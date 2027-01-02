# Insta360 GO Ultra 无线备份控制台 (Mac mini + USB 移动硬盘)

零外部依赖的 Python 3.10+ 本地 Web 控制台，专为 **Insta360 GO Ultra + 单 Wi-Fi Mac mini + USB 外接移动硬盘** 场景设计：

- **Web 网页一键触发**：可在 Mac mini 本机浏览器或同一局域网的手机/电脑上访问 `http://<Mac-mini-IP>:8765` 触发同步。
- **单 Wi-Fi 自动切换与恢复**：点击同步后，Mac mini 自动通过 `networksetup` 切换到 Insta360 GO Ultra 热点（`192.168.42.1`），传输与清理完成后无论成功或失败都会**自动切回家庭 Wi-Fi**；手机网页端在短暂断连期间会自动等待重连并展示结果。
- **双通道原生协议**：通过 `TCP:6666`（Protobuf + 2 秒心跳保活）获取文件列表与删除文件，通过 `HTTP:80` 单文件串行流式下载，支持 `Range` 断点续传与 `.part` 原子落盘。
- **备份全部含 `.lrv` + 相机保留最近 7 天**：
  - 将 `.mp4` / `.insv` / `.jpg` 及 `.lrv` 代理文件按拍摄日期归档到外接硬盘：`<target_dir>/<YYYY>/<YYYY-MM-DD>/<filename>`。
  - 仅删除**同时满足以下两个条件**的相机文件：
    1. 拍摄日期早于或等于 `今天 - 7天`（最近 7 天始终保留在相机内）；
    2. 已落盘外接硬盘且字节大小校验通过（无 `.part` 残留）。
- **防写爆 Mac 内置硬盘（挂载锚点守卫）**：每次同步前检查目标路径中的 `.insta360_vault` 锚点文件与剩余空间，防止移动硬盘未挂载时误写入内置 SSD。

---

## 快速开始（Mac mini）

### 1. 启动 Web 服务

需要 Python 3.10+（无需 `pip install` 任何第三方库）：

```bash
python3 -m insta_sync.cli serve
```

启动后打开浏览器访问：
- Mac mini 本机：`http://127.0.0.1:8765`
- 同一 Wi-Fi 下的手机/笔记本：`http://<Mac-mini的局域网IP>:8765`

### 2. 首次配置（在网页端完成）

1. 填入 **相机 Wi-Fi 名称 (SSID)**（例如 `GO Ultra XXXXXX.OSC`）及密码（通常为 `88888888`）。
2. 填入 **家庭 Wi-Fi 名称**（macOS 14+ 出于隐私保护可能隐藏当前 SSID，强烈建议手动填写以便同步后自动切回；若密码已在系统钥匙串中保存可留空）。
3. 填入 **外接移动硬盘目标目录**（例如 `/Volumes/MySSD/Insta360`）。
4. 确认设置：
   - 相机保留最近天数：`7`
   - 同时备份 `.lrv` 代理文件：勾选
   - 校验落盘后自动删除超期相机文件：勾选
5. 点击 **保存配置**，然后点击 **初始化硬盘锚点**（会在外接硬盘目录创建 `.insta360_vault`）。

### 3. 日常使用

1. 打开 Insta360 GO Ultra 电源并开启相机 Wi-Fi。
2. 打开网页控制台：
   - 首次建议先点 **模拟预览（不下载不删除）** 确认连接与文件清单正常。
   - 日常直接点 **一键同步（备份 + 清理超期文件）**。
3. 同步结束后，Mac mini 自动切回家庭 Wi-Fi，并通过 macOS 通知中心（及可选 Webhook）推送汇总结果。

---

## 配置开机自启（macOS LaunchAgent）

```bash
chmod +x scripts/install_launchd.sh
./scripts/install_launchd.sh
```

之后 Mac mini 只要开机，Web 控制台就会一直在后台运行。

---

## 命令行用法

```bash
# 检查硬盘挂载与配置状态
python3 -m insta_sync.cli status

# 命令行模拟运行
python3 -m insta_sync.cli sync --dry-run

# 命令行立即同步
python3 -m insta_sync.cli sync
```

## 运行自动化测试（含内置 Mock 相机）

```bash
python3 -m unittest discover -s tests -v
```
