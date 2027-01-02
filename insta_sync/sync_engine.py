"""End-to-end Insta360 GO Ultra sync orchestrator with 7-day retention and safe deletion."""

from __future__ import annotations

import collections
import logging
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import ConfigStore, SyncConfig
from .drive_power import DrivePowerManager
from .protocol import GoUltraClient
from .storage import (
    StateStore,
    StorageError,
    build_destination_path,
    check_storage_health,
    extract_capture_date,
    is_lrv_uri,
)
from .transfer import (
    TransferCancelled,
    download_file_resumable,
    probe_remote_file,
)
from .wifi import (
    camera_wifi_session,
    prevent_sleep,
    send_macos_notification,
    send_webhook,
)

log = logging.getLogger("insta_sync.engine")


def _fmt_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


@dataclass
class SyncStatus:
    state: str = "idle"  # idle | running | completed | cancelled | failed
    phase: str = ""  # wifi_switching | listing | downloading | deleting | wifi_restoring | done
    mode: str = ""  # sync | dry_run
    run_id: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    files_total: int = 0
    files_processed: int = 0
    files_downloaded: int = 0
    files_skipped: int = 0
    files_deleted: int = 0
    files_kept_recent: int = 0
    bytes_downloaded: int = 0
    bytes_freed: int = 0
    current_file: str = ""
    current_file_done: int = 0
    current_file_total: int = 0
    speed_bps: float = 0.0
    error_message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SyncEngine:
    """Coordinates Web-triggered sync jobs safely on a single-Wi-Fi Mac mini."""

    def __init__(
        self,
        config_store: ConfigStore,
        *,
        drive_power: DrivePowerManager | None = None,
        today_fn=None,
    ):
        self.config_store = config_store
        self.drive_power = drive_power or DrivePowerManager(config_store)
        self._today_fn = today_fn or date.today
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._status = SyncStatus()
        self._logs: collections.deque[str] = collections.deque(maxlen=300)

    def _emit_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        log.info(msg)
        with self._lock:
            self._logs.append(line)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status.to_dict(),
                "logs": list(self._logs),
            }

    def is_running(self) -> bool:
        with self._lock:
            return self._status.state == "running"

    def cancel(self) -> bool:
        if not self.is_running():
            return False
        self._cancel_event.set()
        self._emit_log("收到取消请求，将在当前数据块完成后安全中止并恢复家庭 Wi-Fi...")
        return True

    def start_async(self, *, dry_run: bool = False) -> bool:
        """Start a sync job in a background thread. Returns False if already running."""
        with self._lock:
            if self._status.state == "running":
                return False
            self._cancel_event.clear()
            self._logs.clear()
            self._status = SyncStatus(
                state="running",
                phase="starting",
                mode="dry_run" if dry_run else "sync",
                started_at=datetime.now().isoformat(timespec="seconds"),
            )

        self._worker_thread = threading.Thread(
            target=self._run_job,
            kwargs={"dry_run": dry_run},
            name="insta-sync-job",
            daemon=True,
        )
        self._worker_thread.start()
        return True

    def run_blocking(self, *, dry_run: bool = False) -> SyncStatus:
        """Run a sync job synchronously (useful for CLI and automated tests)."""
        if not self.start_async(dry_run=dry_run):
            raise RuntimeError("已有同步任务正在运行")
        assert self._worker_thread is not None
        self._worker_thread.join()
        with self._lock:
            return SyncStatus(**self._status.to_dict())

    def _update_status(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._status, k, v)

    def _run_job(self, *, dry_run: bool) -> None:
        config = self.config_store.load()
        mode_label = "模拟运行 (Dry-Run)" if dry_run else "同步并按7天策略释放空间"
        self._emit_log(f"开始任务：{mode_label}")

        final_state = "completed"
        error_message = ""

        # 1. Hold active_session() throughout the entire sync so watchdog cannot unmount mid-sync
        try:
            with self.drive_power.active_session() as health:
                self._emit_log(f"外接硬盘检查通过：{health.message}")
                state_store = StateStore(config.effective_db_path())
                run_id = state_store.create_run("dry_run" if dry_run else "sync")
                self._update_status(run_id=run_id)

                target_dir = Path(config.target_dir).expanduser()
                today = self._today_fn()
                cutoff_date = today - timedelta(days=config.retention_days)
                self._emit_log(
                    f"保留策略：相机保留最近 {config.retention_days} 天（拍摄日期 > {cutoff_date.isoformat()}），"
                    f"早于或等于 {cutoff_date.isoformat()} 且已校验落盘的文件将从相机释放"
                )

                try:
                    with prevent_sleep():
                        self._update_status(phase="wifi_switching")
                        with camera_wifi_session(config, emit=self._emit_log):
                            self._update_status(phase="listing")
                            with GoUltraClient(
                                host=config.camera_host,
                                port=config.camera_tcp_port,
                            ) as cam:
                                all_uris = cam.list_files()
                                if not config.backup_lrv:
                                    uris = [u for u in all_uris if not is_lrv_uri(u)]
                                else:
                                    uris = all_uris

                                self._emit_log(
                                    f"相机文件扫描完成：共 {len(all_uris)} 个文件，本次处理 {len(uris)} 个"
                                    f"（含 LRV: {'是' if config.backup_lrv else '否'}）"
                                )
                                self._update_status(files_total=len(uris), phase="downloading")

                                verified_items: list[tuple[str, Path, int, date]] = []

                                for idx, uri in enumerate(uris, start=1):
                                    if self._cancel_event.is_set():
                                        raise TransferCancelled("用户已取消同步")

                                    filename = Path(uri).name
                                    self._update_status(
                                        current_file=filename,
                                        current_file_done=0,
                                        current_file_total=0,
                                        speed_bps=0.0,
                                    )

                                    info = probe_remote_file(
                                        config.camera_host, config.camera_http_port, uri
                                    )
                                    cap_date = extract_capture_date(filename, info.last_modified)
                                    dest_path = build_destination_path(target_dir, uri, cap_date)

                                    # Check if already backed up with matching size
                                    if dest_path.is_file() and info.size_bytes > 0 and dest_path.stat().st_size == info.size_bytes:
                                        state_store.upsert_backed_up_file(
                                            uri=uri,
                                            filename=filename,
                                            local_path=str(dest_path),
                                            size_bytes=info.size_bytes,
                                            sha256="",
                                            capture_date=cap_date,
                                            is_lrv=is_lrv_uri(uri),
                                        )
                                        verified_items.append((uri, dest_path, info.size_bytes, cap_date))
                                        with self._lock:
                                            self._status.files_skipped += 1
                                            self._status.files_processed = idx
                                        self._emit_log(f"[{idx}/{len(uris)}] 已备份跳过：{filename}")
                                        self.drive_power.touch_activity()
                                        continue

                                    if dry_run:
                                        self._emit_log(
                                            f"[{idx}/{len(uris)}] [模拟] 将下载：{filename} ({_fmt_bytes(max(0, info.size_bytes))}) -> {dest_path}"
                                        )
                                        with self._lock:
                                            self._status.files_processed = idx
                                        continue

                                    self._emit_log(
                                        f"[{idx}/{len(uris)}] 正在下载：{filename} ({_fmt_bytes(max(0, info.size_bytes))})..."
                                    )

                                    last_touch = [0.0]

                                    def _progress(done: int, total: int, speed: float) -> None:
                                        self._update_status(
                                            current_file_done=done,
                                            current_file_total=total,
                                            speed_bps=speed,
                                        )
                                        now_m = time.monotonic()
                                        if now_m - last_touch[0] >= 5.0:
                                            last_touch[0] = now_m
                                            self.drive_power.touch_activity()

                                    res = download_file_resumable(
                                        config.camera_host,
                                        config.camera_http_port,
                                        uri,
                                        dest_path,
                                        expected_size=info.size_bytes if info.size_bytes > 0 else None,
                                        verify_ffprobe=config.verify_with_ffprobe,
                                        cancel_event=self._cancel_event,
                                        on_progress=_progress,
                                    )

                                    state_store.upsert_backed_up_file(
                                        uri=uri,
                                        filename=filename,
                                        local_path=str(dest_path),
                                        size_bytes=res.size_bytes,
                                        sha256=res.sha256,
                                        capture_date=cap_date,
                                        is_lrv=is_lrv_uri(uri),
                                    )
                                    verified_items.append((uri, dest_path, res.size_bytes, cap_date))
                                    with self._lock:
                                        self._status.files_downloaded += 1
                                        self._status.bytes_downloaded += res.size_bytes
                                        self._status.files_processed = idx
                                    resume_note = (
                                        f"（断点续传自 {_fmt_bytes(res.resumed_from)}）"
                                        if res.resumed_from > 0
                                        else ""
                                    )
                                    self._emit_log(
                                        f"[{idx}/{len(uris)}] 已落盘校验：{filename} ({_fmt_bytes(res.size_bytes)}){resume_note}"
                                    )
                                    self.drive_power.touch_activity()

                                # 2. Retention-based camera cleanup (strictly verified files older than retention_days)
                                self._update_status(phase="deleting", current_file="", speed_bps=0.0)
                                eligible_delete: list[tuple[str, int]] = []
                                kept_recent = 0

                                for uri, dest_path, expected_bytes, cap_date in verified_items:
                                    if cap_date > cutoff_date:
                                        kept_recent += 1
                                        continue
                                    # Double-check local disk file before scheduling camera deletion
                                    if (
                                        dest_path.is_file()
                                        and dest_path.stat().st_size == expected_bytes
                                        and not dest_path.with_name(dest_path.name + ".part").exists()
                                    ):
                                        eligible_delete.append((uri, expected_bytes))

                                self._update_status(files_kept_recent=kept_recent)

                                if not config.delete_after_backup:
                                    self._emit_log(
                                        f"已关闭自动删除相机文件（符合{config.retention_days}天清理条件的文件有 {len(eligible_delete)} 个）"
                                    )
                                elif dry_run:
                                    self._emit_log(
                                        f"[模拟] 将从相机释放 {len(eligible_delete)} 个超过 {config.retention_days} 天的已备份文件，"
                                        f"保留 {kept_recent} 个近期文件"
                                    )
                                elif eligible_delete:
                                    uris_to_del = [u for u, _ in eligible_delete]
                                    size_map = {u: sz for u, sz in eligible_delete}
                                    self._emit_log(
                                        f"正在释放相机空间：删除 {len(uris_to_del)} 个超过 {config.retention_days} 天的已校验文件..."
                                    )
                                    deleted, failed = cam.delete_files(uris_to_del)
                                    freed = 0
                                    for u in deleted:
                                        state_store.mark_deleted_from_camera(u)
                                        freed += size_map.get(u, 0)
                                    with self._lock:
                                        self._status.files_deleted = len(deleted)
                                        self._status.bytes_freed = freed
                                    self._emit_log(
                                        f"相机空间释放完成：成功删除 {len(deleted)} 个（释放 {_fmt_bytes(freed)}），"
                                        f"失败 {len(failed)} 个，保留近期文件 {kept_recent} 个"
                                    )
                                else:
                                    self._emit_log(
                                        f"暂无超过 {config.retention_days} 天需清理的文件（保留近期文件 {kept_recent} 个）"
                                    )

                        self._update_status(phase="wifi_restoring")
                except TransferCancelled as exc:
                    final_state = "cancelled"
                    error_message = str(exc)
                    self._emit_log(f"任务已取消：{exc}")
                except Exception as exc:
                    final_state = "failed"
                    error_message = str(exc)
                    self._emit_log(f"任务失败：{exc}")
                    log.exception("Sync run failed")
        except StorageError as exc:
            err_msg = str(exc)
            self._emit_log(f"硬盘检查未通过：{err_msg}")
            self._update_status(
                state="failed",
                phase="done",
                finished_at=datetime.now().isoformat(timespec="seconds"),
                error_message=err_msg,
            )
            self._notify(config, "Insta360 同步失败", err_msg)
            return

        # active_session() has exited cleanly; optionally spin down HDD immediately
        if final_state == "completed" and config.sleep_after_sync and not dry_run:
            try:
                self.drive_power.put_to_sleep()
                self._emit_log("已按省电策略安全卸载移动硬盘并进入休眠静音状态")
            except StorageError as exc:
                self._emit_log(f"提示：同步完成，但自动休眠硬盘失败：{exc}")

        finished_at = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._status.state = final_state
            self._status.phase = "done"
            self._status.finished_at = finished_at
            self._status.error_message = error_message
            snap = SyncStatus(**self._status.to_dict())

        state_store.finish_run(
            run_id,
            status=final_state,
            files_total=snap.files_total,
            files_downloaded=snap.files_downloaded,
            files_skipped=snap.files_skipped,
            files_deleted=snap.files_deleted,
            bytes_downloaded=snap.bytes_downloaded,
            bytes_freed=snap.bytes_freed,
            error_message=error_message,
        )

        # Notify after Wi-Fi has been restored to home network
        if final_state == "completed":
            summary = (
                f"下载 {snap.files_downloaded} 个 ({_fmt_bytes(snap.bytes_downloaded)})，"
                f"跳过 {snap.files_skipped} 个，释放相机 {snap.files_deleted} 个 ({_fmt_bytes(snap.bytes_freed)})"
            )
            self._emit_log(f"同步完成！{summary}")
            self._notify(config, "Insta360 GO Ultra 同步完成", summary)
        elif final_state == "failed":
            self._notify(config, "Insta360 GO Ultra 同步失败", error_message)

    def _notify(self, config: SyncConfig, title: str, message: str) -> None:
        if config.notify_macos:
            send_macos_notification(title, message)
        if config.webhook_url:
            send_webhook(config.webhook_url, title, message)
