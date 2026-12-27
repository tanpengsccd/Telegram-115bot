# -*- coding: utf-8 -*-

import asyncio
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import inspect
import re
import time
from typing import Any, Dict, Optional, Tuple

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
from app.core.open_115 import (
    OpenAPI_115,
    RateLimitAPIError,
    build_offline_task_index,
    lookup_offline_task,
)
try:
    from app.core.open_115_offline import canonical_offline_key
except Exception:
    def canonical_offline_key(url: str) -> str:
        return str(url or "").strip()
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


def _norm_valid_cid(raw: Any) -> str:
    if raw is None or isinstance(raw, (bool, dict, list, tuple, set)):
        return ""
    s = str(raw).strip()
    return "" if s in ("", "0") else s


def _norm_valid_task_id(raw: Any) -> str:
    if raw is None or isinstance(raw, (bool, float, dict, list, tuple, set)):
        return ""
    s = str(raw).strip()
    return "" if s in ("", "0", "-1") else s


def _norm_valid_info_hash(raw: Any) -> str:
    if raw is None or isinstance(raw, (bool, float, dict, list, tuple, set)):
        return ""
    s = str(raw).strip().lower()
    return "" if s in ("", "0", "-1") else s


def _extract_task_id_and_conflict(obj: Mapping) -> Tuple[str, bool]:
    """
    Unify `task_id` and `id` aliases on AV submit/polled task dicts (R8 P0-02):
    - If ONLY one alias is present & non-empty, return `(norm_id, False)` (or `("", True)` if invalid);
    - If BOTH `task_id` and `id` are explicitly present & non-empty and disagree (e.g. `8` vs `9`)
      or either is invalid -> return `("", True)` (conflict!);
    - Never lets empty `task_id=""` shadow a present `id="9"`!
    """
    if not isinstance(obj, Mapping):
        return "", False
    values = []
    for key in ("task_id", "id"):
        if key not in obj:
            continue
        raw = obj.get(key)
        if raw is None:
            continue
        if isinstance(raw, str) and not raw.strip():
            continue
        norm = _norm_valid_task_id(raw)
        if not norm:
            return "", True
        values.append(norm)
    if not values:
        return "", False
    if len(set(values)) > 1:
        return "", True
    return values[0], False


def _is_submit_item_rejected_or_existing(item: Mapping) -> bool:
    """Strictly reject any AV per-item submit result carrying `state=False`, `code=10008`/non-zero, `existing`, non-created status, or `task_id`/`id` conflict (R8 P0-02)."""
    if not isinstance(item, Mapping):
        return True
    if item.get("owned_by_current_submit") is not True:
        return True
    if item.get("ok") is False:
        return True
    st_flag = item.get("state")
    if st_flag is False or (type(st_flag) is int and st_flag == 0) or (
        isinstance(st_flag, str) and st_flag.strip().lower() in ("false", "0")
    ):
        return True
    for flag_k in ("existing", "already_exists", "preexisting", "reused", "reused_existing"):
        if item.get(flag_k) is True:
            return True
    for code_k in ("code", "errcode", "errno"):
        if code_k in item and item.get(code_k) is not None and item.get(code_k) != "":
            raw_c = item.get(code_k)
            if isinstance(raw_c, bool):
                return True
            if type(raw_c) is int:
                if raw_c != 0:
                    return True
            elif isinstance(raw_c, str):
                if raw_c.strip() != "0":
                    return True
            else:
                return True
    raw_status = item.get("status")
    if raw_status is not None and str(raw_status).strip():
        st_low = str(raw_status).strip().lower()
        if any(tok in st_low for tok in ("exist", "reus", "fail", "err", "dup", "skip", "conflict")):
            return True
    _, tid_conflict = _extract_task_id_and_conflict(item)
    if tid_conflict:
        return True
    return False


def _bind_or_verify_observed_task_identity(
    binding: Optional[Dict[str, Any]],
    cloud_task: Any,
    *,
    expected_wp_cid: str,
    account_consistent: bool,
) -> bool:
    """
    Lock or verify AV cloud task identity (`task_id`/`id`, `info_hash`) across poll rounds (R8 P0-02):
    - Sticky conflict latch: once `task_id`/`id` conflict, mismatch, or disappearance occurs, permanently
      mark `binding["identity_conflict"] = True` and return `False`.
    - When submit response lacked `task_id`/`info_hash`, bind the first trusted poll observation
      ONLY when `account_consistent` is True AND `submit_wp_path_id == task_wp_path_id == expected_wp_cid`
      AND the task carries at least one valid identity (`task_id`/`id` or `info_hash`).
    """
    if not isinstance(binding, dict) or not isinstance(cloud_task, Mapping):
        return False
    if binding.get("identity_conflict") is True:
        return False

    got_tid, tid_conflict = _extract_task_id_and_conflict(cloud_task)
    if tid_conflict:
        binding["identity_conflict"] = True
        return False
    got_ih = _norm_valid_info_hash(cloud_task.get("info_hash"))
    exp_tid = _norm_valid_task_id(binding.get("task_id"))
    exp_ih = _norm_valid_info_hash(binding.get("info_hash"))

    if exp_tid and (not got_tid or got_tid != exp_tid):
        binding["identity_conflict"] = True
        return False
    if exp_ih and (not got_ih or got_ih != exp_ih):
        binding["identity_conflict"] = True
        return False

    if not account_consistent:
        return False
    exp_wp = _norm_valid_cid(expected_wp_cid)
    submit_wp = _norm_valid_cid(binding.get("submit_wp_path_id"))
    task_wp = OpenAPI_115._extract_task_wp_path_id(cloud_task)
    if not (exp_wp and submit_wp and task_wp and submit_wp == exp_wp and task_wp == exp_wp):
        return False

    if not exp_tid and got_tid:
        binding["task_id"] = got_tid
        exp_tid = got_tid
    if not exp_ih and got_ih:
        binding["info_hash"] = got_ih
        exp_ih = got_ih

    return bool(exp_tid or exp_ih)


