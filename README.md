<div align="center">

# Telegram-115Bot

**115 开放平台全栈离线下载助手 · Telegram 机器人 + 双皮肤 Web 控制台（PWA）+ 25 工具原生 MCP 服务**

<sub>基于 <a href="https://github.com/qiqiandfei/Telegram-115bot">qiqiandfei/Telegram-115bot</a> 深度演进与安全重构，诚挚致谢原作者奠定的 115 开放平台基础</sub>

[![Python](https://img.shields.io/badge/Python-3.12%2B%20%7C%203.13-3776AB?style=flat-square&logo=python&logoColor=white)](docs/DEPLOY.md)
[![115 OpenAPI](https://img.shields.io/badge/115-OpenAPI%20%2B%20Cloud%20Extract-10B981?style=flat-square)](docs/GUIDE.md)
[![MCP Tools](https://img.shields.io/badge/MCP-25%20Native%20Tools-06B6D4?style=flat-square)](docs/AI-MCP.md)
[![Web UI](https://img.shields.io/badge/Web%20UI-Dual%20Theme%20PWA-6366F1?style=flat-square)](THEME_DEVELOP.md)
[![License](https://img.shields.io/badge/License-MIT-64748B?style=flat-square)](LICENSE)

[English](README_EN.md) · [部署指南](docs/DEPLOY.md) · [AI / MCP 接入（25 工具）](docs/AI-MCP.md) · [完整使用手册](docs/GUIDE.md) · [架构与安全](docs/ARCHITECTURE.md) · [版本与上游同步](docs/UPSTREAM_SYNC.md)

</div>

![Telegram-115Bot 左暗右亮双模运行总览](docs/screenshots/hero-dual-theme.png)
<p align="center"><sub>Obsidian Prism 暗曜棱镜（左暗 / 右亮）· 双层缓存秒显、手动按需刷新护航 115 接口配额</sub></p>

> [!NOTE]
> 本仓库为开源增强分支，定位由纯 TG 机器人升级为 **TG Bot + Web 控制台 + 原生 MCP/REST API 三端协同**。内置 `Obsidian Prism` 与 `Emerald Command` 两套已验证官方皮肤；社区第三方皮肤如需适配最新云解压与文档解析接口，可参考 [THEME_DEVELOP.md](THEME_DEVELOP.md) 自行 Fork 调整。

---

## 核心特色

- **三端统一文本 & 压缩包下载链接提取（TG Bot + Web + MCP/REST API）**：原生支持 **8 种文档**（`.txt` / `.csv` / `.html` / `.htm` / `.xlsx` / `.xlsm` / `.xls` / `.torrent`）与 **10 种压缩包**（`.zip` / `.rar` / `.7z` / `.tar` / `.tgz` / `.tbz2` / `.txz` / `.tar.gz` / `.tar.bz2` / `.tar.xz`，TG 支持 `≤100MB`，Web/MCP 支持 `≤10MB`）；**仅按安全白名单内存解析纯文本/链接文档，自动跳过视频、可执行文件与嵌套压缩包**，支持自动猜密/自定义密码、链接去重与 Bot 一致的文件名子目录归档。
- **高效率 Telegram Bot 交互与防误删护栏**：长清单默认 `<blockquote expandable>` 折叠展示、关键按钮语义化着色（确认绿 / 切换蓝 / 危险红）、多链接 30 秒倒计时一键投递；清空已完成记录严格锁定官方 `flag=0`（底层硬拦截 `flag=4/5` 批量删源文件），下载后按阈值（默认 `100M`）安全清广告并回传磁力清单。
- **25 工具原生 MCP 服务（Streamable HTTP + Stdio）**：零新增外部依赖暴露 **14 只读 + 11 读写共 25 个 `tg115_*` 工具**，支持 AI Agent 直接上传文档/压缩包解析投递（`tg115_parse_file` / `tg115_submit_file_download`）、网盘文件移动/重命名/秒传上传/安全删除、以及 115 云端在线解压与进度追踪。
- **115 云端在线解压 + 双皮肤插件 & 全站隐私脱敏**：官方 OpenAPI 浏览网盘零 Cookie 风控，按需启用 `p115client` 低风控扫码通道即可 3 步预检目录树并在线解压；Web 控制台提供双主题三态深浅切换、永久 `darkreader-lock` 防干扰、一键全站隐私脱敏与移动端 PWA。

### 文本 / 压缩包白名单链接提取（TG / Web / MCP 同源引擎）

![文本与压缩包白名单下载链接提取](docs/screenshots/feature-archive-link-extract.png)

### 25 工具原生 Streamable HTTP MCP 接入面板

![25 工具原生 MCP 服务面板](docs/screenshots/feature-mcp-25-tools.png)

### 双皮肤工作台 · 115 云端在线解压 · 移动端 PWA

![Emerald Command 翡翠浅色高密度工作台](docs/screenshots/emerald-workspace-light.png)

![115 云端在线解压三步目录树预览](docs/screenshots/feature-cloud-extract.png)

<p align="center">
  <img src="docs/screenshots/mobile-obsidian-dark.png" alt="移动端 Obsidian Prism 深色 PWA" width="320" />
  &nbsp;&nbsp;&nbsp;
  <img src="docs/screenshots/mobile-emerald-light.png" alt="移动端 Emerald Command 浅色 PWA" width="320" />
</p>

---

## 15 秒工作原理

```mermaid
flowchart LR
    TG["Telegram Bot<br/>折叠面板 · 压缩包解析"] --> CORE["Telegram-115Bot 单容器服务<br/>白名单链接引擎 · 队列调度 · 账号锁头"]
    WEB["Web 控制台 (PWA)<br/>双皮肤 · 隐私脱敏"] --> CORE
    AI["AI Agent (MCP)<br/>25 工具 Streamable HTTP"] --> CORE
    CORE -->|官方 OpenAPI| O115["115 开放平台<br/>离线 · 文件 · 移动 · 上传"]
    CORE -->|可选低风控 Cookie| P115["115 云端在线解压<br/>预检树 · 单任务互斥"]
```

1. **部署在哪里？** 单个 Docker 容器或一台 Python 3.12+ 宿主机即可独立运行，内置 SQLite 与静态双皮肤，无需额外部署数据库或中控机。
2. **数据经过谁的服务器？** 除直连 Telegram 与 115 官方接口外无任何第三方中转，所有配置、任务追踪与日志仅落盘在你自己的 `config/` 目录。
3. **客户端如何通信？** TG Bot 主动出站轮询（无需暴露公网入站）；Web 与 MCP 复用同一 FastAPI 服务（默认手动刷新 + 限流缓存保护 115 额度）。
4. **有哪些安全隔离？** 高危操作绑定 115 账号指纹与版本锁头（跨号瞬时熔断）、TG 危险按钮使用一次性服务端 nonce、MCP 区分 `read_only`/`full` 与破坏性双锁、支持 Web/MCP 双层脱敏。详情见 [架构与安全说明](docs/ARCHITECTURE.md)。

---

## 30 秒极速上手

```bash
# 1. 启动服务（自包含多阶段 Docker Compose 一键构建运行，无需预建基础镜像）
docker compose up -d
# 2. 浏览器访问 http://198.51.100.10:8115，按 3 步 Web 向导完成管理员初始化与 115 扫码授权
```

<details>
<summary>展开：宿主机运行、MCP 一键接入 JSON 与本地测试命令</summary>

**宿主机 Python 3.12+ / 3.13 运行**
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app/115bot.py
```

**AI 客户端（Claude / Cursor / Antigravity / Magpie）MCP 接入**
```json
{
  "mcpServers": {
    "telegram-115bot": {
      "type": "streamable-http",
      "url": "https://panel.example.com/mcp",
      "headers": { "Authorization": "Bearer demo_token_placeholder" }
    }
  }
}
```

**全仓回归测试**
```bash
.venv/bin/pytest -q --ignore=test_txt_handler.py && .venv/bin/python test_txt_handler.py
```
</details>

---

## 文档导航与致谢

| 文档 | 内容概览 |
| :--- | :--- |
| [docs/DEPLOY.md](docs/DEPLOY.md) | Docker Compose / 宿主机部署、HTTPS 反代、3 步零配置向导与数据备份规范 |
| [docs/AI-MCP.md](docs/AI-MCP.md) | 25 个 `tg115_*` MCP 工具完整清单、文档/压缩包解析 API 与 Stdio 桥接 |
| [docs/GUIDE.md](docs/GUIDE.md) | TG Bot 折叠面板/彩色按钮/压缩包提取、115 云端在线解压与防误删清理详解 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 系统分层架构、账号锁头与防跨号隔离、配置脱敏与权限模型 |
| [docs/UPSTREAM_SYNC.md](docs/UPSTREAM_SYNC.md) | 独立版本真源（`v4.0.0`）与上游 `v3.2.13 → v3.5.3` 评估及移植记录 |
| [THEME_DEVELOP.md](THEME_DEVELOP.md) | 插件化 Web 皮肤开发契约与自定义皮肤打包规范 |

致谢上游 [qiqiandfei/Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot) 与 [p115client](https://github.com/ChenyangGao/p115client) · 基于 [MIT License](LICENSE) 开源。
