# -*- coding: utf-8 -*-
"""Telegram command handlers, panel callback router, and unrecognized-message fallback for menu_handler."""

import asyncio
import html

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

import init
from app.handlers.menu_state import (
    _acquire_bg_retry_lock,
    _evict_cloud_cache_entry,
    _lookup_cloud_cache_entry,
    _mh_attr,
    _norm_queue_filter,
    _release_bg_retry_lock,
    _reload_config_strict,
    _safe_edit_query_html,
    _send_log_file,
    ensure_bottom_panel,
    get_chat_panel_state,
    refresh_bottom_panel_if_exists,
    send_panel_result,
)
from app.handlers.menu_views import (
    build_batch_group_detail_view,
    build_cloud_item_view,
    build_cloud_tasks_view,
    build_help_text,
    build_home_panel,
    build_retry_cap_view,
    build_status_text,
    build_task_detail_view,
    build_tasks_view,
    clear_queue_groups,
)
from app.utils.reaction import (
    REACTION_DONE,
    REACTION_ERROR,
    REACTION_PROCESSING,
    clear_message_reaction_safe,
    set_message_reaction_safe,
)
from app.utils.tg_ui import BTN_DANGER, styled_button


async def _check_authorized_message(update: Update) -> bool:
    if not update.message or not update.effective_user or not update.effective_chat:
        return False
    if not init.check_user(update.effective_user.id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return False
    return True


async def start_panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start and /menu: open/refresh the single persistent panel at the bottom."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    await _mh_attr("ensure_bottom_panel", ensure_bottom_panel)(context.bot, chat_id, page=1)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/help: send full usage documentation and keep panel at the bottom."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, _mh_attr("build_help_text", build_help_text)())
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/status: send account/quota/reset/storage/directories and keep panel at the bottom."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    text = await asyncio.to_thread(_mh_attr("build_status_text", build_status_text), user_id)
    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, text)
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/tasks: send interactive task queue with clickable magnet details."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view))
    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, text, reply_markup=markup)
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def cloud_tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cloud_tasks: open 115 official cloud offline task list manager."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, 1)
    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, text, reply_markup=markup)
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def log_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/log: send current 115bot.log file (never deleted by minimal mode) and keep panel at bottom."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    ok = False
    try:
        ok = await _mh_attr("_send_log_file", _send_log_file)(context.bot, chat_id)
    except Exception as e:
        init.logger.error(f"发送日志文件失败: {e}")
        await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, f"❌ 发送日志文件失败：{html.escape(str(e))}")
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(
            context.bot,
            chat_id,
            update.message.message_id,
            REACTION_DONE if ok else REACTION_ERROR,
        )


