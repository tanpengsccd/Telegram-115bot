# -*- coding: utf-8 -*-
"""Interactive message/document/archive intake handlers, reset-path command, and retry/rename callbacks."""

import asyncio
import html
import os
import re
import tempfile

from telegram import ReplyParameters, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import init
from app.handlers.download_confirm import (
    _build_archive_empty_report_html,
    _build_archive_preview_caption_html,
    _build_category_selection_markup,
    _build_file_confirm_keyboard,
    _get_pending_file_confirmations,
    _register_pending_submission,
    _schedule_confirm_auto_download,
    finalize_download_submission,
    get_file_confirm_auto_timeout_sec,
)
from app.handlers.download_helpers import (
    DownloadUrlType,
    _PARSER_KIND_TO_URL_TYPE,
    _build_quota_summary_lines,
    _dh_attr,
    _get_pending_tasks,
    _redact_tg_error,
    clear_user_last_save_path,
    create_strm_file,
    extract_folder_name_from_text,
    extract_links_from_lines,
    extract_message_text_and_entity_links,
    extract_txt_created_time_str,
    get_default_save_path,
    get_user_last_save_path,
    notice_emby_scan_library,
    sanitize_folder_name,
    save_failed_download_to_db,
)
from app.utils.archive_link_parser import (
    get_archive_base_name,
    is_supported_archive_document,
    parse_archive_links,
)
from app.utils.cover_capture import get_movie_cover
from app.utils.file_link_parser import (
    build_preview_txt_filename,
    get_document_base_and_ext,
    is_supported_link_document,
    parse_document_links,
)
from app.utils.reaction import (
    REACTION_DONE,
    REACTION_ERROR,
    REACTION_PROCESSING,
    set_message_reaction_safe,
)
from app.utils.tg_file_downloader import (
    BOT_API_SAFE_DOWNLOAD_BYTES,
    FileTooLargeError,
    LargeFileDownloadUnavailableError,
    MAX_ARCHIVE_SIZE_BYTES,
    download_telegram_document_to_path,
)


async def trigger_batch_download_after_delay(
    user_id: int,
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    delay: float,
):
    """等待短时间消息合并窗口后触发批量下载或发送分类选择消息。"""
    try:
        await asyncio.sleep(delay)

        buffer = init.pending_messages_buffer.pop(user_id, None)
        if not buffer:
            return

        merged_text = "\n".join(buffer["messages"])
        custom_folder_name = extract_folder_name_from_text(merged_text)
        links_batch = list(buffer["links"])
        reaction_targets_batch = list(buffer.get("reaction_targets") or [])

        if custom_folder_name:
            init.logger.info(f"从合并消息中提取到自定义文件夹名: {custom_folder_name}")

        last_save_path = get_user_last_save_path(user_id)
        if last_save_path:
            auto_note = "🤖 已自动使用上次的保存路径，发送 /reset_save_path 可重新选择。"
            await finalize_download_submission(
                context,
                user_id,
                last_save_path,
                custom_folder_name,
                chat_id=chat_id,
                auto_note=auto_note,
                links=links_batch,
                reaction_targets=reaction_targets_batch,
            )
            return

        confirm_id = _register_pending_submission(
            user_id=user_id,
            chat_id=chat_id,
            links=links_batch,
            custom_folder_name=custom_folder_name,
            reaction_targets=reaction_targets_batch,
            file_name=custom_folder_name or "链接任务",
            doc_kind="TEXT",
        )
        reply_markup = _build_category_selection_markup(confirm_id)

        link_count = len(links_batch)
        quota_info_text, quota_warning = await asyncio.to_thread(_build_quota_summary_lines, link_count)
        folder_hint = f"\n📁 即将下载至: 选择的文件夹/[{custom_folder_name}]" if custom_folder_name else ""
        message_text = (
            f"📥 检测到 {link_count} 个下载链接{folder_hint}{quota_info_text}{quota_warning}\n\n"
            "❓请选择要保存到哪个分类："
        )
        await context.bot.send_message(chat_id=chat_id, text=message_text, reply_markup=reply_markup)

    except asyncio.CancelledError:
        init.logger.debug(f"用户 {user_id} 的定时器被新消息取消")
        raise
    except Exception as e:
        init.logger.error(f"触发批量下载失败: {e}")
        init.pending_messages_buffer.pop(user_id, None)


