# -*- coding: utf-8 -*-

import asyncio
from concurrent.futures import ThreadPoolExecutor
import html
import re

from bs4 import BeautifulSoup
import requests
from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)

import init
from app.core.open_115 import RateLimitAPIError, build_offline_task_index, lookup_offline_task
from app.utils.cover_capture import get_av_cover
from app.utils.tg_ui import BTN_DANGER, BTN_SUCCESS, styled_button

# 全局线程池，用于处理下载任务
download_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="AV_Download")


SELECT_MAIN_CATEGORY, SELECT_SUB_CATEGORY = range(60, 62)


def sanitize_av_number(raw: object) -> str:
    """清洗番号输入，移除路径穿越（..）与路径分隔符等危险字符。"""
    text = str(raw or "").strip()
    text = text.replace("..", "")
    text = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "", text)
    return text.strip(" .")


def _build_av_main_keyboard() -> InlineKeyboardMarkup:
    categories = (init.bot_config or {}).get("category_folder") or []
    keyboard = [
        [styled_button(f"📁 {category['display_name']}", callback_data=f"av:cat:{idx}")]
        for idx, category in enumerate(categories)
    ]
    if hasattr(init, "bot_session") and isinstance(init.bot_session, dict) and "av_last_save" in init.bot_session:
        last_save_path = init.bot_session["av_last_save"]
        keyboard.append([
            styled_button(f"📁 上次保存: {last_save_path}", style=BTN_SUCCESS, callback_data="av:last")
        ])
    keyboard.append([styled_button("取消", style=BTN_DANGER, callback_data="av:cancel")])
    return InlineKeyboardMarkup(keyboard)


def _build_av_sub_keyboard(cat_idx: int, sub_categories: list) -> InlineKeyboardMarkup:
    keyboard = [
        [styled_button(f"📁 {category['name']}", callback_data=f"av:sub:{cat_idx}:{sub_idx}")]
        for sub_idx, category in enumerate(sub_categories)
    ]
    keyboard.append([styled_button("取消", style=BTN_DANGER, callback_data="av:cancel")])
    return InlineKeyboardMarkup(keyboard)


async def start_av_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user or not update.effective_chat:
        return ConversationHandler.END
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return ConversationHandler.END

    if context.args:
        raw_av = " ".join(context.args).strip()
        av_number = sanitize_av_number(raw_av)
        if not av_number:
            await update.message.reply_text("⚠️ 车牌格式无效（包含非法路径字符），请重新输入！")
            return ConversationHandler.END
        context.user_data["av_number"] = av_number
    else:
        await update.message.reply_text("⚠️ 请在'/av '命令后输入车牌！")
        return ConversationHandler.END

    reply_markup = _build_av_main_keyboard()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="❓请选择要保存到哪个分类：",
        reply_markup=reply_markup,
    )
    return SELECT_MAIN_CATEGORY


async def select_main_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "av:cancel":
        return await quit_conversation(update, context)

    if data == "av:last":
        if hasattr(init, "bot_session") and isinstance(init.bot_session, dict) and "av_last_save" in init.bot_session:
            last_path = init.bot_session["av_last_save"]
            av_number = sanitize_av_number(context.user_data.get("av_number"))
            if not av_number:
                await query.edit_message_text("❌ 番号会话已过期，请重新发送 /av。")
                return ConversationHandler.END
            context.user_data["selected_path"] = last_path

            await query.edit_message_text(f"🔍 正在搜索 [{av_number}] 的磁力链接...")
            av_result = await asyncio.to_thread(get_av_result, av_number)

            if not av_result:
                await query.edit_message_text(f"😵‍💫很遗憾，没有找到{av_number.upper()}的对应磁力~")
                return ConversationHandler.END

            await query.edit_message_text(
                f"✅ [{av_number}] 已为您添加到下载队列！\n保存路径: {last_path}\n请稍后~"
            )
            download_executor.submit(download_task, av_result, av_number, last_path, user_id)
            return ConversationHandler.END
        await query.edit_message_text("❌ 未找到最后一次保存路径，请重新选择分类")
        return ConversationHandler.END

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "av" or parts[1] != "cat" or not parts[2].isdigit():
        await query.edit_message_text("❌ 分类按钮已失效，请重新发送 /av。")
        return ConversationHandler.END

    cat_idx = int(parts[2])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /av。")
        return ConversationHandler.END

    category = categories[cat_idx]
    context.user_data["selected_main_category"] = category.get("name", "")
    sub_categories = category.get("path_map") or []
    if not sub_categories:
        await query.edit_message_text("❌ 该分类下未配置保存目录。")
        return ConversationHandler.END

    reply_markup = _build_av_sub_keyboard(cat_idx, sub_categories)
    await query.edit_message_text("❓请选择分类保存目录：", reply_markup=reply_markup)
    return SELECT_SUB_CATEGORY