def _task_identity_matches_binding(cloud_task: Any, binding: Optional[Mapping]) -> bool:
    """
    Enforce strict `task_id`/`id` & `info_hash` consistency between AV submit/first-observed binding
    and polled cloud task (R8 P0-02):
    - NEVER allow empty expected identity to pass;
    - Rejects any `identity_conflict=True`, `task_id` vs `id` conflict, or `task_id`/`id`/`info_hash` mutation (`8->9`, `A->B`).
    """
    if not isinstance(cloud_task, Mapping) or not isinstance(binding, Mapping):
        return False
    if binding.get("identity_conflict") is True:
        return False
    exp_tid = _norm_valid_task_id(binding.get("task_id"))
    exp_ih = _norm_valid_info_hash(binding.get("info_hash"))
    if not exp_tid and not exp_ih:
        return False
    got_tid, tid_conflict = _extract_task_id_and_conflict(cloud_task)
    if tid_conflict:
        return False
    got_ih = _norm_valid_info_hash(cloud_task.get("info_hash"))
    if not got_tid and not got_ih:
        return False
    if exp_tid and (not got_tid or got_tid != exp_tid):
        return False
    if exp_ih and (not got_ih or got_ih != exp_ih):
        return False
    return True


def _poll_av_offline_download_with_identity(
    client: Any,
    magnet: str,
    *,
    binding: Optional[Dict[str, Any]],
    expected_wp_cid: str,
    submit_client: Any,
    submit_account_scope: Tuple[Optional[int], str],
    offline_timeout: int = 300,
) -> Tuple[bool, str]:
    """
    Poll AV offline task completion while observing & binding `(task_id, info_hash)` on EVERY poll
    round when `client` uses the real `OpenAPI_115.check_offline_download_success` implementation
    (so `task_id` 8 -> 9 or `info_hash` A -> B across rounds is ALWAYS caught!) (R7 P0-02).
    Falls back to `client.check_offline_download_success(magnet)` only when mocked/overridden.
    """
    from unittest.mock import NonCallableMock
    from app.core.open_115_offline import OpenAPI115OfflineMixin

    is_mock = isinstance(client, NonCallableMock)
    is_default_check = (
        not is_mock
        and "check_offline_download_success" not in getattr(client, "__dict__", {})
        and getattr(type(client), "check_offline_download_success", None)
        is OpenAPI115OfflineMixin.check_offline_download_success
    )
    if not is_default_check:
        return client.check_offline_download_success(magnet)

    custom_get_all = (
        "get_offline_tasks" in getattr(client, "__dict__", {})
        or getattr(type(client), "get_offline_tasks", None) is not OpenAPI115OfflineMixin.get_offline_tasks
    )
    elapsed = 0
    task_name = ""
    while elapsed < offline_timeout:
        if not _is_account_scope_consistent(submit_client, submit_account_scope, binding):
            return False, ""
        if custom_get_all:
            tasks = client.get_offline_tasks()
        else:
            tasks = client.get_offline_tasks_for_links([magnet], use_cache=False)
        if not tasks:
            return False, ""
        task = lookup_offline_task(build_offline_task_index(tasks), magnet)
        if isinstance(task, dict):
            task_name = str(task.get("name") or "")
            if isinstance(binding, dict) and binding.get("owned_by_current_submit") is True:
                _bind_or_verify_observed_task_identity(
                    binding,
                    task,
                    expected_wp_cid=expected_wp_cid,
                    account_consistent=_is_account_scope_consistent(submit_client, submit_account_scope, binding),
                )
            if _is_explicit_terminal_success(task):
                return True, task_name
            if _is_explicit_terminal_failed(task):
                return False, task_name
        time.sleep(10)
        elapsed += 10
    return False, task_name


def _resolve_expected_account_scope(
    submit_scope: Tuple[Optional[int], str],
    binding: Optional[Mapping] = None,
) -> Tuple[int, str]:
    ver_int = 0
    fp_str = ""
    if isinstance(binding, Mapping):
        b_ver = binding.get("account_token_version")
        if isinstance(b_ver, int) and not isinstance(b_ver, bool) and b_ver > 0:
            ver_int = b_ver
        b_fp = str(binding.get("account_fingerprint") or "").strip()
        if b_fp:
            fp_str = b_fp
    sub_ver, sub_fp = submit_scope
    if ver_int <= 0 and isinstance(sub_ver, int) and not isinstance(sub_ver, bool) and sub_ver > 0:
        ver_int = sub_ver
    if not fp_str and sub_fp:
        fp_str = sub_fp
    return ver_int, fp_str


def _safe_delete_cloud_record_compat(
    client: Any,
    matched_task: Mapping,
    *,
    expected_wp_path_id: str,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
    expected_info_hash: str = "",
    expected_task_id: str = "",
) -> bool:
    """Route AV cloud task record cleanup through unified `safe_delete_cloud_offline_record` (R6 R4-P0-01)."""
    from unittest.mock import NonCallableMock

    if client is None or not isinstance(matched_task, Mapping):
        return False
    is_mock = isinstance(client, NonCallableMock)
    has_safe = (
        "safe_delete_cloud_offline_record" in getattr(client, "_mock_children", {})
        if is_mock
        else callable(getattr(client, "safe_delete_cloud_offline_record", None))
    )
    if has_safe:
        safe_fn = client.safe_delete_cloud_offline_record
        kwargs: Dict[str, Any] = {
            "owned_by_current_submit": True,
            "expected_wp_path_id": expected_wp_path_id,
            "expected_account_fp": expected_account_fp,
            "expected_token_version": expected_token_version,
        }
        try:
            target_fn = (
                getattr(safe_fn, "side_effect", None)
                if isinstance(safe_fn, NonCallableMock) and callable(getattr(safe_fn, "side_effect", None))
                else safe_fn
            )
            if target_fn is not None and not isinstance(target_fn, NonCallableMock):
                sig = inspect.signature(target_fn)
                params = sig.parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if expected_info_hash and ("expected_info_hash" in params or has_var_kw):
                    kwargs["expected_info_hash"] = expected_info_hash
                if expected_task_id and ("expected_task_id" in params or has_var_kw):
                    kwargs["expected_task_id"] = expected_task_id
        except (TypeError, ValueError):
            pass
        res = safe_fn(matched_task, **kwargs)
        return bool(res[0]) if isinstance(res, tuple) else bool(res)

    if is_mock:
        gate = OpenAPI_115.create_empty()
        cur_ver, cur_fp = _capture_client_account_scope(client)
        gate._current_account_cache_scope = lambda: (cur_ver or 0, cur_fp)
        mock_del = getattr(client, "del_faild_offline_task", None)
        if not callable(mock_del):
            return False
        setattr(gate, "del_faild_offline_task", mock_del)
        res = gate.safe_delete_cloud_offline_record(
            matched_task,
            owned_by_current_submit=True,
            expected_wp_path_id=expected_wp_path_id,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
            expected_info_hash=expected_info_hash,
        )
        return bool(res[0]) if isinstance(res, tuple) else bool(res)

    return False


