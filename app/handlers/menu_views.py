# -*- coding: utf-8 -*-
"""View builders for the persistent bottom panel, status, task queue, retry settings, and 115 cloud manager."""

import html
import threading
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import init
from app.handlers.menu_state import (
    BOT_VERSION,
    CLOUD_PAGE_DISPLAY_LIMIT,
    DETAIL_FOLD_MIN_CHARS,
    DETAIL_FOLD_MIN_ITEMS,
    QUEUE_BUTTON_LIMIT,
    QUEUE_FILTERS,
    TASK_DETAIL_BUDGET_CHARS,
    TASK_DETAIL_MAX_ITEMS,
    TZ_CN,
    _CLOUD_CACHE_LOCK,
    _QUEUE_ICONS,
    _cloud_status_icon,
    _fmt_duration,
    _fmt_ts,
    _fmt_wait,
    _get_tg_cloud_account_scope,
    _get_tg_cloud_account_snapshot,
    _issue_cloud_action_nonce,
    _lookup_cloud_cache_entry,
    _make_cloud_hash_prefix,
    _mh_attr,
    _norm_cloud_task_id,
    _norm_queue_filter,
    _store_cloud_cache_entries,
    get_chat_panel_state,
    invalidate_all_tg_cloud_caches,
)
from app.utils.sqlitelib import SqlLiteLib
from app.utils.task_tracker import (
    format_retry_task_name,
    get_task,
    list_queue_tasks,
)
from app.utils.tg_ui import (
    BTN_DANGER,
    BTN_PRIMARY,
    BTN_SUCCESS,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    expandable_blockquote,
    paginate_lines_by_budget,
    styled_button,
)


def extract_quota_reset_info(quota_info: Optional[Dict]) -> List[str]:
    """Extract quota reset/expiry timestamps from 115 get_quota_info() payload."""
    if not isinstance(quota_info, dict):
        return []
    now = int(time.time())
    lines: List[str] = []
    for pkg in quota_info.get("package") or []:
        if not isinstance(pkg, dict):
            continue
        pkg_name = pkg.get("name") or "配额"
        expire_list = pkg.get("expire_info")
        if not isinstance(expire_list, list):
            continue
        for item in expire_list:
            if not isinstance(item, dict):
                continue
            exp_ts = item.get("expire_time")
            if not exp_ts:
                continue
            try:
                exp_int = int(exp_ts)
            except (TypeError, ValueError):
                continue
            exp_str = _fmt_ts(exp_int)
            remain_sec = exp_int - now
            if remain_sec > 0:
                days, rem = divmod(remain_sec, 86400)
                hours = rem // 3600
                countdown = f"（约 {days}天{hours}小时后重置/到期）" if days > 0 else f"（约 {hours}小时后重置/到期）"
            else:
                countdown = "（已到期）"
            surplus = item.get("surplus")
            surplus_hint = f" [剩余 {surplus}]" if surplus is not None else ""
            lines.append(f"• {html.escape(str(pkg_name))}{surplus_hint}: <code>{exp_str}</code> {countdown}")
    return lines