async def start_d_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """接收用户发送/转发的文本或媒体配文下载链接，合并短时间连续消息后提交离线任务。"""
    if not update.message or not update.message.from_user or not update.effective_chat:
        return
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return

    message_text = extract_message_text_and_entity_links(update.message)
    chat_id = update.effective_chat.id

    valid_links = extract_links_from_lines(message_text.split("\n"))
    if not valid_links:
        await update.message.reply_text("⚠️ 未找到有效的下载链接，请检查格式后重试！")
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
        return

    init.logger.info(f"用户 {usr_id} 发送消息，包含 {len(valid_links)} 个有效链接")

    merge_interval_ms = (init.bot_config or {}).get("msgs_merge_interval", 3000)
    merge_interval_sec = merge_interval_ms / 1000.0

    buffer = init.pending_messages_buffer.setdefault(usr_id, {
        "messages": [],
        "links": [],
        "reaction_targets": [],
        "timer_task": None,
        "context": context,
        "chat_id": chat_id,
    })

    buffer["messages"].append(message_text)
    buffer["links"].extend(valid_links)
    buffer.setdefault("reaction_targets", []).append((chat_id, update.message.message_id))
    buffer["context"] = context
    buffer["chat_id"] = chat_id

    if buffer["timer_task"] and not buffer["timer_task"].done():
        buffer["timer_task"].cancel()
        init.logger.debug(f"用户 {usr_id} 有新消息，取消旧定时器")

    buffer["timer_task"] = asyncio.create_task(
        trigger_batch_download_after_delay(usr_id, chat_id, context, merge_interval_sec)
    )

    total_links = len(buffer["links"])
    await update.message.reply_text(
        f"📥 正在收集链接... 已收集 {total_links} 个\n⏳ 等待 {merge_interval_sec:.1f} 秒后处理"
    )


