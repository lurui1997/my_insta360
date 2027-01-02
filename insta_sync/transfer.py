"""Resumable HTTP:80 media downloader with atomic .part writes and integrity checks."""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote

log = logging.getLogger("insta_sync.transfer")

CHUNK_SIZE = 1024 * 1024  # 1 MiB


class TransferError(RuntimeError):
    """Raised when downloading or verifying a camera file fails."""


class TransferCancelled(RuntimeError):
    """Raised when a transfer is cancelled by the user."""


@dataclass
class RemoteFileInfo:
    uri: str
    size_bytes: int
    last_modified: datetime | None


@dataclass
class DownloadResult:
    uri: str
    dest_path: Path
    size_bytes: int
    sha256: str
    bytes_transferred: int
    resumed_from: int


def _encode_uri_path(uri: str) -> str:
    path = uri if uri.startswith("/") else "/" + uri
    return quote(path, safe="/-_.~")


def probe_remote_file(
    host: str,
    http_port: int,
    uri: str,
    timeout: float = 10.0,
) -> RemoteFileInfo:
    """Query file size and Last-Modified via HTTP HEAD."""
    conn = http.client.HTTPConnection(host, http_port, timeout=timeout)
    try:
        conn.request("HEAD", _encode_uri_path(uri))
        resp = conn.getresponse()
        resp.read()
        if resp.status != 200:
            raise TransferError(f"HEAD {uri} 返回 HTTP {resp.status}")
        size_hdr = resp.getheader("Content-Length")
        size_bytes = int(size_hdr) if size_hdr is not None else -1
        lm_hdr = resp.getheader("Last-Modified")
        last_modified = None
        if lm_hdr:
            try:
                last_modified = parsedate_to_datetime(lm_hdr)
            except Exception:
                last_modified = None
        return RemoteFileInfo(uri=uri, size_bytes=size_bytes, last_modified=last_modified)
    except OSError as exc:
        raise TransferError(f"探测文件 {uri} 失败: {exc}") from exc
    finally:
        conn.close()


def verify_media_with_ffprobe(path: Path) -> bool:
    """Optional ffprobe check for video files if ffprobe is installed."""
    if shutil.which("ffprobe") is None:
        return True
    ext = path.suffix.lower()
    if ext not in (".mp4", ".insv", ".lrv", ".mov"):
        return True
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration,size",
                "-of",
                "default=noprint_wrappers=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return proc.returncode == 0
    except Exception as exc:
        log.warning("ffprobe check error for %s: %s", path.name, exc)
        return False


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def download_file_resumable(
    host: str,
    http_port: int,
    uri: str,
    dest_path: Path,
    expected_size: int | None = None,
    *,
    timeout: float = 30.0,
    verify_ffprobe: bool = False,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int, float], None] | None = None,
) -> DownloadResult:
    """Download a single file from camera HTTP:80 with Range resume and atomic rename."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")

    resume_offset = 0
    if part_path.exists():
        part_size = part_path.stat().st_size
        if expected_size is not None and expected_size > 0 and part_size >= expected_size:
            part_size = 0
        resume_offset = part_size

    headers: dict[str, str] = {}
    if resume_offset > 0:
        headers["Range"] = f"bytes={resume_offset}-"

    conn = http.client.HTTPConnection(host, http_port, timeout=timeout)
    try:
        conn.request("GET", _encode_uri_path(uri), headers=headers)
        resp = conn.getresponse()

        if resp.status == 206:
            # Resumed partial download
            cr = resp.getheader("Content-Range") or ""
            total_size = expected_size or 0
            if "/" in cr:
                try:
                    total_size = int(cr.rsplit("/", 1)[1])
                except ValueError:
                    pass
            mode = "r+b"
            written = resume_offset
            resumed_from = resume_offset
        elif resp.status == 200:
            # Server returned full file (either fresh or Range ignored)
            cl = resp.getheader("Content-Length")
            total_size = int(cl) if cl is not None else (expected_size or 0)
            mode = "wb"
            written = 0
            resumed_from = 0
        else:
            resp.read()
            raise TransferError(f"GET {uri} 返回 HTTP {resp.status}")

        start_ts = time.monotonic()
        bytes_this_call = 0

        with part_path.open(mode) as f:
            if mode == "r+b":
                f.seek(resume_offset)
                f.truncate(resume_offset)

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    f.flush()
                    os.fsync(f.fileno())
                    raise TransferCancelled("用户已取消同步")

                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                bytes_this_call += len(chunk)

                if on_progress is not None:
                    elapsed = max(0.001, time.monotonic() - start_ts)
                    speed_bps = bytes_this_call / elapsed
                    on_progress(written, total_size, speed_bps)

            f.flush()
            os.fsync(f.fileno())
    except TransferCancelled:
        raise
    except OSError as exc:
        raise TransferError(f"下载 {uri} 中断: {exc}") from exc
    finally:
        conn.close()

    actual_size = part_path.stat().st_size
    if total_size > 0 and actual_size != total_size:
        raise TransferError(
            f"文件 {dest_path.name} 大小校验失败: 实际 {actual_size} 字节 != 预期 {total_size} 字节"
        )
    if expected_size is not None and expected_size > 0 and actual_size != expected_size:
        raise TransferError(
            f"文件 {dest_path.name} 大小与 HEAD 探测不一致: {actual_size} != {expected_size}"
        )

    if verify_ffprobe and not verify_media_with_ffprobe(part_path):
        raise TransferError(f"ffprobe 媒体完整性校验失败: {dest_path.name}")

    sha256 = compute_sha256(part_path)
    os.replace(part_path, dest_path)

    return DownloadResult(
        uri=uri,
        dest_path=dest_path,
        size_bytes=actual_size,
        sha256=sha256,
        bytes_transferred=bytes_this_call,
        resumed_from=resumed_from,
    )
