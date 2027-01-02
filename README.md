# Insta360 GO Ultra 无线备份控制台 & 老旧硬盘省电中枢 (Mac mini)

零外部依赖的 Python 3.10+ 服务端与响应式 Web Studio 控制台，专为 **Insta360 GO Ultra + Mac mini + 外接移动硬盘（尤其是老旧机械硬盘）** 打造，并与三端适配的 Flutter 移动 App（[lurui1997/insta360-mobile-sync](https://github.com/lurui1997/insta360-mobile-sync)）深度协同。

## 核心能力

1. **Insta360 GO Ultra 双通道原生协议**
   - `TCP:6666`（Protobuf + 2 秒心跳保活）获取文件列表与批量安全释放空间；
   - `HTTP:80` 单文件串行流式下载，支持 `Range` 断点续传与 `.part` 原子落盘；
   - 自动按拍摄日期归档：`<target_dir>/<YYYY>/<YYYY-MM-DD>/<filename>`，完整备份 `.lrv` 代理视频。
2. **老旧机械移动硬盘寿命与省电控制（核心特性）**
   - **状态库位于内置 SSD**：`~/.local/share/my_insta360/sync_state.db`，查历史/同步索引零触盘。
   - **惰性状态查询**：`/api/status`、`/api/drive/status`、`/api/backed-up-uris` 默认不探测外接硬盘，绝不把休眠磁盘频繁唤醒。
   - **按需唤醒 + 读写加锁 + 空闲自动卸载停转**：读写/同步期间持有 `active_session()` 引用计数锁防止中途误卸载；默认空闲 5 分钟后自动 `diskutil unmount` 让老硬盘彻底停转静音，也支持同步完成后立即休眠（`sleep_after_sync`）。
   - **macOS 系统级优化脚本**：`scripts/optimize_hdd_power.sh` 自动关闭 Spotlight 扫盘并配置 `pmset disksleep`。
3. **远程移动硬盘与手机 App 协同 API**
   - `/api/system/info`：免鉴权返回版本、是否需要 Token 及本机局域网接入地址。
   - `/api/backed-up-uris`：静默返回已备份清单（零触盘）。
   - `/api/drive/upload-status` + `/api/drive/upload`：2 MiB 分片断点续传上传 + **SHA-256 校验（损坏自动清理 `.part`）**。
   - `/api/drive/files`、`/api/drive/download`（支持 `Range` 拖拽预览与下载）、`/api/drive/wake`、`/api/drive/sleep`、可选 `X-API-Token` 鉴权。
4. **Precision Studio Web 控制台（桌面 + 手机底部导航）**
   - **同步中枢**：HDD 休眠状态、容量条、空闲倒计时、一键同步、模拟预览、实时速率与可复制日志。
   - **远程硬盘**：休眠保护门禁、面包屑浏览、实时筛选、**视频/照片弹窗在线预览**、拖拽分片上传、安全删除确认。
   - **备份记录**：零触盘查看历史同步任务与已备份素材索引。
   - **系统配置**：手机 App 接入 IP 一键复制、硬盘休眠策略、Wi-Fi 自动切换、7 天保留策略与 API Token / Webhook。

## 快速开始（Mac mini）

```bash
# 1. 优化 macOS 对老旧机械硬盘的休眠与关闭 Spotlight 索引
chmod +x scripts/optimize_hdd_power.sh
./scripts/optimize_hdd_power.sh /Volumes/<你的硬盘名> 5

# 2. 启动服务端与 Web Studio 控制台
python3 -m insta_sync.cli serve
```

浏览器打开 `http://127.0.0.1:8765`（或同一局域网/Tailscale 下的手机访问 `http://<Mac-mini-IP>:8765`）。

## 开机自启（macOS LaunchAgent）

```bash
chmod +x scripts/install_launchd.sh
./scripts/install_launchd.sh
```

## 命令行与测试

```bash
python3 -m insta_sync.cli status
python3 -m insta_sync.cli sync --dry-run
python3 -m insta_sync.cli sync

# 运行全部自动化测试（含 Mock 相机、硬盘锁、SHA-256 校验、Range 预览、Token 鉴权）
python3 -m unittest discover -s tests -v
```
