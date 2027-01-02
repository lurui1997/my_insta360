"""Dependency-free HTTP Web server and Mobile Remote Drive API for Mac mini."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import socket
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .config import ConfigStore
from .drive_power import DrivePowerManager
from .storage import (
    StateStore,
    StorageError,
    build_destination_path,
    extract_capture_date,
    initialize_mount_anchor,
    is_lrv_uri,
)
from .sync_engine import SyncEngine
from .transfer import compute_sha256
from .wifi import detect_wifi_interface, get_current_ssid

log = logging.getLogger("insta_sync.server")

WEB_DIR = Path(__file__).parent / "web"


def get_local_ips() -> list[str]:
    """Best-effort discovery of non-loopback IPv4 addresses for mobile pairing."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            addr = info[4][0]
            if addr and not addr.startswith("127.") and addr not in ips:
                ips.append(addr)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            addr = s.getsockname()[0]
            if addr and not addr.startswith("127.") and addr not in ips:
                ips.insert(0, addr)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def _safe_resolve_under(base_dir: Path, rel_path: str) -> Path:
    """Resolve a user-supplied relative path strictly inside base_dir."""
    base = base_dir.resolve()
    cleaned = rel_path.lstrip("/").strip()
    if ".." in Path(cleaned).parts:
        raise PermissionError("非法路径访问")
    target = (base / cleaned).resolve() if cleaned else base
    if target != base and base not in target.parents:
        raise PermissionError("非法路径访问")
    return target


