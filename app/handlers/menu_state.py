# -*- coding: utf-8 -*-
"""Shared state, locks, formatting, cloud cache, log snapshots, and panel message helpers for menu_handler."""

import asyncio
from collections import OrderedDict
import copy
import inspect
import os
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

import init
from app.utils.reaction import clear_message_reaction_safe
from app.utils.tg_ui import TG_TEXT_LIMIT, clip_html_text_to_budget

TZ_CN = timezone(timedelta(hours=8))
BOT_VERSION = "v3.2.13"
MAX_TG_LOG_BYTES = 45 * 1024 * 1024   # Telegram Bot API limit is 50MB
TRUNCATED_LOG_TAIL_BYTES = 10 * 1024 * 1024
TASK_DETAIL_PAGE_SIZE = 15
TASK_DETAIL_MAX_ITEMS = 80
TASK_DETAIL_BUDGET_CHARS = 2800
DETAIL_FOLD_MIN_ITEMS = 4
DETAIL_FOLD_MIN_CHARS = 240
CLOUD_PAGE_DISPLAY_LIMIT = 10
CLOUD_CACHE_MAX_ENTRIES = 50
CLOUD_HASH_PREFIX_LEN = 16
DEFAULT_PANEL_REFRESH_DEBOUNCE_SEC = 3.0

QUEUE_FILTERS = {
    "all": "全部",
    "run": "进行中",
    "retry": "待重试",
    "done": "已完成",
    "fail": "已失败",
}
QUEUE_BUTTON_LIMIT = 10
_QUEUE_ICONS = {"run": "⏳", "retry": "🔁", "done": "✅", "fail": "☠️"}

_CLOUD_CACHE_LOCK = threading.RLock()
_INFLIGHT_BG_RETRIES_LOCK = threading.Lock()
_INFLIGHT_BG_RETRIES: Set[str] = set()


def _mh_attr(name: str, default):
    """Resolve symbol through the public `menu_handler` facade so unittest.mock.patch keeps working."""
    mod = sys.modules.get("app.handlers.menu_handler") or sys.modules.get("menu_handler")
    return getattr(mod, name, default) if mod is not None else default


def _acquire_bg_retry_lock(group_id: str) -> bool:
    """Atomically claim an inflight manual-retry slot for `group_id` (prevents double-click storms)."""
    if not group_id:
        return False
    with _INFLIGHT_BG_RETRIES_LOCK:
        if group_id in _INFLIGHT_BG_RETRIES:
            return False
        _INFLIGHT_BG_RETRIES.add(group_id)
        return True


def _release_bg_retry_lock(group_id: str) -> None:
    if not group_id:
        return
    with _INFLIGHT_BG_RETRIES_LOCK:
        _INFLIGHT_BG_RETRIES.discard(group_id)


def _make_cloud_hash_prefix(info_hash: object) -> str:
    """Return a colon-free prefix of info_hash (up to 16 chars) safe for Telegram callback_data."""
    raw = str(info_hash or "").strip().replace(":", "")
    return raw[:CLOUD_HASH_PREFIX_LEN]


def _store_cloud_cache_entries(state: Dict, page: int, entries: List[Tuple[str, Dict]]) -> None:
    """Thread-safely store (page, hash_prefix) -> task metadata in a bounded OrderedDict."""
    with _CLOUD_CACHE_LOCK:
        cache = state.get("cloud_cache")
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            state["cloud_cache"] = cache
        for hp, item in entries:
            if not hp:
                continue
            key = (page, hp)
            if key in cache:
                cache.move_to_end(key)
            cache[key] = item
        while len(cache) > CLOUD_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)


def _lookup_cloud_cache_entry(state: Dict, page: int, hash_prefix: str) -> Optional[Dict]:
    """Thread-safely fetch cached cloud task only when BOTH page and info_hash prefix match exactly."""
    if not hash_prefix:
        return None
    with _CLOUD_CACHE_LOCK:
        cache = state.get("cloud_cache")
        if not isinstance(cache, dict):
            return None
        item = cache.get((page, hash_prefix))
        if not isinstance(item, dict):
            return None
        full_hash = str(item.get("info_hash") or "").strip()
        if not full_hash or item.get("page") != page:
            return None
        if _make_cloud_hash_prefix(full_hash) != hash_prefix:
            return None
        return dict(item)


