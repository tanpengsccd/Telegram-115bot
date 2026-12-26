# -*- coding: utf-8 -*-

import asyncio
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import List, Set
from warnings import filterwarnings

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)
from telegram.warnings import PTBUserWarning

import init
from app.core.open_115 import RateLimitAPIError
from app.utils.tg_ui import BTN_DANGER, styled_button

filterwarnings(action="ignore", message=r".*CallbackQueryHandler", category=PTBUserWarning)


SELECT_MAIN_CATEGORY_SYNC, SELECT_SUB_CATEGORY_SYNC = range(30, 32)


def _normalize_configured_path(raw: object) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text != "/":
        text = text.rstrip("/")
    return text


def _get_allowed_sync_paths() -> Set[str]:
    allowed: Set[str] = set()
    for cat in (init.bot_config or {}).get("category_folder") or []:
        if not isinstance(cat, dict):
            continue
        for pm in cat.get("path_map") or []:
            if not isinstance(pm, dict):
                continue
            norm = _normalize_configured_path(pm.get("path"))
            if norm and norm != "/":
                allowed.add(norm)
    return allowed


def _build_sync_main_keyboard() -> InlineKeyboardMarkup:
    categories = (init.bot_config or {}).get("category_folder") or []
    keyboard = [
        [styled_button(f"📁 {category['display_name']}", callback_data=f"sync:cat:{idx}")]
        for idx, category in enumerate(categories)
    ]
    keyboard.append([styled_button("退出", style=BTN_DANGER, callback_data="sync:quit")])
    return InlineKeyboardMarkup(keyboard)


def _build_sync_sub_keyboard(cat_idx: int, sub_categories: list) -> InlineKeyboardMarkup:
    keyboard = [
        [styled_button(f"📁 {category['name']}", callback_data=f"sync:sub:{cat_idx}:{sub_idx}")]
        for sub_idx, category in enumerate(sub_categories)
    ]
    keyboard.append([
        styled_button("返回", callback_data="sync:return"),
        styled_button("退出", style=BTN_DANGER, callback_data="sync:quit"),
    ])
    return InlineKeyboardMarkup(keyboard)


def _resolve_safe_sync_target(selected_path: str, strm_root: Path, mount_root: Path):
    """Validate selected_path against whitelist and strm_root confinement."""
    norm_selected = _normalize_configured_path(selected_path)
    allowed_paths = _get_allowed_sync_paths()
    if not norm_selected or norm_selected not in allowed_paths:
        raise ValueError(f"目标同步目录不在允许配置白名单内: {selected_path}")

    rel_str = norm_selected.lstrip("/")
    rel_selected = Path(rel_str)
    if not rel_str or rel_selected.is_absolute() or ".." in rel_selected.parts:
        raise ValueError(f"非法的同步目录路径: {selected_path}")

    strm_root_resolved = strm_root.resolve()
    mount_root_resolved = mount_root.resolve()
    sync_path = (strm_root_resolved / rel_selected).resolve()
    if not sync_path.is_relative_to(strm_root_resolved) or sync_path == strm_root_resolved:
        raise ValueError(f"目标路径越界或指向 strm_root 根目录: {sync_path}")

    return norm_selected, rel_selected, strm_root_resolved, mount_root_resolved, sync_path


