[← 返回首页 README](../README.md) · [部署与运维指南](DEPLOY.md)

# 版本治理与上游同步评估记录（v3.2.13 → v3.5.3）

## 1. 版本号与单一真源规范

本仓库为基于 [qiqiandfei/Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot) 深度演进的独立开源增强分支，定位已从纯 Telegram 机器人升级为 **TG Bot + 双皮肤 Web 控制台（PWA）+ 25 工具原生 MCP / REST API 三端协同平台**。为彻底避免与上游版本号混淆，自本版本起统一由单一真源 [app/version.py](../app/version.py) 管理：

| 元信息字段 | 当前真源值 | 说明 |
| :--- | :--- | :--- |
| `APP_VERSION` / `BOT_VERSION` | `v4.0.0` | 本增强版独立语义版本，明显区分于上游 `v3.5.3` |
| `UPSTREAM_BASE_VERSION` | `v3.5.3` | 最近一次完成源码级审查与评估的上游基线标签（[v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3)） |
| `build_channel` | 动态解析（默认 `stable`） | 优先级：`APP_BUILD_CHANNEL` → `GIT_BRANCH` → `.git/HEAD`（`main`/`master` 规范化为 `stable`）→ `"stable"` |
| `git_commit` | 动态解析（默认 `unknown`） | 优先级：`APP_GIT_COMMIT` → `GIT_SHA` → 本地 `.git` 短哈希（7 位）→ `"unknown"` |

- 所有入口（[app/115bot.py](../app/115bot.py)、[app/handlers/menu_state.py](../app/handlers/menu_state.py)、[app/core/tg_bot_manager.py](../app/core/tg_bot_manager.py)、[app/web/app.py](../app/web/app.py) 及 Web/MCP 服务）统一从 `app.version` 读取版本号与 `get_build_meta()`，全仓零硬编码旧版本号 `v3.2.13`。

---

## 2. 上游 v3.2.13 → v3.5.3 核心更新全景评估

