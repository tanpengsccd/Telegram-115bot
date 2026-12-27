# -*- coding: utf-8 -*-
"""Telegram Bot `/extract` handler for 115 cloud online archive preview & extraction."""

from __future__ import annotations

import asyncio
import html
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import init
from app.core.cloud_extract_115 import (
    CloudExtractDisabledError,
    CloudExtractError,
    CookieNotConfiguredError,
    ExtractConflictError,
    ExtractPasswordError,
    get_active_extract,
    get_cloud_extract_settings_payload,
    get_extract_progress,
    get_push_progress,
    list_archive_entries,
    list_cloud_files,
    push_extract,
    start_extract,
)
from app.core.open_115 import RateLimitAPIError
from app.handlers.menu_handler import (
    refresh_bottom_panel_if_exists,
    send_panel_result,
)
from app.utils.reaction import (
    REACTION_DONE,
    REACTION_ERROR,
    REACTION_PROCESSING,
    clear_message_reaction_safe,
    set_message_reaction_safe,
)
from app.utils.tg_ui import (
    BTN_DANGER,
    BTN_PRIMARY,
    BTN_SUCCESS,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    expandable_blockquote,
    styled_button,
)

_SESSION_LOCK = threading.RLock()
_SESSIONS: Dict[Tuple[int, int], Dict[str, Any]] = {}
_AWAITING_PWD_SESSIONS: Dict[Tuple[int, int], Dict[str, Any]] = {}
_SESSION_VERSION_SEQ: int = 0
_AWAITING_PWD_TTL_SECONDS = 300.0
_MAX_DISPLAY_BROWSER_ITEMS = 12
_PREVIEW_ENTRY_PAGE_COUNT = 200


def _session_key(chat_id: int, user_id: Optional[int] = None) -> Tuple[int, int]:
    """Scope `/extract` session strictly to `(chat_id, user_id)` so group-chat users never collide."""
    return (int(chat_id), int(user_id) if user_id is not None else 0)


def _next_session_version_locked() -> int:
    global _SESSION_VERSION_SEQ
    _SESSION_VERSION_SEQ += 1
    return _SESSION_VERSION_SEQ


def reset_extract_tg_sessions() -> None:
    """Clear per-(chat, user) `/extract` UI sessions and password-awaiting states (for unit tests)."""
    global _SESSION_VERSION_SEQ
    with _SESSION_LOCK:
        _SESSIONS.clear()
        _AWAITING_PWD_SESSIONS.clear()
        _SESSION_VERSION_SEQ = 0


def _prune_expired_password_waiters_locked(now: Optional[float] = None) -> None:
    cur = time.time() if now is None else now
    stale = [
        k
        for k, entry in _AWAITING_PWD_SESSIONS.items()
        if (float(entry.get("expires_at") or 0.0) if isinstance(entry, dict) else float(entry or 0.0)) <= cur
    ]
    for k in stale:
        _AWAITING_PWD_SESSIONS.pop(k, None)


def _is_awaiting_password(chat_id: int, user_id: int) -> bool:
    """Return True iff `(chat_id, user_id)` is actively awaiting an archive password and not expired."""
    now = time.time()
    with _SESSION_LOCK:
        _prune_expired_password_waiters_locked(now)
        entry = _AWAITING_PWD_SESSIONS.get((int(chat_id), int(user_id)))
        if isinstance(entry, dict):
            return float(entry.get("expires_at") or 0.0) > now
        return bool(entry is not None and float(entry) > now)


def _set_awaiting_password(
    chat_id: int,
    user_id: Optional[int],
    context: Optional[ContextTypes.DEFAULT_TYPE],
    enabled: bool,
    *,
    session_version: Optional[int] = None,
    archive_item: Optional[Dict[str, Any]] = None,
) -> None:
    """Atomically toggle password-awaiting state strictly bound to `(chat_id, user_id)` and `session_version`."""
    if user_id is None:
        return
    key = _session_key(chat_id, user_id)
    with _SESSION_LOCK:
        _prune_expired_password_waiters_locked()
        sess = _SESSIONS.get(key)
        if enabled:
            if sess is not None:
                sess["awaiting_password"] = True
                ver = int(session_version) if session_version is not None else int(sess.get("session_version") or 0)
                snap_archive = dict(archive_item) if isinstance(archive_item, dict) else (
                    dict(sess["selected_archive"]) if isinstance(sess.get("selected_archive"), dict) else None
                )
            else:
                ver = int(session_version or 0)
                snap_archive = dict(archive_item) if isinstance(archive_item, dict) else None
            _AWAITING_PWD_SESSIONS[key] = {
                "expires_at": time.time() + _AWAITING_PWD_TTL_SECONDS,
                "owner_user_id": int(user_id),
                "session_version": ver,
                "archive_item": snap_archive,
            }
        else:
            if sess is not None and int(sess.get("owner_user_id") or 0) == int(user_id):
                sess["awaiting_password"] = False
            _AWAITING_PWD_SESSIONS.pop(key, None)

    if context is not None and isinstance(getattr(context, "user_data", None), dict):
        if enabled:
            context.user_data["cext_await_pwd"] = True
        else:
            context.user_data.pop("cext_await_pwd", None)