async def reset_save_path_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    user_id = update.effective_user.id
    if not init.check_user(user_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return
    cleared = clear_user_last_save_path(user_id)
    if cleared:
        await update.message.reply_text("✅ 已清除保存路径，下次会重新提示分类。")
    else:
        await update.message.reply_text("ℹ️ 当前没有记录的保存路径。")
    await set_message_reaction_safe(context.bot, update.effective_chat.id, update.message.message_id, REACTION_DONE)


async def _handle_archive_document(update: Update, context: ContextTypes.DEFAULT_TYPE, document):
    """处理用户发送的压缩包（<100MB：安全预检、白名单选择性解压、自动猜密、跨文件去重）。"""
    file_name = document.file_name or "archive.zip"
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    raw_size = getattr(document, "file_size", None)

    if raw_size is not None:
        try:
            size_int = int(raw_size)
        except (TypeError, ValueError):
            size_int = 0
        if size_int >= MAX_ARCHIVE_SIZE_BYTES:
            size_mb = size_int / (1024 * 1024)
            await update.message.reply_text(
                f"⚠️ 当前仅支持小于 100MB 的压缩包解析（当前文件为 {size_mb:.1f} MB），请精简或拆分后发送。"
            )
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
            return

    await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_PROCESSING)

    if raw_size is not None:
        try:
            if int(raw_size) > BOT_API_SAFE_DOWNLOAD_BYTES:
                size_mb = int(raw_size) / (1024 * 1024)
                await update.message.reply_text(
                    f"📦 正在下载大压缩包「{file_name}」（{size_mb:.1f} MB）并进行安全预检与链接解析，请稍候..."
                )
        except (TypeError, ValueError):
            pass

    temp_root = getattr(init, "TEMP", None) or "/tmp"
    os.makedirs(temp_root, exist_ok=True)
    tmp_dir_obj = tempfile.TemporaryDirectory(dir=temp_root, prefix="tg_arch_")
    try:
        safe_local_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", os.path.basename(file_name) or "archive.zip")
        dest_path = os.path.join(tmp_dir_obj.name, safe_local_name)

        try:
            saved_path, dl_method = await download_telegram_document_to_path(
                context.bot,
                document,
                dest_path,
                chat_id=chat_id,
                message_id=update.message.message_id,
                max_bytes=MAX_ARCHIVE_SIZE_BYTES,
            )
        except FileTooLargeError as e:
            await update.message.reply_text(f"⚠️ {_redact_tg_error(e)}")
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
            return
        except LargeFileDownloadUnavailableError as e:
            await update.message.reply_text(f"⚠️ {_redact_tg_error(e)}")
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
            return

        init.logger.info(f"压缩包 {file_name} 已下载完成（channel={dl_method}），开始白名单安全预检解析")
        caption_text = (getattr(update.message, "caption", None) or "").strip()
        archive_result = await asyncio.to_thread(
            parse_archive_links,
            saved_path,
            file_name=file_name,
            caption=caption_text,
        )
    finally:
        try:
            tmp_dir_obj.cleanup()
        except Exception:
            pass

    if not archive_result.links:
        empty_html = _build_archive_empty_report_html(file_name, archive_result)
        await update.message.reply_text(empty_html, parse_mode="html")
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
        return

    valid_links = [
        {"link": link, "type": _PARSER_KIND_TO_URL_TYPE.get(kind, DownloadUrlType.MAGNET)}
        for kind, link in archive_result.links
    ]
    link_count = len(valid_links)
    fmt_upper = (archive_result.archive_format or "ARCHIVE").upper()
    doc_kind = f"ARCHIVE({fmt_upper})"
    init.logger.info(
        f"从压缩包 {file_name} ({fmt_upper}) 解析 {archive_result.parsed_file_count} 个文件，"
        f"提取去重后 {link_count} 个链接（跳过非文本 {archive_result.skipped_non_text_count} 个）"
    )

    file_base_name = get_archive_base_name(file_name)
    created_time_suffix = extract_txt_created_time_str(update.message)
    custom_folder_name = sanitize_folder_name(f"{file_base_name}_{created_time_suffix}")

    last_save_path = get_user_last_save_path(user_id)
    default_save_path = get_default_save_path(user_id)
    quota_info_text, quota_warning = await asyncio.to_thread(_build_quota_summary_lines, link_count)

    if link_count > 1:
        preview_filename = build_preview_txt_filename(file_base_name, link_count, created_time_suffix)
        confirm_id = _register_pending_submission(
            user_id=user_id,
            chat_id=chat_id,
            links=valid_links,
            custom_folder_name=custom_folder_name,
            reaction_targets=[(chat_id, update.message.message_id)],
            file_name=file_name,
            doc_kind=doc_kind,
            preview_name=preview_filename,
        )

        timeout_sec = get_file_confirm_auto_timeout_sec() if default_save_path else 0.0
        confirm_keyboard = _build_file_confirm_keyboard(
            confirm_id,
            default_save_path or "",
            timeout_sec=timeout_sec,
        )

        if default_save_path:
            path_hint_html = (
                f"📁 默认文件夹：<code>{html.escape(str(default_save_path))}/"
                f"{html.escape(str(custom_folder_name))}</code>"
            )
            timeout_line = (
                f"⏱ 若 {max(1, int(round(timeout_sec)))} 秒内未操作，将自动下载至默认文件夹（可点击下方按钮取消倒计时）。\n"
                if timeout_sec > 0
                else ""
            )
        else:
            path_hint_html = f"📁 预计保存子目录：<code>选择的分类/{html.escape(str(custom_folder_name))}</code>"
            timeout_line = ""

        footer_html = f"{timeout_line}请查阅上方匹配清单 TXT，确认无误后点击下方按钮开始下载："
        caption_html, base_caption_html = _build_archive_preview_caption_html(
            file_name=file_name,
            link_count=link_count,
            archive_result=archive_result,
            path_hint_html=path_hint_html,
            quota_info_text=quota_info_text,
            quota_warning=quota_warning,
            footer_html=footer_html,
        )
        pending_entry = _get_pending_file_confirmations()[confirm_id]
        pending_entry["base_caption"] = base_caption_html
        pending_entry["caption_parse_mode"] = "html"

        preview_path = os.path.join(temp_root, f"{confirm_id}_preview.txt")
        sent_preview = None
        try:
            with open(preview_path, "w", encoding="utf-8") as f:
                f.write("\n".join(item["link"] for item in valid_links) + "\n")
            with open(preview_path, "rb") as f:
                sent_preview = await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=preview_filename,
                    caption=caption_html,
                    parse_mode="html",
                    reply_markup=confirm_keyboard,
                    reply_parameters=ReplyParameters(
                        message_id=update.message.message_id,
                        allow_sending_without_reply=True,
                    ),
                )
        finally:
            if os.path.exists(preview_path):
                try:
                    os.remove(preview_path)
                except Exception:
                    pass

        if default_save_path and timeout_sec > 0:
            preview_msg_id = getattr(sent_preview, "message_id", None)
            _schedule_confirm_auto_download(context.bot, context, confirm_id, preview_msg_id, timeout_sec)

        from app.handlers.menu_handler import schedule_bottom_panel_refresh
        schedule_bottom_panel_refresh(context.bot, chat_id)
        return

    archive_note_parts = [f"📦 压缩包解析：{fmt_upper}，扫描 {archive_result.parsed_file_count} 个文件"]
    if archive_result.unlocked_by_password:
        archive_note_parts.append(f"通过「{archive_result.password_source_hint or '自动猜密'}」解锁")
    if archive_result.skipped_non_text_count > 0:
        archive_note_parts.append(f"跳过 {archive_result.skipped_non_text_count} 个非文本文件")
    if archive_result.dedup_removed_count > 0:
        archive_note_parts.append(f"去重 {archive_result.dedup_removed_count} 条")
    archive_brief = "，".join(archive_note_parts)

    single_reactions = [(chat_id, update.message.message_id)]
    if last_save_path:
        auto_note = f"{archive_brief}\n🤖 已自动使用上次的保存路径，发送 /reset_save_path 可重新选择。"
        await finalize_download_submission(
            context,
            user_id,
            last_save_path,
            custom_folder_name,
            chat_id=chat_id,
            auto_note=auto_note,
            links=valid_links,
            reaction_targets=single_reactions,
        )
        return

    single_confirm_id = _register_pending_submission(
        user_id=user_id,
        chat_id=chat_id,
        links=valid_links,
        custom_folder_name=custom_folder_name,
        reaction_targets=single_reactions,
        file_name=file_name,
        doc_kind=doc_kind,
    )
    reply_markup = _build_category_selection_markup(single_confirm_id)
    folder_hint = f"\n📁 压缩包「{file_name}」提取到 1 个下载链接\n{archive_brief}"
    message_text = f"{folder_hint.lstrip()}{quota_info_text}{quota_warning}\n\n❓请选择要保存到哪个分类："
    await update.message.reply_text(text=message_text, reply_markup=reply_markup)


