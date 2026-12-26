# -*- coding: utf-8 -*-

from collections import defaultdict
import html
import time
from warnings import filterwarnings

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes
from telegram.warnings import PTBUserWarning

import init
from app.core.open_115 import RateLimitAPIError, build_offline_task_index, lookup_offline_task
from app.utils.cover_capture import get_movie_cover
from app.utils.message_queue import add_task_to_queue
from app.utils.sqlitelib import *
from app.utils.task_tracker import (
    format_retry_task_name,
    is_fallback_retry_name,
    is_valid_extracted_filename,
)

filterwarnings(action="ignore", message=r".*CallbackQueryHandler", category=PTBUserWarning)


def get_failed_tasks():
    """获取所有失败的下载任务"""
    with SqlLiteLib() as sqlite:
        sql = "SELECT * FROM offline_task WHERE is_download = 0 ORDER BY id DESC"
        return sqlite.query_all(sql)


def get_failed_task_by_id(task_id: int):
    """按 ID 获取单条手动重试任务"""
    with SqlLiteLib() as sqlite:
        rows = sqlite.query_all("SELECT * FROM offline_task WHERE id = ?", (task_id,))
        return rows[0] if rows else None


def delete_failed_task_by_id(task_id: int) -> bool:
    """按 ID 删除单条手动重试任务"""
    with SqlLiteLib() as sqlite:
        sqlite.execute_sql("DELETE FROM offline_task WHERE id = ?", (task_id,))
    return True


def retry_single_offline_task_now(task_id: int):
    """立即重试单条 /rl 列表中的离线任务"""
    task = get_failed_task_by_id(task_id)
    if not task or task.get("is_download") == 1:
        return {"ok": False, "completed": False, "message": "未找到该待重试任务（可能已完成或已移除）"}

    link = task.get("magnet") or ""
    save_path = task.get("save_path") or init.bot_config.get("offline_path", "/")
    title = task.get("title") or ""
    task_created_at = task.get("created_at")

    if not link or init.openapi_115 is None:
        return {"ok": False, "completed": False, "message": "链接无效或 115 未初始化"}

    try:
        submitted = init.openapi_115.offline_download_specify_path(link, save_path)
    except RateLimitAPIError as e:
        return {"ok": False, "completed": False, "message": str(e)}
    except Exception as e:
        return {"ok": False, "completed": False, "message": f"提交 115 失败：{e}"}

    if not submitted:
        return {"ok": False, "completed": False, "message": "提交 115 离线任务失败"}

    time.sleep(8)
    try:
        cloud_list = init.openapi_115.get_offline_tasks_for_links([link], use_cache=False) or []
        matched = lookup_offline_task(build_offline_task_index(cloud_list), link)
        if matched and matched.get("status") in (0, 1) and (matched.get("percentDone") or 0) < 100:
            time.sleep(20)
            cloud_list = init.openapi_115.get_offline_tasks_for_links([link], use_cache=False) or []
            matched = lookup_offline_task(build_offline_task_index(cloud_list), link)
    except RateLimitAPIError as e:
        return {"ok": False, "completed": False, "message": str(e)}

    if matched and (matched.get("status") == 2 or matched.get("percentDone") == 100):
        resource_name = matched.get("name") or ""
        info_hash = matched.get("info_hash") or ""
        mark_task_as_completed(task_id)
        if info_hash:
            try:
                init.openapi_115.del_faild_offline_task(info_hash, delete_source_file=False)
            except Exception:
                pass
        display_name = resource_name or format_retry_task_name(title, link, created_at=task_created_at, link_count=1)
        return {"ok": True, "completed": True, "message": f"✅ 重试成功：{display_name}"}

    update_retry_time(task_id)
    if matched and matched.get("info_hash"):
        try:
            init.openapi_115.del_faild_offline_task(matched["info_hash"], delete_source_file=False)
        except Exception:
            pass
    pct = (matched or {}).get("percentDone", 0)
    return {"ok": True, "completed": False, "message": f"⏳ 本次重试尚未完成（进度 {pct}%），已保留在重试列表中"}


def mark_task_as_completed(task_id: int):
    """标记任务为已完成"""
    with SqlLiteLib() as sqlite:
        sql = "UPDATE offline_task SET is_download = 1, completed_at = datetime('now') WHERE id = ?"
        sqlite.execute_sql(sql, (task_id,))


def update_retry_time(task_id: int):
    """更新重试次数"""
    with SqlLiteLib() as sqlite:
        sql = "UPDATE offline_task SET retry_count = retry_count + 1 WHERE id = ?"
        sqlite.execute_sql(sql, (task_id,))


