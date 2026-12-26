# -*- coding: utf-8 -*-

import asyncio
import hashlib
import os
import re
import tempfile
import uuid
from datetime import datetime
from warnings import filterwarnings

from telegram import InlineKeyboardMarkup, ReplyParameters, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

import init
from app.core.open_115 import RateLimitAPIError
from app.utils.reaction import REACTION_DONE, REACTION_ERROR, set_message_reaction_safe
from app.utils.task_tracker import finish_task, register_task, update_task, update_task_item
from app.utils.tg_ui import BTN_DANGER, styled_button

filterwarnings(action="ignore", message=r".*CallbackQueryHandler", category=PTBUserWarning)


SELECT_MAIN_CATEGORY_VIDEO, SELECT_SUB_CATEGORY_VIDEO = range(20, 22)

_FILE_SHA1_CHUNK_SIZE = 1024 * 1024  # 1MB streaming chunks


def _sanitize_video_filename(raw_name: object) -> str:
    """Extract safe basename and strip illegal filesystem characters."""
    base = os.path.basename(str(raw_name or "").strip())
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", base).strip(" .")
    if not cleaned:
        return datetime.now().strftime("%Y%m%d%H%M%S") + ".mp4"
    return cleaned


def _build_video_main_keyboard() -> InlineKeyboardMarkup:
    categories = (init.bot_config or {}).get("category_folder") or []
    keyboard = [
        [styled_button(f"📁 {category['display_name']}", callback_data=f"video:cat:{idx}")]
        for idx, category in enumerate(categories)
    ]
    keyboard.append([styled_button("退出", style=BTN_DANGER, callback_data="video:quit")])
    return InlineKeyboardMarkup(keyboard)


def _build_video_sub_keyboard(cat_idx: int, sub_categories: list) -> InlineKeyboardMarkup:
    keyboard = [
        [styled_button(f"📁 {category['name']}", callback_data=f"video:sub:{cat_idx}:{sub_idx}")]
        for sub_idx, category in enumerate(sub_categories)
    ]
    keyboard.append([
        styled_button("返回", callback_data="video:return"),
        styled_button("退出", style=BTN_DANGER, callback_data="video:quit"),
    ])
    return InlineKeyboardMarkup(keyboard)


async def save_video2115(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user or not update.effective_chat:
        return ConversationHandler.END
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return ConversationHandler.END

    if not init.tg_user_client:
        await update.message.reply_text("⚠️ 如需使用此功能，请先配置[bot_name],[tg_app_id]和[tg_app_hash]！")
        return ConversationHandler.END

    if update.message and update.message.video:
        context.user_data["video"] = {
            "file_name": (
                update.message.document.file_name
                if update.message.document
                else (update.message.video.file_name if update.message.video else None)
            ),
            "chat_id": update.effective_chat.id,
            "message_id": update.message.message_id,
        }
        reply_markup = _build_video_main_keyboard()
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❓请选择要保存到哪个分类：",
            reply_markup=reply_markup,
        )
        return SELECT_MAIN_CATEGORY_VIDEO
    return ConversationHandler.END


async def select_main_category_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""

    if data == "video:quit":
        return await quit_conversation(update, context)

    if data == "video:return":
        reply_markup = _build_video_main_keyboard()
        try:
            await query.edit_message_text("❓请选择要保存到哪个分类：", reply_markup=reply_markup)
        except Exception:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="❓请选择要保存到哪个分类：",
                reply_markup=reply_markup,
            )
        return SELECT_MAIN_CATEGORY_VIDEO

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "video" or parts[1] != "cat" or not parts[2].isdigit():
        await query.edit_message_text("❌ 分类按钮已失效，请重新转发视频。")
        return ConversationHandler.END

    cat_idx = int(parts[2])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新转发视频。")
        return ConversationHandler.END

    category = categories[cat_idx]
    context.user_data["selected_main_category"] = category.get("name", "")
    sub_categories = category.get("path_map") or []
    if not sub_categories:
        await query.edit_message_text("❌ 该分类下未配置保存目录。")
        return ConversationHandler.END

    reply_markup = _build_video_sub_keyboard(cat_idx, sub_categories)
    await query.edit_message_text("❓请选择分类保存目录：", reply_markup=reply_markup)
    return SELECT_SUB_CATEGORY_VIDEO