async def select_sub_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "av:cancel":
        return await quit_conversation(update, context)

    parts = data.split(":")
    if (
        len(parts) != 4
        or parts[0] != "av"
        or parts[1] != "sub"
        or not parts[2].isdigit()
        or not parts[3].isdigit()
    ):
        await query.edit_message_text("❌ 目录按钮已失效，请重新发送 /av。")
        return ConversationHandler.END

    cat_idx, sub_idx = int(parts[2]), int(parts[3])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /av。")
        return ConversationHandler.END
    sub_categories = categories[cat_idx].get("path_map") or []
    if not (0 <= sub_idx < len(sub_categories)):
        await query.edit_message_text("❌ 子目录配置已变更，请重新发送 /av。")
        return ConversationHandler.END

    selected_path = str(sub_categories[sub_idx].get("path") or "").strip()
    av_number = sanitize_av_number(context.user_data.get("av_number"))
    if not av_number:
        await query.edit_message_text("❌ 番号会话已过期，请重新发送 /av。")
        return ConversationHandler.END

    context.user_data["selected_path"] = selected_path
    if not hasattr(init, "bot_session") or not isinstance(init.bot_session, dict):
        init.bot_session = {}
    init.bot_session["av_last_save"] = selected_path

    await query.edit_message_text(f"🔍 正在搜索 [{av_number}] 的磁力链接...")
    av_result = await asyncio.to_thread(get_av_result, av_number)

    if not av_result:
        await query.edit_message_text(f"😵‍💫很遗憾，没有找到{av_number.upper()}的对应磁力~")
        return ConversationHandler.END

    await query.edit_message_text(f"✅ [{av_number}] 已为您添加到下载队列！\n请稍后~")
    download_executor.submit(download_task, av_result, av_number, selected_path, user_id)
    return ConversationHandler.END


async def quit_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        if update.callback_query:
            await update.callback_query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.edit_message_text(text="🚪用户退出本次会话")
    elif update.effective_chat:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="🚪用户退出本次会话")
    return ConversationHandler.END


def get_av_result(av_number):
    result = []
    safe_av = sanitize_av_number(av_number)
    if not safe_av:
        return result
    try:
        response = requests.get(
            "https://sukebei.nyaa.si/",
            params={"q": safe_av, "f": "0", "c": "0_0"},
            timeout=15,
        )
    except Exception as e:
        if init.logger:
            init.logger.warn(f"搜索番号 [{safe_av}] 磁力请求异常: {e}")
        return result

    if response.status_code != 200:
        return result
    soup = BeautifulSoup(response.text, "html.parser")
    for tr in soup.find_all("tr", class_="default"):
        title_a = tr.find("a", href=lambda x: x and x.startswith("/view/"))
        title = title_a.get_text(strip=True) if title_a else "No title found"

        magnet_a = tr.find("a", href=lambda x: x and x.startswith("magnet:"))
        magnet = (magnet_a.get("href") or "").strip() if magnet_a else ""
        if not magnet or magnet == "No magnet found" or not magnet.lower().startswith("magnet:"):
            continue

        result.append({
            "title": title,
            "magnet": magnet,
        })
    return result


def _cleanup_submitted_av_tasks(submitted_magnets: list) -> None:
    """按具体 info_hash 清理本次 AV 下载提交的云端记录（delete_source_file=False），不调用全局 clear_cloud_task()。"""
    if not submitted_magnets or init.openapi_115 is None:
        return
    try:
        fetch_fn = getattr(init.openapi_115, "get_offline_tasks_for_links", None)
        if callable(fetch_fn):
            cloud_tasks = fetch_fn(submitted_magnets, use_cache=False) or []
        else:
            cloud_tasks = init.openapi_115.get_offline_tasks() or []
        cloud_index = build_offline_task_index(cloud_tasks)
        seen_hashes = set()
        for magnet in submitted_magnets:
            matched = lookup_offline_task(cloud_index, magnet)
            info_hash = (matched or {}).get("info_hash")
            if info_hash and info_hash not in seen_hashes:
                seen_hashes.add(info_hash)
                init.openapi_115.del_faild_offline_task(info_hash, delete_source_file=False)
    except RateLimitAPIError as e:
        init.logger.warn(f"清理 AV 云端任务触发 115 访问上限，立即停止清理: {e}")
    except Exception as cleanup_err:
        init.logger.warn(f"清理 AV 云端任务失败: {cleanup_err}")


