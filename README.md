# Telegram-115Bot

基于 **115 开放平台** 的 Telegram 离线下载机器人、**插件化双皮肤 Web 控制台（PWA）** 与 **原生 Streamable HTTP MCP 服务端**。支持零配置向导启动、多格式链接/文档批量解析、自适应轮询与指数退避重试、全站敏感信息一键脱敏，以及 AI Agent（Claude / Cursor / Antigravity / Magpie）通过 MCP 直接管理 115 离线任务。

---

## Web 控制台双主题预览

内置 **CFSM 风格独立 SPA 皮肤插件系统**，默认随仓提供两套风格迥异的官方皮肤（均支持浅色 / 深色 / 跟随系统三态、Dark Reader 按需锁、`⌘K` 全局命令面板、URL 刷新持久化与移动端 PWA），并支持从 GitHub URL、ZIP 包或远程商店热插拔扩展第三方皮肤（开发契约见 [THEME_DEVELOP.md](THEME_DEVELOP.md)）。

### 1. Obsidian Prism · 暗曜棱镜（默认）

| 暗曜深色模式 | 冰川浅色模式 |
| :---: | :---: |
| ![Obsidian Prism 深色总览](docs/screenshots/obsidian-dashboard-dark.png) | ![Obsidian Prism 浅色总览](docs/screenshots/obsidian-dashboard-light.png) |

### 2. Emerald Command · 翡翠工作台

| 翡翠浅色双层工作台总览 | 115 云端任务高密度语义行表 |
| :---: | :---: |
| ![Emerald Command 浅色总览](docs/screenshots/emerald-dashboard-light.png) | ![Emerald Command 115 云端任务](docs/screenshots/emerald-cloud-tasks.png) |

---

## 核心功能展示

| 皮肤插件中心（热切 / 预览 / 安装扩展） | 全站敏感信息一键脱敏（防窥 / 防截屏泄密） |
| :---: | :---: |
| ![皮肤插件中心](docs/screenshots/obsidian-themes-center.png) | ![全站敏感信息脱敏模式](docs/screenshots/obsidian-privacy-mode.png) |

| 原生 Streamable HTTP MCP 服务面板 | 移动端 PWA 响应式界面 |
| :---: | :---: |
| ![MCP 服务接入与权限面板](docs/screenshots/obsidian-mcp-settings.png) | <img src="docs/screenshots/obsidian-mobile-dark.png" alt="移动端响应式总览" width="320" /> |

- **皮肤插件系统**：支持一键切换、新标签隔离预览（`/?theme_preview=<id>`）、GitHub URL / 本地 `.zip` 安装与卸载、单皮肤独立参数持久化，以及防自锁应急入口 `/?theme=obsidian-prism`。
- **全站 + MCP 双层隐私保护**：顶栏 / `⌘K` 一键开启 Web「隐私脱敏」即时隐藏账号、UID、路径、文件名、磁力链接、审计详情与日志；MCP 服务端同步提供 `mask_sensitive` 脱敏开关。
- **115 安全防误删护栏**：清空已完成离线记录严格使用官方 `flag=0`（保留源文件），底层硬锁拦截 `flag=4/5` 批量删源文件；批量下载完成后自动按阈值（默认 `100M`）清理广告小文件并上传磁力备份清单。
- **原生 MCP 服务（`POST /mcp`）**：零新增依赖实现无状态 Streamable HTTP（兼容 `2025-11-25` ~ `2024-11-05`），暴露 **9 只读 + 6 读写共 15 个 `tg115_*` 工具**，支持 `read_only` / `full` 双档权限、独立 Bearer Token、高危删源文件独立锁与本地 Stdio 桥接（[scripts/mcp_stdio_bridge.py](scripts/mcp_stdio_bridge.py)）。

---

## Telegram 机器人核心能力

| 模块 | 核心功能 |
| :--- | :--- |
| **多格式链接与文档投递** | 直接发送/转发 `magnet:`、`.torrent`、`ed2k://`、`thunder://` 链接，或上传 `.txt` / `.csv` / `.html` / `.xlsx` / `.xls` / `.torrent` 文件自动提取去重；多链接自动回传确认清单并支持 30 秒倒计时一键下默认目录 |
| **批量下载与智能重试** | 按 115 接口 115 条/批提交、ETA 自适应轮询 + 10 分钟停滞早停；后台 2 倍指数退避重试（上限 24h~16 天可调），自动生成磁力清单 `.txt`、按阈值清理垃圾文件、可选生成 `.strm` 并通知 Emby 扫库 |
| **常驻底部控制面板** | 极简消息流 + 表情反馈 + 常驻内联面板：统一任务队列（按状态筛选、逐条明细、手动重试）、115 官方云端任务分页/单删/安全清空、扫码授权、配额与容量查询、实时日志导出 |
| **大视频直传与混合运行** | 可选 Telethon 支持转发 >20MB 大视频直传 115；支持 TG + Web 混合运行或纯 Web/API/MCP 模式，Web 端改配置即原子写入 `config.yaml` 并热重启 TG Bot |

---

## 快速部署与 MCP 接入

### 1. 启动服务（零配置 Web 向导）

```bash
# Docker Compose（推荐）
docker compose up -d

# 或宿主机直接运行（Python 3.10+）
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/115bot.py
```

启动后访问 `http://<server-ip>:8115`，首次打开按 3 步 Web 向导完成管理员账号与 115 扫码授权即可（Swagger 文档位于 `/docs`）。

### 2. MCP 客户端一键接入

在 Web 控制台 **系统设置 → 核心凭证 → MCP 服务接入** 可一键复制含当前地址的配置：

```json
{
  "mcpServers": {
    "telegram-115bot": {
      "type": "streamable-http",
      "url": "https://panel.example.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```

### 3. 测试验证

```bash
.venv/bin/pytest -q --ignore=test_txt_handler.py && .venv/bin/python test_txt_handler.py
```

---

## 文档与许可

- 第三方皮肤开发契约：[THEME_DEVELOP.md](THEME_DEVELOP.md)
- 开源许可：[LICENSE](LICENSE)
