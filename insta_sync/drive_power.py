"""External HDD power & longevity manager for Mac mini.

Protects aging USB mechanical hard drives by:
1. Never touching the USB drive during routine status polling (cached status).
2. Automatically unmounting (`diskutil unmount`) after an idle timeout so the
   drive spins down, runs silent, and reduces mechanical wear & power draw.
3. On-demand waking (`diskutil mount <volume_uuid>`) only when an active sync,
   upload, browse, or download operation needs the drive.
"""

from __future__ import annotations

import contextlib
import logging
import plistlib
import subprocess
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .config import ConfigStore, SyncConfig
from .storage import StorageError, StorageHealth, check_storage_health
from .wifi import is_macos

log = logging.getLogger("insta_sync.drive_power")


def _extract_volume_root(target_dir: str) -> Path | None:
    p = Path(target_dir).expanduser()
    parts = p.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        return Path("/") / "Volumes" / parts[2]
    return None


def detect_volume_uuid(volume_path: Path) -> str | None:
    """Query macOS diskutil for the Volume UUID so we can re-mount it on demand."""
    if not is_macos() or not volume_path.exists():
        return None
    try:
        raw = subprocess.check_output(
            ["diskutil", "info", "-plist", str(volume_path)],
            timeout=8,
        )
        info = plistlib.loads(raw)
        return info.get("VolumeUUID") or info.get("DiskUUID") or None
    except Exception as exc:
        log.debug("diskutil info failed for %s: %s", volume_path, exc)
        return None


