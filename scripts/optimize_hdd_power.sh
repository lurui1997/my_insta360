#!/usr/bin/env bash
# Optimize macOS power settings for an aging external USB mechanical hard drive (HDD).
# Usage: ./scripts/optimize_hdd_power.sh /Volumes/MySSD 5
set -euo pipefail

VOLUME_PATH="${1:-/Volumes/MySSD}"
SLEEP_MINUTES="${2:-5}"

if [[ "$(uname)" != "Darwin" ]]; then
  echo "此脚本仅适用于 macOS (Mac mini)"
  exit 1
fi

echo "1. 关闭 Spotlight 对外接硬盘的索引，防止 macOS 后台 mds_stores 频繁唤醒磁盘..."
if [[ -d "$VOLUME_PATH" ]]; then
  sudo mdutil -i off "$VOLUME_PATH" || true
  sudo mdutil -d "$VOLUME_PATH" || true
  touch "$VOLUME_PATH/.metadata_never_index" 2>/dev/null || true
else
  echo "警告：当前未挂载 $VOLUME_PATH，跳过 Spotlight 关闭步骤（挂载后可重跑此脚本）"
fi

echo "2. 设置 macOS 硬盘空闲休眠时间为 ${SLEEP_MINUTES} 分钟..."
sudo pmset -a disksleep "$SLEEP_MINUTES"

echo "完成！当前 pmset 磁盘休眠设置："
pmset -g | grep -E "disksleep|sleep" || true