def _evict_cloud_cache_entry(state: Dict, page: int, hash_prefix: str) -> None:
    with _CLOUD_CACHE_LOCK:
        cache = state.get("cloud_cache")
        if isinstance(cache, dict):
            cache.pop((page, hash_prefix), None)


def _reload_config_strict() -> None:
    """Reload config.yaml strictly without clearing existing init.bot_config on parse/validation errors."""
    prev_cfg = copy.deepcopy(getattr(init, "bot_config", None))
    fn = init.load_yaml_config
    try:
        sig = inspect.signature(fn)
        accepts_strict = (
            "strict" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
    except (TypeError, ValueError):
        accepts_strict = False
    try:
        if accepts_strict:
            fn(strict=True)
        else:
            cfg_file = getattr(init, "CONFIG_FILE", None)
            if cfg_file and os.path.exists(cfg_file):
                from app.core.config_store import load_config_from_disk
                init.bot_config = load_config_from_disk(cfg_file)
            else:
                fn()
    except Exception:
        if prev_cfg is not None:
            init.bot_config = prev_cfg
        raise


def get_panel_refresh_debounce_sec() -> float:
    """Return bottom-panel refresh debounce delay in seconds (defaults to 3.0s, matching message merge interval)."""
    cfg = getattr(init, "bot_config", None) or {}
    if isinstance(cfg, dict) and "panel_refresh_debounce_sec" in cfg:
        try:
            return max(0.0, float(cfg.get("panel_refresh_debounce_sec")))
        except (TypeError, ValueError):
            pass
    return DEFAULT_PANEL_REFRESH_DEBOUNCE_SEC


def _ensure_panel_state_map() -> Dict[int, Dict]:
    if not hasattr(init, "bot_session") or not isinstance(init.bot_session, dict):
        init.bot_session = {}
    state_map = init.bot_session.setdefault("panel_state", {})
    if not isinstance(state_map, dict):
        state_map = {}
        init.bot_session["panel_state"] = state_map
    return state_map


def get_chat_panel_state(chat_id: int) -> Dict:
    """Return mutable per-chat panel state dict (minimal_mode defaults to True)."""
    state_map = _ensure_panel_state_map()
    state = state_map.get(chat_id)
    if not isinstance(state, dict):
        state = {
            "panel_message_id": None,
            "panel_page": 1,
            "minimal_mode": True,
            "last_result_message_id": None,
            "cloud_cache": OrderedDict(),
        }
        state_map[chat_id] = state
    if not isinstance(state.get("cloud_cache"), OrderedDict):
        state["cloud_cache"] = OrderedDict()
    return state


def reset_panel_states() -> None:
    """Clear all per-chat panel states and inflight locks (useful for unit tests)."""
    state_map = _ensure_panel_state_map()
    state_map.clear()
    with _INFLIGHT_BG_RETRIES_LOCK:
        _INFLIGHT_BG_RETRIES.clear()


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return "未知"
    if ts >= 253402200000:
        return "长期 / 永久"
    try:
        return datetime.fromtimestamp(int(ts), tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}时{m}分{s}秒"
    if m > 0:
        return f"{m}分{s}秒"
    return f"{s}秒"


def _fmt_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _fmt_wait(seconds) -> str:
    from app.utils.bot_settings import format_wait_duration
    return format_wait_duration(seconds)


def _norm_queue_filter(key: Optional[str]) -> str:
    """Normalize queue filter keys (keeps backward compatibility with old 'tasks'/'retry' back tokens)."""
    if key in QUEUE_FILTERS:
        return key
    if key == "failed":
        return "fail"
    return "all"


def _cloud_status_icon(status: Optional[int], percent: Optional[int] = None) -> Tuple[str, str]:
    if status == 2 or percent == 100:
        return "✅", "已完成"
    if status == -1:
        return "❌", "失败"
    if status == 1:
        pct = percent if percent is not None else 0
        return "⏳", f"下载中 {pct}%"
    return "🕒", "等待中"


async def _safe_delete_message(bot, chat_id: Optional[int], message_id: Optional[int]) -> bool:
    if not bot or not chat_id or not message_id:
        return False
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return True
    except Exception as e:
        if init.logger:
            init.logger.debug(f"删除消息失败 (chat={chat_id}, msg={message_id}): {e}")
        return False


def prepare_log_snapshot() -> Tuple[Optional[str], str, bool]:
    """Create a collision-free snapshot of 115bot.log in init.TEMP for sending via Telegram."""
    log_path = getattr(init, "LOG_FILE", None) or os.path.join(init.TEMP, "115bot.log")
    if not os.path.exists(log_path):
        legacy_path = os.path.join(init.CONFIG, "115bot.log")
        if os.path.exists(legacy_path):
            log_path = legacy_path
        else:
            return None, "⚠️ 未找到日志文件（115bot.log）。", False

    file_size = os.path.getsize(log_path)
    if file_size == 0:
        return None, "ℹ️ 当前日志文件为空。", False

    os.makedirs(init.TEMP, exist_ok=True)
    ts_str = datetime.now(TZ_CN).strftime("%Y%m%d_%H%M%S")
    rand_hex = uuid.uuid4().hex[:6]
    snapshot_path = os.path.join(init.TEMP, f"115bot_{ts_str}_{rand_hex}.log")
    truncated = False

    if file_size > MAX_TG_LOG_BYTES:
        truncated = True
        with open(log_path, "rb") as src, open(snapshot_path, "wb") as dst:
            src.seek(-TRUNCATED_LOG_TAIL_BYTES, os.SEEK_END)
            dst.write(src.read())
        caption = (
            f"📄 运行日志（原文件 {_fmt_size(file_size)} 超过限制，已截取最新 {_fmt_size(TRUNCATED_LOG_TAIL_BYTES)}）\n"
            f"导出时间：{datetime.now(TZ_CN).strftime('%Y-%m-%d %H:%M:%S')}"
        )
    else:
        shutil.copy2(log_path, snapshot_path)
        caption = (
            f"📄 机器人运行日志（{_fmt_size(file_size)}）\n"
            f"导出时间：{datetime.now(TZ_CN).strftime('%Y-%m-%d %H:%M:%S')}"
        )

    return snapshot_path, caption, truncated


async def _send_log_file(bot, chat_id: int) -> bool:
    """Send log file directly (never deleted by minimal mode so log exports can stack)."""
    prep_fn = _mh_attr("prepare_log_snapshot", prepare_log_snapshot)
    snapshot_path, caption, _ = await asyncio.to_thread(prep_fn)
    if not snapshot_path:
        await bot.send_message(chat_id=chat_id, text=caption)
        return False
    try:
        with open(snapshot_path, "rb") as f:
            await bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=os.path.basename(snapshot_path),
                caption=caption,
            )
        return True
    finally:
        if os.path.exists(snapshot_path):
            try:
                os.remove(snapshot_path)
            except Exception:
                pass