class DrivePowerManager:
    """Reference-counted on-demand mount & idle spin-down controller."""

    def __init__(self, config_store: ConfigStore):
        self.config_store = config_store
        self._lock = threading.Lock()
        self._active_ops = 0
        self._power_state = "unknown"  # active | sleeping | unknown
        self._last_activity_mono: float = 0.0
        self._last_activity_iso: str | None = None
        self._last_sleep_iso: str | None = None
        self._cached_health: StorageHealth | None = None
        self._stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    def start_watchdog(self) -> None:
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._stop_event.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="hdd-idle-watchdog", daemon=True
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._stop_event.set()

    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(30.0):
            try:
                cfg = self.config_store.load()
                if not cfg.disk_auto_sleep:
                    continue
                with self._lock:
                    if self._active_ops > 0 or self._power_state != "active":
                        continue
                    idle_sec = time.monotonic() - self._last_activity_mono
                if idle_sec >= cfg.disk_idle_sleep_minutes * 60:
                    log.info(
                        "External HDD idle for %.1f min (>= %d min); putting to sleep...",
                        idle_sec / 60.0,
                        cfg.disk_idle_sleep_minutes,
                    )
                    self.put_to_sleep()
            except Exception as exc:
                log.debug("HDD watchdog tick error: %s", exc)

    def touch_activity(self) -> None:
        """Refresh the HDD idle timer during active streaming or downloads."""
        with self._lock:
            self._last_activity_mono = time.monotonic()
            self._last_activity_iso = datetime.now().isoformat(timespec="seconds")

    def get_status(self, *, probe: bool = False) -> dict[str, Any]:
        """Return drive power & storage status.

        When probe=False (default for routine Web/App polling), returns cached
        health without issuing any filesystem calls so a sleeping HDD stays spun down.
        """
        cfg = self.config_store.load()
        if probe:
            health = check_storage_health(cfg)
            with self._lock:
                self._cached_health = health
                if health.ready:
                    self._power_state = "active"
                    self._last_activity_mono = time.monotonic()
                    self._last_activity_iso = datetime.now().isoformat(timespec="seconds")
                elif self._power_state == "unknown":
                    self._power_state = "sleeping" if not health.exists else "active"

        with self._lock:
            cached = self._cached_health
            idle_seconds = (
                int(time.monotonic() - self._last_activity_mono)
                if self._power_state == "active" and self._last_activity_mono > 0
                else None
            )
            idle_remaining_seconds = (
                max(0, cfg.disk_idle_sleep_minutes * 60 - idle_seconds)
                if (
                    self._power_state == "active"
                    and cfg.disk_auto_sleep
                    and self._active_ops == 0
                    and idle_seconds is not None
                )
                else None
            )
            state_snapshot = {
                "power_state": self._power_state,
                "active_ops": self._active_ops,
                "auto_sleep": cfg.disk_auto_sleep,
                "idle_sleep_minutes": cfg.disk_idle_sleep_minutes,
                "sleep_after_sync": cfg.sleep_after_sync,
                "idle_seconds": idle_seconds,
                "idle_remaining_seconds": idle_remaining_seconds,
                "last_activity_at": self._last_activity_iso,
                "last_sleep_at": self._last_sleep_iso,
                "volume_uuid": cfg.disk_volume_uuid,
                "storage": asdict(cached)
                if cached is not None
                else {
                    "target_dir": cfg.target_dir,
                    "exists": False,
                    "anchor_ok": False,
                    "free_gb": 0.0,
                    "total_gb": 0.0,
                    "ready": False,
                    "message": "硬盘当前处于省电惰性状态（未唤醒探测，点击“唤醒硬盘”以访问）",
                },
            }
        return state_snapshot

    def wake(self) -> StorageHealth:
        """Mount the external HDD on demand (macOS) and verify storage health."""
        cfg = self.config_store.load()
        vol_root = _extract_volume_root(cfg.target_dir)

        if is_macos() and vol_root is not None and not vol_root.exists():
            target_id = cfg.disk_volume_uuid
            if not target_id:
                raise StorageError(
                    f"移动硬盘 {vol_root} 当前未挂载，且尚未记录 Volume UUID。"
                    "请先在 macOS 挂载一次硬盘并点击“唤醒硬盘”自动记录 UUID。"
                )
            log.info("Waking external HDD via diskutil mount %s", target_id)
            proc = subprocess.run(
                ["diskutil", "mount", target_id],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip()
                raise StorageError(f"唤醒挂载移动硬盘失败: {msg}")
            # Give macOS a moment to register the mount point
            for _ in range(10):
                if vol_root.exists():
                    break
                time.sleep(0.5)

        health = check_storage_health(cfg)
        if health.ready and is_macos() and vol_root is not None and not cfg.disk_volume_uuid:
            uuid = detect_volume_uuid(vol_root)
            if uuid:
                self.config_store.update({"disk_volume_uuid": uuid})
                log.info("Saved external HDD Volume UUID: %s", uuid)

        with self._lock:
            self._cached_health = health
            if health.exists:
                self._power_state = "active"
                self._last_activity_mono = time.monotonic()
                self._last_activity_iso = datetime.now().isoformat(timespec="seconds")
        return health

    def put_to_sleep(self) -> dict[str, Any]:
        """Unmount external HDD on macOS so mechanical platters spin down and go silent."""
        with self._lock:
            if self._active_ops > 0:
                raise StorageError("当前有正在进行的读写/同步任务，无法让移动硬盘休眠")

        cfg = self.config_store.load()
        vol_root = _extract_volume_root(cfg.target_dir)

        if is_macos() and vol_root is not None and vol_root.exists():
            # Save Volume UUID before unmounting so we can wake it later!
            if not cfg.disk_volume_uuid:
                uuid = detect_volume_uuid(vol_root)
                if uuid:
                    self.config_store.update({"disk_volume_uuid": uuid})

            log.info("Putting external HDD to sleep via diskutil unmount %s", vol_root)
            proc = subprocess.run(
                ["diskutil", "unmount", str(vol_root)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip()
                raise StorageError(f"安全卸载硬盘失败（可能有其他程序占用）: {msg}")

        with self._lock:
            self._power_state = "sleeping"
            self._last_sleep_iso = datetime.now().isoformat(timespec="seconds")
            if self._cached_health is not None:
                self._cached_health = StorageHealth(
                    target_dir=self._cached_health.target_dir,
                    exists=False,
                    anchor_ok=self._cached_health.anchor_ok,
                    free_gb=self._cached_health.free_gb,
                    total_gb=self._cached_health.total_gb,
                    ready=False,
                    message="移动硬盘已安全卸载并进入休眠静音状态",
                )
        return self.get_status(probe=False)

    @contextlib.contextmanager
    def active_session(self) -> Iterator[StorageHealth]:
        """Wake HDD, hold an active-op lock during I/O, and refresh idle timer on exit."""
        with self._lock:
            self._active_ops += 1
            need_full_wake = (
                self._power_state != "active"
                or self._cached_health is None
                or not self._cached_health.ready
            )
            cached = self._cached_health

        try:
            if need_full_wake:
                health = self.wake()
            else:
                cfg = self.config_store.load()
                target = Path(cfg.target_dir).expanduser()
                if not target.exists():
                    health = self.wake()
                else:
                    health = cached  # type: ignore[assignment]
                    self.touch_activity()
            if not health.ready:
                raise StorageError(health.message)
            yield health
        finally:
            with self._lock:
                self._active_ops = max(0, self._active_ops - 1)
                self._last_activity_mono = time.monotonic()
                self._last_activity_iso = datetime.now().isoformat(timespec="seconds")