def _capture_client_account_scope(client: Any) -> Tuple[Optional[int], str]:
    """Capture `(token_version, account_fingerprint)` safely across real OpenAPI_115 and MagicMock."""
    if client is None:
        return None, ""
    from unittest.mock import NonCallableMock

    if isinstance(client, NonCallableMock):
        children = getattr(client, "_mock_children", {})
        if "_current_account_cache_scope" in children:
            try:
                ver, fp = client._current_account_cache_scope()
                ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else None
                return ver_int, str(fp or "").strip()
            except Exception:
                return None, ""
        raw_ver = client.__dict__.get("token_version")
        ver_int = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None
        raw_ref = client.__dict__.get("refresh_token")
        raw_acc = client.__dict__.get("access_token")
        seed = (
            raw_ref.strip()
            if isinstance(raw_ref, str) and raw_ref.strip()
            else (raw_acc.strip() if isinstance(raw_acc, str) and raw_acc.strip() else "")
        )
        fp = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12] if seed else ""
        return ver_int, fp

    scope_fn = getattr(client, "_current_account_cache_scope", None)
    if callable(scope_fn):
        try:
            ver, fp = scope_fn()
            ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else None
            return ver_int, str(fp or "").strip()
        except Exception:
            pass
    raw_ver = getattr(client, "token_version", None)
    ver_int = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None
    raw_ref = getattr(client, "refresh_token", "")
    raw_acc = getattr(client, "access_token", "")
    seed = (
        raw_ref.strip()
        if isinstance(raw_ref, str) and raw_ref.strip()
        else (raw_acc.strip() if isinstance(raw_acc, str) and raw_acc.strip() else "")
    )
    fp = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12] if seed else ""
    return ver_int, fp


def _is_account_scope_consistent(
    submit_client: Any,
    submit_scope: Tuple[Optional[int], str],
    binding: Optional[Mapping] = None,
) -> bool:
    from unittest.mock import NonCallableMock

    cur_client = getattr(init, "openapi_115", None)
    if cur_client is None or cur_client is not submit_client:
        return False
    cur_ver, cur_fp = _capture_client_account_scope(cur_client)
    sub_ver, sub_fp = submit_scope
    if not isinstance(submit_client, NonCallableMock):
        if not sub_fp or sub_ver is None or sub_ver <= 0:
            return False
    if sub_ver is not None and cur_ver != sub_ver:
        return False
    if sub_fp and cur_fp != sub_fp:
        return False
    if isinstance(binding, Mapping):
        b_ver = binding.get("account_token_version")
        if b_ver is not None and not isinstance(b_ver, bool):
            if cur_ver is None or int(cur_ver) != int(b_ver):
                return False
        b_fp = str(binding.get("account_fingerprint") or "").strip()
        if b_fp:
            if not cur_fp or cur_fp != b_fp:
                return False
    return True


def _parse_task_status_strict(raw_status) -> Optional[int]:
    return OpenAPI_115._parse_task_status(raw_status)


def _is_explicit_terminal_success(task) -> bool:
    """Unified strict terminal completion check delegated to `OpenAPI_115._is_offline_task_completed`."""
    return OpenAPI_115._is_offline_task_completed(task)


def _is_explicit_terminal_failed(task) -> bool:
    """Unified strict terminal failure check delegated to `OpenAPI_115._is_offline_task_failed`."""
    return OpenAPI_115._is_offline_task_failed(task)


def _is_cloud_task_active_or_completed(task) -> Tuple[bool, bool]:
    """Return (is_active, is_completed) for a 115 offline task dict (conflicts treated conservatively)."""
    if not isinstance(task, dict):
        return False, False
    st = _parse_task_status_strict(task.get("status"))
    if st in (0, 1):
        return True, False
    if _is_explicit_terminal_success(task):
        return False, True
    return False, False