def clear_failed_tasks():
    """清空所有失败的重试任务"""
    with SqlLiteLib() as sqlite:
        sql = "DELETE FROM offline_task WHERE is_download = 0"
        sqlite.execute_sql(sql, ())


def create_offline_url(res_list):
    """将待重试的离线任务按 save_path 分组并按每批 100 条拼接为换行 URL 列表"""
    if init.openapi_115 is None:
        return None
    quota_info = init.openapi_115.get_quota_info()
    if not isinstance(quota_info, dict) or "count" not in quota_info or "used" not in quota_info:
        init.logger.warn("获取115离线配额失败，跳过本次重试")
        return None
    left_offline_quota = quota_info["count"] - quota_info["used"]
    if left_offline_quota < len(res_list):
        return None

    grouped_by_path = defaultdict(list)
    default_save_path = (init.bot_config or {}).get("offline_path", "/")
    for item in res_list:
        magnet = (item.get("magnet") or "").strip()
        if not magnet:
            init.logger.warn(f"跳过无效的离线任务，标题: {item.get('title')}，下载链接为空")
            continue
        sp = (item.get("save_path") or default_save_path or "/").rstrip("/") or "/"
        grouped_by_path[sp].append(magnet)

    batches = []
    for sp, magnets in grouped_by_path.items():
        for i in range(0, len(magnets), 100):
            batches.append((sp, "\n".join(magnets[i:i + 100])))
    return batches