async def handle_txt_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理用户发送的链接文档与压缩包（支持 .txt/.csv/.html/.htm/.xlsx/.xls/.torrent 及 <100MB 压缩包）。"""
    if not update.message or not update.message.from_user or not update.effective_chat:
        return
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return

    document = update.message.document
    if not document:
        return

    if is_supported_archive_document(document):
        try:
            await _handle_archive_document(update, context, document)
        except Exception as e:
            file_name = getattr(document, "file_name", None) or "archive"
            safe_err = _redact_tg_error(e)
            init.logger.error(f"处理压缩包 {file_name} 失败: {safe_err}", exc_info=True)
            await set_message_reaction_safe(context.bot, update.effective_chat.id, update.message.message_id, REACTION_ERROR)
            await update.message.reply_text(f"❌ 处理压缩包时出错: {safe_err}")
        return

    if not is_supported_link_document(document):
        return

    file_name = document.file_name or "file.txt"
    mime_type = document.mime_type or ""
    chat_id = update.effective_chat.id

    try:
        try:
            file = await context.bot.get_file(document.file_id)
            file_content_bytes = await file.download_as_bytearray()
        except Exception as dl_err:
            if "file is too big" in str(dl_err).lower():
                await update.message.reply_text("⚠️ 文件体积超过 Telegram Bot API 单文件下载限制（20MB），请拆分后发送。")
                await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
                return
            raise

        try:
            parsed_pairs, first_non_link_line, doc_kind = await asyncio.to_thread(
                parse_document_links,
                file_name,
                bytes(file_content_bytes),
                mime_type=mime_type,
            )
        except UnicodeDecodeError:
            await update.message.reply_text("⚠️ 无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16），请检查文件格式！")
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
            return

        valid_links = [
            {"link": link, "type": _PARSER_KIND_TO_URL_TYPE.get(kind, DownloadUrlType.MAGNET)}
            for kind, link in parsed_pairs
        ]

        if not valid_links:
            await update.message.reply_text(f"⚠️ {doc_kind} 文件中未找到有效的磁力 / 种子 / ed2k / 迅雷下载链接！")
            await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
            return

        link_count = len(valid_links)
        init.logger.info(f"从 {doc_kind} 文件 {file_name} 中提取到 {link_count} 个有效链接")

        file_base_name, _ = get_document_base_and_ext(file_name)
        created_time_suffix = extract_txt_created_time_str(update.message)
        if doc_kind == "TXT" and first_non_link_line:
            base_folder_name = f"{file_base_name}{first_non_link_line}"
        else:
            base_folder_name = file_base_name
        custom_folder_name = sanitize_folder_name(f"{base_folder_name}_{created_time_suffix}")
        init.logger.info(f"{doc_kind} 文件提取的自定义文件夹名: {custom_folder_name}")

        user_id = update.effective_user.id
        last_save_path = get_user_last_save_path(user_id)
        default_save_path = get_default_save_path(user_id)
        quota_info_text, quota_warning = await asyncio.to_thread(_build_quota_summary_lines, link_count)

        if link_count > 1:
            preview_filename = build_preview_txt_filename(file_base_name, link_count, created_time_suffix)
            confirm_id = _register_pending_submission(
                user_id=user_id,
                chat_id=chat_id,
                links=valid_links,
                custom_folder_name=custom_folder_name,
                reaction_targets=[(chat_id, update.message.message_id)],
                file_name=file_name,
                doc_kind=doc_kind,
                preview_name=preview_filename,
            )

            timeout_sec = get_file_confirm_auto_timeout_sec() if default_save_path else 0.0
            confirm_keyboard = _build_file_confirm_keyboard(
                confirm_id,
                default_save_path or "",
                timeout_sec=timeout_sec,
            )

            if default_save_path:
                path_hint = f"\n📁 默认文件夹: {default_save_path}/{custom_folder_name}"
                timeout_hint = (
                    f"\n⏱ 若 {max(1, int(round(timeout_sec)))} 秒内未操作，将自动下载至默认文件夹（可点击下方按钮取消倒计时）。"
                    if timeout_sec > 0
                    else ""
                )
            else:
                path_hint = f"\n📁 预计保存子目录: 选择的分类/{custom_folder_name}"
                timeout_hint = ""

            base_caption_body = (
                f"📄 已从 {doc_kind} 文件「{file_name}」检测到 {link_count} 个可下载链接"
                f"{path_hint}{quota_info_text}{quota_warning}"
            )
            _get_pending_file_confirmations()[confirm_id]["base_caption"] = base_caption_body

            caption = (
                f"{base_caption_body}{timeout_hint}\n\n"
                "请查阅上方匹配清单 TXT，确认无误后点击下方按钮开始添加下载任务："
            )[:1024]

            temp_dir = getattr(init, "TEMP", None) or "/tmp"
            os.makedirs(temp_dir, exist_ok=True)
            preview_path = os.path.join(temp_dir, f"{confirm_id}_preview.txt")
            sent_preview = None
            try:
                with open(preview_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(item["link"] for item in valid_links) + "\n")
                with open(preview_path, "rb") as f:
                    sent_preview = await context.bot.send_document(
                        chat_id=chat_id,
                        document=f,
                        filename=preview_filename,
                        caption=caption,
                        reply_markup=confirm_keyboard,
                        reply_parameters=ReplyParameters(
                            message_id=update.message.message_id,
                            allow_sending_without_reply=True,
                        ),
                    )
            finally:
                if os.path.exists(preview_path):
                    try:
                        os.remove(preview_path)
                    except Exception:
                        pass

            if default_save_path and timeout_sec > 0:
                preview_msg_id = getattr(sent_preview, "message_id", None)
                _schedule_confirm_auto_download(context.bot, context, confirm_id, preview_msg_id, timeout_sec)

            from app.handlers.menu_handler import schedule_bottom_panel_refresh
            schedule_bottom_panel_refresh(context.bot, chat_id)
            return

        single_reactions = [(chat_id, update.message.message_id)]
        if last_save_path:
            auto_note = "🤖 已自动使用上次的保存路径，发送 /reset_save_path 可重新选择。"
            await finalize_download_submission(
                context,
                user_id,
                last_save_path,
                custom_folder_name,
                chat_id=chat_id,
                auto_note=auto_note,
                links=valid_links,
                reaction_targets=single_reactions,
            )
            return

        single_confirm_id = _register_pending_submission(
            user_id=user_id,
            chat_id=chat_id,
            links=valid_links,
            custom_folder_name=custom_folder_name,
            reaction_targets=single_reactions,
            file_name=file_name,
            doc_kind=doc_kind,
        )
        reply_markup = _build_category_selection_markup(single_confirm_id)
        folder_hint = f"\n📁 文件「{file_name}」将下载至: 选择的文件夹"
        message_text = f"📄 从 {doc_kind} 文件检测到 {link_count} 个下载链接{folder_hint}{quota_info_text}{quota_warning}\n\n❓请选择要保存到哪个分类："
        await update.message.reply_text(text=message_text, reply_markup=reply_markup)

    except Exception as e:
        safe_err = _redact_tg_error(e)
        init.logger.error(f"处理文档 {file_name} 失败: {safe_err}", exc_info=True)
        await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
        await update.message.reply_text(f"❌ 处理文件时出错: {safe_err}")


async def handle_retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理重试任务的回调"""
    query = update.callback_query
    if not query:
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return

    try:
        task_id = (query.data or "").replace("retry_", "")
        pending_tasks = _get_pending_tasks()
        if task_id in pending_tasks:
            task_data = pending_tasks[task_id]
            owner_id = task_data.get("user_id") if isinstance(task_data, dict) else None
            if owner_id is not None and owner_id != user_id:
                await query.answer("⚠️ 该任务属于其他用户，您无权操作。", show_alert=True)
                return
            await query.answer()
            await asyncio.to_thread(
                save_failed_download_to_db,
                task_data["resource_name"],
                task_data["link"],
                task_data["selected_path"],
            )
            await query.edit_message_text("✅ 已将失败任务添加到重试列表，系统将自动重试！")
            pending_tasks.pop(task_id, None)
        else:
            await query.answer()
            await query.edit_message_text("❌ 任务数据已过期")
    except Exception as e:
        init.logger.error(f"处理重试回调失败: {e}")
        await query.edit_message_text("❌ 添加到重试列表失败，请稍后再试")