以下对照基于上游仓库 [qiqiandfei/Telegram-115bot](https://github.com/qiqiandfei/Telegram-115bot) 从 [v3.2.13](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.2.13) 至 [v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3) 的真实提交历史逐项审查得出：

| 上游版本 | 上游核心更新 | 本项目现状对照 | 评估结论 | 依据与说明 |
| :--- | :--- | :--- | :--- | :--- |
| [v3.2.14](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.2.14) | 批量磁力消息 / TXT 离线上传；精细删除失败任务 | 已扩展支持 8 种文档 + 10 种压缩包白名单提取（[file_link_parser.py](../app/utils/file_link_parser.py)、[archive_link_parser.py](../app/utils/archive_link_parser.py)）与按归属 `info_hash` 精确清理 | **已有更优自研实现** | 仅清理本次归属且达到终态的任务，底层永久封禁 `flag=4/5` 批量删源文件 |
| [v3.2.23](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.2.23) | 转存视频自动建目录；日更/涩花按年月整理；重试调度优化 | 已支持视频转存自动建目录；本项目定位聚焦 115 离线/网盘管理，已移除爬虫/RSS 模块 | **已有更优自研实现 / 不适用** | 自动重试由独立任务组引擎（[batch_task_manager.py](../app/core/batch_task_manager.py) + [batch_task_retry.py](../app/core/batch_task_retry.py)）承载 |
| [v3.2.25](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.2.25) | 多进程 Token 同步修复；接入 AI 识别电影名 | 单进程统一调度 + 原子写 Token + 跨号指纹/版本锁头（[open_115_auth.py](../app/core/open_115_auth.py)） | **已有更优自研实现 / 暂不引入 AI 依赖** | 保持零额外 AI 外部密钥依赖，专注高可靠离线与 MCP 协作 |
| [v3.3.0 ~ v3.3.6](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.3.6) | 视频并发转存与取消；环境变量代理；浏览器退出防僵尸 | [video_handler.py](../app/handlers/video_handler.py) 临时目录隔离与流式 SHA-1；[tg_bot_manager.py](../app/core/tg_bot_manager.py) 环境变量代理与优雅停机 | **已有更优自研实现** | 已补齐优雅关闭下载线程池与 MTProto 客户端 |
| [v3.4.0 ~ v3.4.6](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.4.6) | OpenList 302 STRM；目录缓存；QPS/日频限流；TMDB API 迁移 | [open_115.py](../app/core/open_115.py) 已内置限流熔断与双层缓存保护；支持本地 `.strm` 生成与 Emby 扫库 | **已有更优自研实现 / 暂不引入 302** | 若后续有 OpenList 302 明确需求，可基于现有配置中心平滑增量扩展 `strm_mode` |
| [v3.4.7 ~ v3.4.8](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.4.8) | `save_strategy` 默认保存策略；`offline_protection` 离线额度预留与重试上限；`/rl` 分页管理 | 已支持持久化默认保存目录 + 一键重置；已自研更精细的自动重试预算保护（每轮上限 / 每日上限含 `0` 硬阻断 / 手动配额预留 / 3 种积压策略）与全库分页任务中心 | **已有更优自研实现** | 三端（TG 面板 + Web 控制台 + MCP）实时共享全库准确统计与预算状态 |
| [v3.5.0](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.0) | 单容器 Web 控制台、配置中心、操作审计、Cron 化爬虫配置 | 本项目已自研双皮肤插件化 PWA 架构（`Obsidian Prism` + `Emerald Command`）、3 步零配置向导、25 工具原生 MCP 与全站隐私脱敏 | **已有更优自研实现** | 架构完全解耦且支持热切换/安装第三方皮肤，保留 `/?theme=obsidian-prism` 逃生舱 |
| [v3.5.1](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.1) | 剧集季度/集号识别整理（`series_organizer`）；花堂影志数据面板 | 属于媒体刮削整理与特定站点爬虫扩展，与本项目轻量化全栈网盘/MCP 定位不同 | **暂不引入** | 避免引入重刮削状态机与外部站点脆弱依赖，保持核心链路稳定可测 |
| [v3.5.2](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.2) | Web STRM 同步；STRM 原子替换与保留非 `.strm` 元数据；越界防护 | [sync_handler.py](../app/handlers/sync_handler.py) 已实现 staging 临时目录原子切换、非 `.strm` 无损保留、manifest inode 防误删备份轮换、冲突中止与目录树互斥锁 | **已有更优自研实现** | 事务级回滚保护比逐文件增量删改更防半成品污染，后续可按需接入 Web 触发入口 |
| [v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3) | ① **超长文件名 STRM 安全截断与原子写**（`app/utils/strm_path.py`） | 原实现直接拼接 `stem + ".strm"`，超长中文/ASCII 文件名在 Linux 255 字节 `NAME_MAX` 下会触发 `OSError(ENAMETOOLONG)` | **已移植并加固** | 见下方第 3 节：新建 [app/utils/strm_path.py](../app/utils/strm_path.py) 并安全接入 [sync_handler.py](../app/handlers/sync_handler.py) 与 [download_helpers.py](../app/handlers/download_helpers.py) |
| [v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3) | ② **修复按年月归档重复拼接年月目录**（如 `/202612/202612`） | 仅存在于上游爬虫模块 `offline_task_retry.py:add_year_month_to_path()` | **不受影响** | 经全仓源码核查（见下方第 3.2 节），本项目无按年月拼接逻辑，无需修补 |
| [v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3) | ③ **日志轮转脱敏 / 115 状态卡与 Token 热更新 / 智能轮询提速** | 已具备 [logger.py](../app/utils/logger.py) 自动脱敏、`init.py` 轮转日志、Web 115 扫码热更新与跨号熔断、以及批量任务提前收敛轮询 | **已有更优自研实现** | 全路径日志与凭据导出统一走脱敏流，支持 0600 凭据隔离 |
| [v3.5.3](https://github.com/qiqiandfei/Telegram-115bot/tree/v3.5.3) | ④ 光影典藏私人片库、涩花抓取测试器、跨种子重复广告指纹库 | 光影典藏/涩花测试器偏向媒体库与爬虫生态；垃圾清理本项目采用白名单/归属目录双重隔离 | **暂不引入** | 跨种子重复广告指纹可作为后续可选增强项独立评估，不引入外部爬虫模块 |

---

## 3. 上游 v3.4.6 → v3.5.3 高价值 Bugfix 专项核查与移植明细

### 3.1 已移植：超长文件名 STRM 安全截断与原子写入

- **上游来源**：[qiqiandfei/Telegram-115bot@462a2aa](https://github.com/qiqiandfei/Telegram-115bot/commit/462a2aa97cae54444328eaf2eeb8b6aa03b0f3c8)（`v3.5.3` 新增 `app/utils/strm_path.py`）。
- **风险说明**：Linux/容器文件系统单级路径名上限为 **255 UTF-8 字节**（约 85 个汉字）。原 STRM 生成逻辑直接使用 `stem + ".strm"`，遇到超长中文/多语言视频标题时会抛出 `OSError: [Errno 36] File name too long`。
- **落地与加固**：
  1. 新建 [app/utils/strm_path.py](../app/utils/strm_path.py)：
     - 单级路径分量上限 `MAX_PATH_COMPONENT_BYTES = 240`（预留 15 字节安全余量）；
     - `truncate_utf8_bytes()` 按完整 UTF-8 字符边界截断并剥离尾空格与点号；
     - `safe_path_component()` 对未超长文件名原样返回，超长时附加基于原始全名的 **8 位 SHA-1 确定性防冲突后缀**（`_<sha1[:8]>.strm`），并主动拒绝 `/`, `\`, `\x00`, `.`, `..` 非法分量；
     - `safe_relative_path()` 显式拒绝绝对路径与 `..` 路径穿越段；
     - `write_strm_atomically()` 使用短固定长度同目录临时文件（`.tmp.<12hex>.strm`）+ `fsync` + `os.replace()` 原子落盘，失败自动清理残留。
  2. 安全接入 [app/handlers/sync_handler.py](../app/handlers/sync_handler.py)（`_stage_and_swap_strm_files`）与 [app/handlers/download_helpers.py](../app/handlers/download_helpers.py)（`create_strm_file`）：
     - 完整保留原有白名单校验、`is_relative_to()` 越界校验、同名 `.strm` 冲突中止、`STRM_TREE_LOCK_MANAGER` 目录树锁及 manifest 原子回滚保护；
     - 写入 `.strm` 文件**内容**中的挂载视频路径严格保持原始未截断路径，确保 Emby / CloudDrive2 正常播放不受影响。

### 3.2 已核查不受影响：按年月归档重复拼接（如 `/202612/202612`）

- **上游根因**：上游 [commit 462a2aa](https://github.com/qiqiandfei/Telegram-115bot/commit/462a2aa97cae54444328eaf2eeb8b6aa03b0f3c8) 修复了上游 `app/core/offline_task_retry.py` 中的 `add_year_month_to_path(need_add, original_path)`：当 `original_path` 末尾已含当月目录（如 `/202612`）时重复拼接导致 `/202612/202612`。
- **本地全仓排查结论**：
  - 使用 `rg` 全仓扫描 `app/`（`%Y%m`、`sort_by_year_month`、`year_month`、`add_year_month_to_path`）均为 **0 命中**；
  - 本项目已移除全部爬虫与按年月自动归档逻辑，保存路径仅由用户选定分类目录与可选单层子目录组成，且对子目录执行 `sanitize_folder_name()` 规范化；
  - **结论**：本项目**不受该缺陷影响**，无需添加冗余兼容代码。

---

## 4. 后续上游跟踪原则

1. **安全与稳定性修复优先移植**：对上游影响 115 OpenAPI 协议变化、文件系统边界（如路径长度/原子写）、限流策略的通用 bugfix 优先审查移植并补齐回归单测。
2. **定位差异清晰取舍**：不盲目引入与本项目架构重叠的外部爬虫或第二套前端代码，保持单一版本真源（`app/version.py`）与三端（TG / Web / MCP）体验一致。
