# -*- coding: utf-8 -*-
"""Multi-link file/archive confirmation workflow, auto-timeout countdown, and category picker callbacks."""

import asyncio
from collections import OrderedDict
import html
import threading
import time
from typing import Optional, Tuple
import uuid

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import init
from app.handlers.download_batch import download_executor, download_tasks_batch
from app.handlers.download_helpers import (
    _clip_caption_safe,
    _dh_attr,
    get_default_save_path,
    remember_user_last_save_path,
)
from app.utils.archive_link_parser import ArchiveParseResult, format_archive_report_lines
from app.utils.reaction import REACTION_DONE, set_message_reaction_safe
from app.utils.tg_ui import (
    BTN_DANGER,
    BTN_PRIMARY,
    BTN_SUCCESS,
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    expandable_blockquote,
    styled_button,
)

DEFAULT_FILE_CONFIRM_AUTO_TIMEOUT_SEC = 30.0
_MAX_COMPLETED_CONFIRM_IDS = 200
_CONFIRM_STATE_LOCK = threading.Lock()


def get_file_confirm_auto_timeout_sec() -> float:
    """Return timeout (seconds) before an unconfirmed multi-link file auto-downloads to default folder."""
    cfg = getattr(init, "bot_config", None) or {}
    if isinstance(cfg, dict) and "file_confirm_auto_timeout_sec" in cfg:
        try:
            return max(0.0, float(cfg.get("file_confirm_auto_timeout_sec")))
        except (TypeError, ValueError):
            pass
    return DEFAULT_FILE_CONFIRM_AUTO_TIMEOUT_SEC


def _get_completed_confirm_ids() -> OrderedDict:
    """Return bounded OrderedDict tracking recently completed/cancelled confirm_ids."""
    completed = getattr(init, "completed_file_confirmations", None)
    if not isinstance(completed, OrderedDict):
        completed = OrderedDict()
        init.completed_file_confirmations = completed
    return completed


def _mark_confirm_completed(confirm_id: str, status: str) -> None:
    if not confirm_id:
        return
    completed = _get_completed_confirm_ids()
    if confirm_id in completed:
        completed.move_to_end(confirm_id)
    completed[confirm_id] = status
    while len(completed) > _MAX_COMPLETED_CONFIRM_IDS:
        completed.popitem(last=False)


def _get_pending_file_confirmations() -> dict:
    """Return mutable dict storing pending multi-link document confirmation payloads."""
    if not hasattr(init, "pending_file_confirmations") or not isinstance(init.pending_file_confirmations, dict):
        init.pending_file_confirmations = {}
    cutoff = time.time() - 86400
    stale_keys = [k for k, v in init.pending_file_confirmations.items() if (v or {}).get("created_at", 0) < cutoff]
    for k in stale_keys:
        init.pending_file_confirmations.pop(k, None)
    return init.pending_file_confirmations


def _cancel_confirm_timer(entry: dict) -> bool:
    """Cancel the auto-confirm countdown timer on a pending file entry (if active)."""
    if not isinstance(entry, dict):
        return False
    task = entry.pop("auto_timer_task", None)
    cancelled = False
    if task is not None and not task.done():
        try:
            task.cancel()
            cancelled = True
        except Exception:
            pass
    entry["auto_timer_cancelled"] = True
    return cancelled


def _register_pending_submission(
    *,
    user_id: int,
    chat_id: int,
    links: list,
    custom_folder_name: str,
    reaction_targets: list,
    file_name: str = "",
    doc_kind: str = "",
    preview_name: str = "",
) -> str:
    """Register an isolated pending download payload keyed by a short unique ID."""
    confirm_id = uuid.uuid4().hex[:8]
    with _CONFIRM_STATE_LOCK:
        pending_map = _get_pending_file_confirmations()
        pending_map[confirm_id] = {
            "user_id": user_id,
            "chat_id": chat_id,
            "links": list(links),
            "custom_folder_name": custom_folder_name,
            "reaction_targets": list(reaction_targets or []),
            "file_name": file_name,
            "doc_kind": doc_kind,
            "preview_name": preview_name,
            "state": "pending",
            "created_at": time.time(),
        }
    return confirm_id


