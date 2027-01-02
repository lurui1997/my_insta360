"""macOS Wi-Fi auto-switching, sleep prevention, and notification helpers."""

from __future__ import annotations

import contextlib
import json
import logging
import platform
import re
import socket
import subprocess
import time
import urllib.request
from typing import Callable, Iterator

from .config import SyncConfig

log = logging.getLogger("insta_sync.wifi")


class WifiError(RuntimeError):
    """Raised when Wi-Fi switching or camera reachability fails."""


def is_macos() -> bool:
    return platform.system() == "Darwin"


def detect_wifi_interface() -> str:
    """Detect the Wi-Fi device name on macOS (typically en0)."""
    if not is_macos():
        return "en0"
    try:
        out = subprocess.check_output(
            ["networksetup", "-listallhardwareports"], text=True, timeout=5
        )
        blocks = out.split("\n\n")
        for block in blocks:
            if "Wi-Fi" in block or "AirPort" in block:
                m = re.search(r"Device:\s*(\S+)", block)
                if m:
                    return m.group(1)
    except Exception as exc:
        log.warning("Failed to detect Wi-Fi interface: %s", exc)
    return "en0"


def get_current_ssid(interface: str) -> str | None:
    """Best-effort detection of currently connected Wi-Fi SSID on macOS."""
    if not is_macos():
        return None
    try:
        out = subprocess.check_output(
            ["networksetup", "-getairportnetwork", interface],
            text=True,
            stderr=subprocess.STDOUT,
            timeout=5,
        ).strip()
        m = re.search(r"Current Wi-Fi Network:\s*(.+)", out)
        if m:
            ssid = m.group(1).strip()
            if ssid and "<redacted>" not in ssid.lower():
                return ssid
    except Exception as exc:
        log.debug("networksetup -getairportnetwork failed: %s", exc)
    return None


def connect_wifi(interface: str, ssid: str, password: str = "") -> None:
    """Connect macOS Wi-Fi interface to the target SSID."""
    if not is_macos():
        raise WifiError("自动切换 Wi-Fi 仅在 macOS 上支持")
    if not ssid:
        raise WifiError("未配置目标 Wi-Fi SSID")

    cmd = ["networksetup", "-setairportnetwork", interface, ssid]
    if password:
        cmd.append(password)

    log.info("Switching Wi-Fi (%s) to SSID: %s", interface, ssid)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0 or "Failed to join" in combined or "Could not find network" in combined:
        raise WifiError(f"连接 Wi-Fi '{ssid}' 失败: {combined or f'exit={proc.returncode}'}")


def wait_for_camera_port(host: str, port: int, timeout: float = 25.0) -> bool:
    """Poll until the camera's TCP control port accepts connections."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=2.0):
                return True
        except OSError:
            time.sleep(1.0)
    return False


@contextlib.contextmanager
def prevent_sleep() -> Iterator[None]:
    """Keep Mac mini awake during file transfers using `caffeinate -i`."""
    proc = None
    if is_macos():
        try:
            proc = subprocess.Popen(
                ["caffeinate", "-i", "-s"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            log.debug("Could not start caffeinate: %s", exc)
    try:
        yield
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


@contextlib.contextmanager
def camera_wifi_session(
    config: SyncConfig,
    emit: Callable[[str], None] | None = None,
) -> Iterator[None]:
    """Context manager that switches Mac mini Wi-Fi to the camera and ALWAYS restores home Wi-Fi."""
    def _log(msg: str) -> None:
        log.info(msg)
        if emit:
            emit(msg)

    if not config.auto_switch_wifi:
        _log("已关闭自动切换 Wi-Fi，直接尝试连接相机...")
        if not wait_for_camera_port(config.camera_host, config.camera_tcp_port, timeout=10.0):
            raise WifiError(
                f"无法连接相机 {config.camera_host}:{config.camera_tcp_port}，请确认已手动连接到相机 Wi-Fi"
            )
        yield
        return

    if not is_macos():
        # Allow local development / testing on Linux against mock camera
        _log("非 macOS 环境，跳过系统 Wi-Fi 切换，直接连接相机地址")
        if not wait_for_camera_port(config.camera_host, config.camera_tcp_port, timeout=5.0):
            raise WifiError(f"无法连接相机 {config.camera_host}:{config.camera_tcp_port}")
        yield
        return

    if not config.camera_wifi_ssid:
        raise WifiError("已启用自动切换 Wi-Fi，但未配置相机热点名称 (camera_wifi_ssid)")

    iface = config.wifi_interface or detect_wifi_interface()
    detected_ssid = get_current_ssid(iface)
    restore_ssid = config.home_wifi_ssid or detected_ssid or ""
    restore_password = config.home_wifi_password

    if not restore_ssid:
        _log("警告：未能自动读取当前家庭 Wi-Fi 名称，建议在设置中填写“家庭 Wi-Fi 名称”以确保同步后自动切回")

    switched = False
    try:
        if detected_ssid != config.camera_wifi_ssid:
            _log(f"正在切换 Wi-Fi ({iface}) 到相机热点: {config.camera_wifi_ssid} ...")
            connect_wifi(iface, config.camera_wifi_ssid, config.camera_wifi_password)
            switched = True
        else:
            _log(f"当前已连接相机热点: {config.camera_wifi_ssid}")

        _log(f"等待相机 {config.camera_host}:{config.camera_tcp_port} 就绪...")
        if not wait_for_camera_port(
            config.camera_host, config.camera_tcp_port, timeout=float(config.wifi_connect_timeout)
        ):
            raise WifiError(
                f"已连接热点 {config.camera_wifi_ssid}，但 {config.wifi_connect_timeout} 秒内无法连通 "
                f"{config.camera_host}:{config.camera_tcp_port}"
            )
        yield
    finally:
        if switched and restore_ssid and restore_ssid != config.camera_wifi_ssid:
            _log(f"正在将 Wi-Fi ({iface}) 切回家庭网络: {restore_ssid} ...")
            restored = False
            for attempt in range(1, 4):
                try:
                    connect_wifi(iface, restore_ssid, restore_password)
                    restored = True
                    _log(f"已恢复家庭 Wi-Fi: {restore_ssid}")
                    break
                except Exception as exc:
                    _log(f"第 {attempt} 次切回家庭 Wi-Fi 失败: {exc}")
                    time.sleep(2.0)
            if not restored:
                _log(f"警告：未能自动切回家庭 Wi-Fi ({restore_ssid})，请在 Mac mini 上手动检查网络")


def send_macos_notification(title: str, message: str) -> None:
    if not is_macos():
        return
    safe_title = title.replace('"', '\\"')
    safe_msg = message.replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
    except Exception as exc:
        log.debug("macOS notification failed: %s", exc)


def send_webhook(webhook_url: str, title: str, message: str) -> None:
    if not webhook_url:
        return
    try:
        payload = json.dumps({"title": title, "body": message, "text": f"{title}: {message}"}).encode(
            "utf-8"
        )
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception as exc:
        log.warning("Webhook notification failed: %s", exc)