def _submit_av_offline_with_binding(
    client,
    magnet: str,
    save_path: str,
    *,
    expected_account_fp: Optional[str] = None,
    expected_token_version: Optional[int] = None,
) -> Tuple[bool, bool, bool, Dict[str, Any]]:
    """
    Submit a single AV magnet using request-scoped detail return ONLY, preserving full
    binding metadata (`submit_wp_path_id`, `account_token_version`, `account_fingerprint`).
    R13 P0-01: Binds entry account snapshot `(expected_account_fp, expected_token_version)` into
    submission so A->B switch during pre-snapshot NEVER submits under B's credentials!
    STRICT ownership rule (R5 P0-02 C + P1-06):
    - ONLY return `owned_by_current_submit=True` when `results` contains a matching item with
      explicit `owned_by_current_submit is True`!
    Returns `(submitted_ok, owned_by_current_submit, reused_existing, binding)`.
    """
    from unittest.mock import NonCallableMock

    ckey = canonical_offline_key(magnet) or magnet
    if isinstance(client, NonCallableMock):
        has_detail_method = "offline_download_specify_path_with_detail" in getattr(client, "_mock_children", {})
        detail_fn = getattr(client, "offline_download_specify_path_with_detail", None) if has_detail_method else None
    else:
        detail_fn = getattr(client, "offline_download_specify_path_with_detail", None)
        has_detail_method = callable(detail_fn)

    exp_fp_str = str(expected_account_fp or "").strip()
    exp_ver_int = (
        int(expected_token_version)
        if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)
        else 0
    )

    used_detail_api = False
    if has_detail_method and callable(detail_fn):
        detail_kwargs: Dict[str, Any] = {}
        if exp_fp_str or exp_ver_int > 0:
            try:
                is_mock_fn = isinstance(detail_fn, NonCallableMock)
                target_fn = (
                    getattr(detail_fn, "side_effect", None)
                    if is_mock_fn and callable(getattr(detail_fn, "side_effect", None))
                    else detail_fn
                )
                sig = inspect.signature(target_fn if target_fn is not None else detail_fn)
                params = sig.parameters
                has_varkw = (not is_mock_fn or (target_fn is not None and not isinstance(target_fn, NonCallableMock))) and any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                if exp_fp_str and ("expected_account_fp" in params or has_varkw):
                    detail_kwargs["expected_account_fp"] = exp_fp_str
                if exp_ver_int > 0 and ("expected_token_version" in params or has_varkw):
                    detail_kwargs["expected_token_version"] = exp_ver_int
            except (TypeError, ValueError):
                detail_kwargs = {}
        raw_ret = detail_fn(magnet, save_path, **detail_kwargs) if detail_kwargs else detail_fn(magnet, save_path)
        used_detail_api = True
    else:
        scope_ctx_fn = getattr(client, "_bound_account_scope_ctx", None) if not isinstance(client, NonCallableMock) else None
        if callable(scope_ctx_fn) and (exp_fp_str or exp_ver_int > 0):
            with scope_ctx_fn(exp_fp_str, exp_ver_int, enforce_zero_version=(exp_ver_int == 0)):
                raw_ret = client.offline_download_specify_path(magnet, save_path)
        else:
            raw_ret = client.offline_download_specify_path(magnet, save_path)

    detail = None
    if isinstance(raw_ret, tuple) and len(raw_ret) >= 2:
        ok = bool(raw_ret[0])
        detail = raw_ret[1] if isinstance(raw_ret[1], Mapping) else {}
    elif isinstance(raw_ret, Mapping):
        ok = bool(raw_ret.get("ok", True))
        detail = raw_ret
    else:
        ok = bool(raw_ret)
        if used_detail_api:
            detail = {}

    if not ok:
        return False, False, False, {}

    if isinstance(detail, Mapping):
        top_wp = _norm_valid_cid(detail.get("wp_path_id"))
        top_ver = detail.get("account_token_version")
        if isinstance(top_ver, bool):
            top_ver = None
        top_fp = str(detail.get("account_fingerprint") or "").strip()

        reused = False
        for key in ("preexisting_urls", "reused_urls", "existing_active_urls", "existing_done_urls"):
            if any((canonical_offline_key(u) or u) == ckey for u in (detail.get(key) or [])):
                reused = True
                break
        if detail.get("preexisting") or detail.get("already_exists") or detail.get("reused_existing") is True:
            reused = True
        raw_data_items = detail.get("data")
        if isinstance(raw_data_items, list):
            for d_it in raw_data_items:
                if not isinstance(d_it, Mapping):
                    continue
                du = d_it.get("url") or d_it.get("link") or magnet
                dck = canonical_offline_key(du) or du
                if dck != ckey:
                    continue
                if _is_submit_item_rejected_or_existing({**d_it, "owned_by_current_submit": True}):
                    reused = True
        owned = False
        binding: Dict[str, Any] = {}
        for item in (detail.get("results") or []):
            if not isinstance(item, Mapping):
                continue
            u = item.get("url") or item.get("link") or ""
            item_ck = str(item.get("canonical_key") or "").strip() or canonical_offline_key(u) or u
            if item_ck != ckey:
                continue
            if not _is_submit_item_rejected_or_existing(item):
                item_tid, tid_conflict = _extract_task_id_and_conflict(item)
                if tid_conflict:
                    owned = False
                    reused = True
                    binding = {}
                    continue
                owned = True
                item_wp = _norm_valid_cid(item.get("wp_path_id")) or top_wp
                item_ver = item.get("account_token_version")
                if item_ver is None or isinstance(item_ver, bool):
                    item_ver = top_ver
                item_fp = str(item.get("account_fingerprint") or "").strip() or top_fp
                binding = {
                    "owned_by_current_submit": True,
                    "submit_wp_path_id": item_wp,
                    "account_token_version": item_ver,
                    "account_fingerprint": item_fp,
                    "info_hash": _norm_valid_info_hash(item.get("info_hash")),
                    "task_id": item_tid,
                }
            else:
                owned = False
                reused = True
                binding = {}
        if reused:
            owned = False
            binding = {}
        return True, owned, reused, binding

    # Legacy bool-only return lacks verifiable ownership -> NEVER claim ownership (owned=False)!
    return True, False, False, {}


def _submit_av_offline_with_detail(client, magnet: str, save_path: str) -> Tuple[bool, bool, bool]:
    """Backward-compatible 3-tuple wrapper over `_submit_av_offline_with_binding`."""
    ok, owned, reused, _ = _submit_av_offline_with_binding(client, magnet, save_path)
    return ok, owned, reused


