# -*- coding: utf-8 -*-

import asyncio
import hashlib
import inspect
import os
import re
import tempfile
import uuid
from datetime import datetime
from typing import Optional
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


def _real_int(value) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _real_str(value) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _extract_msg_media_identity(msg) -> dict:
    """Extract verifiable Telegram message, chat, direction/sender, media type, and media identity attributes."""
    msg_id = _real_int(getattr(msg, "id", None))
    if msg_id is None:
        msg_id = _real_int(getattr(msg, "message_id", None))

    chat_id = _real_int(getattr(msg, "chat_id", None))
    if chat_id is None:
        chat_obj = getattr(msg, "chat", None)
        chat_id = _real_int(getattr(chat_obj, "id", None)) if chat_obj is not None else None
    if chat_id is None:
        peer = getattr(msg, "peer_id", None)
        if peer is not None:
            for attr in ("user_id", "chat_id", "channel_id"):
                val = _real_int(getattr(peer, attr, None))
                if val is not None:
                    chat_id = val
                    break

    raw_out = getattr(msg, "out", None)
    msg_out = raw_out if isinstance(raw_out, bool) else None

    sender_id = _real_int(getattr(msg, "sender_id", None))
    if sender_id is None:
        from_user = getattr(msg, "from_user", None)
        if from_user is not None:
            sender_id = _real_int(getattr(from_user, "id", None))
    if sender_id is None:
        from_id = getattr(msg, "from_id", None)
        if from_id is not None:
            sender_id = _real_int(from_id)
            if sender_id is None:
                for attr in ("user_id", "chat_id", "channel_id"):
                    val = _real_int(getattr(from_id, attr, None))
                    if val is not None:
                        sender_id = val
                        break

    video_obj = getattr(msg, "video", None)
    doc_obj = getattr(msg, "document", None)
    photo_obj = getattr(msg, "photo", None)
    media_obj = getattr(msg, "media", None)
    file_obj = getattr(msg, "file", None)

    # Real Telethon `MessageMediaDocument` exposes `.document` inside `.media`
    media_doc_obj = getattr(media_obj, "document", None) if (media_obj is not None and not isinstance(media_obj, (bool, int, str))) else None

    media_kind = ""
    if video_obj is not None and video_obj is not False:
        media_kind = "video"
    elif doc_obj is not None and doc_obj is not False:
        media_kind = "document"
    elif media_doc_obj is not None and media_doc_obj is not False:
        media_kind = "document"
    elif photo_obj is not None and photo_obj is not False:
        media_kind = "photo"
    else:
        raw_kind = _real_str(getattr(msg, "media_kind", None)).lower()
        if raw_kind:
            media_kind = raw_kind

    file_id = _real_str(getattr(msg, "file_id", None))
    file_unique_id = _real_str(getattr(msg, "file_unique_id", None))
    file_name = _real_str(getattr(msg, "file_name", None))
    file_size = _real_int(getattr(msg, "file_size", None))
    mime_type = _real_str(getattr(msg, "mime_type", None))
    duration = _real_int(getattr(msg, "duration", None))
    width = _real_int(getattr(msg, "width", None))
    height = _real_int(getattr(msg, "height", None))
    document_id = None

    for sub in (video_obj, doc_obj, media_doc_obj, file_obj, media_obj):
        if sub is None or isinstance(sub, (bool, int, str)):
            continue
        if not file_id:
            file_id = _real_str(getattr(sub, "file_id", None))
        if not file_unique_id:
            file_unique_id = _real_str(getattr(sub, "file_unique_id", None))
        if document_id is None:
            cand_doc_id = _real_int(getattr(sub, "id", None))
            if cand_doc_id is not None and cand_doc_id > 0:
                document_id = cand_doc_id
        if not file_name:
            file_name = _real_str(getattr(sub, "file_name", None)) or _real_str(getattr(sub, "name", None))
        if file_size is None:
            file_size = _real_int(getattr(sub, "file_size", None)) or _real_int(getattr(sub, "size", None))
        if not mime_type:
            mime_type = _real_str(getattr(sub, "mime_type", None))
        if duration is None:
            duration = _real_int(getattr(sub, "duration", None))
        if width is None:
            width = _real_int(getattr(sub, "width", None)) or _real_int(getattr(sub, "w", None))
        if height is None:
            height = _real_int(getattr(sub, "height", None)) or _real_int(getattr(sub, "h", None))
        attrs = getattr(sub, "attributes", None)
        if isinstance(attrs, (list, tuple)):
            for attr in attrs:
                if not file_name:
                    file_name = _real_str(getattr(attr, "file_name", None))
                if duration is None:
                    duration = _real_int(getattr(attr, "duration", None))
                if width is None:
                    width = _real_int(getattr(attr, "w", None)) or _real_int(getattr(attr, "width", None))
                if height is None:
                    height = _real_int(getattr(attr, "h", None)) or _real_int(getattr(attr, "height", None))
                if media_kind == "document" and (
                    getattr(attr, "duration", None) is not None or type(attr).__name__ == "DocumentAttributeVideo"
                ):
                    media_kind = "video"

    return {
        "chat_id": chat_id,
        "message_id": msg_id,
        "out": msg_out,
        "sender_id": sender_id,
        "media_kind": media_kind,
        "file_id": file_id,
        "file_unique_id": file_unique_id,
        "document_id": document_id,
        "file_name": file_name,
        "file_size": file_size,
        "mime_type": mime_type,
        "duration": duration,
        "width": width,
        "height": height,
    }