def _cancel_pending_panel_refresh(state: Dict) -> None:
    """Cancel any scheduled debounced bottom-panel refresh task for this chat."""
    task = state.pop("pending_panel_refresh_task", None)
    if task is not None and not task.done():
        try:
            task.cancel()
        except Exception:
            pass


def _get_panel_lock(state: Dict) -> asyncio.Lock:
    """Return an asyncio.Lock bound to the current running event loop for this chat."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    lock = state.get("panel_lock")
    lock_loop = state.get("panel_lock_loop")
    if lock is None or lock_loop is not loop:
        lock = asyncio.Lock()
        state["panel_lock"] = lock
        state["panel_lock_loop"] = loop
    return lock


async def send_panel_result(
    bot,
    chat_id: int,
    text: str,
    *,
    parse_mode: Optional[str] = "html",
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    is_log: bool = False,
):
    """Send a result message under per-chat panel lock, honoring minimal_mode and 4096-char budget."""
    state = get_chat_panel_state(chat_id)
    lock = _get_panel_lock(state)
    safe_text = (
        clip_html_text_to_budget(text, TG_TEXT_LIMIT)
        if (parse_mode and str(parse_mode).lower() == "html")
        else str(text or "")[:TG_TEXT_LIMIT]
    )
    async with lock:
        if state.get("minimal_mode") and not is_log:
            prev_id = state.get("last_result_message_id")
            if prev_id:
                await _safe_delete_message(bot, chat_id, prev_id)
                state["last_result_message_id"] = None

        sent = await bot.send_message(
            chat_id=chat_id,
            text=safe_text,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )
        if not is_log and sent and getattr(sent, "message_id", None):
            state["last_result_message_id"] = sent.message_id
        return sent


async def ensure_bottom_panel(
    bot,
    chat_id: int,
    *,
    page: Optional[int] = None,
    extra_old_panel_id: Optional[int] = None,
):
    """Delete previous panel message(s) and post exactly ONE fresh panel at the very bottom."""
    from app.handlers.menu_views import build_home_panel

    state = get_chat_panel_state(chat_id)
    _cancel_pending_panel_refresh(state)
    lock = _get_panel_lock(state)
    async with lock:
        if page is not None:
            state["panel_page"] = 2 if page == 2 else 1

        old_ids = []
        if state.get("panel_message_id"):
            old_ids.append(state["panel_message_id"])
        if extra_old_panel_id and extra_old_panel_id not in old_ids:
            old_ids.append(extra_old_panel_id)

        for old_id in old_ids:
            deleted = await _safe_delete_message(bot, chat_id, old_id)
            if not deleted:
                await clear_message_reaction_safe(bot, chat_id, old_id)

        home_fn = _mh_attr("build_home_panel", build_home_panel)
        text, markup = home_fn(page=state["panel_page"], minimal_mode=state["minimal_mode"])
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="html",
            disable_web_page_preview=True,
            reply_markup=markup,
        )
        state["panel_message_id"] = sent.message_id if sent and getattr(sent, "message_id", None) else None
        return sent


async def refresh_bottom_panel_if_exists(bot, chat_id: int) -> None:
    """If this chat already has a control panel, move it back to the very bottom."""
    if not bot or not chat_id:
        return
    state = get_chat_panel_state(chat_id)
    if state.get("panel_message_id"):
        ensure_fn = _mh_attr("ensure_bottom_panel", ensure_bottom_panel)
        await ensure_fn(bot, chat_id)


def schedule_bottom_panel_refresh(bot, chat_id: int, delay: Optional[float] = None) -> Optional[asyncio.Task]:
    """
    Debounced bottom-panel refresh: when multiple files arrive within `delay` seconds
    (defaults to `panel_refresh_debounce_sec`, 3.0s), coalesce them so the control panel
    is deleted and re-posted at the bottom ONLY ONCE.
    """
    if not bot or not chat_id:
        return None
    state = get_chat_panel_state(chat_id)
    if not state.get("panel_message_id"):
        return None

    wait_sec = get_panel_refresh_debounce_sec() if delay is None else max(0.0, float(delay))
    _cancel_pending_panel_refresh(state)

    async def _delayed():
        try:
            await asyncio.sleep(wait_sec)
            refresh_fn = _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)
            await refresh_fn(bot, chat_id)
        except asyncio.CancelledError:
            return
        except Exception as e:
            if init.logger:
                init.logger.debug(f"延迟刷新底部面板失败 (chat={chat_id}): {e}")
        finally:
            if state.get("pending_panel_refresh_task") is asyncio.current_task():
                state.pop("pending_panel_refresh_task", None)

    try:
        task = asyncio.create_task(_delayed())
        state["pending_panel_refresh_task"] = task
        return task
    except RuntimeError:
        return None


async def _safe_edit_query_html(
    query,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    *,
    bot=None,
    chat_id: Optional[int] = None,
):
    """Edit text message in-place within 4096-char HTML budget; fallback to new message for media messages."""
    safe_text = clip_html_text_to_budget(text, TG_TEXT_LIMIT)
    send_res_fn = _mh_attr("send_panel_result", send_panel_result)
    refresh_fn = _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)

    msg = getattr(query, "message", None)
    if msg is not None and not getattr(msg, "text", None) and bot is not None and chat_id is not None:
        await send_res_fn(bot, chat_id, safe_text, reply_markup=reply_markup)
        await refresh_fn(bot, chat_id)
        return True

    try:
        await query.edit_message_text(
            text=safe_text,
            parse_mode="html",
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )
        return False
    except BadRequest as e:
        err = str(e)
        if "Message is not modified" in err:
            return False
        if "no text in the message to edit" in err.lower() and bot is not None and chat_id is not None:
            await send_res_fn(bot, chat_id, safe_text, reply_markup=reply_markup)
            await refresh_fn(bot, chat_id)
            return True
        raise