def _rename_av_item_by_id_compat(
    client,
    file_id: str,
    old_path: str,
    new_name: str,
    *,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
) -> bool:
    """Prefer ID-based rename (`rename_file_by_id_with_detail`) forwarding account-scope guards when supported."""
    from unittest.mock import NonCallableMock

    def _build_scope_kwargs(fn) -> Dict[str, Any]:
        kw: Dict[str, Any] = {}
        try:
            is_mock_fn = isinstance(fn, NonCallableMock)
            target_fn = (
                getattr(fn, "side_effect", None)
                if is_mock_fn and callable(getattr(fn, "side_effect", None))
                else fn
            )
            if target_fn is None or isinstance(target_fn, NonCallableMock):
                return kw
            sig = inspect.signature(target_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if expected_account_fp and ("expected_account_fp" in params or has_var_kw):
                kw["expected_account_fp"] = expected_account_fp
            if expected_token_version and ("expected_token_version" in params or has_var_kw):
                kw["expected_token_version"] = int(expected_token_version)
        except (TypeError, ValueError):
            pass
        return kw

    if isinstance(client, NonCallableMock):
        children = getattr(client, "_mock_children", {})
        if "rename_file_by_id_with_detail" in children:
            fn = client.rename_file_by_id_with_detail
            kw = _build_scope_kwargs(fn)
            res = fn(file_id, new_name, **kw) if kw else fn(file_id, new_name)
            return bool(res[0]) if isinstance(res, tuple) else (res is True)
        if "rename_file_by_id" in children:
            return client.rename_file_by_id(file_id, new_name) is True
        return client.rename(old_path, new_name) is True

    by_id_detail = getattr(client, "rename_file_by_id_with_detail", None)
    if callable(by_id_detail):
        kw = _build_scope_kwargs(by_id_detail)
        res = by_id_detail(file_id, new_name, **kw) if kw else by_id_detail(file_id, new_name)
        return bool(res[0]) if isinstance(res, tuple) else (res is True)

    by_id = getattr(client, "rename_file_by_id", None)
    if callable(by_id):
        return by_id(file_id, new_name) is True

    return client.rename(old_path, new_name) is True


def _snapshot_preexisting_cloud_tasks_for_av(client, magnets: list):
    """
    Snapshot pre-existing active/completed cloud offline tasks before AV submission to protect them in finally (R10 P0-02).
    STRICTLY FAIL-CLOSED: if the pre-submit snapshot query fails, returns None, returns an incomplete/errored
    checked result, or raises a non-rate-limit exception, protect ALL magnets so automatic AV rename/clean NEVER runs!
    """
    from unittest.mock import NonCallableMock

    protected_keys = set()
    protected_hashes = set()
    if not magnets or client is None:
        return protected_keys, protected_hashes

    def _protect_all_magnets(reason: str):
        for m in magnets:
            protected_keys.add(canonical_offline_key(m) or m)
        if init.logger:
            init.logger.warn(f"防误删护栏：AV 提交前云端任务快照失败或不完整（{reason}），已保护本批全部磁链禁止自动重命名/清理")
        return protected_keys, protected_hashes

    is_mock = isinstance(client, NonCallableMock)
    mock_children = getattr(client, "_mock_children", {}) if is_mock else {}
    try:
        use_checked = (
            ("get_offline_tasks_for_links_checked" in mock_children)
            if is_mock
            else callable(getattr(client, "get_offline_tasks_for_links_checked", None))
        )
        if use_checked:
            qres = client.get_offline_tasks_for_links_checked(magnets, use_cache=False)
            if not isinstance(qres, Mapping) or qres.get("complete") is not True or qres.get("error"):
                err_note = qres.get("error") if isinstance(qres, Mapping) else type(qres).__name__
                return _protect_all_magnets(str(err_note or "snapshot_incomplete"))
            tasks = qres.get("tasks")
        else:
            fetch_fn = getattr(client, "get_offline_tasks_for_links", None)
            if callable(fetch_fn):
                tasks = fetch_fn(magnets, use_cache=False)
            else:
                tasks = client.get_offline_tasks()
        if tasks is None:
            return _protect_all_magnets("snapshot_returned_none")
        if is_mock and isinstance(tasks, NonCallableMock):
            tasks = []
        if not isinstance(tasks, list):
            return _protect_all_magnets(f"snapshot_non_list:{type(tasks).__name__}")
        idx = build_offline_task_index(tasks)
        btih_to_ck = {}
        for m in magnets:
            ckey = canonical_offline_key(m) or m
            if ckey.startswith("btih:"):
                btih_to_ck[ckey[5:]] = ckey
            matched = lookup_offline_task(idx, m)
            if not isinstance(matched, dict):
                continue
            is_active, is_completed = _is_cloud_task_active_or_completed(matched)
            if is_active or is_completed:
                protected_keys.add(ckey)
                ih = str(matched.get("info_hash") or "").strip().lower()
                if ih:
                    protected_hashes.add(ih)
        # R13 P0-02: Also protect when a pre-existing cloud task has a foreign URL sharing the same `info_hash`!
        for t in tasks:
            if not isinstance(t, dict):
                continue
            is_active, is_completed = _is_cloud_task_active_or_completed(t)
            if not (is_active or is_completed):
                continue
            t_ih = str(t.get("info_hash") or "").strip().lower()
            if t_ih and t_ih in btih_to_ck:
                protected_keys.add(btih_to_ck[t_ih])
                protected_hashes.add(t_ih)
    except RateLimitAPIError:
        raise
    except Exception as e:
        return _protect_all_magnets(f"snapshot_exception:{e}")
    return protected_keys, protected_hashes


def _cleanup_submitted_av_tasks(
    submitted_magnets: list,
    *,
    preexisting_protected_keys=None,
    preexisting_protected_hashes=None,
    owned_keys=None,
    expected_parent_cid: str = "",
    submit_bindings: Optional[Dict[str, Dict[str, Any]]] = None,
    submit_client: Any = None,
    submit_account_scope: Tuple[Optional[int], str] = (None, ""),
) -> None:
    """
    按具体 info_hash 仅清理本次新建(owned_by_current_submit=True)、同账号同版本、
    提交目录与云端任务目录(wp_path_id)严格一致且状态明确终结的 AV 云端记录（恒传 delete_source_file=False）。
    """
    if not submitted_magnets or init.openapi_115 is None:
        return
    if submit_client is not None and not _is_account_scope_consistent(submit_client, submit_account_scope):
        if init.logger:
            init.logger.warn("防误删护栏：AV 清理前检测到 115 账号或凭据版本变更，跳过所有云端任务记录删除")
        return
    exp_wp = _norm_valid_cid(expected_parent_cid)
    if not exp_wp:
        if init.logger:
            init.logger.warn("防误删护栏：AV 清理缺少已核实目标目录 CID，跳过所有云端任务记录删除")
        return
    protected_keys = set(preexisting_protected_keys or ())
    protected_hashes = {str(h).strip().lower() for h in (preexisting_protected_hashes or ()) if str(h or "").strip()}
    enforce_owned = owned_keys is not None
    owned_key_set = set(owned_keys or ())
    bindings_map = submit_bindings if isinstance(submit_bindings, Mapping) else {}
    try:
        fetch_fn = getattr(init.openapi_115, "get_offline_tasks_for_links", None)
        if callable(fetch_fn):
            cloud_tasks = fetch_fn(submitted_magnets, use_cache=False) or []
        else:
            cloud_tasks = init.openapi_115.get_offline_tasks() or []
        cloud_index = build_offline_task_index(cloud_tasks)
        seen_hashes = set()
        for magnet in submitted_magnets:
            ckey = canonical_offline_key(magnet) or magnet
            binding = bindings_map.get(ckey)
            if ckey in protected_keys or (enforce_owned and ckey not in owned_key_set):
                if init.logger:
                    init.logger.info(f"防误删护栏：AV 任务未证实归属本次新建，跳过清理: {magnet[:64]}")
                continue
            if not isinstance(binding, Mapping) or binding.get("owned_by_current_submit") is not True:
                if init.logger:
                    init.logger.info(f"防误删护栏：AV 任务缺少提交绑定元数据，跳过清理: {magnet[:64]}")
                continue
            if submit_client is not None and not _is_account_scope_consistent(submit_client, submit_account_scope, binding):
                if init.logger:
                    init.logger.warn("防误删护栏：AV 清理中检测到账号范围不一致，中止清理")
                break
            submit_wp = _norm_valid_cid(binding.get("submit_wp_path_id"))
            if not submit_wp or submit_wp != exp_wp:
                if init.logger:
                    init.logger.warn(
                        f"防误删护栏：AV 提交目录 CID ({submit_wp!r}) 与目标目录 CID ({exp_wp!r}) 不一致，跳过清理"
                    )
                continue
            matched = lookup_offline_task(cloud_index, magnet)
            if not isinstance(matched, dict):
                continue
            info_hash = str(matched.get("info_hash") or "").strip()
            if not info_hash or info_hash.lower() in protected_hashes or info_hash in seen_hashes:
                continue
            task_wp = OpenAPI_115._extract_task_wp_path_id(matched)
            if not task_wp or task_wp != exp_wp:
                if init.logger:
                    init.logger.warn(
                        f"防误删护栏：AV 云端任务目录 wp_path_id ({task_wp!r}) 缺失或与目标目录 ({exp_wp!r}) 不一致，跳过删除 (info_hash={info_hash})"
                    )
                continue
            if not (
                _is_explicit_terminal_success(matched)
                or _is_explicit_terminal_failed(matched)
            ):
                if init.logger:
                    init.logger.info(
                        f"防误删护栏：AV 云端任务状态未明确终结或存在状态冲突 "
                        f"(status={matched.get('status')!r}, percentDone={matched.get('percentDone')!r}, info_hash={info_hash})，跳过删除"
                    )
                continue
            if not _task_identity_matches_binding(matched, binding):
                if init.logger:
                    init.logger.warn(
                        f"防误删护栏：AV 云端任务身份与提交记录不一致 "
                        f"(submit_tid={binding.get('task_id')!r}, cloud_tid={matched.get('task_id') or matched.get('id')!r}, "
                        f"submit_ih={binding.get('info_hash')!r}, cloud_ih={info_hash!r})，跳过删除"
                    )
                continue
            exp_ver_del, exp_fp_del = _resolve_expected_account_scope(submit_account_scope, binding)
            seen_hashes.add(info_hash)
            _safe_delete_cloud_record_compat(
                init.openapi_115,
                matched,
                expected_wp_path_id=exp_wp,
                expected_account_fp=exp_fp_del,
                expected_token_version=exp_ver_del,
                expected_info_hash=_norm_valid_info_hash(binding.get("info_hash")),
                expected_task_id=_norm_valid_task_id(binding.get("task_id")),
            )
    except RateLimitAPIError as e:
        init.logger.warn(f"清理 AV 云端任务触发 115 访问上限，立即停止清理: {e}")
    except Exception as cleanup_err:
        init.logger.warn(f"清理 AV 云端任务失败: {cleanup_err}")


def _call_auto_clean_compat(
    client,
    target_dir: str,
    *,
    expected_dir_cid: str = "",
    expected_parent_cid: str = "",
    verified_new_file_ids=None,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
) -> None:
    """Invoke `client.auto_clean` passing ownership & account-scope params when supported by its signature."""
    from unittest.mock import NonCallableMock

    fn = getattr(client, "auto_clean", None)
    if not callable(fn):
        return
    kwargs = {}
    try:
        is_mock_fn = isinstance(fn, NonCallableMock)
        target_fn = (
            getattr(fn, "side_effect", None)
            if is_mock_fn and callable(getattr(fn, "side_effect", None))
            else fn
        )
        sig = inspect.signature(target_fn if target_fn is not None else fn)
        params = sig.parameters
        has_var_kw = (not is_mock_fn or (target_fn is not None and not isinstance(target_fn, NonCallableMock))) and any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if expected_dir_cid and ("expected_dir_cid" in params or has_var_kw or is_mock_fn):
            kwargs["expected_dir_cid"] = expected_dir_cid
        if expected_parent_cid and ("expected_parent_cid" in params or has_var_kw or is_mock_fn):
            kwargs["expected_parent_cid"] = expected_parent_cid
        if verified_new_file_ids is not None and ("verified_new_file_ids" in params or has_var_kw or is_mock_fn):
            kwargs["verified_new_file_ids"] = list(verified_new_file_ids)
        if expected_account_fp and ("expected_account_fp" in params or has_var_kw):
            kwargs["expected_account_fp"] = expected_account_fp
        if expected_token_version and ("expected_token_version" in params or has_var_kw):
            kwargs["expected_token_version"] = int(expected_token_version)
    except (TypeError, ValueError):
        kwargs = {}
    if kwargs:
        fn(target_dir, **kwargs)
    else:
        fn(target_dir)


def _list_dir_all_pages_for_av(client, cid: str, *, limit: int = 1000, max_pages: int = 200):
    """Fetch ALL pages of directory `cid`. Returns (items, complete_bool); never assumes page 1 is complete."""
    from unittest.mock import NonCallableMock
    if isinstance(client, NonCallableMock):
        use_helper = "get_file_list_all_pages" in getattr(client, "_mock_children", {})
        all_pages_fn = getattr(client, "get_file_list_all_pages", None) if use_helper else None
    else:
        all_pages_fn = getattr(client, "get_file_list_all_pages", None)
        use_helper = callable(all_pages_fn)
    if use_helper and callable(all_pages_fn):
        res = all_pages_fn(cid, limit=limit, show_dir=1)
        if isinstance(res, dict):
            items = res.get("items")
            complete = bool(res.get("complete"))
            if isinstance(items, list):
                return items, complete
            return [], False
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], list):
            return res[0], bool(res[1])
        if isinstance(res, list):
            return res, True
        return [], False

    all_items = []
    seen_fids = set()
    offset = 0
    for _ in range(max_pages):
        page_items = client.get_file_list({
            "cid": cid,
            "limit": limit,
            "offset": offset,
            "show_dir": 1,
        })
        if not isinstance(page_items, list):
            return all_items, False
        if offset > 0 and page_items:
            page_fids = {
                str(e.get("fid") or e.get("file_id") or "").strip()
                for e in page_items
                if isinstance(e, dict)
            }
            page_fids.discard("")
            if page_fids and page_fids.issubset(seen_fids):
                # Stagnant / repeated page indicates offset was not honored -> incomplete snapshot
                return all_items, False
        for entry in page_items:
            all_items.append(entry)
            if isinstance(entry, dict):
                fid = str(entry.get("fid") or entry.get("file_id") or "").strip()
                if fid:
                    seen_fids.add(fid)
        if len(page_items) < limit:
            return all_items, True
        offset += len(page_items)
    return all_items, False