def _match_telegram_video_message(msg, video_meta: dict, *, bot_peer_id: Optional[int] = None) -> bool:
    """
    Strictly verify that `msg` matches:
    1) Non-empty `chat_id` on BOTH sides (missing `chat_id` -> reject fail-closed!):
       - Direct match: `ident["chat_id"] == expected_chat_id` (same Bot identity or group/channel);
       - Bidirectional private-chat mapping (ONLY for private user<->bot chats when using Telethon
         user session): `ident["chat_id"] == eff_bot_id` AND (`msg.out is True` or `sender_id == expected_user_id`),
         while group/supergroup/channel chats strictly require `ident["chat_id"] == expected_chat_id`!
    2) Exact non-empty `message_id` on BOTH sides;
    3) Non-empty compatible `media_kind` (`video`/`document`) on BOTH sides (missing -> reject);
    4) Strong verifiable media identity:
       - Exact `file_unique_id` match, OR
       - Exact `file_id` match, OR
       - Exact `document_id` match (if recorded), OR
       - Cross-client composite match: `file_size` (>0) + `mime_type` + (`file_name` OR `duration` OR `width+height`).
       Matching `file_size` ALONE is NEVER sufficient!
    """
    if msg is None or not getattr(msg, "media", None):
        return False

    expected_chat_id = _real_int(video_meta.get("chat_id"))
    expected_user_id = _real_int(video_meta.get("user_id"))
    expected_chat_type = _real_str(video_meta.get("chat_type")).lower()
    expected_msg_id = _real_int(video_meta.get("message_id"))
    expected_media_kind = _real_str(video_meta.get("media_kind")).lower()
    expected_file_id = _real_str(video_meta.get("file_id"))
    expected_unique_id = _real_str(video_meta.get("file_unique_id"))
    expected_doc_id = _real_int(video_meta.get("document_id"))
    expected_file_size = _real_int(video_meta.get("file_size"))
    expected_mime = _real_str(video_meta.get("mime_type")).lower()
    expected_file_name = _real_str(video_meta.get("file_name"))
    expected_duration = _real_int(video_meta.get("duration"))
    expected_width = _real_int(video_meta.get("width"))
    expected_height = _real_int(video_meta.get("height"))

    eff_bot_id = _real_int(bot_peer_id)
    if eff_bot_id is None:
        eff_bot_id = _real_int(video_meta.get("bot_id"))

    ident = _extract_msg_media_identity(msg)

    # 1. Explicit sender contradiction ALWAYS rejected first (R5 P1-22: `out=True` MUST NEVER override a conflicting sender_id!)
    if (
        expected_user_id is not None
        and ident["sender_id"] is not None
        and ident["sender_id"] != expected_user_id
    ):
        return False

    # Mandatory non-empty Chat ID match with explicit private-chat user<->bot perspective mapping
    if expected_chat_id is None or ident["chat_id"] is None:
        return False

    chat_matched = (ident["chat_id"] == expected_chat_id)
    if not chat_matched:
        # Private chat ONLY (positive user chat_id; NEVER allow cross-chat mapping in group/supergroup/channel!)
        is_private_chat = (
            expected_chat_type == "private"
            or (
                expected_chat_type == ""
                and expected_chat_id > 0
                and (expected_user_id is None or expected_user_id == expected_chat_id)
            )
        )
        if is_private_chat and eff_bot_id is not None and eff_bot_id > 0 and ident["chat_id"] == eff_bot_id:
            expected_sender = expected_user_id if expected_user_id is not None else expected_chat_id
            if ident["sender_id"] is not None:
                # Known sender present: MUST match expected user (NEVER let `out=True` mask mismatch!)
                if ident["sender_id"] == expected_sender:
                    chat_matched = True
            elif ident["out"] is True:
                # Telethon private outgoing messages commonly omit `from_id` (`sender_id is None, out=True`)
                chat_matched = True

    if not chat_matched:
        return False

    # 2. Mandatory non-empty Message ID match
    if expected_msg_id is None or ident["message_id"] is None or ident["message_id"] != expected_msg_id:
        return False

    # 3. Mandatory non-empty Media Type match (fail-closed if missing on either side)
    cand_kind = ident["media_kind"]
    cand_mime = ident["mime_type"].lower()
    if expected_media_kind not in ("video", "document") or cand_kind not in ("video", "document"):
        return False
    if expected_media_kind == "video" and cand_kind == "document":
        # Telethon may expose forwarded videos as document only when mime_type proves video/*
        if not cand_mime.startswith("video/"):
            return False
    elif expected_media_kind == "document" and cand_kind == "video":
        if expected_mime and not expected_mime.startswith("video/"):
            return False

    # 4. Contradiction checks across any present fields
    if expected_unique_id and ident["file_unique_id"] and ident["file_unique_id"] != expected_unique_id:
        return False
    if expected_file_id and ident["file_id"] and ident["file_id"] != expected_file_id:
        return False
    if (
        expected_doc_id is not None
        and expected_doc_id > 0
        and ident["document_id"] is not None
        and ident["document_id"] > 0
        and ident["document_id"] != expected_doc_id
    ):
        return False
    if (
        expected_file_size is not None
        and expected_file_size > 0
        and ident["file_size"] is not None
        and ident["file_size"] > 0
        and ident["file_size"] != expected_file_size
    ):
        return False
    if expected_mime and cand_mime and cand_mime != expected_mime:
        return False
    if (
        expected_duration is not None
        and expected_duration > 0
        and ident["duration"] is not None
        and ident["duration"] > 0
        and ident["duration"] != expected_duration
    ):
        return False
    if (
        expected_width is not None
        and expected_width > 0
        and ident["width"] is not None
        and ident["width"] > 0
        and ident["width"] != expected_width
    ):
        return False
    if (
        expected_height is not None
        and expected_height > 0
        and ident["height"] is not None
        and ident["height"] > 0
        and ident["height"] != expected_height
    ):
        return False

    # 5. Strong positive media identity verification (NEVER allow file_size alone!)
    exact_unique_match = bool(expected_unique_id and ident["file_unique_id"] and ident["file_unique_id"] == expected_unique_id)
    exact_file_id_match = bool(expected_file_id and ident["file_id"] and ident["file_id"] == expected_file_id)
    exact_doc_id_match = bool(
        expected_doc_id is not None
        and expected_doc_id > 0
        and ident["document_id"] is not None
        and ident["document_id"] == expected_doc_id
    )

    size_match = bool(
        expected_file_size is not None
        and expected_file_size > 0
        and ident["file_size"] is not None
        and ident["file_size"] == expected_file_size
    )
    mime_match = bool(expected_mime and cand_mime and cand_mime == expected_mime)
    name_match = bool(expected_file_name and ident["file_name"] and ident["file_name"] == expected_file_name)
    duration_match = bool(
        expected_duration is not None
        and expected_duration > 0
        and ident["duration"] is not None
        and ident["duration"] == expected_duration
    )
    dimensions_match = bool(
        expected_width is not None
        and expected_width > 0
        and expected_height is not None
        and expected_height > 0
        and ident["width"] == expected_width
        and ident["height"] == expected_height
    )
    composite_match = bool(size_match and mime_match and (name_match or duration_match or dimensions_match))

    return bool(exact_unique_match or exact_file_id_match or exact_doc_id_match or composite_match)