def _claim_pending_confirmation(
    confirm_id: str,
    *,
    expected_user_id: Optional[int] = None,
    mode: str = "manual",
) -> Tuple[Optional[dict], str]:
    """
    Atomically claim a `pending` confirmation record under `_CONFIRM_STATE_LOCK`
    (`pending -> submitting`) BEFORE any `await` occurs, eliminating manual vs. timeout races.
    Returns `(claimed_entry, reason)` where `reason == "claimed"` on success.
    """
    with _CONFIRM_STATE_LOCK:
        pending_map = _get_pending_file_confirmations()
        entry = pending_map.get(confirm_id)
        if not entry:
            return None, "missing"
        if expected_user_id is not None and entry.get("user_id") != expected_user_id:
            return None, "forbidden"
        if entry.get("state", "pending") != "pending":
            return None, "already_claimed"
        if mode == "auto" and entry.get("auto_timer_cancelled"):
            return None, "timer_cancelled"

        entry["state"] = "submitting"
        pending_map.pop(confirm_id, None)
        if mode != "auto":
            _cancel_confirm_timer(entry)
        else:
            entry.pop("auto_timer_task", None)
        _mark_confirm_completed(confirm_id, mode)
        return entry, "claimed"


def _restore_claimed_confirmation(confirm_id: str, entry: dict) -> None:
    """Restore a claimed confirmation back to `pending` if task submission fails before enqueuing."""
    if not confirm_id or not isinstance(entry, dict):
        return
    with _CONFIRM_STATE_LOCK:
        entry["state"] = "pending"
        _get_pending_file_confirmations()[confirm_id] = entry
        _get_completed_confirm_ids().pop(confirm_id, None)


def _build_file_confirm_keyboard(
    confirm_id: str,
    default_save_path: str,
    *,
    timeout_sec: float = 0.0,
) -> InlineKeyboardMarkup:
    """Build inline confirmation buttons for multi-link file preview TXT (Bot API 9.4 semantic colors)."""
    if default_save_path:
        rows = [
            [styled_button("✅ 确认下载至默认文件夹", style=BTN_SUCCESS, callback_data=f"fconfirm:go:{confirm_id}")],
            [styled_button("📂 确认并下载至其他文件夹", style=BTN_PRIMARY, callback_data=f"fconfirm:cat:{confirm_id}")],
        ]
        if timeout_sec > 0:
            sec_label = max(1, int(round(timeout_sec)))
            rows.append([
                styled_button(f"⏸ 取消{sec_label}秒自动倒计时", callback_data=f"fconfirm:stop_timer:{confirm_id}"),
                styled_button("❌ 取消下载", style=BTN_DANGER, callback_data=f"fconfirm:cancel:{confirm_id}"),
            ])
        else:
            rows.append([styled_button("❌ 取消下载", style=BTN_DANGER, callback_data=f"fconfirm:cancel:{confirm_id}")])
        return InlineKeyboardMarkup(rows)

    return InlineKeyboardMarkup([
        [
            styled_button("📂 确认并下载至其他文件夹", style=BTN_PRIMARY, callback_data=f"fconfirm:cat:{confirm_id}"),
            styled_button("❌ 取消下载", style=BTN_DANGER, callback_data=f"fconfirm:cancel:{confirm_id}"),
        ]
    ])


def _build_category_selection_markup(confirm_id: str = "") -> InlineKeyboardMarkup:
    categories = (init.bot_config or {}).get("category_folder", [])
    if confirm_id:
        keyboard = [
            [styled_button(f"📁 {category['display_name']}", callback_data=f"fcat:{confirm_id}:{idx}")]
            for idx, category in enumerate(categories)
        ]
        keyboard.append([styled_button("❌ 取消", style=BTN_DANGER, callback_data=f"fcancel:{confirm_id}")])
        return InlineKeyboardMarkup(keyboard)

    keyboard = [
        [styled_button(f"📁 {category['display_name']}", callback_data=category["name"])]
        for category in categories
    ]
    keyboard.append([styled_button("取消", style=BTN_DANGER, callback_data="cancel")])
    return InlineKeyboardMarkup(keyboard)