async def handle_download_failure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理下载失败时的用户选择"""
    query = update.callback_query
    if not query:
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return
    await query.answer()
    if query.data == "cancel_download":
        await query.edit_message_text("✅ 已取消，可尝试更换磁力重试！")


async def handle_manual_rename_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理手动重命名的回调"""
    query = update.callback_query
    if not query:
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return

    try:
        task_id = (query.data or "").replace("rename_", "")
        pending_tasks = _get_pending_tasks()
        if task_id in pending_tasks:
            task_data = pending_tasks[task_id]
            owner_id = task_data.get("user_id") if isinstance(task_data, dict) else None
            if owner_id is not None and owner_id != user_id:
                await query.answer("⚠️ 该任务属于其他用户，您无权操作。", show_alert=True)
                return
            await query.answer()
            context.user_data["rename_data"] = task_data
            await query.edit_message_text(
                f"<code>{html.escape(str(task_data['resource_name']))}</code>\n\n"
                "📝 请直接回复TMDB标准名称进行重命名：\n(点击资源名称自动复制)",
                parse_mode="HTML",
            )
            pending_tasks.pop(task_id, None)
        else:
            await query.answer()
            await query.edit_message_text("❌ 任务数据已过期，请重新下载")
    except Exception as e:
        init.logger.error(f"处理手动重命名回调失败: {e}")
        await query.edit_message_text("❌ 处理失败，请稍后再试")