async def minimal_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/minimal: toggle minimal conversation mode."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    state = get_chat_panel_state(chat_id)
    state["minimal_mode"] = not state["minimal_mode"]
    tip = (
        "✨ 已开启<b>对话极简模式</b>：除获取日志外，新反馈会自动替换上一条消息。"
        if state["minimal_mode"]
        else "💬 已关闭<b>对话极简模式</b>：所有操作反馈消息均会保留。"
    )
    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, tip)
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    if update.message:
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def reload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/reload: reload YAML configuration strictly without logging secrets or clearing config on error."""
    if not await _check_authorized_message(update):
        return
    chat_id = update.effective_chat.id
    try:
        await asyncio.to_thread(_reload_config_strict)
        init.logger.info("Reload configuration success")
        await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, "🔁 重载配置完成！")
        await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
        if update.message:
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)
    except Exception as e:
        init.logger.error(f"重载配置失败（已保留原配置）: {e}")
        await _mh_attr("send_panel_result", send_panel_result)(
            context.bot,
            chat_id,
            f"❌ 重载配置失败（已保留原配置）：{html.escape(str(e))}",
        )
        if update.message:
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)


async def handle_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle panel:* callbacks; keep a single main panel at the bottom and edit sub-views cleanly."""
    query = update.callback_query
    if not query:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 您无权操作此机器人", show_alert=True)
        return

    action = query.data or ""
    chat_id = update.effective_chat.id if update.effective_chat else (query.message.chat_id if query.message else None)
    clicked_msg_id = query.message.message_id if query.message else None

    # Pre-check per-group_id concurrency lock for manual retry before answering query (enables show_alert!)
    acquired_bg_retry_gid = ""
    if action.startswith("panel:bg_retry:"):
        parts = action.split(":")
        gid = parts[2] if len(parts) > 2 else ""
        if not gid:
            await query.answer("⚠️ 无效的任务组 ID", show_alert=True)
            return
        if not _acquire_bg_retry_lock(gid):
            await query.answer("⏳ 该任务组正在执行立即重试，请勿重复点击。", show_alert=True)
            return
        acquired_bg_retry_gid = gid

    await query.answer()
    if not chat_id:
        if acquired_bg_retry_gid:
            _release_bg_retry_lock(acquired_bg_retry_gid)
        return

    send_res_fn = _mh_attr("send_panel_result", send_panel_result)
    ensure_panel_fn = _mh_attr("ensure_bottom_panel", ensure_bottom_panel)
    refresh_panel_fn = _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)
    edit_html_fn = _mh_attr("_safe_edit_query_html", _safe_edit_query_html)

    state = get_chat_panel_state(chat_id)
    is_main_panel_action = action in (
        "panel:page:1", "panel:page:2", "panel:home",
        "panel:toggle_minimal", "panel:toggle_auto_retry", "panel:help", "panel:status",
        "panel:tasks", "panel:log", "panel:retry", "panel:reload",
        "panel:reset_path", "panel:auth", "panel:retry_cap",
    ) or action.startswith("panel:cloud:")

    if clicked_msg_id and is_main_panel_action and not state.get("panel_message_id"):
        state["panel_message_id"] = clicked_msg_id

    if clicked_msg_id:
        await set_message_reaction_safe(context.bot, chat_id, clicked_msg_id, REACTION_PROCESSING)

    reposted_panel = False
    bg_retry_task_spawned = False
    try:
        # 1. 主面板翻页（原地切换）
        if action in ("panel:page:1", "panel:page:2", "panel:home"):
            target_page = 2 if action == "panel:page:2" else 1
            state["panel_page"] = target_page
            text, markup = _mh_attr("build_home_panel", build_home_panel)(
                page=target_page,
                minimal_mode=state["minimal_mode"],
            )
            try:
                await edit_html_fn(query, text, markup)
                if clicked_msg_id:
                    state["panel_message_id"] = clicked_msg_id
            except BadRequest:
                await ensure_panel_fn(context.bot, chat_id, page=target_page, extra_old_panel_id=clicked_msg_id)
                reposted_panel = True
            return

        # 2. 对话极简开关 / 自动重试开关
        if action == "panel:toggle_minimal":
            state["minimal_mode"] = not state["minimal_mode"]
            tip = (
                "✨ 已开启<b>对话极简模式</b>：除获取日志外，其他结果消息仅保留最新一条。"
                if state["minimal_mode"]
                else "💬 已关闭<b>对话极简模式</b>：所有反馈消息均会保留。"
            )
            await send_res_fn(context.bot, chat_id, tip)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:toggle_auto_retry":
            from app.utils.bot_settings import (
                build_auto_retry_guide_text,
                is_auto_retry_enabled,
                set_auto_retry_enabled,
            )
            new_enabled = await asyncio.to_thread(set_auto_retry_enabled, not is_auto_retry_enabled())
            init.logger.info(f"自动重试机制开关已切换为: {'开启' if new_enabled else '关闭'}")
            try:
                from app.utils.operation_log import record_operation
                record_operation("TG", "切换自动重试", f"自动重试已{'开启' if new_enabled else '关闭'}")
            except Exception:
                pass
            if new_enabled:
                tip = await asyncio.to_thread(build_auto_retry_guide_text)
            else:
                tip = (
                    "⏸ <b>已关闭自动重试机制</b>\n"
                    "后台定时任务将暂停自动重新提交未完成的磁力；你仍可在「📥 任务队列」点击任务详情中的「🔄 立即重试」手动执行。"
                )
            await send_res_fn(context.bot, chat_id, tip)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:toggle_auto_retry_inline":
            from app.utils.bot_settings import (
                build_auto_retry_guide_text,
                is_auto_retry_enabled,
                set_auto_retry_enabled,
            )
            new_enabled = await asyncio.to_thread(set_auto_retry_enabled, not is_auto_retry_enabled())
            init.logger.info(f"自动重试机制开关（设置页）已切换为: {'开启' if new_enabled else '关闭'}")
            cap_text, cap_markup = await asyncio.to_thread(_mh_attr("build_retry_cap_view", build_retry_cap_view))
            if new_enabled:
                guide_text = await asyncio.to_thread(build_auto_retry_guide_text)
                combined_text = f"{guide_text}\n\n{'─' * 16}\n\n{cap_text}"
            else:
                combined_text = (
                    "⏸ <b>已关闭自动重试机制</b>（后台将暂停自动重试，仍支持任务详情手动重试）。\n\n"
                    + cap_text
                )
            await edit_html_fn(query, combined_text, cap_markup, bot=context.bot, chat_id=chat_id)
            await refresh_panel_fn(context.bot, chat_id)
            return

        # 3. 帮助 / 账号状态
        if action == "panel:help":
            await send_res_fn(context.bot, chat_id, _mh_attr("build_help_text", build_help_text)())
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:status":
            text = await asyncio.to_thread(_mh_attr("build_status_text", build_status_text), user_id)
            await send_res_fn(context.bot, chat_id, text)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        # 4. 任务队列
        if action == "panel:tasks":
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view))
            await send_res_fn(context.bot, chat_id, text, reply_markup=markup)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:tasks_inline":
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view))
            await edit_html_fn(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action.startswith("panel:tq_clear:"):
            fk = _norm_queue_filter(action.split(":")[2] if len(action.split(":")) > 2 else "")
            removed = await asyncio.to_thread(_mh_attr("clear_queue_groups", clear_queue_groups), fk)
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view), fk)
            label = "已完成" if fk == "done" else "已失败"
            await edit_html_fn(
                query,
                f"🗑 已清空 {removed} 条{label}任务记录（不影响网盘文件）。\n\n" + text,
                markup,
                bot=context.bot,
                chat_id=chat_id,
            )
            return

        if action.startswith("panel:tq:"):
            fk = action.split(":")[2] if len(action.split(":")) > 2 else "all"
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view), fk)
            await edit_html_fn(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        # 5. 点击任务查看逐条磁力明细
        if action.startswith("panel:td:"):
            parts = action.split(":")
            task_id = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            mode = parts[4] if len(parts) > 4 else "all"
            text, markup = await asyncio.to_thread(_mh_attr("build_task_detail_view", build_task_detail_view), task_id, page, mode)
            await edit_html_fn(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action.startswith("panel:bd:"):
            parts = action.split(":")
            group_id = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            mode = parts[4] if len(parts) > 4 else "all"
            back = parts[5] if len(parts) > 5 else "tasks"
            text, markup = await asyncio.to_thread(
                _mh_attr("build_batch_group_detail_view", build_batch_group_detail_view),
                group_id,
                page,
                mode,
                back,
            )
            await edit_html_fn(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action.startswith("panel:bg_retry:"):
            parts = action.split(":")
            group_id = acquired_bg_retry_gid
            back = parts[3] if len(parts) > 3 else "retry"
            await edit_html_fn(
                query,
                f"⏳ 正在立即重试批量任务组 <code>{html.escape(group_id)}</code> 的失败项，请稍候（约 10~35 秒）...",
                InlineKeyboardMarkup([[styled_button("🔄 刷新明细", callback_data=f"panel:bd:{group_id}:1:failed:{back}")]]),
                bot=context.bot,
                chat_id=chat_id,
            )

            async def _run_group_retry():
                from app.core.batch_task_retry import retry_batch_group_now
                try:
                    res = await asyncio.to_thread(retry_batch_group_now, group_id)
                    prefix = ("✅ " if res.get("ok") else "❌ ") + html.escape(str(res.get("message") or "")) + "\n\n"
                    text, markup = await asyncio.to_thread(
                        _mh_attr("build_batch_group_detail_view", build_batch_group_detail_view),
                        group_id,
                        1,
                        "all",
                        back,
                    )
                    await edit_html_fn(query, prefix + text, markup, bot=context.bot, chat_id=chat_id)
                except Exception as e:
                    init.logger.error(f"立即重试任务组 {group_id} 失败: {e}", exc_info=True)
                    await edit_html_fn(
                        query,
                        f"❌ 立即重试任务组失败：{html.escape(str(e))}",
                        InlineKeyboardMarkup([[styled_button("⬅️ 返回明细", callback_data=f"panel:bd:{group_id}:1:all:{back}")]]),
                        bot=context.bot,
                        chat_id=chat_id,
                    )
                finally:
                    _release_bg_retry_lock(group_id)

            asyncio.create_task(_run_group_retry())
            bg_retry_task_spawned = True
            return

        if action.startswith("panel:bg_del:"):
            parts = action.split(":")
            group_id = parts[2] if len(parts) > 2 else ""
            back = parts[3] if len(parts) > 3 else "retry"
            from app.core.batch_task_manager import delete_batch_task_group
            await asyncio.to_thread(delete_batch_task_group, group_id)
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view), _norm_queue_filter(back))
            await edit_html_fn(
                query,
                f"🗑 已删除批量任务组记录 <code>{html.escape(group_id)}</code>。\n\n" + text,
                markup,
                bot=context.bot,
                chat_id=chat_id,
            )
            return

        # 6. 115 官方磁力任务列表管理
        if action.startswith("panel:cloud:"):
            page_str = action.split(":")[2] if len(action.split(":")) > 2 else "1"
            page = int(page_str) if page_str.isdigit() else 1
            text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, page)
            await send_res_fn(context.bot, chat_id, text, reply_markup=markup)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action.startswith("panel:cloud_edit:"):
            page_str = action.split(":")[2] if len(action.split(":")) > 2 else "1"
            page = int(page_str) if page_str.isdigit() else 1
            text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, page)
            await edit_html_fn(query, text, markup)
            return

        if action.startswith("panel:cloud_item:"):
            parts = action.split(":")
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            idx_str = parts[3] if len(parts) > 3 else ""
            hash_prefix = parts[4] if len(parts) == 5 else ""
            if not hash_prefix:
                await edit_html_fn(
                    query,
                    "⚠️ 该云端任务按钮已过期，请刷新云端列表后重试。",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]]),
                )
                return
            text, markup = _mh_attr("build_cloud_item_view", build_cloud_item_view)(chat_id, page, idx_str, hash_prefix)
            await edit_html_fn(query, text, markup)
            return

        if action.startswith("panel:cloud_del:"):
            parts = action.split(":")
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            hash_prefix = parts[4] if len(parts) == 6 else ""
            raw_del_src = parts[5] if len(parts) == 6 else ""
            if len(parts) != 6 or not parts[2].isdigit() or not hash_prefix or raw_del_src not in ("0", "1"):
                init.logger.warn(f"拦截旧版或格式非法的云端删除回调: action={action!r}")
                await edit_html_fn(
                    query,
                    "⚠️ 该删除按钮已过期或校验信息不完整，为防误删已拒绝执行，请刷新云端列表。",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]]),
                )
                return
            del_src = raw_del_src == "1"
            item = _lookup_cloud_cache_entry(state, page, hash_prefix)
            if not item or item.get("page") != page or not item.get("info_hash") or init.openapi_115 is None:
                await edit_html_fn(
                    query,
                    "⚠️ 任务信息已变化、页码不匹配或 115 未初始化，为防误删已拒绝执行，请刷新云端列表。",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]]),
                )
                return
            from app.core.open_115 import RateLimitAPIError
            try:
                ok = await asyncio.to_thread(
                    init.openapi_115.del_faild_offline_task,
                    item["info_hash"],
                    del_src,
                )
            except RateLimitAPIError as rl_err:
                await edit_html_fn(
                    query,
                    f"⚠️ 删除云端任务触发 115 访问上限：{html.escape(str(rl_err))}",
                    InlineKeyboardMarkup([[styled_button("🔄 刷新列表", callback_data=f"panel:cloud_edit:{page}")]]),
                )
                return
            if ok:
                _evict_cloud_cache_entry(state, page, hash_prefix)
                try:
                    from app.utils.operation_log import record_operation
                    from app.web.services import invalidate_cloud_tasks_cache
                    invalidate_cloud_tasks_cache()
                    record_operation("TG", "删除115云端任务", f"{item['name'][:40]}（{'含源文件' if del_src else '仅删记录'}）")
                except Exception:
                    pass
            text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, page)
            prefix = (
                f"✅ 已删除云端任务（{'含源文件' if del_src else '仅移除记录'}）：<code>{html.escape(item['name'][:40])}</code>\n\n"
                if ok
                else "❌ 删除该云端任务失败，请稍后重试。\n\n"
            )
            await edit_html_fn(query, prefix + text, markup)
            return

        if action.startswith("panel:cloud_clear_ask:"):
            parts = action.split(":")
            raw_flag = parts[2] if len(parts) > 2 else ""
            if raw_flag == "":
                flag = 1
            elif raw_flag.isdigit():
                flag = int(raw_flag)
            else:
                flag = -1
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            if flag not in (0, 1, 2):
                init.logger.warn(
                    f"拦截非法或已过期的云端清理确认回调: action={action!r}, flag={flag!r}（禁止删除源文件）"
                )
                text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, page)
                prefix = "⚠️ 该清理按钮已过期或不允许通过清空接口删除源文件，已拒绝执行并刷新云端列表。\n\n"
                await edit_html_fn(query, prefix + text, markup)
                return
            confirm_text = (
                "⚠️ <b>确认清空 115 全部云端离线任务记录？</b>\n\n"
                "此操作会清空 115 云端所有离线任务记录（不删除已下载的网盘源文件）。"
            )
            confirm_markup = InlineKeyboardMarkup([
                [
                    styled_button("✅ 确认清空全部记录", style=BTN_DANGER, callback_data=f"panel:cloud_clear:{flag}:{page}"),
                    styled_button("取消", callback_data=f"panel:cloud_edit:{page}"),
                ]
            ])
            await edit_html_fn(query, confirm_text, confirm_markup)
            return

        if action.startswith("panel:cloud_clear:"):
            parts = action.split(":")
            raw_flag = parts[2] if len(parts) > 2 else ""
            if raw_flag == "":
                flag = 0
            elif raw_flag.isdigit():
                flag = int(raw_flag)
            else:
                flag = -1
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            label_map = {
                0: "已完成任务记录（不删源文件）",
                1: "全部任务记录（不删源文件）",
                2: "失败任务",
            }
            if flag not in label_map:
                init.logger.warn(
                    f"拦截非法或已过期的云端清理回调: action={action!r}, flag={flag!r}（禁止删除源文件）"
                )
                text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, page)
                prefix = "⚠️ 该清理按钮已过期或不允许通过清空接口删除源文件，已拒绝执行并自动刷新云端列表，请点击最新按钮重试。\n\n"
                await edit_html_fn(query, prefix + text, markup)
                return
            label = label_map[flag]
            ok = False
            if init.openapi_115 is not None:
                ok = bool(await asyncio.to_thread(init.openapi_115.clear_cloud_task, flag))
            if ok:
                try:
                    from app.utils.operation_log import record_operation
                    from app.web.services import invalidate_cloud_tasks_cache
                    invalidate_cloud_tasks_cache()
                    record_operation("TG", "清空115云端任务", f"清空云端{label}")
                except Exception:
                    pass
            text, markup = await asyncio.to_thread(_mh_attr("build_cloud_tasks_view", build_cloud_tasks_view), chat_id, 1 if ok else page)
            prefix = f"✅ 已清空 115 云端{label}！\n\n" if ok else f"❌ 清空 115 云端{label}失败。\n\n"
            await edit_html_fn(query, prefix + text, markup)
            return

        # 7. 日志导出（不受极简模式删除限制）
        if action == "panel:log":
            await _mh_attr("_send_log_file", _send_log_file)(context.bot, chat_id)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        # 8. 重试列表 / 重试上限设置 / 重载 / 重置目录 / 授权
        if action == "panel:retry":
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view), "retry")
            await send_res_fn(context.bot, chat_id, text, reply_markup=markup)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action in ("panel:retry_inline", "panel:clear_retry"):
            text, markup = await asyncio.to_thread(_mh_attr("build_tasks_view", build_tasks_view), "retry")
            await edit_html_fn(query, text, markup, bot=context.bot, chat_id=chat_id)
            return

        if action == "panel:retry_cap":
            text, markup = await asyncio.to_thread(_mh_attr("build_retry_cap_view", build_retry_cap_view))
            await send_res_fn(context.bot, chat_id, text, reply_markup=markup)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action.startswith("panel:retry_cap_set:"):
            from app.utils.bot_settings import format_retry_cap_label, set_retry_max_wait_hours
            hours_str = action.split(":")[2] if len(action.split(":")) > 2 else "24"
            new_hours = await asyncio.to_thread(set_retry_max_wait_hours, hours_str)
            init.logger.info(f"自动重试最长等待上限已设置为 {new_hours} 小时")
            text, markup = await asyncio.to_thread(_mh_attr("build_retry_cap_view", build_retry_cap_view))
            await edit_html_fn(
                query,
                f"✅ 已将自动重试最长等待上限设置为 <b>{format_retry_cap_label(new_hours)}</b>（对后续每轮重试立即生效）。\n\n" + text,
                markup,
                bot=context.bot,
                chat_id=chat_id,
            )
            await refresh_panel_fn(context.bot, chat_id)
            return

        if action == "panel:reload":
            try:
                await asyncio.to_thread(_reload_config_strict)
                init.logger.info("Reload configuration success (via panel)")
                try:
                    from app.utils.operation_log import record_operation
                    record_operation("TG", "重载配置", "通过 TG 面板热重载 config.yaml")
                except Exception:
                    pass
                await send_res_fn(context.bot, chat_id, "🔁 配置已重载完成！")
            except Exception as reload_err:
                init.logger.error(f"面板重载配置失败（已保留原配置）: {reload_err}")
                await send_res_fn(
                    context.bot,
                    chat_id,
                    f"❌ 重载配置失败（已保留原配置）：{html.escape(str(reload_err))}",
                )
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:reset_path":
            from app.handlers.download_handler import clear_user_last_save_path
            cleared = clear_user_last_save_path(user_id)
            if cleared:
                try:
                    from app.utils.operation_log import record_operation
                    record_operation("TG", "重置默认目录", "清空已记住的默认保存目录")
                except Exception:
                    pass
            msg = "🔄 已重置您的默认保存目录，下次发送链接时将重新选择分类。" if cleared else "ℹ️ 当前尚未记住默认保存目录。"
            await send_res_fn(context.bot, chat_id, msg)
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
            return

        if action == "panel:auth":
            from app.handlers.auth_handler import check_115_app_id
            if not check_115_app_id():
                await send_res_fn(context.bot, chat_id, "⚠️ 115 开放平台 AppID 未配置，请先检查 config.yaml。")
                await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
                reposted_panel = True
                return
            if init.openapi_115 is None:
                await send_res_fn(context.bot, chat_id, "⚠️ 115 客户端尚未初始化，请检查配置后重启机器人。")
                await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
                reposted_panel = True
                return
            await send_res_fn(context.bot, chat_id, "🔑 正在生成 115 授权二维码，请稍候并用 115 App 扫码确认...")
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True

            async def _run_auth():
                try:
                    client = init.openapi_115
                    if client is None:
                        await send_res_fn(context.bot, chat_id, "⚠️ 115 客户端尚未初始化，请检查配置后重启机器人。")
                        return
                    auth_ok = await asyncio.to_thread(client.auth_pkce, user_id, init.bot_config["115_app_id"])
                    if auth_ok is True:
                        await send_res_fn(context.bot, chat_id, "✅ 115 扫码授权成功！")
                    else:
                        await send_res_fn(context.bot, chat_id, "⚠️ 授权未完成或二维码已过期，请重试。")
                except Exception as e:
                    init.logger.error(f"面板触发扫码授权失败: {e}")
                    await send_res_fn(context.bot, chat_id, f"❌ 授权失败：{html.escape(str(e))}")
                finally:
                    await refresh_panel_fn(context.bot, chat_id)

            asyncio.create_task(_run_auth())
    except Exception as e:
        init.logger.error(f"处理面板操作 {action} 失败: {e}", exc_info=True)
        await send_res_fn(context.bot, chat_id, f"❌ 操作失败：{html.escape(str(e))}")
        if is_main_panel_action:
            await ensure_panel_fn(context.bot, chat_id, extra_old_panel_id=clicked_msg_id)
            reposted_panel = True
    finally:
        if acquired_bg_retry_gid and not bg_retry_task_spawned:
            _release_bg_retry_lock(acquired_bg_retry_gid)
        if not reposted_panel and clicked_msg_id:
            await clear_message_reaction_safe(context.bot, chat_id, clicked_msg_id)