def download_task(av_result, av_number, save_path, user_id):
    """异步下载任务"""
    from app.utils.message_queue import add_task_to_queue

    safe_av = sanitize_av_number(av_number).upper()
    if not safe_av:
        add_task_to_queue(
            user_id or init.get_primary_user(),
            None,
            "❌ 番号格式无效，已中止下载。",
            parse_mode="HTML",
        )
        return

    if init.openapi_115 is None:
        add_task_to_queue(
            user_id or init.get_primary_user(),
            None,
            "❌ 115 客户端尚未初始化，请先完成 /auth 授权。",
            parse_mode="HTML",
        )
        return

    submitted_magnets = []
    rate_limited = False
    try:
        for item in av_result:
            magnet = (item.get("magnet") or "").strip()
            if not magnet or not magnet.lower().startswith("magnet:"):
                continue

            offline_success = init.openapi_115.offline_download_specify_path(magnet, save_path)
            if not offline_success:
                continue
            submitted_magnets.append(magnet)

            download_success, resource_name = init.openapi_115.check_offline_download_success(magnet)
            if download_success:
                init.logger.info(f"✅ {safe_av} 离线下载成功！")

                target_dir = f"{save_path}/{safe_av}"
                if resource_name and resource_name != safe_av:
                    old_name = f"{save_path}/{resource_name}"
                    init.openapi_115.rename(old_name, safe_av)

                init.openapi_115.auto_clean(target_dir)

                cover_url, cover_title = get_av_cover(safe_av)
                safe_title = html.escape(str(cover_title or safe_av))
                safe_av_html = html.escape(safe_av)
                safe_dir_html = html.escape(target_dir)
                message = (
                    f"<b>[{safe_av_html}] 下载完成</b>\n\n"
                    f"<b>番号:</b> <code>#{safe_av_html}</code>\n"
                    f"<b>标题:</b> <code>{safe_title}</code>\n"
                    f"<b>保存目录:</b> <code>{safe_dir_html}</code>"
                )
                add_task_to_queue(user_id, cover_url, message, parse_mode="HTML")
                return

        init.logger.info(f"❌ {safe_av} 所有磁力链接都下载失败")
        add_task_to_queue(
            user_id,
            None,
            f"❌ [{html.escape(safe_av)}] 所有磁力链接都下载失败，请稍后重试！",
            parse_mode="HTML",
        )

    except RateLimitAPIError as e:
        rate_limited = True
        init.logger.warn(f"💀下载触发 115 访问上限: {str(e)}")
        add_task_to_queue(
            user_id or init.get_primary_user(),
            f"{init.IMAGE_PATH}/male023.png",
            message=f"❌ {html.escape(str(e))}",
            parse_mode="HTML",
        )
    except Exception as e:
        init.logger.warn(f"💀下载遇到错误: {str(e)}")
        add_task_to_queue(
            user_id or init.get_primary_user(),
            f"{init.IMAGE_PATH}/male023.png",
            message=f"❌ 下载任务执行出错: {html.escape(str(e))}",
            parse_mode="HTML",
        )
    finally:
        if submitted_magnets and not rate_limited:
            _cleanup_submitted_av_tasks(submitted_magnets)


def register_av_download_handlers(application):
    download_handler = ConversationHandler(
        entry_points=[CommandHandler("av", start_av_command)],
        states={
            SELECT_MAIN_CATEGORY: [
                CallbackQueryHandler(select_main_category, pattern=r"^av:(cat:\d+|last|cancel)$")
            ],
            SELECT_SUB_CATEGORY: [
                CallbackQueryHandler(select_sub_category, pattern=r"^av:(sub:\d+:\d+|cancel)$")
            ],
        },
        fallbacks=[CommandHandler("q", quit_conversation)],
    )
    application.add_handler(download_handler)
    init.logger.info("✅ AV Downloader处理器已注册")
