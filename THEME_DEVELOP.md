# Telegram-115Bot 独立 SPA 皮肤插件开发指南（Theme Plugin Engine v1）

本文档面向希望为 **Telegram-115Bot** 开发、定制或发布独立前端皮肤（CFSM-Style SPA Theme Plugin）的开发者，冻结后端皮肤引擎契约、目录规范、`theme.json` Schema、REST API 接口与安全约束。

---

## 1. 架构概览与两级皮肤来源

Telegram-115Bot 采用「前后端完全解耦 + 独立静态 SPA 皮肤包」架构。每套皮肤是一份独立构建的前端静态产物（React / Vue / Svelte / 原生 HTML+JS 均可），通过标准 `/api/v1/*` 与 `/api/v1/themes/*` 接口与后端通信。

### 两级来源与目录

| 来源 (`source`) | 目录路径 | 卸载 (`removable`) | 说明 |
|---|---|---|---|
| `official` | `app/web/themes/<theme_id>/` | `false`（不可卸载） | 随仓发行的官方预置皮肤：`obsidian-prism`（默认皮肤及最终安全兜底）与 `emerald-command` |
| `installed` | `<CONFIG_DIR>/themes/<theme_id>/` | `true`（可覆盖/卸载） | 用户通过 ZIP 上传或 GitHub URL 安装的第三方皮肤；Docker 生产环境位于 `/config/themes/<theme_id>/` |

> **约束与优先级**：
> - `theme_id` 合法正则：`^[a-z0-9][a-z0-9_-]{0,63}$`（仅小写字母、数字、`-`、`_`，不能以符号开头，严禁 `..`、`/`、`\`）。
> - 保留 ID（`builtin`、`default`、`obsidian-prism`、`emerald-command` 及任何已存在的 `official` 皮肤 ID）**严禁**被 `installed` 插件覆盖或删除。
> - 切勿在 `app/web/themes/` 目录下放置 `__init__.py`（避免覆盖后端模块 `app/web/themes.py`）。

---

## 2. 皮肤目录规范与静态资产隔离

推荐构建产物目录结构：

```text
my-awesome-theme/
├── index.html             # 必需：SPA 入口页面
├── theme.json             # 推荐：皮肤元数据与默认选项声明（缺失时自动生成兜底）
├── preview.svg            # 可选：皮肤预览图（支持 .svg / .png / .webp / .jpg）
├── manifest.webmanifest   # 可选：PWA Manifest
├── icon.svg               # 可选：应用图标
├── sw.js                  # 可选：Service Worker
└── assets/                # 静态 JS / CSS / 字体资源（建议带内容 hash）
    ├── index-A1b2C3d4.js
    ├── index-E5f6G7h8.css
    └── inter-latin.woff2