async def handle_unrecognized_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Catch-all fallback in group=0 so every unrecognized message/file receives clear feedback."""
    msg = update.message
    if not msg or not update.effective_user or not update.effective_chat:
        return

    # Supported link/archive documents are handled in group=-1 (including unauthorized rejection),
    # so skip BEFORE auth check to eliminate duplicate unauthorized replies across group=-1 & group=0!
    doc = getattr(msg, "document", None)
    if doc:
        from app.utils.archive_link_parser import is_supported_archive_document
        from app.utils.file_link_parser import is_supported_link_document
        if is_supported_link_document(doc) or is_supported_archive_document(doc):
            return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if not init.check_user(user_id):
        await msg.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return

    text = (getattr(msg, "text", None) or "").strip()
    if text and not text.startswith("/") and (
        context.user_data.get("rename_data") or context.user_data.get("cext_await_pwd")
    ):
        return

    caption = (getattr(msg, "caption", None) or "").strip()
    if text.startswith("/"):
        cmd_token = html.escape(text.split()[0])
        feedback = (
            f"⚠️ 未识别的命令：<code>{cmd_token}</code>\n"
            "请发送 <code>/help</code> 查看全部可用命令，或直接点击下方控制面板。"
        )
    elif doc:
        doc_name = html.escape(str(getattr(doc, "file_name", None) or "未知文件"))
        feedback = (
            f"⚠️ 暂不支持处理该文件：<code>{doc_name}</code>\n"
            "目前支持发送 <b>.txt / .csv / .html / .htm / .xlsx / .xlsm / .xls / .torrent</b> 文件、"
            "<b>&lt;100MB 压缩包（.zip / .rar / .7z / .tar / .tar.gz / .tgz / .tar.bz2 / .tar.xz）</b> 或直接转发视频。"
        )
    elif getattr(msg, "photo", None) or caption:
        feedback = (
            "⚠️ 已收到该媒体消息，但未在配文中检测到有效的下载链接。\n"
            "支持识别 <code>magnet:</code> / <code>ed2k://</code> / <code>thunder://</code> 链接。"
        )
    elif text:
        feedback = (
            "⚠️ 未能识别该消息内容（未检测到 <code>magnet:</code> / <code>ed2k://</code> / <code>thunder://</code> 下载链接，也不是有效命令）。\n"
            "请发送下载链接、<code>.txt</code> 文件，或发送 <code>/help</code> 查看使用说明。"
        )
    else:
        feedback = (
            "⚠️ 暂不支持处理该类型的消息。\n"
            "请发送下载链接、<code>.txt</code> 文件、视频，或点击下方控制面板。"
        )

    await _mh_attr("send_panel_result", send_panel_result)(context.bot, chat_id, feedback)
    await _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)(context.bot, chat_id)
    await set_message_reaction_safe(context.bot, chat_id, msg.message_id, REACTION_ERROR)