class _AwaitingExtractPasswordFilter(filters.MessageFilter):
    """Only match plain text when `(chat_id, user_id)` is actively awaiting an `/extract` password."""

    def filter(self, message) -> bool:
        if message is None or not getattr(message, "text", None):
            return False
        chat = getattr(message, "chat", None)
        user = getattr(message, "from_user", None)
        if chat is None or user is None:
            return False
        return _is_awaiting_password(chat.id, user.id)


_AWAITING_EXTRACT_PASSWORD_FILTER = _AwaitingExtractPasswordFilter()


def _get_session(chat_id: int, user_id: Optional[int] = None) -> Dict[str, Any]:
    key = _session_key(chat_id, user_id)
    with _SESSION_LOCK:
        sess = _SESSIONS.get(key)
        if sess is None:
            sess = {
                "cid": "0",
                "path": "/",
                "path_stack": [("0", "/")],
                "only_archives": False,
                "items": [],
                "selected_archive": None,
                "entries_data": None,
                "awaiting_password": False,
                "owner_user_id": int(user_id) if user_id is not None else 0,
                "session_version": _next_session_version_locked(),
                "target_choices": [],
                "active_extract_id": "",
                "updated_at": time.time(),
            }
            _SESSIONS[key] = sess
        sess["updated_at"] = time.time()
        return sess


def _clear_session(
    chat_id: int,
    context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    user_id: Optional[int] = None,
) -> None:
    with _SESSION_LOCK:
        if user_id is not None:
            key = _session_key(chat_id, user_id)
            _SESSIONS.pop(key, None)
            _AWAITING_PWD_SESSIONS.pop(key, None)
        else:
            for k in [k for k in _SESSIONS if k[0] == int(chat_id)]:
                _SESSIONS.pop(k, None)
            for k in [k for k in _AWAITING_PWD_SESSIONS if k[0] == int(chat_id)]:
                _AWAITING_PWD_SESSIONS.pop(k, None)
    if context is not None and isinstance(getattr(context, "user_data", None), dict):
        context.user_data.pop("cext_await_pwd", None)


async def _safe_edit_or_send(
    query,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    *,
    bot=None,
    chat_id: Optional[int] = None,
) -> None:
    try:
        await query.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        if bot is not None and chat_id is not None:
            await send_panel_result(bot, chat_id, text, reply_markup=reply_markup)
    except Exception:
        if bot is not None and chat_id is not None:
            await send_panel_result(bot, chat_id, text, reply_markup=reply_markup)


def build_extract_disabled_guide_text() -> Tuple[str, InlineKeyboardMarkup]:
    """Render clear onboarding guidance when cloud extract channel or Cookie is not configured."""
    cfg = get_cloud_extract_settings_payload()
    enabled = bool(cfg.get("enabled"))
    cookie_info = cfg.get("cookie") or {}
    has_cookie = bool(cookie_info.get("configured"))

    status_lines = [
        f"• 通道开关：<b>{'已开启' if enabled else '未开启'}</b>",
        f"• 115 Cookie 凭据：<b>{'已配置 (' + html.escape(str(cookie_info.get('masked_uid') or '')) + ')' if has_cookie else '未配置'}</b>",
    ]
    text = (
        "<b>📦 115 云端在线解压尚未就绪</b>\n\n"
        + "\n".join(status_lines)
        + "\n\n"
        "<b>启用步骤（安全混合架构）：</b>\n"
        "1. 打开 Web 控制台 → <b>云端解压</b>（或系统设置）；\n"
        "2. 启用 <b>115 云端在线解压</b> 开关；\n"
        "3. 通过 <b>手动粘贴 Cookie</b> 并测试有效性，或使用 <b>115 扫码登录</b>（推荐默认 <code>支付宝小程序 alipaymini</code> 槽位，不顶网页端且不易触发 IP 风控）。\n\n"
        "<i>说明：网盘目录浏览仍走官方 OpenAPI（零 Cookie 风控），Cookie 仅保存在 0600 独立文件且仅在云端预览/解压时调用。</i>"
    )
    markup = InlineKeyboardMarkup([
        [styled_button("❌ 关闭", style=BTN_DANGER, callback_data="cext:cancel")]
    ])
    return text, markup


def _is_cloud_extract_ready() -> bool:
    cfg = get_cloud_extract_settings_payload()
    return bool(cfg.get("enabled")) and bool((cfg.get("cookie") or {}).get("configured"))