def _stage_and_swap_strm_files(
    strm_root_resolved: Path,
    mount_root_resolved: Path,
    sync_path: Path,
    rel_selected: Path,
    video_files: List[str],
) -> int:
    """Write all .strm files into a sibling staging directory and atomically swap into sync_path."""
    sync_path.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(dir=str(sync_path.parent), prefix=f".{sync_path.name}_stage_"))
    stage_dir_resolved = stage_dir.resolve()
    if not stage_dir_resolved.is_relative_to(strm_root_resolved):
        shutil.rmtree(str(stage_dir), ignore_errors=True)
        raise ValueError("临时同步目录越界")

    created_count = 0
    backup_dir = None
    try:
        for raw_file in video_files:
            rel_file_str = str(raw_file or "").replace("\\", "/").lstrip("/")
            if not rel_file_str:
                continue
            rel_file = Path(rel_file_str)
            if rel_file.is_absolute() or ".." in rel_file.parts or not rel_file.name:
                init.logger.warn(f"跳过非法文件路径（防路径穿越）: {raw_file!r}")
                continue

            target_parent = (stage_dir_resolved / rel_file.parent).resolve()
            if not target_parent.is_relative_to(stage_dir_resolved):
                init.logger.warn(f"跳过越界子目录: {raw_file!r}")
                continue

            strm_name = Path(rel_file.name).stem + ".strm"
            strm_file = (target_parent / strm_name).resolve()
            if not strm_file.is_relative_to(stage_dir_resolved):
                init.logger.warn(f"跳过越界 strm 文件: {raw_file!r}")
                continue

            final_strm_file = (sync_path / rel_file.parent / strm_name).resolve()
            if not final_strm_file.is_relative_to(sync_path) or not final_strm_file.is_relative_to(strm_root_resolved):
                init.logger.warn(f"跳过最终路径越界文件: {raw_file!r}")
                continue

            video_path = (mount_root_resolved / rel_selected / rel_file).resolve()
            if not video_path.is_relative_to(mount_root_resolved):
                init.logger.warn(f"跳过 mount_root 越界视频路径: {raw_file!r}")
                continue

            target_parent.mkdir(parents=True, exist_ok=True)
            with open(strm_file, "w", encoding="utf-8") as f:
                f.write(str(video_path))
            created_count += 1
            init.logger.info(f"成功创建 strm 文件: {final_strm_file}")

        if sync_path.exists():
            backup_dir = sync_path.parent / f".{sync_path.name}_bak_{uuid.uuid4().hex[:8]}"
            os.rename(str(sync_path), str(backup_dir))

        try:
            os.rename(str(stage_dir), str(sync_path))
        except Exception:
            if backup_dir is not None and backup_dir.exists() and not sync_path.exists():
                try:
                    os.rename(str(backup_dir), str(sync_path))
                except Exception as rb_err:
                    init.logger.error(f"回滚旧 strm 目录失败: {rb_err}")
            raise

        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(str(backup_dir), ignore_errors=True)
        return created_count
    finally:
        if stage_dir.exists():
            shutil.rmtree(str(stage_dir), ignore_errors=True)


async def sync_strm_files(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user or not update.effective_chat:
        return ConversationHandler.END
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return ConversationHandler.END

    reply_markup = _build_sync_main_keyboard()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="❓请选择要同步的分类：",
        reply_markup=reply_markup,
    )
    return SELECT_MAIN_CATEGORY_SYNC


async def select_main_category_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "sync:quit":
        return await quit_conversation(update, context)
    if data == "sync:return":
        reply_markup = _build_sync_main_keyboard()
        try:
            await query.edit_message_text("❓请选择要同步的分类：", reply_markup=reply_markup)
        except Exception:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="❓请选择要同步的分类：",
                reply_markup=reply_markup,
            )
        return SELECT_MAIN_CATEGORY_SYNC

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "sync" or parts[1] != "cat" or not parts[2].isdigit():
        await query.edit_message_text("❌ 分类按钮已失效，请重新发送 /sync。")
        return ConversationHandler.END

    cat_idx = int(parts[2])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /sync。")
        return ConversationHandler.END

    category = categories[cat_idx]
    context.user_data["selected_main_category"] = category.get("name", "")
    sub_categories = category.get("path_map") or []
    if not sub_categories:
        await query.edit_message_text("❌ 该分类下未配置目录。")
        return ConversationHandler.END

    reply_markup = _build_sync_sub_keyboard(cat_idx, sub_categories)
    await query.edit_message_text("❓请选择要同步的目录：", reply_markup=reply_markup)
    return SELECT_SUB_CATEGORY_SYNC


