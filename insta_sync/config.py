"""Configuration loading, saving, and validation."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(
    os.environ.get("MY_INSTA360_CONFIG", Path.cwd() / "config.json")
)


@dataclass
class SyncConfig:
    # Camera connection
    camera_host: str = "192.168.42.1"
    camera_tcp_port: int = 6666
    camera_http_port: int = 80

    # macOS Wi-Fi auto-switch (for Wi-Fi-only Mac mini)
    auto_switch_wifi: bool = True
    wifi_interface: str = ""  # Empty = auto-detect (usually en0)
    camera_wifi_ssid: str = ""  # e.g. "GO Ultra XXXXXX.OSC"
    camera_wifi_password: str = "88888888"
    home_wifi_ssid: str = ""  # Recommended to fill in on macOS 14+
    home_wifi_password: str = ""  # Optional if already saved in macOS Keychain
    wifi_connect_timeout: int = 30

    # External USB drive storage & HDD power/longevity protection
    target_dir: str = "/Volumes/MySSD/Insta360"
    require_mount_anchor: bool = True
    anchor_filename: str = ".insta360_vault"
    min_free_gb: float = 5.0
    disk_volume_uuid: str = ""  # Auto-detected via diskutil info on macOS for wake-on-demand
    disk_auto_sleep: bool = True  # Auto-unmount after idle timeout so old HDD spins down
    disk_idle_sleep_minutes: int = 5
    sleep_after_sync: bool = False  # Immediately unmount HDD once a sync job completes

    # Sync & retention policy
    backup_lrv: bool = True
    retention_days: int = 7
    delete_after_backup: bool = True
    verify_with_ffprobe: bool = False

    # Web server, mobile API & notifications
    server_host: str = "0.0.0.0"
    server_port: int = 8765
    api_token: str = ""  # Optional token for remote Flutter App access
    notify_macos: bool = True
    webhook_url: str = ""

    # Runtime / internal: kept on Mac mini internal SSD so SQLite never wakes the external HDD
    state_db_path: str = ""  # Empty = ~/.local/share/my_insta360/sync_state.db

    def to_dict(self, mask_secrets: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if mask_secrets:
            if data.get("camera_wifi_password"):
                data["camera_wifi_password"] = "********"
            if data.get("home_wifi_password"):
                data["home_wifi_password"] = "********"
            if data.get("api_token"):
                data["api_token"] = "********"
        return data

    def effective_db_path(self) -> Path:
        if self.state_db_path:
            return Path(self.state_db_path).expanduser()
        return Path.home() / ".local" / "share" / "my_insta360" / "sync_state.db"


class ConfigStore:
    def __init__(self, path: Path | str = DEFAULT_CONFIG_PATH):
        self.path = Path(path).expanduser()

    def load(self) -> SyncConfig:
        if not self.path.exists():
            cfg = SyncConfig()
            self.save(cfg)
            return cfg
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        valid_keys = {f.name for f in SyncConfig.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid_keys}
        return SyncConfig(**filtered)

    def save(self, config: SyncConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(config.to_dict(mask_secrets=False), indent=2, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def update(self, patch: dict[str, Any]) -> SyncConfig:
        cfg = self.load()
        data = cfg.to_dict(mask_secrets=False)
        valid_keys = set(data.keys())
        for key, value in patch.items():
            if key not in valid_keys:
                continue
            # Keep existing secret if UI sends masked placeholder
            if key in ("camera_wifi_password", "home_wifi_password", "api_token") and value == "********":
                continue
            data[key] = value
        # Basic type coercion
        data["camera_tcp_port"] = int(data["camera_tcp_port"])
        data["camera_http_port"] = int(data["camera_http_port"])
        data["wifi_connect_timeout"] = max(5, int(data["wifi_connect_timeout"]))
        data["min_free_gb"] = max(0.0, float(data["min_free_gb"]))
        data["disk_idle_sleep_minutes"] = max(1, int(data["disk_idle_sleep_minutes"]))
        data["retention_days"] = max(0, int(data["retention_days"]))
        data["server_port"] = int(data["server_port"])
        updated = SyncConfig(**data)
        self.save(updated)
        return updated