def try_to_offline2115_again():
    """重新尝试失败的下载任务（按 save_path 分组提交，逐个 info_hash 安全清理）"""
    if init.openapi_115 is None:
        init.logger.warn("115 客户端尚未初始化，跳过本次失败任务重试")
        return

    failed_tasks = get_failed_tasks()
    if not failed_tasks:
        init.logger.info("重试列表为空，暂时没有需要重试的任务！")
        return

    try:
        grouped_batches = create_offline_url(failed_tasks)
    except RateLimitAPIError as e:
        init.logger.warn(f"获取115离线配额触发访问上限，跳过本次失败任务重试: {e}")
        return
    if not grouped_batches:
        init.logger.warn("离线配额不足或无法获取配额，跳过本次失败任务重试")
        return

    submitted_any = False
    submitted_links = []
    for save_path, offline_tasks in grouped_batches:
        if not offline_tasks:
            continue
        try:
            offline_success = init.openapi_115.offline_download_specify_path(offline_tasks, save_path)
        except RateLimitAPIError as e:
            init.logger.warn(f"重试任务提交触发 115 访问上限，中断本次重试: {e}")
            return
        if offline_success:
            submitted_any = True
            submitted_links.extend(u for u in offline_tasks.splitlines() if u)
            init.logger.info(f"重试任务提交成功（保存路径: {save_path}）")
        else:
            init.logger.error(f"重试任务添加离线失败（保存路径: {save_path}）")
        time.sleep(2)

    if not submitted_any:
        return

    # 等待 15 秒让 115 刷新离线任务状态（原注释误写 5 秒却 sleep 300 秒）
    time.sleep(15)

    try:
        fetch_for_links = getattr(init.openapi_115, "get_offline_tasks_for_links", None)
        if callable(fetch_for_links) and submitted_links:
            offline_task_status = fetch_for_links(submitted_links, use_cache=False)
        else:
            offline_task_status = init.openapi_115.get_offline_tasks()
    except RateLimitAPIError as e:
        init.logger.warn(f"重试任务状态查询触发 115 访问上限，跳过本次后续清理: {e}")
        return
    cloud_index = build_offline_task_index(offline_task_status or [])

    hashes_to_clean = []
    rate_limited = False

    for task in failed_tasks:
        task_id = task["id"]
        link = task["magnet"]
        title = task["title"]
        save_path = (task.get("save_path") or (init.bot_config or {}).get("offline_path", "/") or "/").rstrip("/") or "/"
        task_created_at = task.get("created_at")
        cloud_task = lookup_offline_task(cloud_index, link)
        if cloud_task is None:
            continue

        info_hash = cloud_task.get("info_hash") or ""
        try:
            status_int = int(cloud_task.get("status"))
        except (TypeError, ValueError):
            status_int = 0
        percent_done = cloud_task.get("percentDone") or 0

        if status_int == 2 or percent_done >= 100:
            resource_name = cloud_task.get("name") or ""
            init.logger.info(f"重试任务 {title} 下载完成！")
            try:
                resource_full_path = f"{save_path}/{resource_name}"
                if init.openapi_115.is_directory(resource_full_path):
                    init.openapi_115.auto_clean(resource_full_path)
                    old_name = resource_full_path
                else:
                    init.openapi_115.create_dir_for_file(save_path, "temp")
                    init.openapi_115.move_file(resource_full_path, f"{save_path}/temp")
                    old_name = f"{save_path}/temp"

                display_title = format_retry_task_name(
                    title,
                    link,
                    created_at=task_created_at,
                    link_count=1,
                )
                effective_rename_title = (
                    title
                    if (is_valid_extracted_filename(title) and not is_fallback_retry_name(title))
                    else (resource_name or display_title)
                )
                safe_rename_title = effective_rename_title
                for ch in ("/", "\\", ":", "*", "?", '"', "<", ">", "|"):
                    safe_rename_title = safe_rename_title.replace(ch, "_")
                if old_name != f"{save_path}/{safe_rename_title}":
                    init.openapi_115.rename(old_name, safe_rename_title)
                new_final_path = f"{save_path}/{safe_rename_title}"
                final_title = resource_name or display_title
                file_list = init.openapi_115.get_files_from_dir(new_final_path)
                from app.handlers.download_handler import create_strm_file, notice_emby_scan_library

                create_strm_file(new_final_path, file_list)
                cover_url = get_movie_cover(final_title)
                notice_emby_scan_library()

                display_link = link[:600] + "..." if len(link) > 600 else link
                safe_title_html = html.escape(str(final_title or ""))
                safe_link_html = html.escape(str(display_link or ""))
                safe_path_html = html.escape(str(save_path or ""))
                message = (
                    f"✅ <b>重试任务 <code>{safe_title_html}</code> 下载成功！</b>\n\n"
                    f"<b>资源名称:</b> <code>{safe_title_html}</code>\n"
                    f"<b>磁力链接:</b> <code>{safe_link_html}</code>\n"
                    f"<b>保存路径:</b> <code>{safe_path_html}</code>"
                )
                try:
                    add_task_to_queue(
                        init.get_primary_user(),
                        cover_url or None,
                        message=message,
                        parse_mode="HTML",
                    )
                except TelegramError as e:
                    init.logger.warn(f"Telegram API error: {e}")
                except Exception as e:
                    init.logger.warn(f"Unexpected error: {e}")

                mark_task_as_completed(task_id)
                if info_hash:
                    hashes_to_clean.append(info_hash)
            except RateLimitAPIError as e:
                rate_limited = True
                init.logger.warn(f"重试任务后处理触发 115 访问上限，中断剩余处理: {e}")
                break
            except Exception as e:
                init.logger.error(f"重试任务 {title} 后处理异常: {e}")
        else:
            init.logger.warn(f"重试任务 {title} 下载超时！")
            update_retry_time(task_id)
            if info_hash:
                hashes_to_clean.append(info_hash)

    # 仅按具体 info_hash 清理本次重试涉及的记录（delete_source_file=False），严禁调用全局 clear_cloud_task()
    if not rate_limited and hashes_to_clean:
        for ih in dict.fromkeys(hashes_to_clean):
            try:
                init.openapi_115.del_faild_offline_task(ih, delete_source_file=False)
            except RateLimitAPIError as e:
                init.logger.warn(f"清理重试任务云端记录触发 115 访问上限，中断剩余清理: {e}")
                break
            except Exception as e:
                init.logger.warn(f"清理重试任务云端记录失败 (info_hash={ih}): {e}")


async def view_retry_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rl：重试列表已合并到统一任务队列，直接打开「待重试」筛选"""
    import asyncio
    from app.utils.reaction import REACTION_DONE, set_message_reaction_safe
    from app.handlers.menu_handler import build_tasks_view, send_panel_result, refresh_bottom_panel_if_exists

    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if not init.check_user(update.effective_user.id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return
    chat_id = update.effective_chat.id
    text, markup = await asyncio.to_thread(build_tasks_view, "retry")
    await send_panel_result(context.bot, chat_id, text, reply_markup=markup)
    await refresh_bottom_panel_if_exists(context.bot, chat_id)
    await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_DONE)


async def handle_clear_retry_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理清空重试列表的回调"""
    query = update.callback_query
    if not query:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return

    await query.answer()
    callback_data = query.data

    if callback_data == "clear_all":
        clear_failed_tasks()
        await query.edit_message_text("✅ 重试列表已清空！")
    elif callback_data == "return":
        await query.edit_message_text("操作已取消")


def register_offline_task_handlers(application):
    """注册离线任务处理器"""
    application.add_handler(CommandHandler("rl", view_retry_list))
    application.add_handler(CallbackQueryHandler(handle_clear_retry_list, pattern="^(clear_all|return)$"))
    init.logger.info("✅ Offline Task处理器已注册")