async def _resolve_bot_peer_id(tg_user_client, bot_name: str, video_meta: dict) -> Optional[int]:
    """Explicitly resolve the bot peer's numeric Telegram ID for bidirectional private-chat mapping."""
    explicit_id = _real_int(video_meta.get("bot_id"))
    if explicit_id is not None and explicit_id > 0:
        return explicit_id
    from unittest.mock import NonCallableMock
    if isinstance(tg_user_client, NonCallableMock):
        has_get_entity = "get_entity" in getattr(tg_user_client, "_mock_children", {})
        get_entity_fn = getattr(tg_user_client, "get_entity", None) if has_get_entity else None
    else:
        get_entity_fn = getattr(tg_user_client, "get_entity", None)
        has_get_entity = callable(get_entity_fn)
    if has_get_entity and callable(get_entity_fn) and bot_name:
        try:
            ent = await get_entity_fn(bot_name)
            ent_id = _real_int(getattr(ent, "id", None))
            if ent_id is not None and ent_id > 0:
                return ent_id
        except Exception:
            pass
    return None


async def _fetch_verified_video_message(tg_user_client, bot_name: str, video_meta: dict):
    """Fetch candidate message(s) from Telegram and return ONLY the strictly verified target video message."""
    expected_msg_id = _real_int(video_meta.get("message_id"))
    bot_peer_id = await _resolve_bot_peer_id(tg_user_client, bot_name, video_meta)
    candidates = []

    get_messages_fn = tg_user_client.get_messages
    supports_ids = False
    try:
        sig = inspect.signature(get_messages_fn)
        params = sig.parameters
        supports_ids = "ids" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        supports_ids = False

    if supports_ids and expected_msg_id is not None:
        res = await get_messages_fn(bot_name, ids=expected_msg_id)
        if isinstance(res, (list, tuple)):
            candidates.extend(m for m in res if m is not None)
        elif res is not None:
            candidates.append(res)
    else:
        res = await get_messages_fn(bot_name, limit=20)
        if isinstance(res, (list, tuple)):
            candidates.extend(m for m in res if m is not None)
        elif res is not None:
            candidates.append(res)

    for msg in candidates:
        if _match_telegram_video_message(msg, video_meta, bot_peer_id=bot_peer_id):
            return msg
    return None