def _build_sub_category_selection_markup(confirm_id: str, cat_idx: int, sub_categories: list) -> InlineKeyboardMarkup:
    keyboard = [
        [styled_button(f"📁 {sub['name']}", callback_data=f"fsub:{confirm_id}:{cat_idx}:{sub_idx}")]
        for sub_idx, sub in enumerate(sub_categories)
    ]
    keyboard.append([
        styled_button("⬅️ 返回分类", callback_data=f"fcat_back:{confirm_id}"),
        styled_button("❌ 取消", style=BTN_DANGER, callback_data=f"fcancel:{confirm_id}"),
    ])
    return InlineKeyboardMarkup(keyboard)


def _build_archive_empty_report_html(file_name: str, archive_result: ArchiveParseResult) -> str:
    """Build structured HTML feedback when an archive yields 0 extractable links."""
    safe_name = html.escape(str(file_name or "archive"))
    if archive_result.error_message:
        header = f"❌ 压缩包「<code>{safe_name}</code>」解析失败：{html.escape(archive_result.error_message)}"
    elif archive_result.failed_encrypted_files or (
        archive_result.header_encrypted and not archive_result.unlocked_by_password
    ):
        header = (
            f"🔒 压缩包「<code>{safe_name}</code>」已加密，已自动尝试 "
            f"<b>{archive_result.password_tried_count}</b> 个候选密码仍未解锁。\n"
            "💡 请在发送压缩包时于配文附带 <code>密码:xxx</code>（或 <code>解压密码:xxx</code>）。"
        )
    elif archive_result.parsed_file_count == 0 and (
        archive_result.skipped_non_text_count > 0
        or archive_result.nested_archives
        or archive_result.skipped_oversize
    ):
        header = (
            f"📦 压缩包「<code>{safe_name}</code>」仅包含非文本/视频/可执行/嵌套或超大文件，"
            "未发现可解析文本文件，已跳过解压。"
        )
    else:
        header = (
            f"⚠️ 压缩包「<code>{safe_name}</code>」已安全扫描 "
            f"<b>{archive_result.parsed_file_count}</b> 个白名单文件，未找到有效的磁力 / 种子 / ed2k / 迅雷下载链接。"
        )

    report_lines = format_archive_report_lines(archive_result, include_files=True, max_files_shown=30)
    avail = max(200, TG_TEXT_LIMIT - len(header) - 80)
    clipped = clip_html_lines_to_budget(report_lines, avail)
    if clipped:
        return f"{header}\n\n{expandable_blockquote(clipped)}"
    return header[:TG_TEXT_LIMIT]


def _build_archive_preview_caption_html(
    *,
    file_name: str,
    link_count: int,
    archive_result: ArchiveParseResult,
    path_hint_html: str,
    quota_info_text: str,
    quota_warning: str,
    footer_html: str,
) -> Tuple[str, str]:
    """
    Build an HTML preview caption strictly <= TG_CAPTION_LIMIT (1024) with balanced
    `<blockquote expandable>` archive scan details.
    """
    safe_name = html.escape(str(file_name or "archive")[:80])
    top_parts = [
        f"📦 已从压缩包「<code>{safe_name}</code>」检测到 <b>{link_count}</b> 个可下载链接",
        path_hint_html,
    ]
    if quota_info_text:
        top_parts.append(html.escape(quota_info_text.lstrip("\n")))
    if quota_warning:
        top_parts.append(html.escape(quota_warning.lstrip("\n")))
    top_text = "\n".join(p for p in top_parts if p)

    report_lines = format_archive_report_lines(archive_result, include_files=True, max_files_shown=18)
    bq_overhead = len("<blockquote expandable></blockquote>") + 4
    footer_cost = (len(footer_html) + 2) if footer_html else 0
    effective_footer_cost = max(footer_cost, 60)
    avail_for_bq = TG_CAPTION_LIMIT - len(top_text) - effective_footer_cost - bq_overhead

    base_html = top_text
    if avail_for_bq >= 60 and report_lines:
        clipped_report = clip_html_lines_to_budget(
            report_lines,
            avail_for_bq,
            overflow_hint="<i>…另有 {omitted} 项详见上方 TXT 清单</i>",
        )
        bq = expandable_blockquote(clipped_report)
        if bq:
            base_html = f"{top_text}\n\n{bq}"

    full_html = f"{base_html}\n\n{footer_html}" if footer_html else base_html
    if len(full_html) > TG_CAPTION_LIMIT:
        full_html = _clip_caption_safe(full_html, parse_mode="html", limit=TG_CAPTION_LIMIT)
        base_html = _clip_caption_safe(base_html, parse_mode="html", limit=max(120, TG_CAPTION_LIMIT - 80))
    return full_html, base_html


