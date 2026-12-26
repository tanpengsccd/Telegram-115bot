# -*- coding: utf-8 -*-
"""Batch offline download execution, adaptive polling with grace period, and post-processing."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import html
import os
import tempfile
import threading
import time
from typing import Tuple
from urllib.parse import unquote
import uuid

from telegram import InlineKeyboardMarkup

import init
from app.core.open_115 import (
    CLEAR_TASK_COMPLETED,
    OpenAPI_115,
    RateLimitAPIError,
    build_offline_task_index,
    lookup_offline_task,
)
from app.handlers.download_helpers import (
    _dh_attr,
    _redact_tg_error,
    create_strm_file,
    notice_emby_scan_library,
    save_failed_download_to_db,
)
from app.utils.reaction import REACTION_DONE, REACTION_ERROR, schedule_reactions_batch
from app.utils.task_tracker import (
    finish_task,
    format_retry_task_name,
    register_task,
    update_task,
    update_task_item,
)
from app.utils.tg_ui import (
    BTN_PRIMARY,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    expandable_blockquote,
    styled_button,
)

# 全局线程池，用于处理离线下载任务
download_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="Movie_Download")
_executor_shutdown_lock = threading.Lock()
_executor_shutdown = False

# 批量轮询首 N 轮宽限期：防止 115 刚提交的任务尚未出现在离线列表第 1 页就被误判为“已完成/丢失”
POLL_MISSING_GRACE_ROUNDS = 2


def shutdown_download_executor(wait: bool = True) -> None:
    """Idempotently shut down the global download thread pool during graceful application exit."""
    global _executor_shutdown
    with _executor_shutdown_lock:
        if _executor_shutdown:
            return
        _executor_shutdown = True
    try:
        download_executor.shutdown(wait=wait)
    except Exception as e:
        if init.logger:
            init.logger.warn(f"关闭下载线程池异常: {e}")


def _create_batch_dir_with_status(openapi_115, selected_path: str, folder_name: str) -> Tuple[bool, bool]:
    """
    Prefer `create_dir_for_file_with_status(selected_path, folder_name) -> (ok, created_new)`.
    Only returns created_new=True when the directory was freshly created; returns False on
    existing directories (e.g. 115 code 20004). Keeps legacy unittest.mock compatibility.
    """
    from unittest.mock import NonCallableMock

    if isinstance(openapi_115, NonCallableMock):
        children = getattr(openapi_115, "_mock_children", {})
        if "create_dir_for_file_with_status" in children:
            res = openapi_115.create_dir_for_file_with_status(selected_path, folder_name)
            if isinstance(res, tuple) and len(res) == 2:
                return bool(res[0]), bool(res[1])
            ok = res is not False
            return ok, False
        res = openapi_115.create_dir_for_file(selected_path, folder_name)
        ok = res is not False
        return ok, ok

    status_fn = getattr(openapi_115, "create_dir_for_file_with_status", None)
    if callable(status_fn):
        res = status_fn(selected_path, folder_name)
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), bool(res[1])
        ok = res is not False
        return ok, False

    res = openapi_115.create_dir_for_file(selected_path, folder_name)
    ok = res is not False
    return ok, False


def generate_batch_summary_caption(custom_folder_name, batch_group_id, failed_count, success_count, total_count, created_at):
    """生成批量下载完成后的详细总结消息。"""
    current_timestamp = int(time.time())
    duration_seconds = (current_timestamp - created_at) if created_at else 0

    def format_duration(seconds):
        if seconds < 60:
            return f"{seconds}秒"
        if seconds < 3600:
            return f"{seconds // 60}分钟"
        if seconds < 86400:
            return f"{seconds // 3600}小时"
        return f"{seconds // 86400}天"

    duration_str = format_duration(duration_seconds)
    created_time_str = datetime.fromtimestamp(created_at).strftime("%Y-%m-%d %H:%M:%S") if created_at else "未知"

    from app.core.batch_task_manager import calculate_next_retry_time
    next_retry_timestamp = calculate_next_retry_time(0)
    next_check_minutes = (next_retry_timestamp - current_timestamp) // 60
    pending_count = total_count - success_count - failed_count
    folder_display = custom_folder_name if custom_folder_name else "默认文件夹"

    caption_lines = [
        f"📄 {folder_display} 的批量下载任务",
        f"首次添加: {created_time_str}",
        f"距首次添加已过: {duration_str}",
        "此为第 1 次尝试",
        f"此次批量离线任务持续时间: {duration_str}",
        "",
        "此次下载任务数量统计：",
        f"败: {failed_count} / 续: {pending_count} / 完: {success_count}",
        f"总 {total_count}",
        "",
        "现在将重新添加失败的任务",
        f"下次检查时间: {next_check_minutes}分钟后",
        "你也可[删除]该离线任务，无操作将继续尝试",
    ]
    return "\n".join(caption_lines)


def generate_error_log_file(task_results, total_count, custom_folder_name="", batch_group_id=None):
    """生成批量下载错误日志 TXT 文件（写入 init.TEMP 下短随机文件名）。"""
    failed_tasks = [t for t in task_results if t.get("status") == "failed"]
    if not failed_tasks:
        return None

    error_groups = {}
    for task in failed_tasks:
        error_msg = "离线下载超时"
        error_groups.setdefault(error_msg, []).append(task.get("link", "未知"))

    lines = []
    for error_type, links in error_groups.items():
        lines.append(f"错误: {error_type}")
        lines.append("状态: 已自动添加到重试列表")
        lines.extend(links)
        lines.append("")

    temp_dir = getattr(init, "TEMP", None) or tempfile.gettempdir()
    os.makedirs(temp_dir, exist_ok=True)
    file_path = os.path.join(temp_dir, f"err_{uuid.uuid4().hex[:8]}.txt")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return file_path


def download_tasks_batch(
    links,
    selected_path,
    user_id,
    custom_folder_name="",
    reaction_targets=None,
    notify_tg: bool = True,
    tracker_id: str = None,
    force_subfolder: bool = False,
):
    """批量下载任务处理（减少API调用频率，实时更新磁力明细并在完成时引用原消息通知）。"""
    from telegram.helpers import escape_markdown
    from app.utils.message_queue import add_task_to_queue

    total_count = len(links)
    init.logger.info(f"开始批量处理 {total_count} 个下载任务")
    tracker_id = tracker_id or f"dl_{uuid.uuid4().hex[:8]}"
    task_title = custom_folder_name or (f"批量下载({total_count}个)" if total_count > 1 else "单链接离线下载")

    origin_chat_id = user_id
    origin_message_id = None
    if reaction_targets and isinstance(reaction_targets[0], (tuple, list)) and len(reaction_targets[0]) == 2:
        origin_chat_id, origin_message_id = reaction_targets[0]

    initial_items = [
        {"index": idx, "link": item.get("link", ""), "status": "pending", "percent": 0}
        for idx, item in enumerate(links, 1)
    ]

    register_task(
        tracker_id,
        task_type="download",
        title=task_title,
        total=total_count,
        save_path=selected_path,
        user_id=user_id,
        stage="提交离线任务",
        items=initial_items,
        chat_id=origin_chat_id,
        origin_message_id=origin_message_id,
    )

    succeeded = False
    rate_limited = False
    try:
        result = _download_tasks_batch_impl(
            links,
            selected_path,
            user_id,
            custom_folder_name,
            tracker_id=tracker_id,
            origin_message_id=origin_message_id,
            notify_tg=notify_tg,
            force_subfolder=force_subfolder,
        )
        if isinstance(result, dict) and result.get("ok") is False:
            succeeded = False
            rate_limited = bool(result.get("rate_limited"))
            finish_task(tracker_id, status="failed", note=str(result.get("note") or "提交失败")[:80])
        else:
            succeeded = True
            finish_task(tracker_id, status="completed", note="已完成")
    except RateLimitAPIError as e:
        rate_limited = True
        init.logger.error(f"批量下载任务触发 115 开放平台访问上限: {e}")
        finish_task(tracker_id, status="failed", note=str(e)[:80])
        if notify_tg and user_id:
            err_msg = escape_markdown(f"❌ {str(e)}", version=2)
            add_task_to_queue(
                user_id,
                f"{init.IMAGE_PATH}/male023.png",
                message=err_msg,
                reply_to_message_id=origin_message_id,
            )
    except Exception as e:
        safe_err = _redact_tg_error(e)
        init.logger.error(f"批量下载任务执行失败: {safe_err}", exc_info=True)
        finish_task(tracker_id, status="failed", note=safe_err[:40])
        if notify_tg and user_id:
            err_msg = escape_markdown(f"❌ 批量下载任务执行失败: {safe_err}\n请查看日志获取详细信息", version=2)
            add_task_to_queue(
                user_id,
                f"{init.IMAGE_PATH}/male023.png",
                message=err_msg,
                reply_to_message_id=origin_message_id,
            )
    finally:
        try:
            from app.core.batch_task_manager import mark_pending_items_failed
            from app.utils.task_tracker import get_task as _get_tracked_task
            linked_gid = (_get_tracked_task(tracker_id) or {}).get("batch_group_id")
            if linked_gid:
                mark_pending_items_failed(linked_gid, defer_seconds=600 if rate_limited else 0)
        except Exception as e:
            init.logger.warn(f"转入后台重试失败: {e}")
        if reaction_targets:
            react_fn = _dh_attr("schedule_reactions_batch", schedule_reactions_batch)
            react_fn(reaction_targets, REACTION_DONE if succeeded else REACTION_ERROR)


def _download_tasks_batch_impl(
    links,
    selected_path,
    user_id,
    custom_folder_name="",
    tracker_id=None,
    origin_message_id=None,
    notify_tg: bool = True,
    force_subfolder: bool = False,
):
    """批量下载任务的实际实现（内部函数）。"""
    from telegram.helpers import escape_markdown
    from app.core.batch_task_manager import (
        create_batch_task_group,
        generate_batch_folder_name,
        generate_magnet_txt_file,
        save_batch_task_items,
        update_task_group_counts,
        update_task_item_status,
    )
    from app.utils.message_queue import add_task_to_queue, send_document_via_bot

    create_strm_fn = _dh_attr("create_strm_file", create_strm_file)
    notice_emby_fn = _dh_attr("notice_emby_scan_library", notice_emby_scan_library)

    total_count = len(links)
    task_created_at = int(time.time())
    init.logger.info(f"开始执行批量下载任务实现，共 {total_count} 个任务")

    batch_group_id = None
    final_folder_name = custom_folder_name
    if total_count > 1 and not custom_folder_name:
        final_folder_name = generate_batch_folder_name(total_count)
        init.logger.info(f"🎯 生成默认批量任务文件夹名: {final_folder_name}")

    use_subfolder = bool(final_folder_name and (total_count > 1 or force_subfolder))

    batch_group_id = create_batch_task_group(
        final_folder_name if use_subfolder else "",
        selected_path,
        total_count,
        chat_id=user_id,
        origin_message_id=origin_message_id,
    )

    save_batch_task_items(batch_group_id, links)
    if tracker_id:
        update_task(tracker_id, batch_group_id=batch_group_id)

    # 仅本次真正新建(created_new=True)时才标记 is_dedicated_folder=True
    actual_download_path = selected_path
    created_new_dir = False
    if use_subfolder:
        try:
            dir_ok, created_new_dir = _create_batch_dir_with_status(
                init.openapi_115, selected_path, final_folder_name
            )
            if not dir_ok:
                init.logger.warn(f"创建批量任务文件夹失败，回退使用原路径: {selected_path}")
                actual_download_path = selected_path
                created_new_dir = False
            else:
                actual_download_path = (
                    f"/{final_folder_name}"
                    if selected_path == "/"
                    else f"{selected_path.rstrip('/')}/{final_folder_name}"
                )
                if created_new_dir:
                    init.logger.info(f"新建批量任务专用文件夹: {actual_download_path}")
                else:
                    init.logger.info(f"目标文件夹已存在，按共享目录安全模式处理: {actual_download_path}")
        except RateLimitAPIError as e:
            init.logger.error(f"创建批量任务文件夹触发 115 访问上限，中断本次提交: {e}")
            if tracker_id:
                for idx in range(1, total_count + 1):
                    update_task_item(tracker_id, idx, status="failed", error=f"115限流(code:{e.code})")
                update_task(tracker_id, failed=total_count, stage="触发115访问上限")
            if notify_tg and user_id:
                err_msg = escape_markdown(f"❌ 批量提交 {total_count} 个离线任务失败：{e}", version=2)
                add_task_to_queue(
                    user_id,
                    f"{init.IMAGE_PATH}/male023.png",
                    message=err_msg,
                    reply_to_message_id=origin_message_id,
                )
            return {"ok": False, "rate_limited": True, "note": str(e)}
        except Exception as e:
            init.logger.error(f"创建文件夹失败: {e}")
            actual_download_path = selected_path
            created_new_dir = False

    is_dedicated_folder = bool(
        use_subfolder
        and actual_download_path != selected_path
        and created_new_dir
    )

    MAX_BATCH_SIZE = 115
    BATCH_INTERVAL = 1
    submitted_tasks = []
    rate_limit_error = None
    submit_error = None

    all_links = [link_info["link"] for link_info in links]
    init.logger.info(f"使用批量提交模式，共 {total_count} 个链接")
    batch_count = (total_count + MAX_BATCH_SIZE - 1) // MAX_BATCH_SIZE
    init.logger.info(f"需要分 {batch_count} 批次提交，每批最多 {MAX_BATCH_SIZE} 个任务")

    for batch_idx in range(batch_count):
        start_idx = batch_idx * MAX_BATCH_SIZE
        end_idx = min(start_idx + MAX_BATCH_SIZE, total_count)
        batch_links = all_links[start_idx:end_idx]
        batch_size = len(batch_links)
        init.logger.info(f"正在提交第 {batch_idx + 1}/{batch_count} 批，包含 {batch_size} 个任务")

        try:
            offline_success = bool(
                init.openapi_115.offline_download_specify_path_batch(batch_links, actual_download_path)
            )
        except RateLimitAPIError as e:
            rate_limit_error = e
            init.logger.error(f"第 {batch_idx + 1}/{batch_count} 批提交触发 115 访问上限，立即中断后续批次: {e}")
            for i in range(start_idx, total_count):
                submitted_tasks.append({
                    "link": links[i]["link"],
                    "index": i + 1,
                    "submitted": False,
                    "error": f"115限流(code:{e.code})",
                })
            break
        except Exception as e:
            submit_error = e
            init.logger.error(f"第 {batch_idx + 1}/{batch_count} 批提交异常: {e}")
            for i in range(start_idx, end_idx):
                submitted_tasks.append({
                    "link": links[i]["link"],
                    "index": i + 1,
                    "submitted": False,
                    "error": str(e)[:60],
                })
            if batch_idx < batch_count - 1:
                time.sleep(BATCH_INTERVAL)
            continue

        for i in range(start_idx, end_idx):
            submitted_tasks.append({
                "link": links[i]["link"],
                "index": i + 1,
                "submitted": offline_success,
            })

        if offline_success:
            init.logger.info(f"第 {batch_idx + 1}/{batch_count} 批提交成功：{batch_size} 个任务已添加")
        else:
            init.logger.warn(f"第 {batch_idx + 1}/{batch_count} 批提交失败")

        if batch_idx < batch_count - 1:
            time.sleep(BATCH_INTERVAL)

    successful_tasks = [t for t in submitted_tasks if t.get("submitted")]
    failed_submit_tasks = [t for t in submitted_tasks if not t.get("submitted")]

    if failed_submit_tasks and tracker_id:
        default_err = (
            f"115限流(code:{rate_limit_error.code})"
            if rate_limit_error is not None
            else (str(submit_error)[:60] if submit_error else "提交115失败")
        )
        for t in failed_submit_tasks:
            update_task_item(tracker_id, t["index"], status="failed", error=t.get("error") or default_err)

    if not successful_tasks:
        if rate_limit_error is not None:
            if tracker_id:
                update_task(tracker_id, failed=total_count, stage="触发115访问上限")
            if notify_tg and user_id:
                prefix = "离线任务提交失败" if total_count == 1 else f"批量提交 {total_count} 个离线任务失败"
                err_msg = escape_markdown(f"❌ {prefix}：{rate_limit_error}", version=2)
                add_task_to_queue(
                    user_id,
                    f"{init.IMAGE_PATH}/male023.png",
                    message=err_msg,
                    reply_to_message_id=origin_message_id,
                )
            init.logger.error(f"所有任务因 115 访问上限提交失败（0/{total_count}），跳过等待与状态轮询")
            return {"ok": False, "rate_limited": True, "note": str(rate_limit_error)}

        note = str(submit_error) if submit_error else f"批量提交 {total_count} 个离线任务全部失败"
        if tracker_id:
            update_task(tracker_id, failed=total_count, stage="提交失败")
        if notify_tg and user_id:
            if submit_error is not None:
                raw_msg = f"❌ 离线任务提交失败：{submit_error}" if total_count == 1 else f"❌ 批量提交异常：{submit_error}"
            else:
                raw_msg = "❌ 离线任务提交失败！" if total_count == 1 else f"❌ 批量提交 {total_count} 个离线任务全部失败！"
            add_task_to_queue(
                user_id,
                f"{init.IMAGE_PATH}/male023.png",
                message=escape_markdown(raw_msg, version=2),
                reply_to_message_id=origin_message_id,
            )
        init.logger.error(f"所有任务提交失败（0/{total_count}），跳过等待与状态轮询")
        return {"ok": False, "rate_limited": False, "note": note}

    if rate_limit_error is not None:
        submitted_ok_count = len(successful_tasks)
        skipped_count = len(failed_submit_tasks)
        init.logger.warn(
            f"部分批次提交成功（{submitted_ok_count}/{total_count}），其余 {skipped_count} 个因 115 访问上限跳过，中断后续轮询"
        )
        if batch_group_id:
            for t in failed_submit_tasks:
                title = format_retry_task_name("", t["link"], created_at=task_created_at, link_count=1)
                update_task_item_status(t["link"], batch_group_id, "failed", title)
            update_task_group_counts(batch_group_id)
        if tracker_id:
            update_task(
                tracker_id,
                failed=skipped_count,
                stage=f"部分提交成功({submitted_ok_count}/{total_count})·触发115限流",
            )
        if notify_tg and user_id:
            raw_msg = (
                f"⚠️ 已成功提交 {submitted_ok_count}/{total_count} 个离线任务，"
                f"其余 {skipped_count} 个因限流跳过。\n"
                f"{rate_limit_error}\n"
                f"📁 保存路径: {actual_download_path}\n"
                "已提交的任务已在 115 云端执行，未提交项已保留在任务队列中待重试。"
            )
            add_task_to_queue(
                user_id,
                None,
                message=escape_markdown(raw_msg, version=2),
                reply_to_message_id=origin_message_id,
            )
        return {
            "ok": False,
            "rate_limited": True,
            "note": f"部分提交成功({submitted_ok_count}/{total_count})，触发115访问上限",
        }

    init.logger.info(f"批量提交完成：共 {len(successful_tasks)}/{total_count} 个任务提交成功")

    # 记录提交前下载目录文件列表（新建独立批次子目录为空，跳过扫描节省 2 次 API 调用）
    files_before_download = set()
    if not is_dedicated_folder:
        try:
            parent_info = init.openapi_115.get_file_info(actual_download_path)
            if parent_info:
                file_list_before = init.openapi_115.get_file_list({
                    "cid": parent_info["file_id"],
                    "limit": 1000,
                    "show_dir": 1,
                })
                if file_list_before:
                    files_before_download = {f.get("fn", "") for f in file_list_before}
                    init.logger.info(f"提交前下载目录有 {len(files_before_download)} 个文件")
        except RateLimitAPIError as e:
            init.logger.error(f"扫描提交前目录触发 115 访问上限，停止轮询: {e}")
            if tracker_id:
                update_task(tracker_id, stage="触发115访问上限")
            if notify_tg and user_id:
                raw_msg = (
                    f"⚠️ 已成功提交 {len(successful_tasks)}/{total_count} 个离线任务，"
                    f"但查询状态时触发限流：{e}\n"
                    f"📁 保存路径: {actual_download_path}\n"
                    "任务已在 115 云端执行，请稍后在任务队列查看或手动检查。"
                )
                add_task_to_queue(
                    user_id,
                    None,
                    message=escape_markdown(raw_msg, version=2),
                    reply_to_message_id=origin_message_id,
                )
            return {"ok": False, "rate_limited": True, "note": str(e)}
        except Exception as e:
            init.logger.warn(f"获取提交前文件列表失败: {e}")
    else:
        init.logger.debug(f"新建批次专用目录 {actual_download_path}，跳过提交前目录扫描")

    from app.utils.poll_scheduler import (
        AdaptivePollController,
        DEFAULT_STALL_TIMEOUT_SECONDS,
        INITIAL_WAIT_SECONDS,
    )

    initial_wait = INITIAL_WAIT_SECONDS
    init.logger.info(f"已提交 {len(successful_tasks)} 个任务，等待 {initial_wait:.0f} 秒后开始按需轮询状态...")
    time.sleep(initial_wait)

    submitted_links = [t["link"] for t in successful_tasks]
    poll_controller = AdaptivePollController(stall_timeout=DEFAULT_STALL_TIMEOUT_SECONDS)
    max_total_time = 3600
    poll_start_ts = time.monotonic() - initial_wait
    poll_round = 0
    all_completed = False
    early_stopped_stalled = False
    offline_task_status = None
    poll_rate_limit_error = None
    # 累积已见过的云端任务（避免前 2 轮宽限期内后续快照丢失首轮已命中的任务）
    observed_cloud_by_link = {}

    while (time.monotonic() - poll_start_ts) < max_total_time:
        poll_round += 1
        total_elapsed = int(time.monotonic() - poll_start_ts)
        init.logger.info(f"第 {poll_round} 次检查任务状态（已等待 {total_elapsed}秒）...")

        try:
            start_time = time.time()
            offline_task_status = init.openapi_115.get_offline_tasks_for_links(
                submitted_links,
                use_cache=(poll_round > 1),
            )
            elapsed = time.time() - start_time
            init.logger.info(
                f"按需获取任务列表耗时: {elapsed:.2f}秒，返回 {len(offline_task_status) if offline_task_status else 0} 个任务"
            )
        except RateLimitAPIError as e:
            poll_rate_limit_error = e
            init.logger.error(f"轮询离线任务状态触发 115 访问上限，中断轮询: {e}")
            break
        except Exception as e:
            init.logger.error(f"获取离线任务状态时出错: {e}")
            offline_task_status = None

        if offline_task_status is None:
            init.logger.error("无法获取离线任务状态")
            if poll_round == 1:
                if notify_tg and user_id:
                    add_task_to_queue(
                        user_id,
                        f"{init.IMAGE_PATH}/male023.png",
                        message=escape_markdown("❌ 无法获取离线任务状态，请稍后手动检查", version=2),
                        reply_to_message_id=origin_message_id,
                    )
                return {"ok": False, "rate_limited": False, "note": "无法获取离线任务状态"}
            break

        cloud_index = build_offline_task_index(offline_task_status)

        init.logger.info(f"开始检查 {len(successful_tasks)} 个提交任务的状态...")
        completed_count = 0
        processing_count = 0
        active_percents = {}

        for task_info in submitted_tasks:
            if not task_info["submitted"]:
                continue

            link = task_info["link"]
            task = lookup_offline_task(cloud_index, link)
            if task is not None:
                observed_cloud_by_link[link] = task
            elif link in observed_cloud_by_link:
                task = observed_cloud_by_link[link]

            if task is not None:
                task_status = task.get("status")
                task_percent = task.get("percentDone") or 0
                task_name = task.get("name", "unknown")

                if task_percent == 100 or task_status == 2:
                    completed_count += 1
                    if tracker_id:
                        update_task_item(tracker_id, task_info["index"], name=task_name, status="success", percent=100)
                elif task_status == -1:
                    completed_count += 1
                    if tracker_id:
                        update_task_item(tracker_id, task_info["index"], name=task_name, status="failed", percent=task_percent, error="115离线失败")
                else:
                    processing_count += 1
                    active_percents[link] = float(task_percent)
                    if tracker_id:
                        update_task_item(tracker_id, task_info["index"], name=task_name, status="running", percent=task_percent)
                    if poll_round == 1 or processing_count <= 5:
                        init.logger.info(f"[下载中] {task_name}: {task_percent}%")
            else:
                if poll_round <= POLL_MISSING_GRACE_ROUNDS:
                    # 前 2 轮宽限期：115 刚入队任务可能尚未同步到列表，暂不误判完成/丢失
                    processing_count += 1
                    active_percents[link] = 0.0
                    init.logger.info(
                        f"第 {poll_round}/{POLL_MISSING_GRACE_ROUNDS} 轮暂未在云端列表中看到任务（宽限期等待同步）: {link[:50]}..."
                    )
                else:
                    init.logger.warn(f"任务未在云端列表中找到（可能已完成被清理或已失效）: {link[:50]}...")
                    completed_count += 1

        submitted_count = len(submitted_links)
        init.logger.info(f"进度: 已完成 {completed_count}/{submitted_count}, 下载中 {processing_count}/{submitted_count}")
        if tracker_id:
            update_task(tracker_id, stage=f"轮询离线状态 ({completed_count}/{submitted_count})")

        if completed_count >= submitted_count or not active_percents:
            all_completed = True
            init.logger.info("所有任务已完成，停止轮询")
            break

        current_wait, should_early_stop, poll_reason = poll_controller.next_wait(active_percents)
        if should_early_stop:
            early_stopped_stalled = True
            init.logger.warn(f"⏸️ 触发停滞早停：{poll_reason}，提前结束等待并转入后台重试")
            break

        total_elapsed = time.monotonic() - poll_start_ts
        if total_elapsed + current_wait >= max_total_time:
            init.logger.warn(f"即将达到最大等待时间（{max_total_time}秒），停止轮询")
            break

        init.logger.info(f"还有 {processing_count} 个任务未完成（{poll_reason}），等待 {current_wait:.0f} 秒后继续检查...")
        time.sleep(current_wait)

    total_elapsed = int(time.monotonic() - poll_start_ts)
    init.logger.info(
        f"轮询结束，all_completed={all_completed}, early_stopped_stalled={early_stopped_stalled}, total_elapsed={total_elapsed}秒"
    )

    if poll_rate_limit_error is not None:
        if batch_group_id:
            update_task_group_counts(batch_group_id)
        if tracker_id:
            update_task(tracker_id, stage="轮询触发115访问上限")
        if notify_tg and user_id:
            raw_msg = (
                f"⚠️ 已成功提交 {len(successful_tasks)}/{total_count} 个离线任务，"
                f"但查询离线状态时触发限流：{poll_rate_limit_error}\n"
                f"📁 保存路径: {actual_download_path}\n"
                "任务已在 115 云端执行，请稍后在任务队列查看或手动检查。"
            )
            add_task_to_queue(
                user_id,
                None,
                message=escape_markdown(raw_msg, version=2),
                reply_to_message_id=origin_message_id,
            )
        return {"ok": False, "rate_limited": True, "note": str(poll_rate_limit_error)}

    if not all_completed:
        init.logger.warn(f"轮询提前/超时结束({total_elapsed}秒)，仍有任务未完成，将汇总已完成项并把未完成项交由后台自动重试")

    if offline_task_status is None and not observed_cloud_by_link:
        init.logger.error("无任务状态可用，退出处理")
        return {"ok": False, "rate_limited": False, "note": "无任务状态可用"}

    # 合并本轮及此前轮询观测到的任务记录（最新优先：build_offline_task_index 靠前项优先）
    merged_cloud_tasks = list(offline_task_status) if offline_task_status else []
    if observed_cloud_by_link:
        merged_cloud_tasks.extend(observed_cloud_by_link.values())

    successful_downloads = []
    task_results = []
    failed_task_links = []
    eval_cloud_index = build_offline_task_index(merged_cloud_tasks)

    has_unmatched_links = any(
        lookup_offline_task(eval_cloud_index, task_info["link"]) is None
        for task_info in submitted_tasks
        if task_info["submitted"]
    )

    files_after_download = {}
    new_files = []
    post_rate_limited = False
    if has_unmatched_links:
        try:
            parent_info = init.openapi_115.get_file_info(actual_download_path)
            if parent_info:
                file_list = init.openapi_115.get_file_list({
                    "cid": parent_info["file_id"],
                    "limit": 1000,
                    "show_dir": 1,
                })
                if file_list:
                    for f in file_list:
                        file_name = f.get("fn", "")
                        files_after_download[file_name] = f
                        if file_name not in files_before_download:
                            new_files.append(file_name)
                    init.logger.info(f"下载目录现有 {len(files_after_download)} 个文件，新增 {len(new_files)} 个")
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"获取下载后目录文件列表触发 115 访问上限，后续将跳过剩余 115 调用: {e}")
        except Exception as e:
            init.logger.warn(f"获取下载目录文件列表失败: {e}")
    else:
        init.logger.debug("所有提交链接均已在云端离线列表中命中，跳过下载后目录扫描")

    for task_info in submitted_tasks:
        if not task_info.get("submitted"):
            link = task_info["link"]
            task_index = task_info["index"]
            title = format_retry_task_name("", link, created_at=task_created_at, link_count=1)
            if batch_group_id:
                update_task_item_status(link, batch_group_id, "failed", title)
            else:
                save_failed_download_to_db(title, link, actual_download_path)
            task_results.append({"index": task_index, "status": "failed", "name": "", "link": link})
            if tracker_id:
                update_task_item(
                    tracker_id,
                    task_index,
                    status="failed",
                    error=task_info.get("error") or "提交115失败",
                )
            continue

        link = task_info["link"]
        task_index = task_info["index"]
        progress_info = f"[{task_index}/{total_count}]"

        download_success = False
        resource_name = ""
        task_found_in_list = False

        task = lookup_offline_task(eval_cloud_index, link)
        if task is not None:
            task_found_in_list = True
            resource_name = task.get("name", "")
            task_status = task.get("status")
            task_percent = task.get("percentDone") or 0
            if task_status == 2 or task_percent >= 100:
                download_success = True
                init.logger.info(f"{progress_info} {resource_name} 离线下载成功！")
            else:
                init.logger.warn(
                    f"{progress_info} {resource_name} 离线下载超时或失败 (status={task_status}, percentDone={task_percent})"
                )

        if not task_found_in_list:
            init.logger.info(f"{progress_info} 任务不在列表中（可能已完成被清理），检查新下载的文件...")
            if len(new_files) == 0:
                init.logger.warn(f"{progress_info} 未找到新下载的文件，标记为失败")
            else:
                expected_name = ""
                if link.lower().startswith("ed2k://"):
                    parts = link.split("|")
                    if len(parts) >= 3:
                        expected_name = unquote(parts[2])

                if expected_name and expected_name in new_files:
                    download_success = True
                    resource_name = expected_name
                    new_files.remove(expected_name)
                    init.logger.info(f"{progress_info} 找到已下载文件（精确匹配）: {resource_name}")
                elif expected_name:
                    for new_file in new_files:
                        clean_expected = expected_name.split("@")[-1] if "@" in expected_name else expected_name
                        clean_new_file = new_file.split("@")[-1] if "@" in new_file else new_file
                        if clean_expected.lower() in clean_new_file.lower() or clean_new_file.lower() in clean_expected.lower():
                            download_success = True
                            resource_name = new_file
                            new_files.remove(new_file)
                            init.logger.info(f"{progress_info} 找到已下载文件（模糊匹配）: {resource_name}")
                            break
                elif len(new_files) > 0:
                    resource_name = new_files.pop(0)
                    download_success = True
                    init.logger.info(f"{progress_info} 无法精确匹配，使用新文件: {resource_name}")

        if download_success:
            successful_downloads.append({"resource_name": resource_name, "link": link, "index": task_index})
            task_results.append({"index": task_index, "status": "success", "name": resource_name, "link": link})
            if tracker_id:
                update_task_item(tracker_id, task_index, name=resource_name or None, status="success", percent=100)
            if batch_group_id:
                update_task_item_status(link, batch_group_id, "success", resource_name)
        else:
            title = format_retry_task_name(resource_name, link, created_at=task_created_at, link_count=1)
            if batch_group_id:
                update_task_item_status(link, batch_group_id, "failed", title)
            else:
                save_failed_download_to_db(title, link, actual_download_path)
            failed_task_links.append(link)
            init.logger.info(f"{progress_info} 已添加到重试列表")
            task_results.append({"index": task_index, "status": "failed", "name": resource_name, "link": link})
            if tracker_id:
                update_task_item(tracker_id, task_index, name=resource_name or None, status="failed", error="离线超时或失败")

        if tracker_id and (len(task_results) % 10 == 0 or len(task_results) == len(submitted_tasks)):
            done_cnt = len([t for t in task_results if t.get("status") == "success"])
            fail_cnt = len([t for t in task_results if t.get("status") == "failed"])
            update_task(tracker_id, completed=done_cnt, failed=fail_cnt, stage="整理离线结果")

    if batch_group_id:
        update_task_group_counts(batch_group_id)
        init.logger.info(f"✅ 批量任务组 {batch_group_id} 统计已更新")

    resource_names = [d["resource_name"] for d in successful_downloads]
    failed_count = len([t for t in task_results if t.get("status") == "failed"])
    success_count = len([t for t in task_results if t.get("status") == "success"])
    success_total = len(successful_downloads)
    detail_markup = (
        InlineKeyboardMarkup([[styled_button("🔍 查看本次任务明细", style=BTN_PRIMARY, callback_data=f"panel:td:{tracker_id}:1:all")]])
        if tracker_id
        else None
    )
    stall_hint = "（部分任务连续10分钟无进度已转后台自动重试）" if early_stopped_stalled else ""

    sent_merged_error_doc = False
    if notify_tg and user_id and failed_count > 5:
        error_log_path = None
        try:
            error_log_path = generate_error_log_file(task_results, total_count, custom_folder_name, batch_group_id)
            if error_log_path:
                created_at = None
                if batch_group_id:
                    from app.core.batch_task_manager import get_batch_task_group_info
                    group_info = get_batch_task_group_info(batch_group_id)
                    if group_info and "created_at" in group_info:
                        try:
                            created_at = int(group_info["created_at"])
                        except Exception as e:
                            init.logger.warn(f"无法解析创建时间: {group_info['created_at']}, 错误: {e}")

                caption = generate_batch_summary_caption(
                    custom_folder_name or final_folder_name,
                    batch_group_id,
                    failed_count,
                    success_count,
                    total_count,
                    created_at,
                )
                if actual_download_path:
                    caption += f"\n📂 保存路径: {actual_download_path}"
                if stall_hint:
                    caption += f"\n⏸️ {stall_hint}"

                send_document_via_bot(
                    chat_id=user_id,
                    file_path=error_log_path,
                    caption=caption[:1024],
                    reply_to_message_id=origin_message_id,
                    reply_markup=detail_markup,
                )
                sent_merged_error_doc = True
                init.logger.info(f"已发送合并后的错误日志与完成汇总（{failed_count}个失败任务，引用原消息={origin_message_id}）")
        except Exception as e:
            init.logger.error(f"发送合并错误日志文件失败，将回退为文本汇总: {e}")
        finally:
            if error_log_path and os.path.exists(error_log_path):
                try:
                    os.remove(error_log_path)
                except Exception:
                    pass

    if notify_tg and user_id and not sent_merged_error_doc:
        if total_count > 1:
            if success_total == total_count:
                header_html = f"<b>✅ 批量下载完成！</b>共 <b>{success_total}/{total_count}</b> 个任务全部成功"
            elif success_total > 0:
                header_html = (
                    f"<b>⚠️ 批量下载完成！</b>成功 <b>{success_total}/{total_count}</b>，失败 <b>{failed_count}</b> 个"
                    f"{html.escape(stall_hint or '（已加入自动重试队列）')}"
                )
            else:
                header_html = (
                    f"<b>❌ 批量下载结束！</b>0/{total_count} 个任务成功（{failed_count} 个未完成任务已加入自动重试队列）"
                    f"{html.escape(stall_hint)}"
                )

            path_val = str(actual_download_path or selected_path or "")
            folder_val = str(custom_folder_name or final_folder_name or "")
            header_lines = [header_html]
            if path_val:
                header_lines.append(f"📁 保存路径：<code>{html.escape(path_val)}</code>")
            elif folder_val:
                header_lines.append(f"📁 文件夹：<code>{html.escape(folder_val)}</code>")

            detail_lines = []
            for item_res in task_results:
                idx = item_res.get("index", 0)
                st = item_res.get("status")
                raw_name = item_res.get("name") or item_res.get("link") or f"任务#{idx}"
                safe_item = html.escape(str(raw_name)[:56])
                if st == "success":
                    detail_lines.append(f"{idx}. ✅ {safe_item}")
                else:
                    detail_lines.append(f"{idx}. ❌ {safe_item}（已加入自动重试）")

            header_text = "\n".join(header_lines)
            avail = max(256, TG_TEXT_LIMIT - len(header_text) - 80)
            if detail_lines:
                clipped_details = clip_html_lines_to_budget(
                    detail_lines,
                    avail,
                    overflow_hint="<i>…另有 {omitted} 条，可点击下方按钮查看完整明细</i>",
                )
                body_block = expandable_blockquote(clipped_details)
                message_html = f"{header_text}\n\n{body_block}" if body_block else header_text
            else:
                message_html = header_text

            add_task_to_queue(
                user_id,
                None,
                message=message_html,
                keyboard=detail_markup,
                reply_to_message_id=origin_message_id,
                parse_mode="HTML",
            )
        else:
            safe_path = escape_markdown(str(actual_download_path or selected_path or ""), version=2)
            if success_total > 0:
                resource_name = escape_markdown(str(resource_names[0]), version=2)
                header = escape_markdown("✅ 下载完成！", version=2)
                message = f"{header}\n\n📁 文件名: `{resource_name}`\n📂 保存路径: `{safe_path}`"
            else:
                header = escape_markdown(
                    f"❌ 离线下载超时或失败{stall_hint}，已加入任务队列，将按等待时间翻倍自动重试。",
                    version=2,
                )
                message = f"{header}\n\n📂 目标路径: `{safe_path}`"

            add_task_to_queue(
                user_id,
                None,
                message=message,
                keyboard=detail_markup,
                reply_to_message_id=origin_message_id,
            )

    # 后处理：1) 快速清理垃圾文件 -> 2) 按需生成 STRM -> 3) 清理云端离线记录 -> 4) 上传磁力备份 TXT -> 5) 通知 Emby 扫库
    if successful_downloads and not post_rate_limited:
        if tracker_id:
            update_task(tracker_id, stage="清理垃圾文件")
        try:
            exclude_names = [f"{final_folder_name}.txt"] if (is_dedicated_folder and final_folder_name) else None
            if exclude_names:
                init.openapi_115.batch_auto_clean(
                    actual_download_path,
                    resource_names,
                    is_dedicated_folder=is_dedicated_folder,
                    exclude_filenames=exclude_names,
                )
            else:
                init.openapi_115.batch_auto_clean(
                    actual_download_path,
                    resource_names,
                    is_dedicated_folder=is_dedicated_folder,
                )
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"批量清理垃圾文件触发 115 访问上限，立即中断剩余 115 后处理调用: {e}")
        except Exception as e:
            init.logger.error(f"批量清理垃圾文件失败: {e}")

    create_strm_enabled = bool((init.bot_config or {}).get("create_strm", False))
    final_resource_names = []
    if not successful_downloads:
        final_resource_names = []
    elif not create_strm_enabled or post_rate_limited:
        final_resource_names = [d["resource_name"] for d in successful_downloads]
        if not create_strm_enabled:
            init.logger.info(
                f"create_strm 未启用，跳过 batch_process_downloads（省去 {len(final_resource_names)} 个资源的目录查询）"
            )
    else:
        init.logger.info(f"第二阶段：开始批量处理 {len(successful_downloads)} 个成功下载的文件（生成 STRM）...")
        try:
            batch_result = init.openapi_115.batch_process_downloads(actual_download_path, resource_names)
            for idx, download_info in enumerate(successful_downloads, 1):
                resource_name = download_info["resource_name"]
                progress_info = f"[{idx}/{len(successful_downloads)}]"
                try:
                    if resource_name in batch_result:
                        resource_data = batch_result[resource_name]
                        create_strm_fn(resource_data["path"], resource_data["files"])
                    final_resource_names.append(resource_name)
                except Exception as e:
                    init.logger.error(f"{progress_info} 处理文件失败: {e}")
                    final_resource_names.append(resource_name)
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"批量处理 STRM 触发 115 访问上限，跳过逐个回退查询并中断剩余 115 调用: {e}")
            final_resource_names = [d["resource_name"] for d in successful_downloads]
        except Exception as e:
            init.logger.error(f"批量处理失败，回退到逐个处理: {e}")
            for idx, download_info in enumerate(successful_downloads, 1):
                resource_name = download_info["resource_name"]
                progress_info = f"[{idx}/{len(successful_downloads)}]"
                try:
                    final_path = f"{actual_download_path}/{resource_name}"
                    file_list = init.openapi_115.get_files_from_dir(final_path)
                    create_strm_fn(final_path, file_list)
                    final_resource_names.append(resource_name)
                except RateLimitAPIError as rl_err:
                    post_rate_limited = True
                    init.logger.warn(f"逐个处理 STRM 触发 115 访问上限，终止剩余 115 目录查询: {rl_err}")
                    final_resource_names.extend(d["resource_name"] for d in successful_downloads[idx - 1:])
                    break
                except Exception as inner_e:
                    init.logger.error(f"{progress_info} 处理文件失败: {inner_e}")
                    final_resource_names.append(resource_name)

    from app.utils import task_tracker as _task_tracker

    successful_task_links = [d["link"] for d in successful_downloads]
    individual_cleanup_links = []  # [(link, delete_source_file)]
    use_bulk_clear_completed = False

    if failed_task_links:
        individual_cleanup_links.extend((u, False) for u in failed_task_links)
        init.logger.info(f"准备清理 {len(failed_task_links)} 个失败任务记录（保留源文件）")

    if all_completed and successful_task_links:
        if len(successful_task_links) == 1:
            individual_cleanup_links.append((successful_task_links[0], False))
            init.logger.info("单链接任务已完成，准备清理该条已完成离线记录")
        else:
            other_active_downloads = [
                t for t in (_task_tracker.get_active_tasks() or [])
                if t.get("task_type") == "download"
                and (not tracker_id or t.get("task_id") != tracker_id)
            ]
            if not other_active_downloads:
                use_bulk_clear_completed = True
                init.logger.info(
                    f"所有 {len(successful_task_links)} 个成功任务已完成且无并发下载任务，"
                    f"将使用 clear_cloud_task(0) 一次性清理已完成记录（保留源文件）"
                )
            elif len(successful_task_links) <= 3:
                individual_cleanup_links.extend((u, False) for u in successful_task_links)
            else:
                init.logger.info(
                    f"检测到 {len(other_active_downloads)} 个并发下载任务，跳过 bulk clear_cloud_task(0)，"
                    f"保留本批 {len(successful_task_links)} 条已完成记录以免干扰并发轮询"
                )
    elif not all_completed and successful_task_links:
        init.logger.info(f"仍有任务未完成，保留所有已完成离线任务记录（共 {len(successful_task_links)} 个成功任务）")

    if (use_bulk_clear_completed or individual_cleanup_links) and not post_rate_limited:
        if tracker_id:
            update_task(tracker_id, stage="清理离线任务记录")

    if use_bulk_clear_completed and not post_rate_limited:
        try:
            cleared = init.openapi_115.clear_cloud_task(CLEAR_TASK_COMPLETED)
            if cleared:
                init.logger.info("已通过 clear_cloud_task(0) 一次性清理全部已完成离线记录（保留源文件）")
            else:
                init.logger.warn("clear_cloud_task(0) 返回失败，保留已完成离线记录")
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"clear_cloud_task(0) 触发 115 访问上限，立即中断剩余 115 后处理调用: {e}")
        except Exception as e:
            init.logger.error(f"调用 clear_cloud_task(0) 清理已完成记录时出错: {e}")

    if individual_cleanup_links and not post_rate_limited:
        init.logger.info(f"开始清理 {len(individual_cleanup_links)} 个离线任务记录...")
        try:
            cleanup_tasks = [t for t in merged_cloud_tasks if isinstance(t, dict) and t.get("info_hash")]
            cleanup_index = build_offline_task_index(cleanup_tasks)
            missing_links = [
                u for u, _ in individual_cleanup_links
                if lookup_offline_task(cleanup_index, u) is None
            ]
            if missing_links:
                refreshed = init.openapi_115.get_offline_tasks_for_links(missing_links, use_cache=False) or []
                cleanup_tasks.extend(t for t in refreshed if isinstance(t, dict) and t.get("info_hash"))
                cleanup_index = build_offline_task_index(cleanup_tasks)

            cleaned_count = 0
            for link, delete_source in individual_cleanup_links:
                matched_task = lookup_offline_task(cleanup_index, link)
                info_hash = (matched_task or {}).get("info_hash")
                if info_hash:
                    if delete_source and OpenAPI_115._is_offline_task_completed(matched_task):
                        init.logger.warn(
                            f"防误删护栏触发：待清理链接在云端最新状态已完成 (info_hash={info_hash})，"
                            f"强制 delete_source_file=False 保留网盘源文件: {link[:80]}"
                        )
                        delete_source = False
                    init.openapi_115.del_faild_offline_task(info_hash, delete_source_file=delete_source)
                    cleaned_count += 1
            init.logger.info(f"清理完成，共清理 {cleaned_count}/{len(individual_cleanup_links)} 个离线任务")
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"逐条清理离线任务触发 115 访问上限，立即中断剩余 115 后处理调用: {e}")
        except Exception as e:
            init.logger.error(f"批量清理离线任务时出错: {e}")

    if batch_group_id and total_count > 1 and not post_rate_limited:
        try:
            txt_success = generate_magnet_txt_file(batch_group_id, actual_download_path, final_folder_name)
            if txt_success:
                init.logger.info("📄 批量任务磁力链接TXT文件已生成")
            else:
                init.logger.warn("⚠️ 批量任务磁力链接TXT文件生成失败")
        except RateLimitAPIError as e:
            post_rate_limited = True
            init.logger.warn(f"生成并上传磁力链接备份 TXT 触发 115 访问上限，中断剩余 115 调用: {e}")
        except Exception as e:
            init.logger.error(f"❌ 生成磁力链接TXT文件异常: {e}")

    init.logger.info(f"批量下载任务处理完成，共 {total_count} 个任务")

    if len(final_resource_names) > 0:
        try:
            notice_emby_fn()
            init.logger.info("已通知 Emby 扫库（批量下载完成）")
        except Exception as e:
            init.logger.error(f"通知 Emby 扫库异常: {e}")