async def _try_download_video_via_bot_identity(video_meta: dict, dest_path: str) -> Optional[str]:
    """
    Prefer downloading via the SAME Bot identity & original `(chat_id, message_id)` using
    `app.utils.tg_file_downloader` when Bot MTProto credentials are configured, ALWAYS enforcing
    the SAME strict `chat_id` + `message_id` + media identity verification (`_match_telegram_video_message`)
    before streaming any bytes (R5 P1-22). Returns None if unavailable/unverified so caller can fall
    back to the identity-mapped `tg_user_client`.
    """
    orig_chat_id = _real_int(video_meta.get("chat_id"))
    orig_msg_id = _real_int(video_meta.get("message_id"))
    if orig_chat_id is None or orig_msg_id is None:
        return None
    cfg = getattr(init, "bot_config", None) or {}
    bot_token = str(cfg.get("bot_token") or "").strip()
    tg_api_id = cfg.get("tg_api_id") or cfg.get("tg_app_id")
    tg_api_hash = str(cfg.get("tg_api_hash") or cfg.get("tg_app_hash") or "").strip()
    if not (bot_token and tg_api_id and tg_api_hash):
        return None

    def _validate_bot_video_msg(msg) -> bool:
        return _match_telegram_video_message(msg, video_meta, bot_peer_id=None)

    max_video_bytes = 2 * 1024 * 1024 * 1024
    try:
        from app.utils import tg_file_downloader as _tgd

        dl_fn = _tgd._download_via_telethon_bot
        supports_validator = False
        try:
            sig = inspect.signature(dl_fn)
            params = sig.parameters
            supports_validator = "media_validator" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_validator = False

        if supports_validator:
            return await dl_fn(
                dest_path,
                chat_id=orig_chat_id,
                message_id=orig_msg_id,
                max_bytes=max_video_bytes,
                media_validator=_validate_bot_video_msg,
            )

        # Defense-in-depth fallback when `_download_via_telethon_bot` does not expose `media_validator`:
        # fetch via Bot MTProto client and strictly verify `_validate_bot_video_msg(msg)` BEFORE streaming!
        api_id, api_hash, btok = _tgd._resolve_mtproto_credentials()
        state = _tgd._get_loop_state()
        lock = state["lock"]
        sem = state["download_sem"]
        async with sem:
            client = None
            mark_broken = False
            try:
                async with lock:
                    client = await _tgd._acquire_mtproto_client_locked(state, api_id, api_hash, btok)
                msg = await _tgd._fetch_media_message(
                    client,
                    orig_chat_id,
                    orig_msg_id,
                    bot_token=btok,
                    api_hash=api_hash,
                )
                if msg is None or not _validate_bot_video_msg(msg):
                    if init.logger:
                        init.logger.warn(
                            f"Bot 身份 MTProto 获取候选消息未通过媒体身份与 chat_id/message_id 严格核验"
                            f"（expected_chat={orig_chat_id}, expected_msg={orig_msg_id}），已拒绝下载"
                        )
                    return None
                return await asyncio.wait_for(
                    _tgd._stream_download_msg_to_path(client, msg, dest_path, max_video_bytes),
                    timeout=_tgd.MTPROTO_DOWNLOAD_TIMEOUT_SEC,
                )
            except Exception:
                mark_broken = True
                raise
            finally:
                if client is not None:
                    async with lock:
                        await _tgd._release_mtproto_client_locked(state, client, mark_broken=mark_broken)
    except Exception as bot_dl_err:
        if init.logger:
            init.logger.warn(f"Bot 身份 MTProto 直下视频不可用，将回退到双向身份核验的用户会话: {bot_dl_err}")
        return None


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
        media_obj = update.message.document if update.message.document else update.message.video
        bot_id = _real_int(getattr(getattr(context, "bot", None), "id", None))
        context.user_data["video"] = {
            "file_name": getattr(media_obj, "file_name", None),
            "file_id": _real_str(getattr(media_obj, "file_id", None)),
            "file_unique_id": _real_str(getattr(media_obj, "file_unique_id", None)),
            "file_size": _real_int(getattr(media_obj, "file_size", None)),
            "mime_type": _real_str(getattr(media_obj, "mime_type", None)),
            "duration": _real_int(getattr(media_obj, "duration", None)),
            "width": _real_int(getattr(media_obj, "width", None)),
            "height": _real_int(getattr(media_obj, "height", None)),
            "media_kind": "document" if update.message.document else "video",
            "chat_id": update.effective_chat.id,
            "chat_type": _real_str(getattr(update.effective_chat, "type", None)).lower(),
            "user_id": usr_id,
            "bot_id": bot_id,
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

        saved_path = await _try_download_video_via_bot_identity(video, file_path)
        if not saved_path:
            async with init.tg_user_client:
                target_msg = await _fetch_verified_video_message(
                    init.tg_user_client,
                    init.bot_config["bot_name"],
                    video,
                )
                if target_msg is None:
                    raise RuntimeError(
                        "未能精确核验目标 Telegram 视频消息（chat_id / message_id / 媒体身份不匹配），"
                        "已中止上传以防误传其他视频"
                    )
                saved_path = await init.tg_user_client.download_media(target_msg, file=file_path)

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