async def _edit_callback_notice(query, context, chat_id: int, text: str, reply_markup=None, parse_mode=None):
    """Safely update either a text message or a document caption strictly within Telegram limits."""
    extra = {"parse_mode": parse_mode} if parse_mode else {}
    if getattr(getattr(query, "message", None), "text", None):
        safe_text = _clip_caption_safe(text, parse_mode=parse_mode, limit=TG_TEXT_LIMIT)
        await query.edit_message_text(text=safe_text, reply_markup=reply_markup, **extra)
    else:
        caption_val = _clip_caption_safe(text, parse_mode=parse_mode, limit=TG_CAPTION_LIMIT)
        try:
            await query.edit_message_caption(caption=caption_val, reply_markup=reply_markup, **extra)
        except Exception:
            safe_msg = _clip_caption_safe(text, parse_mode=parse_mode, limit=TG_TEXT_LIMIT)
            await context.bot.send_message(chat_id=chat_id, text=safe_msg, reply_markup=reply_markup, **extra)


async def finalize_download_submission(
    context,
    user_id,
    selected_path,
    custom_folder_name,
    *,
    query=None,
    chat_id=None,
    auto_note="",
    links=None,
    reaction_targets=None,
    commit_state: Optional[dict] = None,
):
    used_legacy_user_data = links is None
    if used_legacy_user_data:
        links = context.user_data.get("links", [])
    if not links:
        message = "❌ 未找到下载链接数据，请重新发送链接"
        if query:
            if getattr(getattr(query, "message", None), "text", None):
                await query.edit_message_text(message)
            else:
                try:
                    await query.edit_message_caption(caption=message, reply_markup=None)
                except Exception:
                    target_cid = chat_id or (query.message.chat_id if getattr(query, "message", None) else user_id)
                    await context.bot.send_message(chat_id=target_cid, text=message)
        elif chat_id is not None:
            await context.bot.send_message(chat_id=chat_id, text=message)
        return

    total_count = len(links)
    remember_user_last_save_path(user_id, selected_path)

    reaction_targets = list(
        context.user_data.get("reaction_targets") or [] if reaction_targets is None else reaction_targets
    )

    # SOLE COMMIT POINT: submit to download executor BEFORE sending success UI!
    executor = _dh_attr("download_executor", download_executor)
    batch_fn = _dh_attr("download_tasks_batch", download_tasks_batch)
    executor.submit(
        batch_fn,
        links,
        selected_path,
        user_id,
        custom_folder_name,
        reaction_targets,
    )
    if isinstance(commit_state, dict):
        commit_state["submitted"] = True

    # Post-commit UI/audit/panel refresh: NEVER raise to trigger rollback or duplicate submission!
    folder_display = f"{selected_path}/{custom_folder_name}" if (custom_folder_name and total_count > 1) else selected_path
    message_lines = [
        f"✅ 已为您添加 {total_count} 个下载任务到队列！",
        f"📁 保存路径: {folder_display}",
        "请稍后~",
    ]
    if auto_note:
        message_lines.append(auto_note)
    text = "\n".join(message_lines)

    try:
        if query:
            if getattr(getattr(query, "message", None), "text", None):
                await query.edit_message_text(text)
            else:
                try:
                    await query.edit_message_caption(caption=text, reply_markup=None)
                except Exception:
                    target_cid = chat_id or (query.message.chat_id if getattr(query, "message", None) else user_id)
                    await context.bot.send_message(chat_id=target_cid, text=text)
        elif chat_id is not None:
            await context.bot.send_message(chat_id=chat_id, text=text)
    except Exception as ui_err:
        if init.logger:
            init.logger.warn(f"下载任务已提交，但更新确认消息 UI 失败（绝不回滚重提）: {ui_err}")

    try:
        from app.utils.operation_log import record_operation
        record_operation("TG", "提交离线下载", f"添加 {total_count} 条链接 → {folder_display}")
    except Exception:
        pass

    if used_legacy_user_data and isinstance(getattr(context, "user_data", None), dict):
        for k in ("links", "custom_folder_name", "total_links", "reaction_targets", "selected_main_category"):
            context.user_data.pop(k, None)

    target_chat_id = chat_id
    if target_chat_id is None and query and getattr(query, "message", None):
        target_chat_id = query.message.chat_id
    if target_chat_id:
        try:
            from app.handlers.menu_handler import refresh_bottom_panel_if_exists
            await refresh_bottom_panel_if_exists(context.bot, target_chat_id)
        except Exception as panel_err:
            if init.logger:
                init.logger.warn(f"下载任务已提交，但刷新底部控制面板失败（绝不回滚重提）: {panel_err}")