def build_home_panel(
    page: int = 1,
    minimal_mode: bool = True,
    retry_cap_hours: Optional[int] = None,
    auto_retry_enabled: Optional[bool] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build main persistent bottom panel (Page 1: core actions, Page 2: low-frequency/settings)."""
    page = 2 if page == 2 else 1
    minimal_label = "已开启" if minimal_mode else "已关闭"

    if page == 1:
        text = (
            f"<b>🍿 Telegram-115Bot {BOT_VERSION} 控制面板（第 1/2 页）</b>\n\n"
            "点击下方按钮执行操作，或直接发送 <b>磁力 / 种子 / ed2k / 迅雷链接</b>、"
            "<b>.txt / .csv / .html / .htm / Excel / .torrent 文件</b>、"
            "<b>&lt;100MB 压缩包（.zip / .rar / .7z / .tar*，支持白名单安全解析与自动猜密）</b> 或 <b>视频</b>。\n"
            f"对话极简模式：<b>{minimal_label}</b>（主面板始终保持在最底部）"
        )
        keyboard = [
            [
                styled_button("📊 账号与状态", callback_data="panel:status"),
                styled_button("📥 任务队列", style=BTN_PRIMARY, callback_data="panel:tasks"),
            ],
            [
                styled_button("☁️ 115云端任务", style=BTN_PRIMARY, callback_data="panel:cloud:1"),
                styled_button("❓ 帮助", callback_data="panel:help"),
            ],
            [
                styled_button("📄 获取日志", callback_data="panel:log"),
                styled_button("➡️ 下一页", callback_data="panel:page:2"),
            ],
        ]
    else:
        from app.utils.bot_settings import (
            format_retry_cap_label,
            get_retry_max_wait_hours,
            is_auto_retry_enabled,
        )
        cap_hours = retry_cap_hours if retry_cap_hours is not None else get_retry_max_wait_hours()
        cap_short = f"{cap_hours}小时" if cap_hours <= 24 else f"{cap_hours // 24}天"
        auto_retry = is_auto_retry_enabled() if auto_retry_enabled is None else bool(auto_retry_enabled)
        auto_retry_label = "已开启" if auto_retry else "已关闭"
        auto_retry_btn = "🔁 自动重试：开启" if auto_retry else "🔁 自动重试：关闭"
        minimal_btn = "✨ 对话极简：开启" if minimal_mode else "✨ 对话极简：关闭"
        text = (
            f"<b>⚙️ Telegram-115Bot {BOT_VERSION} 更多功能（第 2/2 页）</b>\n\n"
            "低频维护与系统设置功能：\n"
            f"• 对话极简模式：<b>{minimal_label}</b>（开启后除日志外只保留最新 1 条反馈消息）\n"
            f"• 自动重试机制：<b>{auto_retry_label}</b>（最长等待：{format_retry_cap_label(cap_hours)}）"
        )
        keyboard = [
            [
                styled_button("🔄 重载配置", callback_data="panel:reload"),
                styled_button("🗂 重置默认目录", callback_data="panel:reset_path"),
            ],
            [
                styled_button("🔑 115 扫码授权", style=BTN_PRIMARY, callback_data="panel:auth"),
                styled_button(minimal_btn, style=BTN_SUCCESS if minimal_mode else None, callback_data="panel:toggle_minimal"),
            ],
            [
                styled_button(auto_retry_btn, style=BTN_SUCCESS if auto_retry else None, callback_data="panel:toggle_auto_retry"),
                styled_button(f"⏱ 重试上限：{cap_short}", callback_data="panel:retry_cap"),
            ],
            [
                styled_button("⬅️ 上一页", callback_data="panel:page:1"),
            ],
        ]

    return text, InlineKeyboardMarkup(keyboard)


def build_help_text() -> str:
    """Build accurate command & usage reference with collapsible details."""
    header = (
        f"<b>📖 Telegram-115Bot {BOT_VERSION} 完整使用说明</b>\n"
        "一站式 115 离线下载与云端管理助手：支持链接、文档、&lt;100MB 压缩包安全解析与自动猜密、以及视频转存。\n\n"
        "<b>🧭 快捷命令</b>\n"
        "• <code>/start</code> 或 <code>/menu</code> - 打开常驻底部主控面板\n"
        "• <code>/status</code> - 查看账号、VIP、离线配额与重置时间、容量及已配置目录\n"
        "• <code>/tasks</code> - 统一任务队列（按状态筛选、点击查看逐条磁力明细与重试计划）\n"
        "• <code>/cloud_tasks</code> - 管理 115 官方云端磁力任务（分页、单删、批量清理）\n"
        "• <code>/extract</code> - 115 网盘云端在线解压（浏览压缩包、折叠预览包内清单并云端解压）\n"
        "• <code>/log</code> - 导出运行日志（<code>115bot.log</code>，极简模式下也保留历史日志）\n"
        "• <code>/minimal</code> - 切换「对话极简模式」｜<code>/help</code> - 查看本说明"
    )
    details = (
        "<b>📥 离线下载与压缩包解析</b>\n"
        "• <b>直接发送/转发链接</b>：支持 <code>magnet:</code> / <code>ed2k://</code> / <code>thunder://</code>（支持纯文本、图片配文、超链接实体及短时间多条消息合并；首行+尾行非链接文字自动作文件夹名）\n"
        "• <b>直接发送链接文档</b>（<code>.txt</code> / <code>.csv</code> / <code>.html</code> / <code>.htm</code> / <code>.xlsx</code> / <code>.xls</code> / <code>.torrent</code>，无 500KB 限制）：匹配超过 1 条时先回传 <code>原文件名+数量V+时间.txt</code>，可一键下载至默认目录或选其他目录，30 秒无操作自动下载至默认目录（可取消倒计时）\n"
        "• <b>直接发送压缩包（&lt;100MB）</b>：支持 <code>.zip</code> / <code>.rar</code> / <code>.7z</code> / <code>.tar</code> / <code>.tar.gz</code> / <code>.tgz</code> / <code>.tar.bz2</code> / <code>.tar.xz</code>；采用<b>白名单安全选择性解压</b>（仅提取文本/Excel/种子文件，绝不解压视频、可执行文件与嵌套压缩包，单文件 ≤10MB、累计 ≤50MB），支持从配文/注释/文件名/包内未加密文本自动提取关键字密码与域名进行<b>智能猜密</b>，并跨文件去重后走同一确认流程（加密包可在配文附带 <code>密码:xxx</code>）\n"
        "• <b>完成引用通知</b>：任务完成后自动引用原消息汇报结果汇总\n"
        "• <code>/reset_save_path</code> - 重置已记住的默认保存目录\n"
        "• <code>/rl</code> - 打开任务队列「待重试」筛选；自动重试默认关闭，可在面板第 2 页开启（2 倍退避，默认上限 24 小时，可选 2/4/8/16 天）\n\n"
        "<b>🎬 其他功能命令</b>\n"
        "• <code>/av 番号</code> - 自动检索番号磁力并提交离线下载\n"
        "• <code>/sync</code> - 同步指定目录并创建 <code>.strm</code> 软链（⚠️ 会清理目标目录旧文件）\n"
        "• <b>转发视频给机器人</b> - 选择保存目录后自动转存到 115 网盘\n\n"
        "<b>⚙️ 系统与表情反馈</b>\n"
        "• <code>/auth</code> - 115 扫码授权｜<code>/reload</code> - 热重载 <code>config/config.yaml</code>｜<code>/q</code> - 取消会话\n"
        "• 发送消息或文件立即标 <code>👀</code>，完成后变为 <code>👌</code>（异常或无法识别为 <code>😢</code>）；点击面板按钮完成后自动移除并将主面板置底"
    )
    return f"{header}\n\n{expandable_blockquote(details)}"


def build_status_text(user_id: int) -> str:
    """Gather 115 account, quota, reset time, storage capacity, and download directories."""
    from app.core.open_115 import RateLimitAPIError
    from app.handlers.download_handler import get_user_last_save_path

    lines = ["<b>📊 当前状态与账号信息</b>", ""]

    user_info = None
    quota_info = None
    rate_limit_err = None
    if init.openapi_115 is not None:
        try:
            user_info = init.openapi_115.get_user_info()
            if isinstance(user_info, dict) and "user_name" in user_info:
                quota_info = init.openapi_115.get_quota_info()
        except RateLimitAPIError as e:
            rate_limit_err = str(e)
            init.logger.warn(f"状态查询触发 115 访问上限: {e}")
        except Exception as e:
            init.logger.warn(f"状态查询获取115信息异常: {e}")

    if isinstance(user_info, dict) and "user_name" in user_info:
        user_name = html.escape(str(user_info.get("user_name", "未知")))
        uid = html.escape(str(user_info.get("user_id", "-")))
        vip_info = user_info.get("vip_info") or {}
        vip_level = html.escape(str(vip_info.get("level_name") or "普通用户"))
        vip_expire = _fmt_ts(vip_info.get("expire"))

        rt_space = user_info.get("rt_space_info") or {}
        total_space = html.escape(str(rt_space.get("all_total", {}).get("size_format", "未知")))
        used_space = html.escape(str(rt_space.get("all_use", {}).get("size_format", "未知")))
        remain_space = html.escape(str(rt_space.get("all_remain", {}).get("size_format", "未知")))

        lines.append("<b>👤 115 账号</b>")
        lines.append(f"• 用户名：<b>{user_name}</b>（ID: <code>{uid}</code>）")
        lines.append(f"• 会员等级：{vip_level}（到期：<code>{vip_expire}</code>）")
        lines.append("")
        lines.append("<b>💾 网盘容量</b>")
        lines.append(f"• 总容量：<code>{total_space}</code>｜已用：<code>{used_space}</code>｜剩余：<code>{remain_space}</code>")
    elif rate_limit_err:
        lines.append("<b>👤 115 账号</b>")
        lines.append(f"• ⚠️ {html.escape(rate_limit_err)}")
    else:
        lines.append("<b>👤 115 账号</b>")
        lines.append("• ⚠️ 115 尚未授权或 Token 已失效，请到第 2 页点击「🔑 115 扫码授权」或发送 <code>/auth</code>。")

    reset_lines: List[str] = []
    lines.append("")
    lines.append("<b>🎫 离线下载份额</b>")
    if isinstance(quota_info, dict) and "count" in quota_info:
        total_q = quota_info.get("count", 0)
        used_q = quota_info.get("used", 0)
        surplus_q = quota_info.get("surplus", max(0, total_q - used_q))
        max_size = quota_info.get("max_size")
        size_hint = f"｜单次上限：<code>{max_size}</code>" if max_size else ""
        lines.append(f"• 剩余：<b>{surplus_q}</b> / {total_q}（已用 {used_q}）{size_hint}")
        reset_lines = extract_quota_reset_info(quota_info)
        if not reset_lines:
            lines.append("• 配额重置时间：暂未返回到期信息")
    elif rate_limit_err:
        lines.append(f"• ⚠️ {html.escape(rate_limit_err)}")
    else:
        lines.append("• 暂无法获取离线配额信息")

    lines.append("")
    lines.append("<b>📁 默认下载目录</b>")
    last_path = get_user_last_save_path(user_id)
    if last_path:
        lines.append(f"• 当前默认目录：<code>{html.escape(str(last_path))}</code>")
    else:
        lines.append("• 当前默认目录：<i>未记住（下次发送链接时选择）</i>")

    cat_lines: List[str] = []
    categories = (init.bot_config or {}).get("category_folder") or []
    if categories:
        for cat in categories:
            display = html.escape(str(cat.get("display_name") or cat.get("name") or "未命名分类"))
            for pm in cat.get("path_map") or []:
                pm_name = html.escape(str(pm.get("name") or ""))
                pm_path = html.escape(str(pm.get("path") or ""))
                label = f"{display}/{pm_name}" if pm_name and pm_name != display else display
                cat_lines.append(f"• {label}：<code>{pm_path}</code>")

    footer_line = f"<i>查询时间：{datetime.now(TZ_CN).strftime('%H:%M:%S')}</i>"
    detail_entries_count = len(reset_lines) + len(cat_lines)

    if detail_entries_count >= 3:
        fold_lines: List[str] = []
        if reset_lines:
            fold_lines.append(f"<b>📅 配额重置 / 到期明细（{len(reset_lines)}）</b>")
            fold_lines.extend(reset_lines)
        if cat_lines:
            if fold_lines:
                fold_lines.append("")
            fold_lines.append(f"<b>🗂 全部已配置分类目录（{len(cat_lines)}）</b>")
            fold_lines.extend(cat_lines)
        base_header = "\n".join(lines)
        avail = max(200, TG_TEXT_LIMIT - len(base_header) - len(footer_line) - 64)
        clipped = clip_html_lines_to_budget(fold_lines, avail)
        if clipped:
            lines.append("")
            lines.append(expandable_blockquote(clipped))
    else:
        if reset_lines:
            lines.append("")
            lines.append("<b>📅 配额重置 / 到期时间</b>")
            lines.extend(reset_lines)
        if cat_lines:
            lines.append("")
            lines.append("<b>🗂 已配置分类目录</b>")
            lines.extend(cat_lines)
        elif not categories:
            lines.append("• 尚未在 config.yaml 中配置分类目录")

    lines.append("")
    lines.append(footer_line)
    return "\n".join(lines)


def _get_local_batch_db_stats() -> Dict[str, int]:
    stats = {"pending_retry": 0, "dead": 0, "active_groups": 0, "offline_retry": 0}
    try:
        with SqlLiteLib() as sqlite:
            stats["pending_retry"] = sqlite.query_one(
                "SELECT COUNT(*) FROM batch_task_item WHERE status = 'failed'"
            ) or 0
            stats["dead"] = sqlite.query_one(
                "SELECT COUNT(*) FROM batch_task_item WHERE status = 'dead'"
            ) or 0
            stats["active_groups"] = sqlite.query_one(
                "SELECT COUNT(*) FROM batch_task_group WHERE status IN ('pending', 'partial')"
            ) or 0
            stats["offline_retry"] = sqlite.query_one(
                "SELECT COUNT(*) FROM offline_task WHERE is_download = 0"
            ) or 0
    except Exception as e:
        init.logger.debug(f"读取任务数据库统计失败: {e}")
    return stats


_cloud_page_fetch_tls = threading.local()


def _reset_last_cloud_page_account_switched() -> None:
    _cloud_page_fetch_tls.account_switched = False
    _cloud_page_fetch_tls.last_error = ""


def _was_last_cloud_page_account_switched() -> bool:
    return bool(getattr(_cloud_page_fetch_tls, "account_switched", False))


def _get_last_cloud_page_error() -> str:
    return str(getattr(_cloud_page_fetch_tls, "last_error", "") or "").strip()


def _extract_cloud_page_explicit_error(page_data: Dict) -> Optional[str]:
    """
    R8 P1-07: Detect explicit upstream error flags on a single cloud task page payload so an error
    page (e.g. `ok=False`, `state=False/0`, non-zero `errno`/`errcode`/`code`, non-empty `error`/`err`,
    or `complete=False`/`truncated=True`) is NEVER rendered or cached as a valid or empty task list!
    """
    if page_data.get("ok") is False:
        return str(page_data.get("error") or page_data.get("message") or page_data.get("errmsg") or "upstream_error").strip()
    if "state" in page_data and page_data.get("state") is not None:
        st = page_data.get("state")
        if st is False or (type(st) is int and st == 0) or (
            isinstance(st, str) and st.strip().lower() in ("false", "0")
        ):
            return str(page_data.get("error") or page_data.get("message") or page_data.get("errmsg") or "upstream_state_false").strip()
    for code_key in ("errno", "errcode", "code"):
        if code_key in page_data and page_data.get(code_key) is not None and page_data.get(code_key) != "":
            raw_c = page_data.get(code_key)
            if isinstance(raw_c, bool):
                return f"invalid_{code_key}"
            if type(raw_c) is int:
                if raw_c != 0:
                    msg = str(page_data.get("error") or page_data.get("message") or page_data.get("errmsg") or "").strip()
                    return msg or f"{code_key}={raw_c}"
            elif isinstance(raw_c, str):
                sc = raw_c.strip()
                if sc != "0":
                    msg = str(page_data.get("error") or page_data.get("message") or page_data.get("errmsg") or "").strip()
                    return msg or f"{code_key}={sc}"
            else:
                return f"invalid_{code_key}"
    for err_key in ("error", "err", "errmsg"):
        if err_key in page_data:
            ev = page_data.get(err_key)
            if ev is not None and ev is not False and str(ev).strip() != "":
                return str(ev).strip()
    if page_data.get("complete") is False or page_data.get("truncated") is True:
        return str(page_data.get("error") or "incomplete_cloud_page").strip()
    return None


def _parse_strict_page_int(raw: object, *, min_value: int = 0) -> Tuple[Optional[int], bool]:
    """Parse strict integer pagination metadata (rejects bool/float/NaN/non-digit/below min_value)."""
    if raw is None or isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        return (raw, True) if raw >= min_value else (None, False)
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            val = int(s)
            return (val, True) if val >= min_value else (None, False)
    return None, False


def _validate_single_page_cloud_tasks(tasks: object) -> bool:
    """
    Validate every element of a single cloud task page (R7 P1-07):
    - `tasks` must be a list where EVERY element is a `dict` (prevents AttributeError on `null`);
    - Every task must pass `OpenAPI_115._offline_task_unique_id` (blocks `task_id=0`,
      `info_hash="-1"`, `info_hash=[]`, or all-empty identity from leaking into display lists).
    """
    if not isinstance(tasks, list):
        return False
    from app.core.open_115 import OpenAPI_115

    for item in tasks:
        if not isinstance(item, dict):
            return False
        if OpenAPI_115._offline_task_unique_id(item) is None:
            return False
    return True


def _fetch_cloud_tasks_page(page: int = 1) -> Tuple[Optional[List[Dict]], int, int]:
    """
    Fetch a single page of 115 official cloud offline tasks with strict account-scope, explicit
    upstream error, pagination, and per-item identity validation (R8 P1-07 + R4-P1-01):
    - Captures active `(client, account_fp, token_version, account_scope)` before call and re-verifies after;
    - Any mid-flight account switch or `account_switched=True` sets TLS flag and returns `None`;
    - Rejects explicit upstream error flags (`ok=False`, `state=False/0`, non-zero `errno`/`code`,
      non-empty `error`, `complete=False`, `truncated=True`) BEFORE inspecting `tasks`;
    - Rejects malformed `tasks`, non-dict (`null`) entries, invalid task identities (`task_id=0`),
      or invalid pagination metadata (`count="bad"`, `page_count=0`, or missing pagination on non-empty page).
    """
    from app.core.open_115 import RateLimitAPIError

    _cloud_page_fetch_tls.account_switched = False
    _cloud_page_fetch_tls.last_error = ""
    req_client, req_fp, req_ver, req_scope = _get_tg_cloud_account_snapshot()
    if req_client is None or req_scope is None:
        return None, 0, 1
    try:
        page_data = req_client.get_offline_tasks_by_page(page=page)
        # Re-verify account & token version BEFORE trusting ANY response bytes!
        cur_client, cur_fp, cur_ver, cur_scope = _get_tg_cloud_account_snapshot()
        if (
            cur_client is not req_client
            or cur_fp != req_fp
            or cur_ver != req_ver
            or cur_scope != req_scope
        ):
            _cloud_page_fetch_tls.account_switched = True
            return None, 0, 1
        if isinstance(page_data, dict):
            if page_data.get("account_switched") is True:
                _cloud_page_fetch_tls.account_switched = True
                return None, 0, 1
            explicit_err = _extract_cloud_page_explicit_error(page_data)
            if explicit_err is not None:
                _cloud_page_fetch_tls.last_error = explicit_err
                return None, 0, 1
            tasks = page_data.get("tasks")
            if not _validate_single_page_cloud_tasks(tasks):
                _cloud_page_fetch_tls.last_error = "invalid_task_item"
                return None, 0, 1
            has_count = "count" in page_data
            has_page_count = "page_count" in page_data
            if not has_count and not has_page_count and len(tasks) > 0:
                _cloud_page_fetch_tls.last_error = "missing_pagination_metadata"
                return None, 0, 1
            if has_count:
                total, ok_c = _parse_strict_page_int(page_data.get("count"), min_value=0)
                if not ok_c or total is None or total < len(tasks):
                    _cloud_page_fetch_tls.last_error = "invalid_count"
                    return None, 0, 1
            else:
                total = len(tasks)
            if has_page_count:
                # R13 P1-02: Unify empty-list contract with Core — `page_count=0, count=0, tasks=[]` is a valid empty list!
                raw_pc, ok_pc = _parse_strict_page_int(page_data.get("page_count"), min_value=0)
                if not ok_pc or raw_pc is None:
                    _cloud_page_fetch_tls.last_error = "invalid_page_count"
                    return None, 0, 1
                if raw_pc == 0:
                    if len(tasks) > 0 or total > 0:
                        _cloud_page_fetch_tls.last_error = "invalid_page_count"
                        return None, 0, 1
                    page_count = 1
                else:
                    page_count = raw_pc
            else:
                page_count = 1
            return tasks, total, page_count
    except RateLimitAPIError:
        raise
    except Exception as e:
        _cloud_page_fetch_tls.last_error = str(e)
        init.logger.warn(f"查询115云端离线任务第{page}页异常: {e}")
    return None, 0, 1


def _load_queue_groups(limit: Optional[int] = None) -> List[Dict]:
    """Load persisted task groups (batch + single-link) with aggregated status & retry info (full-DB by default)."""
    from app.core.batch_task_manager import query_queue_groups_page
    groups, _ = query_queue_groups_page(category="all", page=1, page_size=limit)
    return groups


def _build_queue_group_entry(g: Dict, fk: str) -> Tuple[str, int, str, str]:
    cat = g["category"]
    mode = "failed" if cat in ("retry", "fail") else "all"
    if g.get("stage_override"):
        label = f"⚠️ {g['display_name'][:18]} ({g['stage_override']})"
    else:
        label = f"{_QUEUE_ICONS[cat]} {g['display_name'][:20]} ({g['s']}/{g['total']}·第{g['attempt']}次)"
    priority = {"run": 0, "retry": 1}.get(cat, 2)
    return (cat, priority, label, f"panel:bd:{g['group_id']}:1:{mode}:{fk}")


def build_tasks_view(filter_key: str = "all", page: int = 1) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Unified Task Queue (merged with retry list):
    - computes full-database counts (no 200-group truncation);
    - supports server-side pagination across all historical groups;
    - every task is an interactive button showing success/total and current attempt number.
    """
    from app.core.batch_task_manager import get_queue_groups_summary, query_queue_groups_page
    from app.utils.bot_settings import (
        format_retry_cap_label,
        get_retry_budget_status,
        is_auto_retry_enabled,
    )

    fk = _norm_queue_filter(filter_key)
    req_page = max(1, int(page or 1))
    mem_tasks = list_queue_tasks(limit=20)
    mem_running = [t for t in mem_tasks if t.get("status") == "running"]
    running_gids = {t.get("batch_group_id") for t in mem_running if t.get("batch_group_id")}
    mem_unlinked_finished = [
        t for t in mem_tasks if t.get("status") != "running" and not t.get("batch_group_id")
    ]

    load_groups_fn = _mh_attr("_load_queue_groups", _load_queue_groups)
    is_mocked_loader = load_groups_fn is not _load_queue_groups

    live_run_entries: List[Tuple[str, int, str, str]] = []
    for t in mem_running:
        kind_icon = "⬆️" if t.get("task_type") == "upload" else "⬇️"
        title = str(t.get("title", "任务"))[:18]
        label = f"⏳{kind_icon} {title} ({t.get('completed', 0)}/{t.get('total', 1)}·第1次)"
        live_run_entries.append(("run", 0, label, f"panel:td:{t['task_id']}:1:all"))

    live_fin_entries: List[Tuple[str, int, str, str]] = []
    for t in mem_unlinked_finished:
        cat = "done" if t.get("status") == "completed" else "fail"
        kind_icon = "⬆️" if t.get("task_type") == "upload" else "⬇️"
        title = str(t.get("title", "任务"))[:18]
        label = f"{_QUEUE_ICONS[cat]}{kind_icon} {title} ({t.get('completed', 0)}/{t.get('total', 1)}·第1次)"
        live_fin_entries.append((cat, 2, label, f"panel:td:{t['task_id']}:1:all"))

    failed_items_total = 0
    persisted_counts = {"all": 0, "run": 0, "retry": 0, "done": 0, "fail": 0}

    if is_mocked_loader:
        groups = [g for g in (load_groups_fn() or []) if g.get("group_id") not in running_gids]
        for g in groups:
            c = g.get("category", "done")
            if c in persisted_counts:
                persisted_counts[c] += 1
            failed_items_total += int(g.get("f") or 0)
        persisted_counts["all"] = sum(persisted_counts[k] for k in ("run", "retry", "done", "fail"))

        all_entries: List[Tuple[str, int, str, str]] = list(live_run_entries)
        for g in groups:
            all_entries.append(_build_queue_group_entry(g, fk))
        all_entries.extend(live_fin_entries)
        all_entries.sort(key=lambda e: e[1])

        counts = {key: sum(1 for e in all_entries if e[0] == key) for key in ("run", "retry", "done", "fail")}
        counts["all"] = len(all_entries)
        visible_all = [e for e in all_entries if fk == "all" or e[0] == fk]
        total_visible = len(visible_all)
        total_pages = max(1, (total_visible + QUEUE_BUTTON_LIMIT - 1) // QUEUE_BUTTON_LIMIT)
        cur_page = min(req_page, total_pages)
        start_idx = (cur_page - 1) * QUEUE_BUTTON_LIMIT
        page_entries = visible_all[start_idx:start_idx + QUEUE_BUTTON_LIMIT]
    else:
        db_summary = get_queue_groups_summary(exclude_group_ids=running_gids)
        persisted_counts = dict(db_summary.get("counts") or persisted_counts)
        failed_items_total = int(db_summary.get("failed_items") or 0)

        live_run_match = live_run_entries if fk in ("all", "run") else []
        live_fin_match = [e for e in live_fin_entries if fk == "all" or e[0] == fk]
        counts = {
            "run": len(live_run_entries) + persisted_counts["run"],
            "retry": persisted_counts["retry"],
            "done": sum(1 for e in live_fin_entries if e[0] == "done") + persisted_counts["done"],
            "fail": sum(1 for e in live_fin_entries if e[0] == "fail") + persisted_counts["fail"],
        }
        counts["all"] = counts["run"] + counts["retry"] + counts["done"] + counts["fail"]

        db_matched_total = persisted_counts["all"] if fk == "all" else persisted_counts[fk]
        total_visible = len(live_run_match) + db_matched_total + len(live_fin_match)
        total_pages = max(1, (total_visible + QUEUE_BUTTON_LIMIT - 1) // QUEUE_BUTTON_LIMIT)
        cur_page = min(req_page, total_pages)
        start_idx = (cur_page - 1) * QUEUE_BUTTON_LIMIT
        end_idx = start_idx + QUEUE_BUTTON_LIMIT

        page_entries = []
        n_run = len(live_run_match)
        if start_idx < n_run:
            page_entries.extend(live_run_match[start_idx:end_idx])

        db_start = max(0, start_idx - n_run)
        db_end = max(0, min(end_idx - n_run, db_matched_total))
        db_need = db_end - db_start
        if db_need > 0:
            db_groups, _ = query_queue_groups_page(
                category=fk,
                page=1,
                page_size=db_need,
                offset=db_start,
                exclude_group_ids=running_gids,
            )
            for g in db_groups:
                page_entries.append(_build_queue_group_entry(g, fk))

        fin_base = n_run + db_matched_total
        if end_idx > fin_base:
            fin_start = max(0, start_idx - fin_base)
            fin_end = max(0, end_idx - fin_base)
            page_entries.extend(live_fin_match[fin_start:fin_end])

    from app.core.open_115 import RateLimitAPIError

    fetch_cloud_fn = _mh_attr("_fetch_cloud_tasks_page", _fetch_cloud_tasks_page)
    cloud_rate_limit_err = None
    try:
        cloud_tasks, cloud_total, _ = fetch_cloud_fn(page=1)
    except RateLimitAPIError as e:
        cloud_tasks, cloud_total = None, 0
        cloud_rate_limit_err = str(e)
    running_cloud = [t for t in (cloud_tasks or []) if t.get("status") in (0, 1)]

    retry_label = f"🔁 待重试 <b>{counts['retry']}</b>"
    if failed_items_total > 0:
        retry_label += f"（{failed_items_total} 条链接）"

    lines = [
        f"<b>📥 任务队列</b>（筛选：<b>{QUEUE_FILTERS[fk]}</b>）",
        "",
        f"⚡ 进行中 <b>{counts['run']}</b>｜{retry_label}｜✅ 已完成 <b>{counts['done']}</b>｜☠️ 已失败 <b>{counts['fail']}</b>",
    ]
    if isinstance(cloud_tasks, list):
        lines.append(f"☁️ 115 云端任务：总计 <b>{cloud_total}</b> 条（首页进行中 <b>{len(running_cloud)}</b> 条）")
    elif cloud_rate_limit_err:
        lines.append(f"☁️ 115 云端任务：⚠️ {html.escape(cloud_rate_limit_err)}")
    else:
        lines.append("☁️ 115 云端任务：暂无法获取")
    budget = get_retry_budget_status(include_backlog_counts=False)
    if is_auto_retry_enabled():
        lines.append(
            f"⏱ 自动重试：<b>已开启</b>（上限 <b>{format_retry_cap_label()}</b>｜"
            f"每轮 ≤{budget['per_round']}｜今日 {budget['daily_used']}/{budget['daily_limit']}｜"
            f"保留配额 {budget['quota_reserve']}｜{html.escape(budget['backlog_strategy_label'])}）"
        )
    else:
        lines.append("⏸ 自动重试：<b>已关闭</b>（可在面板第 2 页或 Web 设置页配置预算后开启，或点任务详情手动重试）")
    lines.append("")

    if page_entries:
        extra = (
            f"（第 {cur_page}/{total_pages} 页，共 {total_visible} 条）"
            if total_visible > QUEUE_BUTTON_LIMIT
            else ""
        )
        lines.append(f"<i>👇 点击下方任务查看逐条磁力明细、尝试次数与下次重试时间{extra}</i>")
    elif counts["all"] == 0:
        lines.append("<b>💡 下载 / 上传使用说明</b>")
        lines.append("• <b>离线下载</b>：直接发送/转发 <code>magnet:</code> / <code>.torrent</code> / <code>ed2k://</code> / <code>thunder://</code> 链接，或发送 <code>.txt</code> / <code>.csv</code> / <code>.html</code> / <code>.htm</code> / <code>Excel(.xlsx/.xls)</code> / <code>.torrent</code> / <code>&lt;100MB 压缩包(.zip/.rar/.7z/.tar*)</code> 文件")
        lines.append("• <b>视频上传</b>：直接转发视频给机器人，选择保存目录即可转存至 115")
    else:
        lines.append(f"🈳 当前筛选（{QUEUE_FILTERS[fk]}）下没有任务")
    lines.append(f"\n<i>查询时间：{datetime.now(TZ_CN).strftime('%H:%M:%S')}</i>")

    def _filter_btn(key: str) -> InlineKeyboardButton:
        mark = "▶ " if key == fk else ""
        return styled_button(
            f"{mark}{QUEUE_FILTERS[key]} {counts[key]}",
            style=BTN_PRIMARY if key == fk else None,
            callback_data=f"panel:tq:{key}",
        )

    keyboard: List[List[InlineKeyboardButton]] = [
        [_filter_btn("all"), _filter_btn("run"), _filter_btn("retry")],
        [_filter_btn("done"), _filter_btn("fail")],
    ]
    for _, _, label, cb in page_entries:
        keyboard.append([styled_button(label, callback_data=cb)])

    if total_pages > 1:
        nav_row: List[InlineKeyboardButton] = []
        if cur_page > 1:
            nav_row.append(styled_button("⬅️ 上一页", callback_data=f"panel:tq:{fk}:{cur_page - 1}"))
        nav_row.append(styled_button(f"第 {cur_page}/{total_pages} 页", callback_data=f"panel:tq:{fk}:{cur_page}"))
        if cur_page < total_pages:
            nav_row.append(styled_button("下一页 ➡️", callback_data=f"panel:tq:{fk}:{cur_page + 1}"))
        keyboard.append(nav_row)

    bottom = [
        styled_button("🔄 刷新", callback_data=f"panel:tq:{fk}:{cur_page}"),
        styled_button("☁️ 115云端任务", style=BTN_PRIMARY, callback_data="panel:cloud_edit:1"),
    ]
    keyboard.append(bottom)
    clearable_cnt = persisted_counts.get(fk, 0) if fk in ("done", "fail") else 0
    if fk in ("done", "fail") and clearable_cnt > 0:
        keyboard.append([
            styled_button(
                f"🗑 清空全部已完成记录 ({clearable_cnt} 组)" if fk == "done" else f"🗑 清空全部已失败记录 ({clearable_cnt} 组)",
                style=BTN_DANGER,
                callback_data=f"panel:tq_clear_ask:{fk}",
            )
        ])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_clear_queue_confirm_view(category: str) -> Tuple[str, InlineKeyboardMarkup]:
    """Build exact-count confirmation dialog before clearing all persisted 'done' or 'fail' local task groups."""
    fk = "done" if category == "done" else "fail"
    label = "已完成" if fk == "done" else "已失败"
    mem_running = [t for t in list_queue_tasks(limit=20) if t.get("status") == "running"]
    running_gids = {t.get("batch_group_id") for t in mem_running if t.get("batch_group_id")}
    from app.core.batch_task_manager import preview_clear_task_groups
    preview = preview_clear_task_groups(fk, exclude_group_ids=running_gids)
    g_cnt = int(preview.get("group_count") or 0)
    i_cnt = int(preview.get("item_count") or 0)

    if g_cnt <= 0:
        return (
            f"ℹ️ 当前本地数据库中没有可清空的「{label}」持久化任务组记录。",
            InlineKeyboardMarkup([[styled_button("⬅️ 返回任务队列", callback_data=f"panel:tq:{fk}:1")]]),
        )

    lines = [
        f"⚠️ <b>确认清空全部「{label}」本地记录？</b>",
        "",
        f"• <b>操作范围</b>：本地数据库全部「{label}」持久化任务组（与列表顶部全量统计一致）",
        f"• <b>涉及数量</b>：<b>{g_cnt}</b> 个任务组（共 <b>{i_cnt}</b> 条本地链接记录）",
        "• <b>安全说明</b>：仅删除本地 SQLite 历史记录，<b>绝不删除</b> 115 网盘中的任何文件，也不影响正在运行中的任务。",
    ]
    markup = InlineKeyboardMarkup([
        [
            styled_button(
                f"🗑 确认清空全部 {g_cnt} 组",
                style=BTN_DANGER,
                callback_data=f"panel:tq_clear_confirm:{fk}",
            )
        ],
        [
            styled_button("取消并返回", callback_data=f"panel:tq:{fk}:1"),
        ],
    ])
    return "\n".join(lines), markup


def clear_queue_groups(category: str, *, exclude_group_ids: Optional[set] = None) -> int:
    """Delete ALL persisted task-group records of a finished category ('done' / 'fail'); never deletes cloud files."""
    if category not in ("done", "fail"):
        return 0
    load_groups_fn = _mh_attr("_load_queue_groups", _load_queue_groups)
    if load_groups_fn is not _load_queue_groups:
        from app.core.batch_task_manager import delete_batch_task_group
        removed = 0
        try:
            mocked_groups = load_groups_fn(limit=None)
        except TypeError:
            mocked_groups = load_groups_fn()
        for g in (mocked_groups or []):
            if g.get("category") == category:
                delete_batch_task_group(g["group_id"])
                removed += 1
        return removed

    from app.core.batch_task_manager import clear_task_groups_by_category
    if exclude_group_ids is None:
        mem_running = [t for t in list_queue_tasks(limit=30) if t.get("status") == "running"]
        exclude_group_ids = {t.get("batch_group_id") for t in mem_running if t.get("batch_group_id")}
    res = clear_task_groups_by_category(category, exclude_group_ids=exclude_group_ids)
    return int(res.get("removed") or 0)


def build_batch_group_detail_view(
    group_id: str,
    page: int = 1,
    mode: str = "all",
    back: str = "all",
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build dynamically-paginated collapsible per-magnet detail view for a persisted task group."""
    from app.core.batch_task_manager import (
        get_batch_task_group_info,
        get_batch_task_items,
        get_group_actual_path,
        get_group_display_name,
        summarize_group_items,
    )
    from app.utils.bot_settings import format_retry_cap_label, is_auto_retry_enabled

    fk = _norm_queue_filter(back)
    back_cb = f"panel:tq:{fk}"
    back_label = "⬅️ 返回任务队列"

    group_info = get_batch_task_group_info(group_id)
    if not group_info:
        return (
            "⚠️ 未找到该任务记录（可能已被删除）。",
            InlineKeyboardMarkup([[styled_button(back_label, callback_data=back_cb)]]),
        )

    items = get_batch_task_items(group_id)
    summary = summarize_group_items(items)
    display_name = get_group_display_name(group_info, items)

    # R6 R5-P2-01: 任务组隔离态优先于子项统计（即便 0 条子项写入也绝不误报「全部完成」!）
    group_status = str(group_info.get("status") or "").strip()
    raw_u_cnt = int(summary.get("path_unconfirmed") or 0)
    is_path_unconfirmed = (group_status == "path_unconfirmed" or raw_u_cnt > 0)
    effective_u_cnt = raw_u_cnt if raw_u_cnt > 0 else (max(int(group_info.get("total_count") or 0), 1) if is_path_unconfirmed else 0)
    effective_category = "fail" if is_path_unconfirmed else summary["category"]

    mode = "failed" if mode == "failed" else "all"
    filtered = (
        [it for it in items if it.get("status") in ("failed", "dead", "pending", "path_unconfirmed")]
        if mode == "failed"
        else items
    )
    unfinished_cnt = summary["failed"] + summary["dead"] + summary["pending"] + effective_u_cnt

    badge = (
        "⚠️ 目标目录待确认"
        if is_path_unconfirmed
        else {
            "run": "⏳ 进行中",
            "retry": "🔁 待自动重试",
            "done": "✅ 全部完成",
            "fail": "☠️ 已失败",
        }[effective_category]
    )
    full_path = get_group_actual_path(group_info)
    cap_label = format_retry_cap_label()
    now_ts = int(time.time())

    header_lines = [
        f"<b>🔍 任务明细：{html.escape(display_name[:60])}</b>",
        f"• 状态：{badge}｜添加时间：<code>{_fmt_ts(group_info.get('created_at'))}</code>",
        f"• 统计：成功 <b>{summary['success']}</b>｜待重试 <b>{summary['failed']}</b>｜已失败 <b>{summary['dead']}</b>"
        + (f"｜进行中 <b>{summary['pending']}</b>" if summary["pending"] else "")
        + (f"｜待确认 <b>{effective_u_cnt}</b>" if effective_u_cnt else "")
        + f"｜共 <b>{len(items) or group_info.get('total_count', 0)}</b>",
    ]
    if full_path:
        header_lines.append(f"• 目录：<code>{html.escape(full_path)}</code>")
    header_lines.append(f"• 🔄 第 {summary['attempt']} 次尝试任务")
    if summary["failed"]:
        if is_auto_retry_enabled():
            next_at = summary["next_retry_at"]
            if next_at and next_at > now_ts:
                header_lines.append(f"• ⏰ 下次自动重试：（{_fmt_wait(next_at - now_ts)}后）<code>{_fmt_ts(next_at)}</code>")
            else:
                header_lines.append("• ⏰ 下次自动重试：即将执行（等待调度器触发）")
            if summary["current_wait"]:
                header_lines.append(f"• ⏱ 本轮等待：{_fmt_wait(summary['current_wait'])}（每次翻倍，最长 {cap_label}）")
        else:
            header_lines.append("• ⏸ 自动重试：<b>已关闭</b>（可在面板第 2 页开启，或点击下方「🔄 立即重试」手动执行）")
    elif summary.get("path_unconfirmed") or str(group_info.get("status") or "").strip() == "path_unconfirmed":
        header_lines.append("• ⚠️ 目标目录待确认：回退目录持久化未完成，已暂停自动与手动重试以防投递错误目录")
    elif summary["dead"]:
        header_lines.append(f"• ⛔ 等待时间已达上限（{cap_label}）仍未完成，已标记失败")
    elif summary["pending"]:
        header_lines.append("• ⏳ 对话内正在跟踪下载进度")

    footer_line = f"<i>更新时间：{datetime.now(TZ_CN).strftime('%H:%M:%S')}</i>"

    all_detail_lines: List[str] = []
    for idx, it in enumerate(filtered, 1):
        ist = it.get("status")
        attempt_no = int(it.get("retry_count") or 0) + 1
        item_name = format_retry_task_name(
            it.get("resource_name"),
            it.get("magnet") or "",
            created_at=it.get("created_at") or group_info.get("created_at"),
            link_count=1,
        )
        safe_name = html.escape(item_name[:56])
        if ist == "success":
            all_detail_lines.append(f"{idx}. ✅ {safe_name}")
        elif ist == "failed":
            wait_hint = f"，本轮等待 {_fmt_wait(it.get('current_wait'))}" if it.get("current_wait") and it.get("last_retry_at") else ""
            all_detail_lines.append(f"{idx}. 🔁 {safe_name}（第 {attempt_no} 次尝试{wait_hint}）")
        elif ist == "path_unconfirmed":
            all_detail_lines.append(f"{idx}. ⚠️ {safe_name}（目标目录待确认）")
        elif ist == "dead":
            all_detail_lines.append(f"{idx}. ☠️ {safe_name}（第 {attempt_no} 次尝试后失败）")
        else:
            all_detail_lines.append(f"{idx}. ⏳ {safe_name}（下载中）")

    header_overhead = sum(len(l) + 1 for l in header_lines) + len(footer_line) + 120
    budget = min(TASK_DETAIL_BUDGET_CHARS, max(512, TG_TEXT_LIMIT - header_overhead))
    page_lines, page, total_pages, _ = paginate_lines_by_budget(
        all_detail_lines,
        page=page,
        max_chars=budget,
        max_items=TASK_DETAIL_MAX_ITEMS,
    )

    view_label = "仅未完成项" if mode == "failed" else "全部明细"
    page_suffix = f"（第 {page}/{total_pages} 页，共 {len(filtered)} 条）" if total_pages > 1 else f"（共 {len(filtered)} 条）"
    lines = list(header_lines)
    lines.append(f"• 视图：{view_label}{page_suffix}")
    lines.append("")

    if page_lines:
        body_html = "\n".join(page_lines)
        if len(page_lines) >= DETAIL_FOLD_MIN_ITEMS or len(body_html) > DETAIL_FOLD_MIN_CHARS:
            lines.append(expandable_blockquote(body_html))
        else:
            lines.append(body_html)
    else:
        lines.append("🈳 当前筛选条件下没有记录。")

    lines.append("")
    lines.append(footer_line)

    keyboard: List[List[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav_row = []
        if page > 1:
            nav_row.append(styled_button("⬅️ 上一页", callback_data=f"panel:bd:{group_id}:{page - 1}:{mode}:{fk}"))
        nav_row.append(styled_button(f"{page}/{total_pages}", callback_data=f"panel:bd:{group_id}:{page}:{mode}:{fk}"))
        if page < total_pages:
            nav_row.append(styled_button("➡️ 下一页", callback_data=f"panel:bd:{group_id}:{page + 1}:{mode}:{fk}"))
        keyboard.append(nav_row)

    toggle_mode = "all" if mode == "failed" else "failed"
    toggle_label = "📋 显示全部" if mode == "failed" else f"❌ 只看未完成({unfinished_cnt})"
    keyboard.append([
        styled_button("🔄 刷新明细", callback_data=f"panel:bd:{group_id}:{page}:{mode}:{fk}"),
        styled_button(toggle_label, callback_data=f"panel:bd:{group_id}:1:{toggle_mode}:{fk}"),
    ])
    action_row = []
    if summary["failed"] or summary["dead"]:
        action_row.append(styled_button("🔄 立即重试", style=BTN_PRIMARY, callback_data=f"panel:bg_retry:{group_id}:{fk}"))
    action_row.append(styled_button("🗑 删除记录", style=BTN_DANGER, callback_data=f"panel:bg_del:{group_id}:{fk}"))
    keyboard.append(action_row)
    keyboard.append([styled_button(back_label, callback_data=back_cb)])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_tasks_text() -> str:
    """Backward-compatible helper returning only the task queue HTML text."""
    view_fn = _mh_attr("build_tasks_view", build_tasks_view)
    text, _ = view_fn()
    return text


def build_task_detail_view(task_id: str, page: int = 1, mode: str = "all") -> Tuple[str, InlineKeyboardMarkup]:
    """Build dynamically-paginated collapsible per-magnet detail view for a queued or recent task."""
    task = get_task(task_id)
    if not task:
        return (
            "⚠️ 未找到该任务记录（可能已过期或机器人重启）。",
            InlineKeyboardMarkup([[styled_button("⬅️ 返回任务队列", callback_data="panel:tasks_inline")]]),
        )

    items = task.get("items") or []
    mode = "failed" if mode == "failed" else "all"
    filtered = [it for it in items if it.get("status") == "failed"] if mode == "failed" else items

    total_items = len(items)
    done_cnt = sum(1 for it in items if it.get("status") == "success")
    fail_cnt = sum(1 for it in items if it.get("status") == "failed")
    run_cnt = sum(1 for it in items if it.get("status") in ("running", "submitted", "pending"))

    status_badge = "⏳ 进行中" if task.get("status") == "running" else ("✅ 已完成" if task.get("status") == "completed" else "❌ 失败")
    end_ts = task.get("finished_at") or time.time()
    elapsed = _fmt_duration(end_ts - task.get("started_at", end_ts))

    header_lines = [
        f"<b>🔍 任务明细：{html.escape(str(task.get('title', '未命名')))}</b>",
        f"• 状态：{status_badge}｜阶段：{html.escape(str(task.get('stage', '')))}",
        f"• 统计：成功 <b>{done_cnt}</b>｜失败 <b>{fail_cnt}</b>｜进行中/待处理 <b>{run_cnt}</b>｜共 <b>{total_items or task.get('total', 0)}</b>",
        f"• 耗时：{elapsed}" + (f"｜目录：<code>{html.escape(str(task.get('save_path')))}</code>" if task.get("save_path") else ""),
        "• 🔄 第 1 次尝试任务（对话内实时跟踪；未完成项结束后自动转入后台翻倍重试）",
    ]
    footer_line = f"<i>更新时间：{datetime.now(TZ_CN).strftime('%H:%M:%S')}</i>"

    all_detail_lines: List[str] = []
    for it in filtered:
        idx = it.get("index", 0)
        st = it.get("status", "pending")
        pct = it.get("percent", 0)
        name = html.escape(str(it.get("name") or it.get("link") or f"任务#{idx}")[:48])
        err = html.escape(str(it.get("error") or ""))
        if st == "success":
            all_detail_lines.append(f"{idx}. ✅ {name}")
        elif st == "failed":
            err_part = f"（{err}）" if err else "（失败）"
            all_detail_lines.append(f"{idx}. ❌ {name}{err_part}")
        elif st == "running":
            all_detail_lines.append(f"{idx}. ⏳ {name}（<code>{pct}%</code>）")
        else:
            all_detail_lines.append(f"{idx}. 🕒 {name}（等待中）")

    header_overhead = sum(len(l) + 1 for l in header_lines) + len(footer_line) + 120
    budget = min(TASK_DETAIL_BUDGET_CHARS, max(512, TG_TEXT_LIMIT - header_overhead))
    page_lines, page, total_pages, _ = paginate_lines_by_budget(
        all_detail_lines,
        page=page,
        max_chars=budget,
        max_items=TASK_DETAIL_MAX_ITEMS,
    )

    view_label = "仅失败项" if mode == "failed" else "全部明细"
    page_suffix = f"（第 {page}/{total_pages} 页，共 {len(filtered)} 条）" if total_pages > 1 else f"（共 {len(filtered)} 条）"
    lines = list(header_lines)
    lines.append(f"• 视图：{view_label}{page_suffix}")
    lines.append("")

    if page_lines:
        body_html = "\n".join(page_lines)
        if len(page_lines) >= DETAIL_FOLD_MIN_ITEMS or len(body_html) > DETAIL_FOLD_MIN_CHARS:
            lines.append(expandable_blockquote(body_html))
        else:
            lines.append(body_html)
    else:
        lines.append("🈳 当前筛选条件下没有记录。")

    lines.append("")
    lines.append(footer_line)

    keyboard: List[List[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav_row = []
        if page > 1:
            nav_row.append(styled_button("⬅️ 上一页", callback_data=f"panel:td:{task_id}:{page - 1}:{mode}"))
        nav_row.append(styled_button(f"{page}/{total_pages}", callback_data=f"panel:td:{task_id}:{page}:{mode}"))
        if page < total_pages:
            nav_row.append(styled_button("➡️ 下一页", callback_data=f"panel:td:{task_id}:{page + 1}:{mode}"))
        keyboard.append(nav_row)

    toggle_mode = "all" if mode == "failed" else "failed"
    toggle_label = "📋 显示全部" if mode == "failed" else f"❌ 只看失败({fail_cnt})"
    keyboard.append([
        styled_button("🔄 刷新明细", callback_data=f"panel:td:{task_id}:{page}:{mode}"),
        styled_button(toggle_label, callback_data=f"panel:td:{task_id}:1:{toggle_mode}"),
    ])
    if task.get("batch_group_id"):
        keyboard.append([
            styled_button("🗂 查看重试记录", callback_data=f"panel:bd:{task['batch_group_id']}:1:all:all"),
        ])
    keyboard.append([
        styled_button("⬅️ 返回任务队列", callback_data="panel:tq:all"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_cloud_tasks_view(chat_id: int, page: int = 1) -> Tuple[str, InlineKeyboardMarkup]:
    """Build 115 Official Cloud Offline Task Manager view with account-bound cache, collapsible list & safe actions."""
    from app.core.open_115 import OpenAPI_115, RateLimitAPIError

    page = max(1, int(page or 1))
    fetch_cloud_fn = _mh_attr("_fetch_cloud_tasks_page", _fetch_cloud_tasks_page)
    state = get_chat_panel_state(chat_id)
    view_client, view_fp, view_ver, view_scope = _get_tg_cloud_account_snapshot()
    view_snapshot = (view_client, view_fp, view_ver, view_scope)
    _reset_last_cloud_page_account_switched()
    rate_limit_err = None
    try:
        tasks, total_count, page_count = fetch_cloud_fn(page=page)
    except RateLimitAPIError as e:
        tasks, total_count, page_count = None, 0, 1
        rate_limit_err = str(e)

    def _build_switched_cloud_view() -> Tuple[str, InlineKeyboardMarkup]:
        invalidate_all_tg_cloud_caches()
        sw_lines = [
            f"<b>☁️ 115 官方磁力任务列表管理（第 {page}/1 页）</b>",
            "",
            "⚠️ 账号已切换，请刷新云端任务列表。",
        ]
        sw_markup = InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]])
        return "\n".join(sw_lines), sw_markup

    # R7 R4-P1-01 + R6-P0-01: 渲染与写入 TG 缓存前核验账号指纹与版本，切号立即清空旧缓存且绝不渲染旧数据！
    post_client, post_fp, post_ver, post_scope = _get_tg_cloud_account_snapshot()
    switched = _was_last_cloud_page_account_switched() or (
        view_scope is not None
        and (post_client is not view_client or post_fp != view_fp or post_ver != view_ver or post_scope != view_scope)
    )
    if switched:
        return _build_switched_cloud_view()

    cache_entries: List[Tuple[str, Dict]] = []
    manage_buttons_data: List[Tuple[int, str]] = []

    header_lines = [f"<b>☁️ 115 官方磁力任务列表管理（第 {page}/{page_count} 页）</b>", ""]

    if tasks is None or not _validate_single_page_cloud_tasks(tasks):
        last_err = _get_last_cloud_page_error()
        if rate_limit_err:
            header_lines.append(f"⚠️ {html.escape(rate_limit_err)}")
        elif tasks is not None:
            header_lines.append("⚠️ 云端离线任务列表包含损坏或非法身份条目，已拒绝展示，请稍后刷新重试。")
        elif last_err:
            header_lines.append(f"⚠️ 获取 115 云端离线任务失败（上游返回错误：{html.escape(last_err[:120])}），请稍后刷新重试。")
        else:
            header_lines.append("⚠️ 无法获取 115 云端离线任务（可能未授权或网络异常，请检查 /auth）。")
        markup = InlineKeyboardMarkup([[styled_button("🔄 重试", callback_data=f"panel:cloud_edit:{page}")]])
        return "\n".join(header_lines), markup

    # R6 P1-06: 统一复用核心终态函数，冲突态 (2/15%, 1/100%) 计入进行中而非已完成
    finished = [t for t in tasks if OpenAPI_115._is_offline_task_completed(t)]
    failed = [t for t in tasks if OpenAPI_115._is_offline_task_failed(t)]
    running = [
        t for t in tasks
        if not OpenAPI_115._is_offline_task_completed(t) and not OpenAPI_115._is_offline_task_failed(t)
    ]
    header_lines.append(
        f"• 云端总任务：<b>{total_count}</b> 条｜本页 {len(tasks)} 条（进行中 <b>{len(running)}</b>｜已完成 <b>{len(finished)}</b>｜失败 <b>{len(failed)}</b>）"
    )

    footer_lines = [
        "<i>👇 点击序号按钮可管理单条任务（前 10 条快捷操作），或使用下方一键清理：</i>",
        f"<i>更新时间：{datetime.now(TZ_CN).strftime('%H:%M:%S')}</i>",
    ]

    task_lines: List[str] = []
    for idx, t in enumerate(tasks, 1):
        icon, status_text = _cloud_status_icon(t.get("status"), t.get("percentDone"))
        name = str(t.get("name") or "未命名任务")
        task_lines.append(f"{idx}. {icon} {html.escape(name[:46])}（<code>{status_text}</code>）")
        if idx <= CLOUD_PAGE_DISPLAY_LIMIT:
            raw_hash = str(t.get("info_hash") or "").strip()
            hash_prefix = _make_cloud_hash_prefix(raw_hash)
            if hash_prefix:
                cache_entries.append((
                    hash_prefix,
                    {
                        "idx": idx,
                        "info_hash": raw_hash,
                        "task_id": _norm_cloud_task_id(t),
                        "wp_path_id": OpenAPI_115._extract_task_wp_path_id(t),
                        "name": name,
                        "status": t.get("status"),
                        "percentDone": t.get("percentDone", 0),
                        "url": t.get("url", ""),
                        "page": page,
                    },
                ))
            manage_buttons_data.append((idx, hash_prefix))

    store_fn = _mh_attr("_store_cloud_cache_entries", _store_cloud_cache_entries)
    try:
        stored_ok = store_fn(
            state,
            page,
            cache_entries,
            account_scope=view_scope,
            account_fp=view_fp,
            token_version=view_ver,
            client_id=id(view_client) if view_client is not None else None,
        )
    except TypeError:
        stored_ok = store_fn(state, page, cache_entries, account_scope=view_scope)
    if stored_ok is False:
        return _build_switched_cloud_view()

    # R6-P0-01: 为所有清空云端记录按钮签发与当前账号快照绑定的服务端一次性随机 nonce！
    nonce_clear_0 = _issue_cloud_action_nonce(
        state, action="cloud_clear", page=page, flag=0, expected_snapshot=view_snapshot
    )
    nonce_clear_2 = _issue_cloud_action_nonce(
        state, action="cloud_clear", page=page, flag=2, expected_snapshot=view_snapshot
    )
    nonce_clear_ask_1 = _issue_cloud_action_nonce(
        state, action="cloud_clear_ask", page=page, flag=1, expected_snapshot=view_snapshot
    )
    if not (nonce_clear_0 and nonce_clear_2 and nonce_clear_ask_1):
        return _build_switched_cloud_view()

    lines = list(header_lines)
    lines.append("")

    if task_lines:
        overhead = sum(len(l) + 1 for l in header_lines) + sum(len(l) + 1 for l in footer_lines) + 100
        budget = max(512, min(TASK_DETAIL_BUDGET_CHARS, TG_TEXT_LIMIT - overhead))
        clipped = clip_html_lines_to_budget(
            task_lines,
            budget,
            overflow_hint="<i>…本页另有 {omitted} 条，可使用下方批量清理或翻页</i>",
        )
        if len(task_lines) > 3:
            lines.append(expandable_blockquote(clipped))
        else:
            lines.append(clipped)
    else:
        lines.append("🈳 当前页没有任何云端离线任务。")

    lines.append("")
    lines.extend(footer_lines)

    keyboard: List[List[InlineKeyboardButton]] = []
    if manage_buttons_data:
        row: List[InlineKeyboardButton] = []
        for idx, hash_prefix in manage_buttons_data:
            row.append(styled_button(f"管理 #{idx}", callback_data=f"panel:cloud_item:{page}:{idx}:{hash_prefix}"))
            if len(row) == 5:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

    nav_row: List[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(styled_button("⬅️ 上一页", callback_data=f"panel:cloud_edit:{page - 1}"))
    nav_row.append(styled_button("🔄 刷新", callback_data=f"panel:cloud_edit:{page}"))
    if page < page_count:
        nav_row.append(styled_button("➡️ 下一页", callback_data=f"panel:cloud_edit:{page + 1}"))
    keyboard.append(nav_row)

    keyboard.append([
        styled_button("🧹 清空已完成", callback_data=f"panel:cloud_clear:0:{page}:{nonce_clear_0}"),
        styled_button("🗑 清空失败任务", style=BTN_DANGER, callback_data=f"panel:cloud_clear:2:{page}:{nonce_clear_2}"),
    ])
    keyboard.append([
        styled_button("⚠️ 清空全部记录", style=BTN_DANGER, callback_data=f"panel:cloud_clear_ask:1:{page}:{nonce_clear_ask_1}"),
        styled_button("📥 返回任务队列", callback_data="panel:tasks_inline"),
    ])

    # Final snapshot check right before returning rendered text (blocks end-of-render account switch!)
    end_client, end_fp, end_ver, end_scope = _get_tg_cloud_account_snapshot()
    if (
        end_client is not view_client
        or end_fp != view_fp
        or end_ver != view_ver
        or end_scope != view_scope
    ):
        return _build_switched_cloud_view()
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_cloud_item_view(
    chat_id: int,
    page: int,
    idx_str: str,
    hash_prefix: str = "",
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build single 115 cloud task detail + one-time nonce-bound delete options (R6-P0-01)."""
    state = get_chat_panel_state(chat_id)
    page = max(1, int(page or 1))
    item_client, item_fp, item_ver, item_scope = _get_tg_cloud_account_snapshot()
    item_snapshot = (item_client, item_fp, item_ver, item_scope)
    item = None
    if hash_prefix:
        item = _lookup_cloud_cache_entry(state, page, hash_prefix)
    else:
        if item_scope is not None:
            with _CLOUD_CACHE_LOCK:
                cache = state.get("cloud_cache") or {}
                if state.get("cloud_cache_scope") != item_scope:
                    if isinstance(cache, dict):
                        cache.clear()
                    nonces = state.get("cloud_action_nonces")
                    if isinstance(nonces, dict):
                        nonces.clear()
                    state["cloud_cache_scope"] = None
                else:
                    for cached in reversed(list(cache.values())):
                        if (
                            isinstance(cached, dict)
                            and cached.get("account_scope") == item_scope
                            and ("account_fp" not in cached or cached.get("account_fp") == item_fp)
                            and ("token_version" not in cached or cached.get("token_version") == item_ver)
                            and cached.get("page") == page
                            and str(cached.get("idx")) == str(idx_str)
                        ):
                            item = dict(cached)
                            break

    if not item or not item.get("info_hash") or item_client is None or item_scope is None:
        return (
            "⚠️ 该云端任务缓存已刷新、账号已切换或与当前页不匹配，请先返回列表刷新后重试。",
            InlineKeyboardMarkup([[styled_button("⬅️ 返回云端列表", callback_data=f"panel:cloud_edit:{page}")]]),
        )

    icon, status_text = _cloud_status_icon(item.get("status"), item.get("percentDone"))
    raw_name = str(item.get("name") or "未命名任务")
    name = html.escape(raw_name)
    raw_hash = str(item.get("info_hash") or "").strip()
    raw_tid = str(item.get("task_id") or "").strip()
    raw_wp = str(item.get("wp_path_id") or "").strip()
    raw_url = str(item.get("url") or "").strip()
    hp = _make_cloud_hash_prefix(raw_hash)
    info_hash = html.escape(raw_hash)
    url_preview = html.escape(raw_url[:120])

    nonce_keep = _issue_cloud_action_nonce(
        state,
        action="cloud_del",
        page=page,
        info_hash=raw_hash,
        task_id=raw_tid,
        wp_path_id=raw_wp,
        name=raw_name,
        url=raw_url,
        delete_source=False,
        expected_snapshot=item_snapshot,
    )
    nonce_del_src = _issue_cloud_action_nonce(
        state,
        action="cloud_del",
        page=page,
        info_hash=raw_hash,
        task_id=raw_tid,
        wp_path_id=raw_wp,
        name=raw_name,
        url=raw_url,
        delete_source=True,
        expected_snapshot=item_snapshot,
    )
    if not (nonce_keep and nonce_del_src):
        invalidate_all_tg_cloud_caches()
        return (
            "⚠️ 账号已切换，请刷新云端任务列表。",
            InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]]),
        )

    def _del_cb(del_flag: str, nonce: str) -> str:
        full = f"panel:cloud_del:{page}:{idx_str}:{hp}:{del_flag}:{nonce}"
        if len(full.encode("utf-8")) <= 64:
            return full
        return f"panel:cloud_del:n:{nonce}"

    text = (
        f"<b>☁️ 115 云端任务详情 #{html.escape(str(idx_str))}</b>\n\n"
        f"• 名称：<b>{name}</b>\n"
        f"• 状态：{icon} <code>{status_text}</code>\n"
        f"• Hash：<code>{info_hash}</code>\n"
        + (f"• 链接：<code>{url_preview}</code>\n" if url_preview else "")
        + "\n请选择要执行的操作："
    )
    markup = InlineKeyboardMarkup([
        [styled_button("🗑 仅移除任务记录（保留已下文件）", style=BTN_DANGER, callback_data=_del_cb("0", nonce_keep))],
        [styled_button("⚠️ 删除任务并同时删除源文件", style=BTN_DANGER, callback_data=_del_cb("1", nonce_del_src))],
        [styled_button("⬅️ 返回云端列表", callback_data=f"panel:cloud_edit:{page}")],
    ])
    return text, markup


def _build_retry_message() -> Tuple[str, InlineKeyboardMarkup]:
    """Backward-compatible alias: the retry list is now merged into the Task Queue (「待重试」filter)."""
    view_fn = _mh_attr("build_tasks_view", build_tasks_view)
    return view_fn("retry")


def build_retry_cap_view() -> Tuple[str, InlineKeyboardMarkup]:
    """Panel view to toggle auto-retry and choose the retry max-wait cap (24h / 48h / 96h / 192h / 384h=16天)."""
    from app.utils.bot_settings import (
        RETRY_CAP_OPTIONS_HOURS,
        build_retry_wait_chain_str,
        format_retry_cap_label,
        get_retry_max_wait_hours,
        is_auto_retry_enabled,
    )
    current = get_retry_max_wait_hours()
    enabled = is_auto_retry_enabled()
    chain, attempt_count = build_retry_wait_chain_str(current)
    status_desc = "已开启" if enabled else "已关闭（默认关闭，开启后后台定时执行）"
    text = (
        "<b>⏱ 自动重试设置与最长等待上限</b>\n\n"
        f"• 自动重试开关：<b>{status_desc}</b>\n"
        f"• 当前最长上限：<b>{format_retry_cap_label(current)}</b>\n\n"
        "规则：开启自动重试后，每次重新添加磁力等待时间是上一次的 <b>2 倍</b>；"
        "当等待时间翻倍到上限且这一轮仍未完成时，标记为失败并引用原消息通知。\n\n"
        f"当前设置下的等待序列（共 {attempt_count} 次尝试）：\n<code>{chain}</code>\n\n"
        "可切换开关或选择新的上限："
    )
    buttons = [
        styled_button(
            ("✅ " if h == current else "") + format_retry_cap_label(h),
            style=BTN_PRIMARY if h == current else None,
            callback_data=f"panel:retry_cap_set:{h}",
        )
        for h in RETRY_CAP_OPTIONS_HOURS
    ]
    keyboard = [
        [
            styled_button(
                "⏸ 关闭自动重试" if enabled else "🔁 开启自动重试",
                style=None if enabled else BTN_SUCCESS,
                callback_data="panel:toggle_auto_retry_inline",
            )
        ]
    ]
    keyboard.extend([buttons[i:i + 2] for i in range(0, len(buttons), 2)])
    return text, InlineKeyboardMarkup(keyboard)