async def select_sub_category_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "video:return":
        return await select_main_category_video(update, context)
    if data == "video:quit":
        return await quit_conversation(update, context)

    parts = data.split(":")
    if (
        len(parts) != 4
        or parts[0] != "video"
        or parts[1] != "sub"
        or not parts[2].isdigit()
        or not parts[3].isdigit()
    ):
        await query.edit_message_text("❌ 目录按钮已失效，请重新转发视频。")
        return ConversationHandler.END

    cat_idx, sub_idx = int(parts[2]), int(parts[3])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新转发视频。")
        return ConversationHandler.END
    sub_categories = categories[cat_idx].get("path_map") or []
    if not (0 <= sub_idx < len(sub_categories)):
        await query.edit_message_text("❌ 子目录配置已变更，请重新转发视频。")
        return ConversationHandler.END

    selected_path = str(sub_categories[sub_idx].get("path") or "").strip()
    if not selected_path:
        await query.edit_message_text("❌ 保存目录配置无效。")
        return ConversationHandler.END

    if init.openapi_115 is None:
        await query.edit_message_text("❌ 115 客户端尚未初始化，请先完成 /auth 授权。")
        return ConversationHandler.END

    video = context.user_data.get("video")
    if not isinstance(video, dict):
        await query.edit_message_text("❌ 视频会话数据已过期，请重新转发视频。")
        return ConversationHandler.END

    file_name = _sanitize_video_filename(video.get("file_name"))
    orig_chat_id = video.get("chat_id")
    orig_msg_id = video.get("message_id")
    upload_task_id = f"upload_{uuid.uuid4().hex[:8]}"
    register_task(
        upload_task_id,
        task_type="upload",
        title=file_name,
        total=1,
        save_path=selected_path,
        user_id=user_id,
        stage="从Telegram下载视频",
        items=[{"index": 1, "name": file_name, "status": "running", "percent": 10}],
        chat_id=orig_chat_id or update.effective_chat.id,
        origin_message_id=orig_msg_id,
    )
    reply_params = (
        ReplyParameters(message_id=orig_msg_id, allow_sending_without_reply=True)
        if orig_msg_id
        else None
    )

    temp_root = getattr(init, "TEMP", None) or tempfile.gettempdir()
    os.makedirs(temp_root, exist_ok=True)
    tmp_dir = tempfile.TemporaryDirectory(dir=temp_root, prefix="tg_video_")
    file_path = os.path.join(tmp_dir.name, file_name)

    is_upload = False
    try:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"😼收到视频文件: [{file_name}] \n正在下载中...",
        )

        saved_path = None
        async with init.tg_user_client:
            msgs = await init.tg_user_client.get_messages(init.bot_config["bot_name"], limit=5)
            for msg in msgs:
                if msg.media:
                    saved_path = await init.tg_user_client.download_media(msg, file=file_path)
                    break

        if not saved_path or not os.path.isfile(saved_path):
            raise RuntimeError("未能从 Telegram 下载到视频文件")

        format_name = await asyncio.to_thread(detect_video_format, saved_path)
        new_file_path = saved_path
        if format_name != "unknown":
            stem, _ = os.path.splitext(saved_path)
            candidate_path = f"{stem}.{format_name}"
            if candidate_path != saved_path:
                os.rename(saved_path, candidate_path)
                new_file_path = candidate_path

        update_task(upload_task_id, stage="上传至115网盘")
        update_task_item(upload_task_id, 1, status="running", percent=60)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"✅ 视频文件[{os.path.basename(new_file_path)}]下载完成，正在上传至115...",
        )
        file_size = os.path.getsize(new_file_path)
        sha1_value = await asyncio.to_thread(file_sha1, new_file_path)
        is_upload, bingo = await asyncio.to_thread(
            init.openapi_115.upload_file,
            target=selected_path,
            file_name=file_name,
            file_size=file_size,
            fileid=sha1_value,
            file_path=new_file_path,
            request_times=1,
        )
        if is_upload:
            update_task_item(upload_task_id, 1, status="success", percent=100)
            if bingo:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"⚡ 视频 [{file_name}] 已秒传至 {selected_path}！",
                    reply_parameters=reply_params,
                )
            else:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"✅ 视频 [{file_name}] 已上传完成，保存路径：{selected_path}",
                    reply_parameters=reply_params,
                )
        else:
            update_task_item(upload_task_id, 1, status="failed", error="115上传失败")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"❌ 视频 [{file_name}] 上传失败！",
                reply_parameters=reply_params,
            )
    except RateLimitAPIError as e:
        init.logger.warn(f"视频上传触发 115 访问上限: {e}")
        update_task_item(upload_task_id, 1, status="failed", error=f"115限流(code:{e.code})")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"⚠️ 上传触发 115 访问上限：{e}",
            reply_parameters=reply_params,
        )
    except Exception as e:
        init.logger.error(f"视频上传处理失败: {e}", exc_info=True)
        update_task_item(upload_task_id, 1, status="failed", error=str(e)[:60])
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"❌ 上传异常：{e}",
            reply_parameters=reply_params,
        )
    finally:
        finish_task(
            upload_task_id,
            status="completed" if is_upload else "failed",
            note="上传完成" if is_upload else "上传失败",
        )
        if orig_chat_id and orig_msg_id:
            await set_message_reaction_safe(
                context.bot,
                orig_chat_id,
                orig_msg_id,
                REACTION_DONE if is_upload else REACTION_ERROR,
            )
        try:
            tmp_dir.cleanup()
        except Exception as cleanup_err:
            init.logger.warn(f"清理视频临时目录失败: {cleanup_err}")

    return ConversationHandler.END