def _schedule_confirm_auto_download(
    bot,
    context,
    confirm_id: str,
    preview_message_id: int,
    timeout_sec: float,
):
    """After `timeout_sec` with no user action, auto-submit pending multi-link task to the default folder."""
    if timeout_sec <= 0:
        return None
    with _CONFIRM_STATE_LOCK:
        pending_map = _get_pending_file_confirmations()
        entry = pending_map.get(confirm_id)
        if not entry or entry.get("state", "pending") != "pending":
            return None

    async def _auto_go():
        try:
            await asyncio.sleep(timeout_sec)
            popped, claim_reason = _claim_pending_confirmation(confirm_id, mode="auto")
            if not popped or claim_reason != "claimed":
                return
            user_id = popped["user_id"]
            chat_id = popped["chat_id"]
            links = popped["links"]
            custom_folder_name = popped["custom_folder_name"]
            reaction_targets = popped.get("reaction_targets") or []
            target_path = get_default_save_path(user_id)
            if not target_path:
                _restore_claimed_confirmation(confirm_id, popped)
                return

            sec_label = max(1, int(round(timeout_sec)))
            folder_display = f"{target_path}/{custom_folder_name}" if (custom_folder_name and len(links) > 1) else target_path
            remember_user_last_save_path(user_id, target_path)

            executor = _dh_attr("download_executor", download_executor)
            batch_fn = _dh_attr("download_tasks_batch", download_tasks_batch)
            try:
                executor.submit(
                    batch_fn,
                    links,
                    target_path,
                    user_id,
                    custom_folder_name,
                    reaction_targets,
                )
            except Exception:
                _restore_claimed_confirmation(confirm_id, popped)
                raise
            popped["state"] = "submitted"

            notice = (
                f"⏱ {sec_label} 秒内未选择目录，已自动确认下载至默认文件夹！\n"
                f"✅ 已为您添加 {len(links)} 个下载任务到队列！\n"
                f"📁 保存路径: {folder_display}\n"
                "请稍后~"
            )
            if preview_message_id:
                try:
                    await bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=preview_message_id,
                        caption=notice[:1024],
                        reply_markup=None,
                    )
                except Exception:
                    await bot.send_message(chat_id=chat_id, text=notice)
            else:
                await bot.send_message(chat_id=chat_id, text=notice)

            try:
                from app.utils.operation_log import record_operation
                record_operation("TG", "超时自动下载", f"30秒自动确认 {len(links)} 条链接 → {folder_display}")
            except Exception:
                pass
            from app.handlers.menu_handler import schedule_bottom_panel_refresh
            schedule_bottom_panel_refresh(bot, chat_id)
        except asyncio.CancelledError:
            return
        except Exception as e:
            if init.logger:
                init.logger.error(f"自动超时确认下载失败 ({confirm_id}): {e}", exc_info=True)

    try:
        with _CONFIRM_STATE_LOCK:
            current_entry = _get_pending_file_confirmations().get(confirm_id)
            if not current_entry or current_entry.get("state", "pending") != "pending":
                return None
            task = asyncio.create_task(_auto_go())
            current_entry["auto_timer_task"] = task
            current_entry["auto_timer_cancelled"] = False
            current_entry["auto_timeout_sec"] = float(timeout_sec)
            current_entry["preview_message_id"] = preview_message_id
            return task
    except RuntimeError:
        return None