class SyncWebApp:
    """Holds shared state for the HTTP server, HDD power manager, and sync engine."""

    def __init__(
        self,
        config_store: ConfigStore,
        engine: SyncEngine | None = None,
        drive_power: DrivePowerManager | None = None,
    ):
        self.config_store = config_store
        self.drive_power = drive_power or (
            engine.drive_power if engine is not None else DrivePowerManager(config_store)
        )
        self.engine = engine or SyncEngine(config_store, drive_power=self.drive_power)
        self.drive_power.start_watchdog()

    def get_system_info(self) -> dict[str, Any]:
        cfg = self.config_store.load()
        return {
            "version": __version__,
            "auth_required": bool(cfg.api_token),
            "port": cfg.server_port,
            "local_ips": get_local_ips(),
        }

    def get_dashboard_state(self, *, probe_storage: bool = False) -> dict[str, Any]:
        cfg = self.config_store.load()
        drive_info = self.drive_power.get_status(probe=probe_storage)
        iface = cfg.wifi_interface or detect_wifi_interface()
        current_ssid = get_current_ssid(iface)
        engine_state = self.engine.get_status()
        return {
            "status": engine_state["status"],
            "logs": engine_state["logs"],
            "storage": drive_info["storage"],
            "drive_power": {k: v for k, v in drive_info.items() if k != "storage"},
            "wifi": {
                "interface": iface,
                "current_ssid": current_ssid,
                "auto_switch_wifi": cfg.auto_switch_wifi,
                "camera_wifi_ssid": cfg.camera_wifi_ssid,
                "home_wifi_ssid": cfg.home_wifi_ssid,
            },
            "server": {
                "version": __version__,
                "port": cfg.server_port,
                "local_ips": get_local_ips(),
                "auth_required": bool(cfg.api_token),
            },
        }

    def get_history(self) -> dict[str, Any]:
        cfg = self.config_store.load()
        db_path = cfg.effective_db_path()
        if not db_path.exists():
            return {"runs": [], "files": []}
        store = StateStore(db_path)
        return {
            "runs": store.list_runs(limit=50),
            "files": store.list_files(limit=300),
        }

    def get_backed_up_uris(self) -> dict[str, Any]:
        """Reads internal SSD SQLite ONLY — never touches or wakes the external HDD."""
        cfg = self.config_store.load()
        db_path = cfg.effective_db_path()
        if not db_path.exists():
            return {"uris": [], "count": 0, "files": []}
        store = StateStore(db_path)
        rows = store.list_files(limit=5000)
        files = [
            {
                "uri": r["uri"],
                "filename": r["filename"],
                "size_bytes": r["size_bytes"],
                "capture_date": r["capture_date"],
                "is_lrv": bool(r["is_lrv"]),
                "deleted_from_camera_at": r["deleted_from_camera_at"],
            }
            for r in rows
        ]
        return {
            "uris": [f["uri"] for f in files],
            "count": len(files),
            "files": files,
        }

    def get_upload_status(self, filename: str) -> dict[str, Any]:
        clean_name = Path(filename).name
        if not clean_name or clean_name in (".", ".."):
            raise ValueError("无效文件名")
        cfg = self.config_store.load()
        target_root = Path(cfg.target_dir).expanduser()
        cap_date = extract_capture_date(clean_name)
        dest_path = build_destination_path(target_root, clean_name, cap_date)
        part_path = dest_path.with_name(dest_path.name + ".part")

        with self.drive_power.active_session():
            exists_final = dest_path.is_file()
            final_size = dest_path.stat().st_size if exists_final else 0
            part_size = part_path.stat().st_size if part_path.is_file() else 0
            rel_path = dest_path.resolve().relative_to(target_root.resolve()).as_posix()
            return {
                "filename": clean_name,
                "exists_final": exists_final,
                "final_size": final_size,
                "part_size": part_size,
                "path": rel_path,
            }

    def list_drive_entries(self, rel_path: str = "") -> dict[str, Any]:
        cfg = self.config_store.load()
        target_root = Path(cfg.target_dir).expanduser()
        with self.drive_power.active_session():
            folder = _safe_resolve_under(target_root, rel_path)
            if not folder.exists() or not folder.is_dir():
                raise FileNotFoundError(f"目录不存在: {rel_path or '/'}")

            entries: list[dict[str, Any]] = []
            for item in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if item.name.startswith("."):
                    continue
                stat = item.stat()
                item_rel = item.relative_to(target_root.resolve()).as_posix()
                entries.append(
                    {
                        "name": item.name,
                        "path": item_rel,
                        "is_dir": item.is_dir(),
                        "size_bytes": 0 if item.is_dir() else stat.st_size,
                        "mtime": int(stat.st_mtime),
                    }
                )
            return {
                "path": rel_path.strip("/"),
                "entries": entries,
            }

    def delete_drive_file(self, rel_path: str) -> dict[str, Any]:
        if not rel_path.strip("/"):
            raise PermissionError("不能删除根目录")
        cfg = self.config_store.load()
        target_root = Path(cfg.target_dir).expanduser()
        with self.drive_power.active_session():
            target = _safe_resolve_under(target_root, rel_path)
            if not target.exists():
                raise FileNotFoundError(f"文件不存在: {rel_path}")
            if target.is_dir():
                raise PermissionError("暂不支持直接删除整个目录，请先删除目录内文件")
            size = target.stat().st_size
            target.unlink()
            return {"ok": True, "deleted": rel_path, "bytes_freed": size}

    def handle_chunk_upload(
        self,
        *,
        filename: str,
        camera_uri: str,
        offset: int,
        total_size: int,
        chunk_data: bytes,
        expected_sha256: str = "",
    ) -> dict[str, Any]:
        clean_name = Path(filename).name
        if not clean_name or clean_name in (".", ".."):
            raise ValueError("无效文件名")
        if offset < 0 or total_size <= 0 or offset + len(chunk_data) > total_size:
            raise ValueError("无效的分片偏移或总大小")

        cfg = self.config_store.load()
        target_root = Path(cfg.target_dir).expanduser()
        cap_date = extract_capture_date(clean_name)
        dest_path = build_destination_path(target_root, clean_name, cap_date)
        part_path = dest_path.with_name(dest_path.name + ".part")

        with self.drive_power.active_session():
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            if offset > 0:
                if not part_path.exists():
                    raise ValueError("断点续传分片文件不存在，请从 offset=0 重新上传")
                current_part_size = part_path.stat().st_size
                if current_part_size < offset:
                    raise ValueError(
                        f"断点偏移超出已有分片大小: offset={offset} > part_size={current_part_size}"
                    )
                mode = "r+b"
            else:
                mode = "wb"

            with part_path.open(mode) as f:
                if mode == "r+b":
                    f.seek(offset)
                    f.truncate(offset)
                f.write(chunk_data)
                f.flush()
                os.fsync(f.fileno())

            written_end = offset + len(chunk_data)
            completed = written_end == total_size

            if not completed:
                return {
                    "ok": True,
                    "completed": False,
                    "received_bytes": written_end,
                    "total_bytes": total_size,
                }

            actual_size = part_path.stat().st_size
            if actual_size != total_size:
                raise ValueError(f"文件大小校验失败: 实际 {actual_size} != 预期 {total_size}")

            actual_sha256 = compute_sha256(part_path)
            if expected_sha256 and actual_sha256.lower() != expected_sha256.lower():
                part_path.unlink(missing_ok=True)
                raise ValueError("SHA-256 校验失败，已清理损坏分片，请重新上传")

            os.replace(part_path, dest_path)

            state_store = StateStore(cfg.effective_db_path())
            uri = camera_uri or f"/DCIM/Camera01/{clean_name}"
            state_store.upsert_backed_up_file(
                uri=uri,
                filename=clean_name,
                local_path=str(dest_path),
                size_bytes=actual_size,
                sha256=actual_sha256,
                capture_date=cap_date,
                is_lrv=is_lrv_uri(clean_name),
            )
            rel_saved = dest_path.resolve().relative_to(target_root.resolve()).as_posix()
            drive_snap = self.drive_power.get_status(probe=False)
            return {
                "ok": True,
                "completed": True,
                "path": rel_saved,
                "size_bytes": actual_size,
                "sha256": actual_sha256,
                "drive_power": {k: v for k, v in drive_snap.items() if k != "storage"},
            }