```

### 动态静态托管与 HTML 路径重写机制

后端不写死 `/assets` 目录，而是通过以下 3 条规则实现 **100% 资产隔离与零缓存串皮**：

1. **命名空间托管 `GET /__themes/{theme_id}/{asset_path}`**：
   - `index.html`、`sw.js`、`manifest.webmanifest` 强制返回 `Cache-Control: no-cache, no-store, must-revalidate`。
   - `/assets/` 下带内容 hash 的构建产物返回 `Cache-Control: public, max-age=31536000, immutable`。
   - `.woff2` 显式返回 `Content-Type: font/woff2`。
2. **入口 HTML 自动改写**：
   - 后端读取 `index.html` 时，自动将 `src="/assets/`、`href="/assets/`、`src="./assets/`、`href="./assets/`、`href="/manifest.webmanifest"`、`href="/icon.svg"`、`src="/sw.js"` 重写为 `/__themes/{resolved_theme_id}/...`。
   - 同时在 `<head>` 内注入运行时元信息：
     ```html
     <meta name="tg115-active-theme" content="{resolved_theme_id}">
     ```
   - 皮肤前端可通过 `document.querySelector('meta[name="tg115-active-theme"]')?.content` 在首帧同步获知当前渲染的皮肤 ID。
3. **兼容回退 `GET /assets/{asset_path}`**：
   - 兼容未做路径前缀处理、在 JS 运行期动态请求 `/assets/*` 的第三方皮肤：后端优先遵循应急/预览 Cookie，其次解析当前 `effective_theme` 目录下的 `assets/` 文件。

> **Vite 打包建议**：使用默认 `base: "/"` 或 `base: "./"` 即可，后端会自动完成路径重写与隔离。

---

## 3. `theme.json` Schema 规范

```json
{
  "id": "neon-console",
  "name": "Neon Console",
  "title": "霓虹控制台",
  "version": "1.0.0",
  "author": "YourName",
  "description": "面向桌面与移动端的高对比度深浅双模控制台皮肤",
  "tags": ["dark", "minimal", "responsive"],
  "api_version": "1",
  "modes": ["system", "dark", "light"],
  "default_mode": "system",
  "preview": "preview.svg",
  "repo_url": "https://github.com/example-org/tg115-theme-neon",
  "default_options": {
    "accent": "indigo",
    "density": "comfortable",
    "show_quick_tips": true
  }
}
```

### 字段说明

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `id` | `string` | 推荐 | 文件名/仓库名 slug | 必须匹配 `^[a-z0-9][a-z0-9_-]{0,63}$`，不可使用保留 ID |
| `name` | `string` | 推荐 | `id` | 英文/标识名称 |
| `title` | `string` | 推荐 | `name` | 界面展示名称（推荐中文或双语） |
| `version` | `string` | 否 | `"1.0.0"` | 语义化版本号 |
| `author` | `string` | 否 | `""` | 作者名称 |
| `description` | `string` | 否 | `""` | 简短功能与视觉介绍 |
| `tags` | `string[]` | 否 | `[]` | 特性标签 |
| `api_version` | `string` | 否 | `"1"` | 声明兼容的后端皮肤引擎 API 版本 |
| `modes` | `string[]` | 否 | `["light", "dark"]` | 支持的外观模式集合（子集：`system` / `dark` / `light`） |
| `default_mode` | `string` | 否 | `"system"` | 推荐默认外观模式 |
| `preview` | `string` | 否 | 自动探测 `preview.*` | 相对皮肤根目录的预览图路径（`.svg`/`.png`/`.webp`/`.jpg`） |
| `repo_url` | `string` | 否 | `""` | 项目仓库或主页 HTTPS 链接 |
| `default_options` | `object` | 否 | `{}` | 皮肤默认自定义配置；与 `config.yaml` 中 `web.theme_options[theme_id]` 合并返回 |

---

## 4. 后端 REST API 契约

所有接口统一挂载在 `/api/v1` 下。鉴权方式支持：
- Web 登录 Cookie：`tg115_session`（`HttpOnly`，由 `POST /api/v1/auth/login` 签发）
- 外部 API Header：`X-API-Key: <API_KEY>` 或 `Authorization: Bearer <API_KEY>`

### 4.1 皮肤引擎 API（`/api/v1/themes/*`）

| 方法与路径 | 鉴权 | 说明 |
|---|---|---|
| `GET /api/v1/themes/runtime` | **公开免登录** | 读取当前非敏感外观态（防止登录页触发 401）。可选 `?theme_id=<id>` 查询预览皮肤元信息与选项 |
| `GET /api/v1/themes` | 需登录 | 获取全部已发现皮肤列表（含 `official` 与 `installed`）、激活态、模式与商店地址 |
| `POST /api/v1/themes/activate` | 需登录 | Body `{"theme_id": "..."}`，校验存在且含 `index.html`，原子落盘 `config.yaml` 并写审计日志 |
| `PATCH /api/v1/themes/options` | 需登录 | Body `{"theme_id"?, "options"?, "theme_mode"?}`，`options` 须为 plain object 且 JSON ≤ 64KB，按 `theme_id` 隔离持久化 |
| `POST /api/v1/themes/install/zip` | 需登录 | `multipart/form-data` 上传 `file`（`.zip`，可选 `theme_id`），安全校验后原子安装 |
| `POST /api/v1/themes/install/github` | 需登录 | Body `{"url": "https://github.com/owner/repo[/tree/ref]", "theme_id"?}`，白名单拉取 zipball 并安装 |
| `DELETE /api/v1/themes/{theme_id}` | 需登录 | 卸载外部皮肤；禁止删除 `official` 与保留 ID（返回 `400`）；删除当前激活皮肤时先原子回退至 `obsidian-prism` |
| `GET /api/v1/themes/store?force=false` | 需登录 | 代理拉取远程 HTTPS 商店清单（5 分钟内存缓存，网络失败优雅返回 `ok: false` 不报 `500`） |
| `PATCH /api/v1/themes/store-url` | 需登录 | Body `{"store_url": "..."}`，仅允许空串或公网 `https://` URL（拦截私网/localhost SSRF） |
| `GET /api/v1/themes/{theme_id}/preview` | **公开免登录** | 托管皮肤预览图（`.svg`/`.png`/`.webp`/`.jpg`），缺失返回 `404` |

#### `GET /api/v1/themes/runtime` 响应示例

```json
{
  "api_version": "1",
  "active_theme": "obsidian-prism",
  "effective_theme": "obsidian-prism",
  "theme_mode": "system",
  "theme_meta": {
    "id": "obsidian-prism",
    "name": "Obsidian Prism",
    "title": "Obsidian Prism · 暗曜棱镜",
    "version": "1.0.0",
    "author": "Telegram-115Bot Official",
    "description": "...",
    "tags": ["official", "dark-first", "cockpit"],
    "api_version": "1",
    "modes": ["dark", "light", "system"],
    "default_mode": "dark",
    "source": "official",
    "removable": false,
    "active": true,
    "has_preview": true,
    "preview_url": "/api/v1/themes/obsidian-prism/preview",
    "repo_url": "",
    "installed_at": null,
    "default_options": {},
    "options": {}
  },
  "theme_options": {},
  "bypass_url": "/?theme=obsidian-prism"
}
```

### 4.2 核心业务与 MCP 管理 API 速查（`/api/v1/*`）

开发独立皮肤时可对接的完整后端能力：

- **健康与初始化向导**：`GET /api/v1/health`、`GET /api/v1/setup/status`、`POST /api/v1/setup/qr/start`、`GET /api/v1/setup/qr/{id}`、`POST /api/v1/setup/complete`
- **认证会话**：`POST /api/v1/auth/login`、`POST /api/v1/auth/logout`、`GET /api/v1/auth/me`
- **系统状态与操作日志**：`GET /api/v1/status?force=false`、`GET /api/v1/operations`、`DELETE /api/v1/operations`
- **115 扫码授权**：`POST /api/v1/115/qr/start`、`GET /api/v1/115/qr/{id}`、`POST /api/v1/115/qr/{id}/cancel`
- **链接与多格式文件下载**：`POST /api/v1/files/parse`、`POST /api/v1/files/submit`、`POST /api/v1/downloads/parse-text`、`POST /api/v1/downloads/submit`
- **统一任务队列**：`GET /api/v1/tasks`、`GET /api/v1/tasks/live/{id}`、`GET /api/v1/tasks/groups/{id}`、`POST /api/v1/tasks/groups/{id}/retry`、`DELETE /api/v1/tasks/groups/{id}`、`POST /api/v1/tasks/groups/batch-retry`、`POST /api/v1/tasks/groups/batch-delete`、`DELETE /api/v1/tasks/groups?category=done|fail`
- **115 云端任务**：`GET /api/v1/cloud/tasks`、`DELETE /api/v1/cloud/tasks/{info_hash}`、`POST /api/v1/cloud/tasks/batch-delete`、`POST /api/v1/cloud/tasks/clear`
- **配置、TG Bot 与日志**：`GET/PATCH /api/v1/settings`、`POST /api/v1/settings/password`、`POST /api/v1/settings/api-key/rotate`、`POST /api/v1/settings/reload`、`GET/PUT /api/v1/config`、`GET /api/v1/config/export`、`POST /api/v1/config/import`、`GET /api/v1/tg/status`、`POST /api/v1/tg/restart`、`GET /api/v1/logs`、`GET /api/v1/logs/download`
- **MCP 服务端管理**：`GET /api/v1/mcp/settings`、`PATCH /api/v1/mcp/settings`、`POST /api/v1/mcp/token/rotate`（对应原生 Streamable HTTP 端点 `POST /mcp` 与公开图标 `GET /mcp/icon.svg`）
- **实时 SSE 推送**：`GET /api/v1/events/stream`、`GET /api/v1/logs/stream`

---

## 5. 三态深浅主题与 Dark Reader 协同协议

为了确保皮肤在系统跟随、深浅切换以及浏览器 Dark Reader 扩展环境下不产生闪烁或双重反色，建议所有皮肤实现以下标准协议：

1. **后端单一真源**：
   - 首屏调用免登录的 `GET /api/v1/themes/runtime` 读取 `theme_mode`（`"system" | "dark" | "light"`），并在用户切换模式时调用 `PATCH /api/v1/themes/options` 传入 `{ "theme_mode": mode }` 落盘。
   - 可在 `localStorage` 缓存最近一次 `theme_mode` 供首屏内联脚本防闪烁（FOUC），待 `/themes/runtime` 返回后再同步校正。
2. **三态解析与 DOM 标记**：
   - 当 `theme_mode === "system"` 时，监听 `window.matchMedia("(prefers-color-scheme: dark)")` 动态解析为 `"dark"` 或 `"light"`。
   - 将解析结果同步写入 `document.documentElement`：
     - `classList.toggle("dark", resolved === "dark")`
     - `dataset.theme = resolved`
     - `style.colorScheme = resolved`
3. **Dark Reader 协同防二次反色**：
   - 具备原生深色模式的皮肤，在 `<head>` 中声明：
     ```html
     <meta name="color-scheme" content="light dark" />
     <meta name="darkreader-lock" />
     ```
   - 仅支持浅色的皮肤请勿盲目添加 `darkreader-lock`，以免破坏深色模式用户可读性。

---

## 6. 应急逃生门、管理员预览与自动降级

1. **应急防自锁逃生门（`/?theme=obsidian-prism`）**：
   - 任何时刻（包括第三方皮肤脚本崩溃导致登录页白屏），直接访问 `http://<host>:8115/?theme=obsidian-prism`（同时兼容 `/?theme=default` 与旧书签 `/?theme=builtin`）即可强制路由至默认官方皮肤 `obsidian-prism`（若 `obsidian-prism` 不可用则依次回退至其他可用官方皮肤），资源全部隔离在 `/__themes/obsidian-prism/...` 下。
2. **管理员皮肤隔离预览（`/?theme_preview=<theme_id>`）**：
   - 在正式切换全站激活皮肤前，管理员可在已登录状态下打开 `/?theme_preview=<theme_id>` 隔离预览目标皮肤。
   - 未认证访问 `/?theme_preview=<id>` 后端直接返回 `HTTP 401`，严禁匿名探测未激活皮肤。
3. **损坏自动降级**：
   - 若 `config.yaml` 中的 `web.active_theme` 对应目录缺失或缺少 `index.html`，后端自动记录 warning 日志并降级渲染 `obsidian-prism`（或可用官方皮肤），同时在响应头附带 `X-Theme-Fallback: obsidian-prism`，永不白屏。

---

## 7. 打包、发布与远程商店规范

### 7.1 ZIP 皮肤包打包要求

将构建输出目录打包为 `.zip`（支持直接平铺根目录，也支持单层包裹目录如 `my-theme-v1.0/index.html`，后端会自动剥离单一顶层目录并忽略 `__MACOSX/` 与 `.DS_Store`）：

```bash
cd dist && zip -r ../my-theme-v1.0.0.zip .
```

**服务端安全门禁（违反任一条返回 `HTTP 400`）**：
- 扩展名必须为 `.zip`，压缩包体积 ≤ **30 MB**；
- 解压总文件数 ≤ **2000**，实际流式解压总大小 ≤ **60 MB**（防 Zip Bomb）；
- 严禁路径穿越（`../`、绝对路径、反斜杠越界，防 Zip-Slip）；
- 严禁包含任何符号链接（symlink）；
- 解压后根目录必须存在 `index.html`；
- 禁止使用保留 ID（`builtin`、`default`、`obsidian-prism`、`emerald-command` 及其他官方预置 ID）。

### 7.2 GitHub 仓库发布要求

支持通过 `POST /api/v1/themes/install/github` 直接安装：
- 仅白名单放行 `https://github.com/<owner>/<repo>` 或 `https://github.com/<owner>/<repo>/tree/<ref>`。
- 推荐将构建好的静态产物发布到专门的 `dist` / `release` 分支（根目录包含 `index.html` 与 `theme.json`），用户填入 `https://github.com/example-org/my-theme/tree/dist` 即可一键安装。

### 7.3 远程皮肤商店 JSON 规范

在控制台配置公网 `https://` 商店索引 URL（如 `https://themes.example.com/index.json`）后，后端会代理拉取并缓存 5 分钟：

```json
{
  "schema": "tg115-theme-store/v1",
  "themes": [
    {
      "id": "neon-console",
      "name": "Neon Console",
      "title": "霓虹控制台",
      "version": "1.0.0",
      "author": "Community",
      "description": "高对比度赛博控制台皮肤",
      "tags": ["dark", "minimal"],
      "api_version": "1",
      "modes": ["system", "dark", "light"],
      "default_mode": "dark",
      "preview_url": "https://themes.example.com/neon-console/preview.svg",
      "repo_url": "https://github.com/example-org/tg115-theme-neon/tree/dist",
      "zip_url": "https://themes.example.com/neon-console/neon-console-1.0.0.zip"
    }
  ]
}
```
