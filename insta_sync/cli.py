"""Command-line entry point for Insta360 GO Ultra sync service."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ConfigStore, DEFAULT_CONFIG_PATH
from .server import run_server
from .storage import check_storage_health, initialize_mount_anchor
from .sync_engine import SyncEngine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="insta-sync",
        description="Insta360 GO Ultra Wi-Fi 自动备份与 7 天保留清理工具 (Mac mini + USB 移动硬盘)",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"配置文件路径（默认：{DEFAULT_CONFIG_PATH}）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")

    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动 Web 控制台（推荐配合 launchd 后台常驻）")
    p_serve.add_argument("--host", default=None, help="监听地址（覆盖 config.json）")
    p_serve.add_argument("--port", type=int, default=None, help="监听端口（覆盖 config.json）")

    p_sync = sub.add_parser("sync", help="命令行立即执行一次同步")
    p_sync.add_argument("--dry-run", action="store_true", help="仅模拟扫描，不实际下载和删除")

    sub.add_parser("init-anchor", help="在当前配置的外接移动硬盘目录创建防误写锚点文件")
    sub.add_parser("status", help="检查外接硬盘挂载与配置状态")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    store = ConfigStore(args.config)

    if args.command == "serve":
        run_server(store, host=args.host, port=args.port)
        return 0

    if args.command == "init-anchor":
        cfg = store.load()
        anchor = initialize_mount_anchor(cfg)
        print(f"锚点文件已创建：{anchor}")
        return 0

    if args.command == "status":
        cfg = store.load()
        health = check_storage_health(cfg)
        print(f"配置文件：{store.path}")
        print(f"目标目录：{health.target_dir}")
        print(f"硬盘状态：{'就绪' if health.ready else '未就绪'} - {health.message}")
        print(f"自动切 Wi-Fi：{'开启' if cfg.auto_switch_wifi else '关闭'} (相机: {cfg.camera_wifi_ssid or '未配置'})")
        print(f"保留天数：{cfg.retention_days} 天 | 备份 LRV：{'是' if cfg.backup_lrv else '否'}")
        return 0 if health.ready else 1

    if args.command == "sync":
        engine = SyncEngine(store)
        res = engine.run_blocking(dry_run=args.dry_run)
        print(
            f"结果: {res.state} | 下载: {res.files_downloaded} | 跳过: {res.files_skipped} | "
            f"释放: {res.files_deleted} | 保留近期: {res.files_kept_recent}"
        )
        if res.error_message:
            print(f"错误: {res.error_message}", file=sys.stderr)
        return 0 if res.state == "completed" else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