def _build_already_handled_alert(confirm_id: str) -> str:
    done_reason = _get_completed_confirm_ids().get(confirm_id)
    if done_reason == "auto":
        return "ℹ️ 该任务已超时自动提交至默认文件夹，无需重复操作。"
    if done_reason == "manual":
        return "ℹ️ 该任务已手动提交下载，无需重复操作。"
    if done_reason == "cancelled":
        return "ℹ️ 该任务已取消。"
    return "⚠️ 该确认请求已处理或已过期，请重新发送文件。"


async def handle_file_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    处理带独立 confirm_id 的全链路回调（支持同时发送多个文件互不干扰）：
    - fconfirm:go:<cid> / fconfirm:cat:<cid> / fconfirm:stop_timer:<cid> / fconfirm:cancel:<cid>
    - fcat:<cid>:<cat_idx> / fcat_back:<cid> / fsub:<cid>:<cat_idx>:<sub_idx> / fcancel:<cid>
    所有终态抢占与定时器取消均在任何 `await`（包括 `await query.answer()`）之前于锁内原子完成！
    """
    query = update.callback_query
    if not query:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    fallback_chat = query.message.chat_id if getattr(query, "message", None) else user_id
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return

    raw_data = query.data or ""
    parts = raw_data.split(":")
    prefix = parts[0] if parts else ""

    if prefix == "fconfirm":
        op = parts[1] if len(parts) > 1 else ""
        confirm_id = parts[2] if len(parts) > 2 else ""
    elif prefix == "fcancel":
        op = "cancel"
        confirm_id = parts[1] if len(parts) > 1 else ""
    elif prefix == "fcat_back":
        op = "cat_back"
        confirm_id = parts[1] if len(parts) > 1 else ""
    elif prefix == "fcat":
        op = "select_main"
        confirm_id = parts[1] if len(parts) > 1 else ""
    elif prefix == "fsub":
        op = "select_sub"
        confirm_id = parts[1] if len(parts) > 1 else ""
    else:
        await query.answer()
        return

    categories = (init.bot_config or {}).get("category_folder", [])

    # Atomic state check & transition BEFORE any `await` (including `await query.answer()`)!
    claimed_entry: Optional[dict] = None
    target_submit_path: Optional[str] = None
    submit_auto_note: str = ""
    effective_op = op
    selected_cat = None
    cancelled_active_timer = False
    saved_timeout_sec = 0.0
    saved_preview_msg_id = 0

    with _CONFIRM_STATE_LOCK:
        pending_map = _get_pending_file_confirmations()
        entry = pending_map.get(confirm_id)
        if not entry or entry.get("state", "pending") != "pending":
            alert_text = _build_already_handled_alert(confirm_id)
            early_alert = alert_text
        elif entry.get("user_id") != user_id:
            early_alert = "⚠️ 该确认任务属于其他用户，您无权操作。"
        elif op == "cat" and entry.get("cat_prompted"):
            early_alert = "ℹ️ 分类选择菜单已发送，请在下方消息中选择保存目录。"
        else:
            early_alert = ""
            # Always stop auto-download timer atomically before yielding to the event loop
            saved_timeout_sec = float(entry.get("auto_timeout_sec") or 0.0)
            saved_preview_msg_id = int(entry.get("preview_message_id") or 0)
            cancelled_active_timer = _cancel_confirm_timer(entry)

            if op == "cancel":
                entry["state"] = "cancelled"
                pending_map.pop(confirm_id, None)
                _mark_confirm_completed(confirm_id, "cancelled")
                claimed_entry = entry
            elif op == "go":
                target_default_path = get_default_save_path(user_id)
                if target_default_path:
                    entry["state"] = "submitting"
                    pending_map.pop(confirm_id, None)
                    _mark_confirm_completed(confirm_id, "manual")
                    claimed_entry = entry
                    target_submit_path = target_default_path
                    submit_auto_note = "🤖 已确认下载至默认文件夹（/reset_save_path 可重置）。"
                elif entry.get("cat_prompted"):
                    early_alert = "ℹ️ 分类选择菜单已发送，请在下方消息中选择保存目录。"
                else:
                    effective_op = "cat"
                    entry["cat_prompted"] = True
                    claimed_entry = entry
            elif op == "cat":
                entry["cat_prompted"] = True
                claimed_entry = entry
            elif op == "select_main":
                cat_idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
                if 0 <= cat_idx < len(categories):
                    selected_cat = categories[cat_idx]
                    sub_categories = selected_cat.get("path_map") or []
                    if len(sub_categories) == 1:
                        entry["state"] = "submitting"
                        pending_map.pop(confirm_id, None)
                        _mark_confirm_completed(confirm_id, "manual")
                        target_submit_path = sub_categories[0]["path"]
                        submit_auto_note = f"📁 {sub_categories[0]['name']} 只有一个保存目录，已自动选择。"
                claimed_entry = entry
            elif op == "select_sub":
                cat_idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
                sub_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
                if 0 <= cat_idx < len(categories):
                    sub_categories = categories[cat_idx].get("path_map") or []
                    if 0 <= sub_idx < len(sub_categories):
                        entry["state"] = "submitting"
                        pending_map.pop(confirm_id, None)
                        _mark_confirm_completed(confirm_id, "manual")
                        target_submit_path = sub_categories[sub_idx]["path"]
                claimed_entry = entry
            else:
                claimed_entry = entry

    if early_alert:
        await query.answer(early_alert, show_alert=True)
        return

    assert claimed_entry is not None

    links = claimed_entry["links"]
    custom_folder_name = claimed_entry["custom_folder_name"]
    reaction_targets = claimed_entry.get("reaction_targets") or []
    chat_id = claimed_entry.get("chat_id") or fallback_chat
    file_name = claimed_entry.get("file_name") or custom_folder_name or "下载任务"
    link_count = len(links)

    # For submission paths, wrap pre-commit steps (including `await query.answer()`) in `try ... finally`
    # so ANY failure OR `BaseException` (such as `asyncio.CancelledError`) BEFORE `executor.submit()`
    # restores the claimed pending entry; once `executor.submit()` succeeds (`commit_state["submitted"] = True`),
    # post-submit UI/panel failures NEVER restore/resubmit!
    if target_submit_path is not None:
        commit_state = {"submitted": False}
        try:
            await query.answer()
            await finalize_download_submission(
                context,
                user_id,
                target_submit_path,
                custom_folder_name,
                query=query,
                chat_id=chat_id,
                auto_note=submit_auto_note,
                links=links,
                reaction_targets=reaction_targets,
                commit_state=commit_state,
            )
            claimed_entry["state"] = "submitted"
        except Exception:
            if not commit_state["submitted"]:
                raise
            claimed_entry["state"] = "submitted"
            if init.logger:
                init.logger.warn(f"确认回调任务 ({confirm_id}) 已提交，忽略后续异常以避免重复提交")
        finally:
            if not commit_state["submitted"]:
                _restore_claimed_confirmation(confirm_id, claimed_entry)
            else:
                claimed_entry["state"] = "submitted"
        return

    if effective_op == "cancel":
        cancel_committed = False
        try:
            await query.answer()
            cancel_committed = True
        finally:
            if not cancel_committed:
                _restore_claimed_confirmation(confirm_id, claimed_entry)
        await _edit_callback_notice(
            query,
            context,
            chat_id,
            f"🚪 已取消「{file_name}」的下载任务（{link_count} 个链接未提交）。",
            reply_markup=None,
        )
        for t_chat, t_msg in reaction_targets:
            await set_message_reaction_safe(context.bot, t_chat, t_msg, REACTION_DONE)
        from app.handlers.menu_handler import refresh_bottom_panel_if_exists
        await refresh_bottom_panel_if_exists(context.bot, chat_id)
        return

    if effective_op == "cat":
        cat_menu_sent = False
        try:
            await query.answer()
            # 先成功发送新分类选择菜单，再清除原确认消息的键盘（R4 P1-23）：
            # 若发送失败或 CancelledError，原确认键盘完整保留且恢复 cat_prompted=False 与超时任务！
            reply_markup = _build_category_selection_markup(confirm_id)
            target_hint = f"选择的文件夹/[{custom_folder_name}]" if (custom_folder_name and link_count > 1) else "选择的文件夹"
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"📄 任务「{file_name}」（{link_count} 个链接）\n📁 即将下载至：{target_hint}\n\n❓请选择要保存到哪个分类：",
                reply_markup=reply_markup,
            )
            cat_menu_sent = True
            try:
                await query.edit_message_caption(
                    caption=_clip_caption_safe(
                        f"✅ 已确认「{file_name}」（{link_count} 个链接），请在下方选择保存分类：",
                        limit=TG_CAPTION_LIMIT,
                    ),
                    reply_markup=None,
                )
            except Exception:
                pass
        finally:
            if not cat_menu_sent:
                with _CONFIRM_STATE_LOCK:
                    claimed_entry["cat_prompted"] = False
                if cancelled_active_timer and saved_timeout_sec > 0:
                    _schedule_confirm_auto_download(
                        context.bot,
                        context,
                        confirm_id,
                        saved_preview_msg_id,
                        timeout_sec=saved_timeout_sec,
                    )
        from app.handlers.menu_handler import refresh_bottom_panel_if_exists
        await refresh_bottom_panel_if_exists(context.bot, chat_id)
        return

    await query.answer()

    if effective_op == "stop_timer":
        default_path = get_default_save_path(user_id) or ""
        caption_pm = claimed_entry.get("caption_parse_mode")
        base_body = claimed_entry.get("base_caption") or f"📄 文件「{file_name}」（{link_count} 个链接）"
        new_caption = _clip_caption_safe(
            f"{base_body}\n\n⏸ 已取消自动倒计时，请查阅清单后手动选择操作：",
            parse_mode=caption_pm,
            limit=TG_CAPTION_LIMIT,
        )
        new_markup = _build_file_confirm_keyboard(confirm_id, default_path, timeout_sec=0.0)
        await _edit_callback_notice(
            query,
            context,
            chat_id,
            new_caption,
            reply_markup=new_markup,
            parse_mode=caption_pm,
        )
        return

    if effective_op == "cat_back":
        reply_markup = _build_category_selection_markup(confirm_id)
        target_hint = f"选择的文件夹/[{custom_folder_name}]" if (custom_folder_name and link_count > 1) else "选择的文件夹"
        await _edit_callback_notice(
            query,
            context,
            chat_id,
            f"📄 任务「{file_name}」（{link_count} 个链接）\n📁 即将下载至：{target_hint}\n\n❓请选择要保存到哪个分类：",
            reply_markup=reply_markup,
        )
        return

    if effective_op == "select_main":
        cat_idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        if selected_cat is None or not (0 <= cat_idx < len(categories)):
            await _edit_callback_notice(
                query, context, chat_id, "⚠️ 分类配置已变更，请重新选择。", reply_markup=_build_category_selection_markup(confirm_id)
            )
            return
        sub_categories = selected_cat.get("path_map") or []
        reply_markup = _build_sub_category_selection_markup(confirm_id, cat_idx, sub_categories)
        await _edit_callback_notice(
            query,
            context,
            chat_id,
            f"📄 任务「{file_name}」（{link_count} 个链接）\n❓请选择「{selected_cat.get('display_name', '')}」下的保存目录：",
            reply_markup=reply_markup,
        )
        return

    if effective_op == "select_sub":
        await _edit_callback_notice(
            query, context, chat_id, "⚠️ 分类或子目录配置已变更，请重新选择。", reply_markup=_build_category_selection_markup(confirm_id)
        )