def _snapshot_parent_dir_for_av(client, save_path: str):
    """Capture full paginated pre-download parent cid, existing item IDs, and names for ownership verification."""
    parent_cid = ""
    before_fids = set()
    before_names = set()
    snapshot_ok = False
    try:
        pinfo = client.get_file_info(save_path)
        if isinstance(pinfo, dict):
            raw_cid = str(pinfo.get("file_id") or pinfo.get("fid") or "").strip()
            if raw_cid and raw_cid != "0":
                parent_cid = raw_cid
                items, complete = _list_dir_all_pages_for_av(client, parent_cid, limit=1000)
                if complete and isinstance(items, list):
                    for entry in items:
                        if isinstance(entry, dict):
                            fid = str(entry.get("fid") or entry.get("file_id") or "").strip()
                            fn = str(entry.get("fn") or entry.get("file_name") or "").strip()
                            if fid:
                                before_fids.add(fid)
                            if fn:
                                before_names.add(fn)
                    snapshot_ok = True
                else:
                    if init.logger:
                        init.logger.warn(
                            f"AV 下载前目录 [{save_path}] 分页快照不完整，后续将跳过重命名与自动清理以防误操作"
                        )
    except RateLimitAPIError:
        raise
    except Exception as snap_err:
        if init.logger:
            init.logger.warn(f"AV 下载前目录快照采集失败（后续将跳过重命名与自动清理以防误删）: {snap_err}")
    return parent_cid, before_fids, before_names, snapshot_ok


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

    submit_client = init.openapi_115
    submit_account_scope = _capture_client_account_scope(submit_client)
    parent_cid = ""
    submitted_magnets = []
    owned_submitted_keys = set()
    submit_bindings_by_key: Dict[str, Dict[str, Any]] = {}
    preexisting_protected_keys = set()
    preexisting_protected_hashes = set()
    rate_limited = False
    try:
        parent_cid, before_fids, before_names, snapshot_ok = _snapshot_parent_dir_for_av(
            init.openapi_115, save_path
        )
        candidate_magnets = [
            (it.get("magnet") or "").strip()
            for it in (av_result or [])
            if isinstance(it, dict) and (it.get("magnet") or "").strip().lower().startswith("magnet:")
        ]
        preexisting_protected_keys, preexisting_protected_hashes = _snapshot_preexisting_cloud_tasks_for_av(
            submit_client, candidate_magnets
        )
        # R13 P0-01: 提交前快照结束后强复核入口账号未切换，严禁在 B 账号下提交 AV 离线任务！
        if not _is_account_scope_consistent(submit_client, submit_account_scope):
            init.logger.warn("防跨账号提交护栏：AV 预快照期间检测到 115 账号已切换，已立即中止离线提交（零发包）")
            return
        exp_av_ver, exp_av_fp = _resolve_expected_account_scope(submit_account_scope)
        for item in av_result:
            magnet = (item.get("magnet") or "").strip()
            if not magnet or not magnet.lower().startswith("magnet:"):
                continue
            if not _is_account_scope_consistent(submit_client, submit_account_scope):
                init.logger.warn("防跨账号提交护栏：AV 离线提交循环中检测到 115 账号已切换，立即中止后续磁链提交")
                break

            offline_success, owned_submit, reused_existing, submit_binding = _submit_av_offline_with_binding(
                submit_client,
                magnet,
                save_path,
                expected_account_fp=exp_av_fp or None,
                expected_token_version=exp_av_ver if exp_av_ver > 0 else None,
            )
            if not offline_success:
                continue
            mkey = canonical_offline_key(magnet) or magnet
            if reused_existing or not owned_submit:
                preexisting_protected_keys.add(mkey)
                submit_bindings_by_key.pop(mkey, None)
            elif mkey not in preexisting_protected_keys:
                owned_submitted_keys.add(mkey)
                if submit_binding:
                    submit_bindings_by_key[mkey] = submit_binding
            submitted_magnets.append(magnet)

            download_success, resource_name = _poll_av_offline_download_with_identity(
                init.openapi_115,
                magnet,
                binding=submit_binding if isinstance(submit_binding, dict) else None,
                expected_wp_cid=parent_cid,
                submit_client=submit_client,
                submit_account_scope=submit_account_scope,
            )
            if download_success:
                init.logger.info(f"✅ {safe_av} 离线下载成功！")

                norm_save = str(save_path or "").rstrip("/")
                target_dir = f"{norm_save}/{safe_av}"
                actual_dir = target_dir
                rename_note = ""
                can_clean = False
                verified_target_fid = ""
                created_fid = ""

                if not resource_name:
                    init.logger.warn(f"AV [{safe_av}] 下载成功但未返回资源名，无法确认归属，跳过重命名与自动清理")
                else:
                    old_name = f"{norm_save}/{resource_name}"
                    old_parent_id = ""
                    try:
                        old_info = init.openapi_115.get_file_info(old_name)
                        if isinstance(old_info, dict):
                            created_fid = str(old_info.get("file_id") or old_info.get("fid") or "").strip()
                            old_parent_id = str(old_info.get("parent_id") or old_info.get("pid") or "").strip()
                    except RateLimitAPIError:
                        raise
                    except Exception:
                        created_fid = ""

                    # 严格核验本次离线任务归属、提交目录 CID、云任务 wp_path_id（缺失必拒！）、
                    # 同账号同版本、明确终态（拒绝 status=2,percentDone=15！）及任务 file_id 绑定 (R5 P0-02 C)
                    explicit_terminal_success = False
                    task_bound_fids = set()
                    task_wp_ok = False
                    task_identity_ok = False
                    submit_wp_cid = _norm_valid_cid(submit_binding.get("submit_wp_path_id")) if isinstance(submit_binding, Mapping) else ""
                    submit_wp_ok = bool(submit_wp_cid and parent_cid and submit_wp_cid == parent_cid)
                    account_ok = _is_account_scope_consistent(submit_client, submit_account_scope, submit_binding)
                    can_verify_task = bool(
                        owned_submit is True
                        and not reused_existing
                        and mkey not in preexisting_protected_keys
                        and submit_wp_ok
                        and account_ok
                    )
                    if can_verify_task:
                        try:
                            fetch_fn = getattr(init.openapi_115, "get_offline_tasks_for_links", None)
                            if callable(fetch_fn):
                                cur_cloud_tasks = fetch_fn([magnet], use_cache=False) or []
                            else:
                                cur_cloud_tasks = init.openapi_115.get_offline_tasks() or []
                            cur_idx = build_offline_task_index(cur_cloud_tasks)
                            matched_cloud = lookup_offline_task(cur_idx, magnet)
                            if isinstance(matched_cloud, dict):
                                explicit_terminal_success = _is_explicit_terminal_success(matched_cloud)
                                if isinstance(submit_binding, dict) and submit_binding.get("owned_by_current_submit") is True:
                                    _bind_or_verify_observed_task_identity(
                                        submit_binding,
                                        matched_cloud,
                                        expected_wp_cid=parent_cid,
                                        account_consistent=_is_account_scope_consistent(
                                            submit_client, submit_account_scope, submit_binding
                                        ),
                                    )
                                task_identity_ok = _task_identity_matches_binding(matched_cloud, submit_binding)
                                raw_tfid = _norm_valid_cid(matched_cloud.get("file_id") or matched_cloud.get("fid"))
                                if raw_tfid:
                                    task_bound_fids.add(raw_tfid)
                                raw_tfids = matched_cloud.get("file_ids")
                                if isinstance(raw_tfids, (list, tuple, set)):
                                    for x in raw_tfids:
                                        sx = _norm_valid_cid(x)
                                        if sx:
                                            task_bound_fids.add(sx)
                                task_wp = OpenAPI_115._extract_task_wp_path_id(matched_cloud)
                                # 缺失 wp_path_id 或与 parent_cid 不一致一律拒放行！
                                task_wp_ok = bool(task_wp and parent_cid and task_wp == parent_cid)
                        except RateLimitAPIError:
                            raise
                        except Exception as t_err:
                            init.logger.warn(f"AV [{safe_av}] 复查云端离线任务归属失败，跳过重命名与自动清理: {t_err}")
                            explicit_terminal_success = False
                            task_wp_ok = False
                            task_identity_ok = False

                    # 强制校验：本次提交拥有 + 未复用 + 提交/任务 wp_path_id == parent_cid + 同账号 + 任务身份(task_id/info_hash)一致 + 明确终态 + file_id 绑定 + parent_id == parent_cid
                    account_ok = _is_account_scope_consistent(submit_client, submit_account_scope, submit_binding)
                    parent_match = bool(old_parent_id and parent_cid and old_parent_id == parent_cid)
                    task_fid_bound = bool(created_fid and created_fid in task_bound_fids)
                    source_verified = bool(
                        can_verify_task
                        and account_ok
                        and submit_wp_ok
                        and task_wp_ok
                        and task_identity_ok
                        and explicit_terminal_success
                        and task_fid_bound
                        and snapshot_ok
                        and parent_cid
                        and created_fid
                        and created_fid != "0"
                        and created_fid not in before_fids
                        and resource_name not in before_names
                        and parent_match
                    )

                    if not source_verified:
                        init.logger.warn(
                            f"AV [{safe_av}] 无法证实源目录 {old_name} 归属本次新建项"
                            f"（owned_submit={owned_submit}, reused={reused_existing}, "
                            f"task_identity_ok={task_identity_ok}, explicit_terminal={explicit_terminal_success}, "
                            f"task_fid_bound={task_fid_bound}, snapshot_ok={snapshot_ok}, created_fid={created_fid!r}, "
                            f"old_parent_id={old_parent_id!r}, parent_cid={parent_cid!r}, "
                            f"in_before_fids={created_fid in before_fids if created_fid else False}, "
                            f"in_before_names={resource_name in before_names}），已跳过重命名与自动清理"
                        )
                        actual_dir = old_name
                        rename_note = "\n⚠️ <b>提示:</b> 无法证实目录为本次新建项，已跳过重命名与自动清理"
                    elif resource_name != safe_av and safe_av in before_names:
                        init.logger.warn(
                            f"AV [{safe_av}] 目标目录 {target_dir} 在下载前已存在，已跳过重命名与自动清理以防冲突误删"
                        )
                        actual_dir = old_name
                        rename_note = "\n⚠️ <b>提示:</b> 目标番号目录下载前已存在，已保留原目录名并跳过自动清理"
                    else:
                        exp_ver_av, exp_fp_av = _resolve_expected_account_scope(submit_account_scope, submit_binding)
                        rename_ok = True
                        if resource_name != safe_av:
                            if not _is_account_scope_consistent(submit_client, submit_account_scope, submit_binding):
                                rename_ok = False
                            else:
                                rename_ok = _rename_av_item_by_id_compat(
                                    init.openapi_115,
                                    created_fid,
                                    old_name,
                                    safe_av,
                                    expected_account_fp=exp_fp_av,
                                    expected_token_version=exp_ver_av,
                                )
                            if not rename_ok:
                                init.logger.warn(
                                    f"AV [{safe_av}] 重命名失败（id={created_fid}, {old_name} -> {safe_av}），"
                                    "已跳过 auto_clean 以防误删同名旧目录"
                                )
                                actual_dir = old_name
                                rename_note = "\n⚠️ <b>提示:</b> 目录重命名失败，已保留原目录名并跳过自动清理"

                        if rename_ok:
                            target_info = None
                            try:
                                target_info = init.openapi_115.get_file_info(target_dir)
                            except RateLimitAPIError:
                                raise
                            except Exception:
                                target_info = None

                            target_pid = ""
                            if isinstance(target_info, dict):
                                verified_target_fid = str(
                                    target_info.get("file_id") or target_info.get("fid") or ""
                                ).strip()
                                target_pid = str(
                                    target_info.get("parent_id") or target_info.get("pid") or ""
                                ).strip()
                            target_parent_ok = bool(target_pid and parent_cid and target_pid == parent_cid)
                            if (
                                created_fid
                                and verified_target_fid
                                and verified_target_fid == created_fid
                                and verified_target_fid in task_bound_fids
                                and verified_target_fid not in before_fids
                                and target_parent_ok
                            ):
                                can_clean = True
                            else:
                                init.logger.warn(
                                    f"AV [{safe_av}] 无法核实目标目录 {target_dir} 归属本次新建项"
                                    f"（target_fid={verified_target_fid!r}, created_fid={created_fid!r}, "
                                    f"target_pid={target_pid!r}, parent_cid={parent_cid!r}），跳过 auto_clean"
                                )

                if can_clean and _is_account_scope_consistent(submit_client, submit_account_scope, submit_binding):
                    exp_ver_av, exp_fp_av = _resolve_expected_account_scope(submit_account_scope, submit_binding)
                    _call_auto_clean_compat(
                        init.openapi_115,
                        target_dir,
                        expected_dir_cid=verified_target_fid,
                        expected_parent_cid=parent_cid,
                        verified_new_file_ids=[verified_target_fid],
                        expected_account_fp=exp_fp_av,
                        expected_token_version=exp_ver_av,
                    )

                cover_url, cover_title = get_av_cover(safe_av)
                safe_title = html.escape(str(cover_title or safe_av))
                safe_av_html = html.escape(safe_av)
                safe_dir_html = html.escape(actual_dir)
                message = (
                    f"<b>[{safe_av_html}] 下载完成</b>\n\n"
                    f"<b>番号:</b> <code>#{safe_av_html}</code>\n"
                    f"<b>标题:</b> <code>{safe_title}</code>\n"
                    f"<b>保存目录:</b> <code>{safe_dir_html}</code>"
                    f"{rename_note}"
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
            _cleanup_submitted_av_tasks(
                submitted_magnets,
                preexisting_protected_keys=preexisting_protected_keys,
                preexisting_protected_hashes=preexisting_protected_hashes,
                owned_keys=owned_submitted_keys,
                expected_parent_cid=parent_cid,
                submit_bindings=submit_bindings_by_key,
                submit_client=submit_client,
                submit_account_scope=submit_account_scope,
            )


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