async def handle_manual_rename(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理手动重命名（阻塞 I/O 全程放线程池，已彻底移除 Aria2 推送逻辑）。"""
    if not update.message or not update.message.text or not update.effective_chat:
        return
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        return

    rename_data = context.user_data.get("rename_data")
    if not rename_data:
        return

    try:
        new_resource_name = sanitize_folder_name(update.message.text.strip())
        if not new_resource_name:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⚠️ 名称不能为空或全为非法字符，请重新输入。",
            )
            return

        old_resource_name = rename_data["resource_name"]
        selected_path = rename_data["selected_path"]
        download_url = rename_data["link"]
        add2retry = rename_data["add2retry"]

        if add2retry:
            await asyncio.to_thread(
                save_failed_download_to_db,
                new_resource_name,
                download_url,
                selected_path,
            )
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="✅ 已将失败任务添加到重试列表，系统将自动重试！",
            )
            context.user_data.pop("rename_data", None)
            return

        if init.openapi_115 is None:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="❌ 115 客户端尚未初始化，请先完成 /auth 授权。",
            )
            context.user_data.pop("rename_data", None)
            return

        final_path = rename_data["final_path"]
        await asyncio.to_thread(init.openapi_115.rename, final_path, new_resource_name)

        new_final_path = f"{selected_path}/{new_resource_name}"
        file_list = await asyncio.to_thread(init.openapi_115.get_files_from_dir, new_final_path)
        await asyncio.to_thread(_dh_attr("create_strm_file", create_strm_file), new_final_path, file_list)

        cover_url = await asyncio.to_thread(get_movie_cover, new_resource_name)
        is_noticed = await asyncio.to_thread(_dh_attr("notice_emby_scan_library", notice_emby_scan_library))

        safe_name_html = html.escape(new_resource_name)
        if is_noticed:
            message = f"✅ 重命名成功：<code>{safe_name_html}</code>\n\n<b>👻 已通知Emby扫库，请稍后确认！</b>"
        else:
            message = f"✅ 重命名成功：<code>{safe_name_html}</code>\n\n<b>⚠️ 未能通知Emby，请先配置'EMBY API KEY'！</b>"

        if cover_url:
            try:
                init.logger.info(f"cover_url: {cover_url}")
                await context.bot.send_photo(
                    chat_id=update.effective_chat.id,
                    photo=cover_url,
                    caption=message,
                    parse_mode="HTML",
                )
            except TelegramError as e:
                init.logger.warn(f"Telegram API error: {e}")
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=message,
                    parse_mode="HTML",
                )
            except Exception as e:
                init.logger.warn(f"Unexpected error: {e}")
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=message,
                    parse_mode="HTML",
                )
        else:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=message,
                parse_mode="HTML",
            )

        context.user_data.pop("rename_data", None)
        init.logger.info(f"重命名操作完成：{old_resource_name} -> {new_resource_name}")
        await set_message_reaction_safe(context.bot, update.effective_chat.id, update.message.message_id, REACTION_DONE)
    except Exception as e:
        safe_err = _redact_tg_error(e)
        init.logger.error(f"重命名处理失败: {safe_err}")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"❌ 重命名失败: {safe_err}",
        )
        await set_message_reaction_safe(context.bot, update.effective_chat.id, update.message.message_id, REACTION_ERROR)
        context.user_data.pop("rename_data", None)
