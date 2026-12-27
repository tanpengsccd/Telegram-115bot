[← 返回首页 README](../README.md)

# AI / MCP 与 REST API 接入指南（25 个原生工具）

Telegram-115Bot 内置零外部依赖的 **Streamable HTTP MCP 服务端**（兼容协议版本 `2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`），端点为 `POST /mcp`，并附带本地 Stdio 桥接脚本 [scripts/mcp_stdio_bridge.py](../scripts/mcp_stdio_bridge.py)。

---

## 1. 客户端接入配置

### Streamable HTTP（Claude / Cursor / Antigravity / Magpie 推荐）

```json
{
  "mcpServers": {
    "telegram-115bot": {
      "type": "streamable-http",
      "url": "https://panel.example.com/mcp",
      "headers": {
        "Authorization": "Bearer demo_token_placeholder"
      }
    }
  }
}
```

### 本地 Stdio 桥接（适用于仅支持 Stdio 的客户端）

```json
{
  "mcpServers": {
    "telegram-115bot": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/Telegram-115bot/scripts/mcp_stdio_bridge.py"],
      "env": {
        "TG115_MCP_URL": "https://panel.example.com/mcp",
        "TG115_MCP_TOKEN": "demo_token_placeholder"
      }
    }
  }
}
```

---

## 2. 特色能力：MCP / REST API 文档与压缩包下载链接提取

与 Telegram 机器人、Web 控制台完全共享同一套底层安全解析引擎，AI Agent 可直接传入 **Base64 编码**的文本/表格/种子/压缩包文件，完成安全提取、去重与一键投递：

- **支持 8 种链接文档**：`.txt`、`.csv`、`.html`、`.htm`、`.xlsx`、`.xlsm`、`.xls`、`.torrent`
- **支持 10 种压缩包（`≤10MB`）**：`.zip`、`.rar`、`.7z`、`.tar`、`.tgz`、`.tbz2`、`.txz`、`.tar.gz`、`.tar.bz2`、`.tar.xz`
- **安全白名单防误解压**：仅在内存读取白名单文本/链接文档，自动跳过视频、可执行文件、符号链接与嵌套压缩包，自动防止 Zip Slip 路径穿越与解压炸弹。
- **自动对齐 Bot 目录规则（`folder_strategy`）**：
  - `auto`（默认）：当未显式指定 `save_path` / `custom_folder_name` 时，自动沿用默认保存目录并按文件名 + 首行非链接标题生成子目录（完全对齐 Telegram 机器人逻辑）；
  - `always`：强制按文件名建子目录；
  - `none`：直接保存到目标目录不建子目录。
- **REST API 对应端点**：
  - `POST /api/v1/files/parse`（`multipart/form-data`，支持 `archive_password` 与 `folder_strategy`）
  - `POST /api/v1/downloads/parse-text`
  - `POST /api/v1/downloads/submit`

---

## 3. 25 个 `tg115_*` 工具完整清单

### 只读工具（14 个 · `read_only` 与 `full` 模式均可用）

| 工具名 | 功能说明 |
| :--- | :--- |
| `tg115_get_overview` | 获取 115 容量、离线配额与重置倒计时、TG Bot 状态、清理策略、任务计数与激活皮肤 |
| `tg115_list_task_groups` | 按状态筛选列出实时任务与持久化批量任务组（`all`/`active`/`retry`/`done`/`dead`） |
| `tg115_get_task_group` | 查询指定持久化任务组的保存目录、状态统计与逐条磁力链接明细 |
| `tg115_get_live_task` | 按 `tracker_id` 查询实时离线任务阶段与逐条执行进度 |
| `tg115_list_cloud_tasks` | 分页查询 115 官方云端离线下载任务列表、进度与 `info_hash` |
| `tg115_list_cloud_files` | 通过官方 OpenAPI（零 Cookie）浏览 115 网盘目录并标注可云解压压缩包 |
| `tg115_parse_links` | 从原始文本无副作用提取 `magnet` / `ed2k` / `thunder` / `.torrent` 链接与推荐子目录名 |
| `tg115_parse_file` | 无副作用解析 Base64 上传的 8 种文档或 `≤10MB` 10 种压缩包，返回去重链接与安全白名单报告 |
| `tg115_preview_cloud_archive` | 对 115 网盘压缩包（`pick_code`）执行云解析预检并预览目录树，不写入文件 |
| `tg115_get_cloud_extract_progress` | 查询指定 `extract_id` 或当前活跃云端解压任务实时进度与互斥锁状态 |
| `tg115_list_categories` | 列出已配置的 115 分类目录（`category_folder`）、默认路径与记忆路径 |
| `tg115_list_themes` | 列出官方与第三方已安装皮肤、激活状态与深浅模式 |
| `tg115_list_operation_logs` | 按时间倒序查询 Web / API / TG / MCP 统一操作审计流水 |
| `tg115_get_recent_logs` | 读取 `115bot.log` 尾部运行日志（1–500 行，强制打码一切凭据） |

### 读写与管理工单（11 个 · 需在设置中切换为 `full` 读写模式）

| 工具名 | 功能与安全护栏 |
| :--- | :--- |
| `tg115_submit_download` | 提交单条或多条链接/文本至 115 离线下载队列 |
| `tg115_submit_file_download` | 上传 8 种文档或 `≤10MB` 压缩包解析去重并自动对齐 Bot 目录规则投递下载 |
| `tg115_retry_task_group` | 对指定任务组中的失败/待重试链接立即触发重试 |
| `tg115_delete_task_group` | 仅删除本地 SQLite 任务组记录，不删网盘文件 |
| `tg115_clear_cloud_tasks` | 清空 115 云端离线任务记录；仅允许安全标记 `0/1/2`，硬锁禁止 `flag=4/5` 删源文件 |
| `tg115_delete_cloud_task` | 按 `info_hash` 删单条云任务；默认仅删记录，删源需显式开启「允许 MCP 删除网盘源文件」 |
| `tg115_extract_cloud_archive` | 触发预检通过的 115 网盘压缩包在线解压（全局单任务互斥锁 + 冷却间隔 + 审计） |
| `tg115_mv_cloud_file` | 通过官方 OpenAPI（零 Cookie）移动或重命名 1–50 个网盘文件/目录 |
| `tg115_upload_cloud_file` | 通过官方 OpenAPI（SHA1 秒传优先 + 阿里云 OSS 直传）上传 `1B–10MB` 文件至 115 网盘 |
| `tg115_delete_cloud_files` | 通过官方 OpenAPI 将 1–50 个网盘文件移入回收站；默认 `dry_run=true`，实删需开启高危锁 |
| `tg115_activate_theme` | 热切换 Web 控制台激活皮肤并原子写盘 |

---

## 4. 安全边界与脱敏机制

- **双档权限**：默认可保持 `read_only` 只读模式；切至 `full` 读写模式后，破坏性删源/删文件操作仍受独立高危开关 `allow_destructive` 控制。
- **服务端隐私脱敏（`mask_sensitive`）**：开启后所有工具响应自动对 115 昵称、UID、目录路径、文件名与磁力链接打码，避免敏感个人数据进入大模型上下文。
- **独立 Bearer Token**：支持在设置页一键轮换 MCP 专属 Token，与 Web 登录会话完全隔离。