def build_cloud_browser_view(
    chat_id: int,
    *,
    cid: Optional[str] = None,
    path: Optional[str] = None,
    only_archives: Optional[bool] = None,
    user_id: Optional[int] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Build directory/archive browser view via official OpenAPI (zero Cookie calls)."""
    sess = _get_session(chat_id, user_id)
    target_cid = sess["cid"] if cid is None else str(cid)
    target_path = "" if path is None else str(path)
    filter_arch = sess["only_archives"] if only_archives is None else bool(only_archives)

    listing = list_cloud_files(
        cid=target_cid,
        path=target_path,
        only_archives=filter_arch,
        keep_dirs=True,
        limit=100,
        offset=0,
    )

    items = listing.get("items") or []
    cur_cid = str(listing.get("cid") or target_cid or "0")
    cur_path = str(listing.get("path") or sess.get("path") or "/")

    with _SESSION_LOCK:
        sess["cid"] = cur_cid
        sess["path"] = cur_path
        sess["only_archives"] = filter_arch
        sess["items"] = items[:_MAX_DISPLAY_BROWSER_ITEMS]
        sess["awaiting_password"] = False

    active_info = get_active_extract(refresh=False)
    active_task = active_info.get("task") if active_info.get("has_active") else None

    lines = [
        "<b>📦 115 云端在线解压 · 网盘目录浏览</b>",
        f"• 当前目录：<code>{html.escape(cur_path)}</code>（CID: <code>{html.escape(cur_cid)}</code>）",
        f"• 筛选：<b>{'仅看目录与压缩包' if filter_arch else '全部文件'}</b>｜目录 <b>{listing.get('dir_count', 0)}</b>｜可解压包 <b>{listing.get('extractable_count', 0)}</b>",
    ]
    if active_task:
        lines.append(
            f"• ⏳ 进行中任务：<code>{html.escape(str(active_task.get('archive_name') or active_task.get('extract_id')))}</code>（{active_task.get('percent', 0)}%）"
        )

    blocked_archives = [it for it in items if it.get("is_archive") and not it.get("extractable")]
    if blocked_archives:
        lines.append("")
        lines.append(f"<i>⚠️ 当前目录有 {len(blocked_archives)} 个压缩包不支持云解压（如分卷包/超 20GB/非 zip·rar·7z），点击可查看拦截原因。</i>")

    if not items:
        lines.append("\n🈳 当前目录下没有匹配的文件夹或压缩包。")
    else:
        lines.append("\n<i>👇 点击文件夹进入子目录，点击可解压压缩包预览包内文件清单：</i>")

    keyboard: List[List[InlineKeyboardButton]] = []
    for idx, item in enumerate(items[:_MAX_DISPLAY_BROWSER_ITEMS]):
        name = str(item.get("name") or "")
        short_name = name[:28] + ("…" if len(name) > 28 else "")
        if item.get("is_dir"):
            keyboard.append([styled_button(f"📁 {short_name}", callback_data=f"cext:dir:{idx}")])
        elif item.get("extractable"):
            size_text = item.get("size_text") or ""
            keyboard.append([
                styled_button(
                    f"📦 {short_name} ({size_text})",
                    style=BTN_PRIMARY,
                    callback_data=f"cext:arch:{idx}",
                )
            ])
        elif item.get("is_archive"):
            keyboard.append([styled_button(f"⛔ {short_name} (不支持)", callback_data=f"cext:arch:{idx}")])

    nav_row: List[InlineKeyboardButton] = []
    if len(sess.get("path_stack") or []) > 1 or cur_cid != "0":
        nav_row.append(styled_button("⬆️ 返回上级", callback_data="cext:up"))
    nav_row.append(
        styled_button(
            "📋 显示全部" if filter_arch else "📦 仅看压缩包",
            callback_data="cext:toggle_arch",
        )
    )
    keyboard.append(nav_row)

    ctrl_row = [
        styled_button("🔄 刷新目录", style=BTN_PRIMARY, callback_data="cext:refresh"),
        styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
    ]
    keyboard.append(ctrl_row)
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_archive_preview_view(
    chat_id: int,
    archive_item: Dict[str, Any],
    entries_data: Dict[str, Any],
    *,
    user_id: Optional[int] = None,
) -> Tuple[str, InlineKeyboardMarkup]:
    """
    Build archive preview view with `<blockquote expandable>` collapsible file list
    and semantic action buttons (blue refresh, green confirm extract, red cancel).
    """
    archive_name = str(archive_item.get("name") or archive_item.get("pick_code") or "压缩包")
    size_text = str(archive_item.get("size_text") or "")
    entries = entries_data.get("entries") or []
    dir_cnt = int(entries_data.get("dir_count") or 0)
    file_cnt = int(entries_data.get("file_count") or 0)
    has_more = bool(entries_data.get("has_more"))
    sess = _get_session(chat_id, user_id)
    cur_path = str(sess.get("path") or "/")

    header_lines = [
        f"<b>📦 云端压缩包预览：{html.escape(archive_name[:64])}</b>",
        f"• 大小：<code>{html.escape(size_text or '未知')}</code>｜包内首层：目录 <b>{dir_cnt}</b> · 文件 <b>{file_cnt}</b>"
        + ("（仍有更多条目）" if has_more else ""),
        f"• 当前默认解压目标：<code>{html.escape(cur_path)}</code>",
    ]

    entry_lines: List[str] = []
    for idx, entry in enumerate(entries, 1):
        ename = html.escape(str(entry.get("name") or "")[:64])
        if entry.get("is_dir"):
            entry_lines.append(f"{idx}. 📁 {ename}/")
        else:
            sz = html.escape(str(entry.get("size_text") or ""))
            entry_lines.append(f"{idx}. 📄 {ename}（<code>{sz}</code>）")

    header_text = "\n".join(header_lines)
    footer_text = "<i>确认无误后点击下方绿色按钮启动 115 云端在线解压（全程在 115 服务器端完成）。</i>"
    avail = max(300, TG_TEXT_LIMIT - len(header_text) - len(footer_text) - 96)

    if entry_lines:
        clipped_body = clip_html_lines_to_budget(
            entry_lines,
            avail,
            overflow_hint="<i>…包内另有 {omitted} 项已省略，可在 Web 端查看完整目录树</i>",
        )
        body_block = expandable_blockquote(clipped_body)
    else:
        body_block = expandable_blockquote("<i>（压缩包首层为空目录或无可列条目）</i>")

    full_text = f"{header_text}\n\n{body_block}\n\n{footer_text}"

    keyboard = [
        [
            styled_button("✅ 确认解压至当前目录", style=BTN_SUCCESS, callback_data="cext:go_here"),
        ],
        [
            styled_button("📁 选择其他目标目录", callback_data="cext:pick_dst"),
            styled_button("🔄 刷新清单", style=BTN_PRIMARY, callback_data="cext:repreview"),
        ],
        [
            styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
            styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
        ],
    ]
    return full_text, InlineKeyboardMarkup(keyboard)


def _collect_target_folder_choices(user_id: int) -> List[Tuple[str, str]]:
    """Collect configured category_folder & default save path options for destination picker."""
    from app.handlers.download_handler import get_default_save_path

    choices: List[Tuple[str, str]] = []
    seen = set()

    def _add(label: str, path: str) -> None:
        p = str(path or "").strip()
        if p and p not in seen:
            seen.add(p)
            choices.append((label, p))

    default_path = get_default_save_path(user_id)
    if default_path:
        _add(f"⭐ 默认目录 ({default_path})", default_path)

    for cat in (init.bot_config or {}).get("category_folder") or []:
        if not isinstance(cat, dict):
            continue
        disp = str(cat.get("display_name") or cat.get("name") or "").strip()
        for pm in cat.get("path_map") or []:
            if isinstance(pm, dict) and pm.get("path"):
                pm_name = str(pm.get("name") or disp).strip()
                label = f"📁 {disp}/{pm_name}" if (disp and pm_name and pm_name != disp) else f"📁 {pm_name or disp}"
                _add(label, str(pm["path"]))

    _add("🏠 网盘根目录 (/)", "/")
    return choices[:10]


def _push_and_preview_sync(
    chat_id: int,
    archive_item: Dict[str, Any],
    *,
    secret: str = "",
    user_id: Optional[int] = None,
) -> Tuple[str, str, InlineKeyboardMarkup]:
    """
    Synchronous helper performing push_extract -> short poll -> list_archive_entries.
    Returns `(state, html_text, markup)` where `state` in `("ready", "need_password", "running", "failed")`.
    """
    pc = str(archive_item.get("pick_code") or "")
    name = str(archive_item.get("name") or pc)
    size = int(archive_item.get("size") or 0)

    try:
        push_res = push_extract(pc, secret=secret, archive_name=name, size=size)
    except ExtractPasswordError as pe:
        text = (
            f"<b>🔐 需要解压密码：{html.escape(name[:64])}</b>\n\n"
            f"⚠️ {html.escape(pe.message)}\n"
            "请直接回复发送该压缩包的解压密码（系统会自动尝试删除密码消息，且绝不记入日志）。"
        )
        markup = InlineKeyboardMarkup([
            [
                styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
            ]
        ])
        return "need_password", text, markup

    if not push_res.get("ready") and push_res.get("status") == "running":
        for _ in range(3):
            time.sleep(0.5)
            push_res = get_push_progress(pc)
            if push_res.get("ready") or push_res.get("status") in ("need_password", "failed"):
                break

    if push_res.get("status") == "need_password":
        text = (
            f"<b>🔐 需要解压密码：{html.escape(name[:64])}</b>\n\n"
            f"⚠️ {html.escape(str(push_res.get('message') or '该压缩包已加密或密码错误'))}\n"
            "请直接回复发送该压缩包的解压密码（绝不记入日志）。"
        )
        markup = InlineKeyboardMarkup([
            [
                styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
            ]
        ])
        return "need_password", text, markup

    if push_res.get("status") == "running":
        text = (
            f"<b>⏳ 正在云端解析压缩包：{html.escape(name[:64])}</b>\n\n"
            f"{html.escape(str(push_res.get('message') or '正在解析...'))}\n"
            "大压缩包解析可能需要数秒，请点击下方蓝色按钮刷新解析进度。"
        )
        markup = InlineKeyboardMarkup([
            [
                styled_button("🔄 刷新解析状态", style=BTN_PRIMARY, callback_data="cext:poll_push"),
                styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
            ]
        ])
        return "running", text, markup

    if not push_res.get("ready"):
        text = (
            f"<b>❌ 无法解析压缩包：{html.escape(name[:64])}</b>\n\n"
            f"原因：{html.escape(str(push_res.get('message') or '压缩包损坏或不受支持'))}"
        )
        markup = InlineKeyboardMarkup([
            [
                styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
            ]
        ])
        return "failed", text, markup

    entries_data = list_archive_entries(pc, path="", next_marker="", page_count=_PREVIEW_ENTRY_PAGE_COUNT)
    with _SESSION_LOCK:
        sess = _get_session(chat_id, user_id)
        sess["selected_archive"] = archive_item
        sess["entries_data"] = entries_data
        sess["awaiting_password"] = False
    text, markup = build_archive_preview_view(chat_id, archive_item, entries_data, user_id=user_id)
    return "ready", text, markup


# ── Command & Message Handlers ───────────────────────────────────────────────

async def extract_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/extract [path]`: browse 115 archives, preview contents, and execute cloud extraction."""
    msg = update.message
    if not msg or not update.effective_user or not update.effective_chat:
        return
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if not init.check_user(user_id):
        await msg.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return

    if not _is_cloud_extract_ready():
        text, markup = await asyncio.to_thread(build_extract_disabled_guide_text)
        await send_panel_result(context.bot, chat_id, text, reply_markup=markup)
        await refresh_bottom_panel_if_exists(context.bot, chat_id)
        await set_message_reaction_safe(context.bot, chat_id, msg.message_id, REACTION_DONE)
        return

    if init.openapi_115 is None:
        await send_panel_result(
            context.bot,
            chat_id,
            "⚠️ 115 官方开放平台尚未授权，无法浏览网盘目录。请先发送 <code>/auth</code> 完成官方授权。",
        )
        await set_message_reaction_safe(context.bot, chat_id, msg.message_id, REACTION_ERROR)
        return

    raw_arg = " ".join(context.args or []).strip() if getattr(context, "args", None) else ""
    _clear_session(chat_id, context, user_id=user_id)
    sess = _get_session(chat_id, user_id)
    if raw_arg:
        norm_p = "/" + raw_arg.strip("/") if raw_arg != "/" else "/"
        sess["path"] = norm_p
        sess["path_stack"] = [("0", "/")]

    try:
        text, markup = await asyncio.to_thread(
            build_cloud_browser_view,
            chat_id,
            cid="0",
            path=raw_arg,
            only_archives=False,
            user_id=user_id,
        )
        await send_panel_result(context.bot, chat_id, text, reply_markup=markup)
        await refresh_bottom_panel_if_exists(context.bot, chat_id)
        await set_message_reaction_safe(context.bot, chat_id, msg.message_id, REACTION_DONE)
    except (CloudExtractError, RateLimitAPIError, RuntimeError, ValueError) as e:
        await send_panel_result(context.bot, chat_id, f"❌ 打开云端解压浏览器失败：{html.escape(str(e))}")
        await set_message_reaction_safe(context.bot, chat_id, msg.message_id, REACTION_ERROR)


async def handle_extract_password_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Receive user-typed archive extraction password strictly scoped to `(chat_id, user_id, session_version)`."""
    msg = update.message
    if not msg or not update.effective_user or not update.effective_chat:
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not (_is_awaiting_password(chat_id, user_id) or context.user_data.get("cext_await_pwd")):
        return

    if not init.check_user(user_id):
        return

    secret = (msg.text or "").strip()
    key = _session_key(chat_id, user_id)
    archive_item = None
    bound_version = 0

    # Atomically verify original owner & session_version inside `_SESSION_LOCK` BEFORE consuming password state!
    with _SESSION_LOCK:
        _prune_expired_password_waiters_locked()
        waiter = _AWAITING_PWD_SESSIONS.get(key)
        sess = _SESSIONS.get(key)
        if waiter is None and not context.user_data.get("cext_await_pwd"):
            return
        if sess is None:
            _AWAITING_PWD_SESSIONS.pop(key, None)
            if isinstance(getattr(context, "user_data", None), dict):
                context.user_data.pop("cext_await_pwd", None)
            archive_item = None
        else:
            owner_uid = sess.get("owner_user_id")
            if owner_uid is not None and int(owner_uid) != int(user_id):
                return
            sess_ver = int(sess.get("session_version") or 0)
            if isinstance(waiter, dict):
                waiter_owner = waiter.get("owner_user_id")
                waiter_ver = int(waiter.get("session_version") or 0)
                if waiter_owner is not None and int(waiter_owner) != int(user_id):
                    return
                if waiter_ver and sess_ver and waiter_ver != sess_ver:
                    _AWAITING_PWD_SESSIONS.pop(key, None)
                    if isinstance(getattr(context, "user_data", None), dict):
                        context.user_data.pop("cext_await_pwd", None)
                    archive_item = None
                else:
                    archive_item = waiter.get("archive_item") or sess.get("selected_archive")
                    bound_version = sess_ver
            else:
                archive_item = sess.get("selected_archive")
                bound_version = sess_ver

            sess["awaiting_password"] = False
            _AWAITING_PWD_SESSIONS.pop(key, None)

    if isinstance(getattr(context, "user_data", None), dict):
        context.user_data.pop("cext_await_pwd", None)

    # Best-effort delete user's plaintext password message; warn user if deletion fails
    deleted_pwd_msg = False
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=msg.message_id)
        deleted_pwd_msg = True
    except Exception:
        deleted_pwd_msg = False

    delete_warn_html = (
        ""
        if deleted_pwd_msg
        else "\n\n<i>💡 提示：机器人无法自动删除您刚发送的密码消息（可能缺少消息删除权限），建议手动删除以保护隐私。</i>"
    )

    if not archive_item:
        await send_panel_result(
            context.bot,
            chat_id,
            f"⚠️ 解压会话已过期，请重新发送 <code>/extract</code>。{delete_warn_html}",
        )
        return

    try:
        state, text, markup = await asyncio.to_thread(
            _push_and_preview_sync,
            chat_id,
            archive_item,
            secret=secret,
            user_id=user_id,
        )
        if state == "need_password":
            _set_awaiting_password(
                chat_id,
                user_id,
                context,
                True,
                session_version=bound_version,
                archive_item=archive_item,
            )
        await send_panel_result(context.bot, chat_id, f"{text}{delete_warn_html}", reply_markup=markup)
        await refresh_bottom_panel_if_exists(context.bot, chat_id)
    except (CloudExtractError, RateLimitAPIError, ValueError) as e:
        await send_panel_result(
            context.bot,
            chat_id,
            f"❌ 密码解析失败：{html.escape(str(e))}{delete_warn_html}",
        )


async def _poll_extract_progress_bg(bot, chat_id: int, query, extract_id: str, archive_name: str, target_path: str) -> None:
    """Background progress poller updating the Telegram card until completion or timeout."""
    for _ in range(15):
        await asyncio.sleep(2.0)
        try:
            prog = await asyncio.to_thread(get_extract_progress, extract_id)
        except Exception as e:
            await _safe_edit_or_send(
                query,
                f"⚠️ 查询云端解压进度异常：{html.escape(str(e))}",
                InlineKeyboardMarkup([[styled_button("🔄 刷新进度", style=BTN_PRIMARY, callback_data="cext:poll_ext")]]),
                bot=bot,
                chat_id=chat_id,
            )
            return

        st = prog.get("status")
        pct = prog.get("percent", 0)
        if st == "completed":
            done_text = (
                f"<b>✅ 115 云端在线解压完成！</b>\n\n"
                f"• 压缩包：<code>{html.escape(archive_name[:64])}</code>\n"
                f"• 解压目录：<code>{html.escape(target_path)}</code>\n"
                f"• 进度：<b>100%</b>"
            )
            await _safe_edit_or_send(
                query,
                done_text,
                InlineKeyboardMarkup([[styled_button("📦 继续浏览网盘", style=BTN_PRIMARY, callback_data="cext:back_dir")]]),
                bot=bot,
                chat_id=chat_id,
            )
            await refresh_bottom_panel_if_exists(bot, chat_id)
            return
        if st == "failed":
            fail_text = (
                f"<b>❌ 115 云端在线解压失败</b>\n\n"
                f"• 压缩包：<code>{html.escape(archive_name[:64])}</code>\n"
                f"• 原因：{html.escape(str(prog.get('message') or '未知错误'))}"
            )
            await _safe_edit_or_send(
                query,
                fail_text,
                InlineKeyboardMarkup([[styled_button("⬅️ 返回目录", callback_data="cext:back_dir")]]),
                bot=bot,
                chat_id=chat_id,
            )
            return

        run_text = (
            f"<b>⏳ 正在 115 云端在线解压...</b>\n\n"
            f"• 压缩包：<code>{html.escape(archive_name[:64])}</code>\n"
            f"• 目标目录：<code>{html.escape(target_path)}</code>\n"
            f"• 当前进度：<b>{pct}%</b>"
        )
        await _safe_edit_or_send(
            query,
            run_text,
            InlineKeyboardMarkup([[styled_button("🔄 刷新进度", style=BTN_PRIMARY, callback_data="cext:poll_ext")]]),
            bot=bot,
            chat_id=chat_id,
        )


async def handle_extract_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle all `cext:*` inline button callbacks."""
    query = update.callback_query
    if not query:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 您无权操作此机器人", show_alert=True)
        return

    await query.answer()
    chat_id = update.effective_chat.id if update.effective_chat else (query.message.chat_id if query.message else None)
    if not chat_id:
        return

    action = query.data or ""
    clicked_msg_id = query.message.message_id if query.message else None
    if clicked_msg_id:
        await set_message_reaction_safe(context.bot, chat_id, clicked_msg_id, REACTION_PROCESSING)

    try:
        if action == "cext:cancel":
            _clear_session(chat_id, context, user_id=user_id)
            await _safe_edit_or_send(query, "🛑 已取消 115 云端在线解压会话。", None, bot=context.bot, chat_id=chat_id)
            return

        if not _is_cloud_extract_ready():
            text, markup = await asyncio.to_thread(build_extract_disabled_guide_text)
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        sess = _get_session(chat_id, user_id)

        if action == "cext:refresh" or action == "cext:back_dir":
            _set_awaiting_password(chat_id, user_id, context, False)
            text, markup = await asyncio.to_thread(build_cloud_browser_view, chat_id, cid=sess["cid"], user_id=user_id)
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action == "cext:toggle_arch":
            text, markup = await asyncio.to_thread(
                build_cloud_browser_view,
                chat_id,
                cid=sess["cid"],
                only_archives=not sess.get("only_archives", False),
                user_id=user_id,
            )
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action == "cext:up":
            stack = list(sess.get("path_stack") or [("0", "/")])
            if len(stack) > 1:
                stack.pop()
            parent_cid, parent_path = stack[-1]
            with _SESSION_LOCK:
                sess["path_stack"] = stack
                sess["cid"] = parent_cid
                sess["path"] = parent_path
            text, markup = await asyncio.to_thread(build_cloud_browser_view, chat_id, cid=parent_cid, user_id=user_id)
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action.startswith("cext:dir:"):
            idx_str = action.split(":")[2] if len(action.split(":")) > 2 else ""
            items = sess.get("items") or []
            if not idx_str.isdigit() or int(idx_str) >= len(items):
                await _safe_edit_or_send(
                    query,
                    "⚠️ 目录列表已过期，请刷新。",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新目录", style=BTN_PRIMARY, callback_data="cext:refresh")]]),
                    bot=context.bot,
                    chat_id=chat_id,
                )
                return
            item = items[int(idx_str)]
            cur_path = str(sess.get("path") or "/").rstrip("/")
            next_path = f"{cur_path}/{item['name']}" if cur_path else f"/{item['name']}"
            with _SESSION_LOCK:
                sess["path_stack"] = [*(sess.get("path_stack") or [("0", "/")]), (item["file_id"], next_path)]
                sess["path"] = next_path
            text, markup = await asyncio.to_thread(build_cloud_browser_view, chat_id, cid=item["file_id"], user_id=user_id)
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action.startswith("cext:arch:"):
            idx_str = action.split(":")[2] if len(action.split(":")) > 2 else ""
            items = sess.get("items") or []
            if not idx_str.isdigit() or int(idx_str) >= len(items):
                await _safe_edit_or_send(
                    query,
                    "⚠️ 文件列表已过期，请刷新。",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新目录", style=BTN_PRIMARY, callback_data="cext:refresh")]]),
                    bot=context.bot,
                    chat_id=chat_id,
                )
                return
            item = items[int(idx_str)]
            if not item.get("extractable"):
                reason = str(item.get("extract_block_reason") or "该压缩包暂不支持云端在线解压")
                await _safe_edit_or_send(
                    query,
                    f"<b>⛔ 无法云端解压</b>\n\n• 文件：<code>{html.escape(str(item.get('name') or ''))}</code>\n• 原因：{html.escape(reason)}",
                    InlineKeyboardMarkup([
                        [
                            styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                            styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
                        ]
                    ]),
                    bot=context.bot,
                    chat_id=chat_id,
                )
                return

            with _SESSION_LOCK:
                sess["selected_archive"] = item
                sess["owner_user_id"] = int(user_id)
                sess["session_version"] = _next_session_version_locked()
                sel_ver = int(sess["session_version"])
            state, text, markup = await asyncio.to_thread(_push_and_preview_sync, chat_id, item, user_id=user_id)
            if state == "need_password":
                _set_awaiting_password(
                    chat_id,
                    user_id,
                    context,
                    True,
                    session_version=sel_ver,
                    archive_item=item,
                )
            await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action in ("cext:poll_push", "cext:repreview"):
            with _SESSION_LOCK:
                archive_item = sess.get("selected_archive")
                sel_ver = int(sess.get("session_version") or 0)
            if not archive_item:
                await _safe_edit_or_send(query, "⚠️ 未选中压缩包，请重新浏览目录。", None, bot=context.bot, chat_id=chat_id)
                return
            pc = str(archive_item.get("pick_code") or "")
            push_res = await asyncio.to_thread(get_push_progress, pc)
            if push_res.get("ready"):
                entries_data = await asyncio.to_thread(
                    list_archive_entries,
                    pc,
                    path="",
                    next_marker="",
                    page_count=_PREVIEW_ENTRY_PAGE_COUNT,
                )
                text, markup = build_archive_preview_view(chat_id, archive_item, entries_data, user_id=user_id)
                await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
            elif push_res.get("status") == "need_password":
                _set_awaiting_password(
                    chat_id,
                    user_id,
                    context,
                    True,
                    session_version=sel_ver,
                    archive_item=archive_item,
                )
                await _safe_edit_or_send(
                    query,
                    f"<b>🔐 需要解压密码</b>\n\n{html.escape(str(push_res.get('message') or '请发送解压密码'))}",
                    InlineKeyboardMarkup([[styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel")]]),
                    bot=context.bot,
                    chat_id=chat_id,
                )
            else:
                await _safe_edit_or_send(
                    query,
                    f"<b>⏳ 解析状态更新</b>\n\n{html.escape(str(push_res.get('message') or '解析中...'))}",
                    InlineKeyboardMarkup([
                        [
                            styled_button("🔄 刷新解析状态", style=BTN_PRIMARY, callback_data="cext:poll_push"),
                            styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
                        ]
                    ]),
                    bot=context.bot,
                    chat_id=chat_id,
                )
            return

        if action == "cext:pick_dst":
            choices = _collect_target_folder_choices(user_id)
            with _SESSION_LOCK:
                sess["target_choices"] = choices
            kb = [
                [styled_button(label[:36], style=BTN_SUCCESS if idx == 0 else None, callback_data=f"cext:dst:{idx}")]
                for idx, (label, _) in enumerate(choices)
            ]
            kb.append([
                styled_button("⬅️ 返回预览", callback_data="cext:repreview"),
                styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
            ])
            await _safe_edit_or_send(
                query,
                "<b>📁 选择云端解压目标目录</b>\n\n若目标目录不存在，系统将通过官方 OpenAPI 自动创建：",
                InlineKeyboardMarkup(kb),
                bot=context.bot,
                chat_id=chat_id,
            )
            return

        if action == "cext:go_here" or action.startswith("cext:dst:"):
            archive_item = sess.get("selected_archive")
            if not archive_item:
                await _safe_edit_or_send(query, "⚠️ 未选中压缩包，请重新发送 <code>/extract</code>。", None, bot=context.bot, chat_id=chat_id)
                return

            to_pid = ""
            to_path = ""
            if action == "cext:go_here":
                to_pid = str(sess.get("cid") or "0")
            else:
                idx_str = action.split(":")[2] if len(action.split(":")) > 2 else ""
                choices = sess.get("target_choices") or []
                if not idx_str.isdigit() or int(idx_str) >= len(choices):
                    await _safe_edit_or_send(query, "⚠️ 目标目录选项已过期，请重新选择。", None, bot=context.bot, chat_id=chat_id)
                    return
                _, to_path = choices[int(idx_str)]

            res = await asyncio.to_thread(
                start_extract,
                str(archive_item.get("pick_code") or ""),
                to_pid=to_pid,
                to_path=to_path,
                archive_name=str(archive_item.get("name") or ""),
                source="TG",
            )
            extract_id = str(res.get("extract_id") or "")
            target_display = str(res.get("target_path") or to_path or sess.get("path") or "/")
            archive_name = str(archive_item.get("name") or "")
            with _SESSION_LOCK:
                sess["active_extract_id"] = extract_id

            await _safe_edit_or_send(
                query,
                (
                    f"<b>⏳ 已启动 115 云端在线解压</b>\n\n"
                    f"• 压缩包：<code>{html.escape(archive_name[:64])}</code>\n"
                    f"• 目标目录：<code>{html.escape(target_display)}</code>\n"
                    f"• 任务 ID：<code>{html.escape(extract_id)}</code>\n"
                    "• 进度：<b>0%</b>（后台自动回传结果，也可点击刷新）"
                ),
                InlineKeyboardMarkup([[styled_button("🔄 刷新进度", style=BTN_PRIMARY, callback_data="cext:poll_ext")]]),
                bot=context.bot,
                chat_id=chat_id,
            )
            asyncio.create_task(
                _poll_extract_progress_bg(context.bot, chat_id, query, extract_id, archive_name, target_display)
            )
            return

        if action == "cext:poll_ext":
            eid = str(sess.get("active_extract_id") or "")
            if not eid:
                active = get_active_extract(refresh=True)
                eid = str((active.get("task") or {}).get("extract_id") or "")
            if not eid:
                await _safe_edit_or_send(query, "ℹ️ 当前没有活跃的云端解压任务。", None, bot=context.bot, chat_id=chat_id)
                return
            prog = await asyncio.to_thread(get_extract_progress, eid)
            status_icon = "✅" if prog.get("status") == "completed" else ("❌" if prog.get("status") == "failed" else "⏳")
            text = (
                f"<b>{status_icon} 云端解压进度</b>\n\n"
                f"• 任务 ID：<code>{html.escape(eid)}</code>\n"
                f"• 进度：<b>{prog.get('percent', 0)}%</b>\n"
                f"• 状态：{html.escape(str(prog.get('message') or ''))}"
            )
            kb = (
                [[styled_button("📦 继续浏览网盘", style=BTN_PRIMARY, callback_data="cext:back_dir")]]
                if prog.get("status") in ("completed", "failed")
                else [[styled_button("🔄 刷新进度", style=BTN_PRIMARY, callback_data="cext:poll_ext")]]
            )
            await _safe_edit_or_send(query, text, InlineKeyboardMarkup(kb), bot=context.bot, chat_id=chat_id)
            return

    except (CloudExtractDisabledError, CookieNotConfiguredError):
        text, markup = await asyncio.to_thread(build_extract_disabled_guide_text)
        await _safe_edit_or_send(query, text, markup, bot=context.bot, chat_id=chat_id)
    except ExtractConflictError as ce:
        await _safe_edit_or_send(
            query,
            f"<b>⏳ 并发冲突拦截</b>\n\n{html.escape(ce.message)}",
            InlineKeyboardMarkup([
                [
                    styled_button("🔄 查询进行中任务", style=BTN_PRIMARY, callback_data="cext:poll_ext"),
                    styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                ]
            ]),
            bot=context.bot,
            chat_id=chat_id,
        )
    except (CloudExtractError, RateLimitAPIError, RuntimeError, ValueError) as e:
        await _safe_edit_or_send(
            query,
            f"❌ 云端解压操作失败：{html.escape(str(e))}",
            InlineKeyboardMarkup([
                [
                    styled_button("⬅️ 返回目录", callback_data="cext:back_dir"),
                    styled_button("❌ 取消", style=BTN_DANGER, callback_data="cext:cancel"),
                ]
            ]),
            bot=context.bot,
            chat_id=chat_id,
        )
    finally:
        if clicked_msg_id:
            await clear_message_reaction_safe(context.bot, chat_id, clicked_msg_id)


def register_cloud_extract_handlers(application) -> None:
    """Register `/extract` command, `cext:` callbacks, and strictly scoped password reply handler."""
    application.add_handler(CommandHandler("extract", extract_command))
    application.add_handler(CallbackQueryHandler(handle_extract_callback, pattern=r"^cext:"))
    application.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND
            & filters.UpdateType.MESSAGE
            & _AWAITING_EXTRACT_PASSWORD_FILTER,
            handle_extract_password_message,
        ),
        group=1,
    )
    if init.logger:
        init.logger.info("✅ 115 云端在线解压 (/extract) 处理器已注册")