async def select_sub_category_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "sync:quit":
        return await quit_conversation(update, context)
    if data == "sync:return":
        return await select_main_category_sync(update, context)

    parts = data.split(":")
    if (
        len(parts) != 4
        or parts[0] != "sync"
        or parts[1] != "sub"
        or not parts[2].isdigit()
        or not parts[3].isdigit()
    ):
        await query.edit_message_text("❌ 目录按钮已失效，请重新发送 /sync。")
        return ConversationHandler.END

    cat_idx, sub_idx = int(parts[2]), int(parts[3])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /sync。")
        return ConversationHandler.END
    sub_categories = categories[cat_idx].get("path_map") or []
    if not (0 <= sub_idx < len(sub_categories)):
        await query.edit_message_text("❌ 子目录配置已变更，请重新发送 /sync。")
        return ConversationHandler.END

    selected_path = str(sub_categories[sub_idx].get("path") or "").strip()

    if init.openapi_115 is None:
        await query.edit_message_text("❌ 115 客户端尚未初始化，请先完成 /auth 授权。")
        return ConversationHandler.END

    cfg = init.bot_config or {}
    mount_root_raw = str(cfg.get("mount_root") or "").strip()
    strm_root_raw = str(cfg.get("strm_root") or "").strip()
    if not mount_root_raw or not strm_root_raw:
        await query.edit_message_text("❌ 未配置 mount_root 或 strm_root，无法同步 strm 文件。")
        return ConversationHandler.END

    try:
        norm_selected, rel_selected, strm_root_resolved, mount_root_resolved, sync_path = _resolve_safe_sync_target(
            selected_path,
            Path(strm_root_raw),
            Path(mount_root_raw),
        )
    except ValueError as ve:
        init.logger.warn(f"拒绝不安全的 /sync 路径请求: {ve}")
        await query.edit_message_text(f"❌ {ve}")
        return ConversationHandler.END

    init.logger.debug(f"selected_path: {norm_selected}")
    try:
        await query.edit_message_text(text=f"🔄 [{norm_selected}] 正在从 115 获取文件列表，请稍后...")
        video_files = await asyncio.to_thread(init.openapi_115.get_sync_dir, norm_selected, 4)
        if video_files is None:
            await query.edit_message_text(text=f"❌ 获取 [{norm_selected}] 文件列表失败，本地 strm 未受影响。")
            return ConversationHandler.END

        created_count = await asyncio.to_thread(
            _stage_and_swap_strm_files,
            strm_root_resolved,
            mount_root_resolved,
            sync_path,
            rel_selected,
            list(video_files),
        )
        await query.edit_message_text(text=f"✅ [{norm_selected}] strm文件同步完成（共 {created_count} 个）！")
        return ConversationHandler.END
    except RateLimitAPIError as e:
        init.logger.warn(f"同步 strm 触发 115 访问上限: {e}")
        await query.edit_message_text(text=f"⚠️ 同步触发 115 访问上限（本地 strm 未受影响）：{e}")
        return ConversationHandler.END
    except Exception as e:
        init.logger.error(f"同步 strm 文件失败: {e}", exc_info=True)
        await query.edit_message_text(text=f"❌ 同步strm文件失败：{str(e)}！")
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


def register_sync_handlers(application):
    sync_handler = ConversationHandler(
        entry_points=[CommandHandler("sync", sync_strm_files)],
        states={
            SELECT_MAIN_CATEGORY_SYNC: [
                CallbackQueryHandler(select_main_category_sync, pattern=r"^sync:(cat:\d+|return|quit)$")
            ],
            SELECT_SUB_CATEGORY_SYNC: [
                CallbackQueryHandler(select_sub_category_sync, pattern=r"^sync:(sub:\d+:\d+|return|quit)$")
            ],
        },
        fallbacks=[CommandHandler("q", quit_conversation)],
        per_chat=True,
    )
    application.add_handler(sync_handler)
    init.logger.info("✅ Sync处理器已注册")
