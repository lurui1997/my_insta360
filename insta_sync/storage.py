"""External USB drive safety checks, date-based archiving, and SQLite state store."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .config import SyncConfig

# Matches YYYYMMDD inside Insta360 filenames such as:
#   VID_20261220_102030_00_001.mp4
#   LRV_20261220_102030_01_001.lrv
#   IMG_20261220_110512_00_002.jpg
#   PRO_VID_20261220_102030_00_001.mp4
DATE_PATTERN = re.compile(r"(?:^|_)(\d{4})(\d{2})(\d{2})(?:_|$)")


class StorageError(RuntimeError):
    """Raised when the external USB drive is unmounted, missing anchor, or low on space."""


@dataclass
class StorageHealth:
    target_dir: str
    exists: bool
    anchor_ok: bool
    free_gb: float
    total_gb: float
    ready: bool
    message: str


def is_lrv_uri(uri: str) -> bool:
    return uri.lower().endswith(".lrv")


def extract_capture_date(filename: str, fallback_dt: datetime | None = None) -> date:
    """Extract YYYY-MM-DD capture date from an Insta360 filename."""
    m = DATE_PATTERN.search(filename)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    if fallback_dt is not None:
        return fallback_dt.date()
    return datetime.now().date()


def build_destination_path(target_dir: Path, uri: str, capture_date: date) -> Path:
    """Build `<target_dir>/<YYYY>/<YYYY-MM-DD>/<filename>`."""
    filename = Path(uri).name
    return target_dir / f"{capture_date.year:04d}" / capture_date.isoformat() / filename


def check_storage_health(config: SyncConfig) -> StorageHealth:
    target = Path(config.target_dir).expanduser()
    exists = target.exists() and target.is_dir()
    anchor_path = target / config.anchor_filename
    anchor_ok = (not config.require_mount_anchor) or anchor_path.is_file()

    free_gb = 0.0
    total_gb = 0.0
    if exists:
        usage = shutil.disk_usage(target)
        free_gb = round(usage.free / (1024**3), 2)
        total_gb = round(usage.total / (1024**3), 2)

    if not exists:
        return StorageHealth(
            target_dir=str(target),
            exists=False,
            anchor_ok=False,
            free_gb=0.0,
            total_gb=0.0,
            ready=False,
            message=f"目标目录不存在（移动硬盘可能未挂载）: {target}",
        )
    if not anchor_ok:
        return StorageHealth(
            target_dir=str(target),
            exists=True,
            anchor_ok=False,
            free_gb=free_gb,
            total_gb=total_gb,
            ready=False,
            message=f"未找到外接硬盘锚点文件 {anchor_path}，请先点击“初始化硬盘锚点”以防误写 Mac 内置硬盘",
        )
    if free_gb < config.min_free_gb:
        return StorageHealth(
            target_dir=str(target),
            exists=True,
            anchor_ok=True,
            free_gb=free_gb,
            total_gb=total_gb,
            ready=False,
            message=f"硬盘剩余空间不足 ({free_gb:.2f} GB < {config.min_free_gb:.2f} GB)",
        )
    return StorageHealth(
        target_dir=str(target),
        exists=True,
        anchor_ok=True,
        free_gb=free_gb,
        total_gb=total_gb,
        ready=True,
        message=f"移动硬盘就绪，剩余 {free_gb:.2f} GB / 总计 {total_gb:.2f} GB",
    )


def initialize_mount_anchor(config: SyncConfig) -> Path:
    """Create the target directory and anchor file on the connected USB drive."""
    target = Path(config.target_dir).expanduser()
    # Guard against creating a fake folder under /Volumes/<Name> when volume is not mounted on macOS
    parts = target.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        volume_root = Path("/") / "Volumes" / parts[2]
        if not volume_root.exists():
            raise StorageError(f"卷 {volume_root} 不存在，请先插入并挂载移动硬盘")
    target.mkdir(parents=True, exist_ok=True)
    anchor = target / config.anchor_filename
    anchor.write_text(
        f"my_insta360 external drive anchor\ncreated_at={datetime.now(timezone.utc).isoformat()}\n",
        encoding="utf-8",
    )
    return anchor


class StateStore:
    """Thread-safe SQLite database tracking backed-up files and sync runs."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS synced_files (
                    uri TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    capture_date TEXT NOT NULL,
                    is_lrv INTEGER NOT NULL DEFAULT 0,
                    backed_up_at TEXT NOT NULL,
                    deleted_from_camera_at TEXT
                );

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    files_total INTEGER NOT NULL DEFAULT 0,
                    files_downloaded INTEGER NOT NULL DEFAULT 0,
                    files_skipped INTEGER NOT NULL DEFAULT 0,
                    files_deleted INTEGER NOT NULL DEFAULT 0,
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    bytes_freed INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT DEFAULT ''
                );
                """
            )

    def get_file(self, uri: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM synced_files WHERE uri = ?", (uri,)).fetchone()
            return dict(row) if row else None

    def upsert_backed_up_file(
        self,
        uri: str,
        filename: str,
        local_path: str,
        size_bytes: int,
        sha256: str,
        capture_date: date,
        is_lrv: bool,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO synced_files
                    (uri, filename, local_path, size_bytes, sha256, capture_date, is_lrv, backed_up_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(uri) DO UPDATE SET
                    local_path = excluded.local_path,
                    size_bytes = excluded.size_bytes,
                    sha256 = CASE WHEN excluded.sha256 != '' THEN excluded.sha256 ELSE synced_files.sha256 END,
                    capture_date = excluded.capture_date,
                    is_lrv = excluded.is_lrv,
                    backed_up_at = excluded.backed_up_at
                """,
                (uri, filename, local_path, size_bytes, sha256, capture_date.isoformat(), int(is_lrv), now),
            )

    def mark_deleted_from_camera(self, uri: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE synced_files SET deleted_from_camera_at = ? WHERE uri = ?",
                (now, uri),
            )

    def list_files(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM synced_files
                ORDER BY capture_date DESC, filename DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_run(self, mode: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (started_at, mode, status) VALUES (?, ?, ?)",
                (now, mode, "running"),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        files_total: int,
        files_downloaded: int,
        files_skipped: int,
        files_deleted: int,
        bytes_downloaded: int,
        bytes_freed: int,
        error_message: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE sync_runs SET
                    finished_at = ?,
                    status = ?,
                    files_total = ?,
                    files_downloaded = ?,
                    files_skipped = ?,
                    files_deleted = ?,
                    bytes_downloaded = ?,
                    bytes_freed = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    now,
                    status,
                    files_total,
                    files_downloaded,
                    files_skipped,
                    files_deleted,
                    bytes_downloaded,
                    bytes_freed,
                    error_message,
                    run_id,
                ),
            )

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