async def quit_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        if update.callback_query:
            await update.callback_query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.edit_message_text(text="🚪用户退出本次会话")
    else:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="🚪用户退出本次会话")
    return ConversationHandler.END


def detect_video_format(file_path):
    video_signatures = {
        "mp4": [b"\x00\x00\x00\x18\x66\x74\x79\x70", b"\x00\x00\x00\x20\x66\x74\x79\x70"],
        "avi": [b"\x52\x49\x46\x46", b"\x41\x56\x49\x20"],
        "mkv": [b"\x1A\x45\xDF\xA3"],
        "flv": [b"\x46\x4C\x56"],
        "mov": [b"\x00\x00\x00\x14\x66\x74\x79\x70\x71\x74\x20\x20", b"\x6D\x6F\x6F\x76"],
        "wmv": [b"\x30\x26\xB2\x75\x8E\x66\xCF\x11"],
        "webm": [b"\x1A\x45\xDF\xA3"],
    }

    with open(file_path, "rb") as f:
        file_header = f.read(12)

    for format_name, signatures in video_signatures.items():
        if any(file_header.startswith(signature) for signature in signatures):
            return format_name
    return "unknown"


def file_sha1(file_path, chunk_size: int = _FILE_SHA1_CHUNK_SIZE) -> str:
    """Stream-hash file in 1MB chunks to avoid loading large videos into memory."""
    hasher = hashlib.sha1()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def register_video_handlers(application):
    video_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.VIDEO & filters.UpdateType.MESSAGE, save_video2115)],
        states={
            SELECT_MAIN_CATEGORY_VIDEO: [
                CallbackQueryHandler(select_main_category_video, pattern=r"^video:(cat:\d+|return|quit)$")
            ],
            SELECT_SUB_CATEGORY_VIDEO: [
                CallbackQueryHandler(select_sub_category_video, pattern=r"^video:(sub:\d+:\d+|return|quit)$")
            ],
        },
        fallbacks=[CommandHandler("q", quit_conversation)],
    )
    application.add_handler(video_handler)
    init.logger.info("✅ Video处理器已注册")