def make_handler(app: SyncWebApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("%s - %s", self.address_string(), fmt % args)

        def _check_auth(self, *, allow_query_token: bool = False, qs: dict[str, list[str]] | None = None) -> bool:
            cfg = app.config_store.load()
            if not cfg.api_token:
                return True
            token = self.headers.get("X-API-Token", "")
            if not token:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    token = auth[7:].strip()
            if not token and allow_query_token and qs is not None:
                token = qs.get("token", [""])[0]
            if token != cfg.api_token:
                self._send_json({"error": "未授权访问（API Token 无效）"}, status=HTTPStatus.UNAUTHORIZED)
                return False
            return True

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, Authorization, X-API-Token, X-Filename, X-Camera-Uri, X-Offset, X-Total-Size, X-Expected-Sha256",
            )
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                html_path = WEB_DIR / "index.html"
                body = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                return

            if path == "/api/system/info":
                info = app.get_system_info()
                info["port"] = self.server.server_address[1]
                self._send_json(info)
                return

            allow_q = path == "/api/drive/download"
            if not self._check_auth(allow_query_token=allow_q, qs=qs):
                return

            if path == "/api/status":
                probe = qs.get("probe", ["0"])[0] in ("1", "true", "yes")
                self._send_json(app.get_dashboard_state(probe_storage=probe))
                return

            if path == "/api/config":
                cfg = app.config_store.load()
                self._send_json(cfg.to_dict(mask_secrets=True))
                return

            if path == "/api/history":
                self._send_json(app.get_history())
                return

            if path == "/api/backed-up-uris":
                self._send_json(app.get_backed_up_uris())
                return

            if path == "/api/drive/status":
                probe = qs.get("probe", ["0"])[0] in ("1", "true", "yes")
                self._send_json(app.drive_power.get_status(probe=probe))
                return

            if path == "/api/drive/upload-status":
                filename = unquote(qs.get("filename", [""])[0])
                try:
                    self._send_json(app.get_upload_status(filename))
                except (StorageError, ValueError, PermissionError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/drive/files":
                rel = unquote(qs.get("path", [""])[0])
                try:
                    self._send_json(app.list_drive_entries(rel))
                except (StorageError, FileNotFoundError, PermissionError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/drive/download":
                rel = unquote(qs.get("path", [""])[0])
                self._stream_drive_file(rel)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def _stream_drive_file(self, rel_path: str) -> None:
            cfg = app.config_store.load()
            target_root = Path(cfg.target_dir).expanduser()
            try:
                with app.drive_power.active_session():
                    file_path = _safe_resolve_under(target_root, rel_path)
                    if not file_path.is_file():
                        self._send_json({"error": "文件不存在"}, status=HTTPStatus.NOT_FOUND)
                        return
                    total = file_path.stat().st_size
                    ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                    rng = self.headers.get("Range")
                    start, end = 0, max(0, total - 1)
                    status = HTTPStatus.OK
                    if rng and rng.startswith("bytes=") and total > 0:
                        spec = rng[6:].split("-", 1)
                        start = int(spec[0]) if spec[0] else 0
                        end = int(spec[1]) if len(spec) > 1 and spec[1] else total - 1
                        end = min(end, total - 1)
                        if start > end or start >= total:
                            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.end_headers()
                            return
                        status = HTTPStatus.PARTIAL_CONTENT
                    length = 0 if total == 0 else max(0, end - start + 1)
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Content-Length", str(length))
                    if status == HTTPStatus.PARTIAL_CONTENT:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.end_headers()
                    if length > 0:
                        with file_path.open("rb") as f:
                            f.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = f.read(min(1024 * 1024, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
            except (StorageError, PermissionError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except BrokenPipeError:
                pass

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/drive/files":
                rel = unquote(qs.get("path", [""])[0])
                try:
                    self._send_json(app.delete_drive_file(rel))
                except (StorageError, FileNotFoundError, PermissionError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            # Binary chunked upload endpoint (does not parse body as JSON)
            if path == "/api/drive/upload":
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    chunk_data = self.rfile.read(length) if length > 0 else b""
                    filename = unquote(self.headers.get("X-Filename", ""))
                    camera_uri = unquote(self.headers.get("X-Camera-Uri", ""))
                    offset = int(self.headers.get("X-Offset", "0") or "0")
                    total_size = int(self.headers.get("X-Total-Size", str(len(chunk_data))) or "0")
                    expected_sha256 = self.headers.get("X-Expected-Sha256", "")
                    res = app.handle_chunk_upload(
                        filename=filename,
                        camera_uri=camera_uri,
                        offset=offset,
                        total_size=total_size,
                        chunk_data=chunk_data,
                        expected_sha256=expected_sha256,
                    )
                    self._send_json(res)
                except (StorageError, ValueError, PermissionError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"error": f"上传失败: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": f"无效的 JSON 请求体: {exc}"}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/config":
                if app.engine.is_running():
                    self._send_json(
                        {"error": "同步任务进行中，请等待完成后再修改配置"},
                        status=HTTPStatus.CONFLICT,
                    )
                    return
                try:
                    updated = app.config_store.update(body)
                    self._send_json({"ok": True, "config": updated.to_dict(mask_secrets=True)})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/storage/init-anchor":
                try:
                    cfg = app.config_store.load()
                    anchor = initialize_mount_anchor(cfg)
                    health = app.drive_power.wake()
                    self._send_json(
                        {
                            "ok": True,
                            "anchor": str(anchor),
                            "storage": asdict(health),
                            "drive": app.drive_power.get_status(probe=False),
                        }
                    )
                except StorageError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"error": f"初始化锚点失败: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/drive/wake":
                try:
                    health = app.drive_power.wake()
                    self._send_json({"ok": health.ready, "drive": app.drive_power.get_status(probe=False)})
                except StorageError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/drive/sleep":
                try:
                    status_obj = app.drive_power.put_to_sleep()
                    self._send_json({"ok": True, "drive": status_obj})
                except StorageError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
                return

            if path == "/api/sync/start":
                dry_run = bool(body.get("dry_run", False))
                started = app.engine.start_async(dry_run=dry_run)
                if not started:
                    self._send_json({"error": "已有同步任务正在运行"}, status=HTTPStatus.CONFLICT)
                    return
                self._send_json({"ok": True, "dry_run": dry_run})
                return

            if path == "/api/sync/cancel":
                cancelled = app.engine.cancel()
                self._send_json({"ok": cancelled})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return Handler


def create_server(
    config_store: ConfigStore,
    host: str | None = None,
    port: int | None = None,
    engine: SyncEngine | None = None,
) -> tuple[ThreadingHTTPServer, SyncWebApp]:
    cfg = config_store.load()
    bind_host = host if host is not None else cfg.server_host
    bind_port = port if port is not None else cfg.server_port
    app = SyncWebApp(config_store, engine=engine)
    httpd = ThreadingHTTPServer((bind_host, bind_port), make_handler(app))
    httpd.daemon_threads = True
    return httpd, app


def run_server(config_store: ConfigStore, host: str | None = None, port: int | None = None) -> None:
    httpd, app = create_server(config_store, host=host, port=port)
    bind_host, bind_port = httpd.server_address[:2]
    log.info("Insta360 GO Ultra Sync Server listening on http://%s:%d", bind_host, bind_port)
    print(f"Insta360 GO Ultra Sync Server 已启动：http://127.0.0.1:{bind_port}")
    if bind_host == "0.0.0.0":
        for ip in get_local_ips():
            print(f"局域网/Tailscale 设备可访问：http://{ip}:{bind_port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        app.drive_power.stop_watchdog()
        httpd.server_close()
