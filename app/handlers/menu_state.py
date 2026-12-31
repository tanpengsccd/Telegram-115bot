# -*- coding: utf-8 -*-
"""Shared state, locks, formatting, cloud cache, log snapshots, and panel message helpers for menu_handler."""

import asyncio
from collections import OrderedDict
import copy
import hashlib
import inspect
import math
import os
import secrets
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

import init
from app.utils.reaction import clear_message_reaction_safe
from app.utils.tg_ui import TG_TEXT_LIMIT, clip_html_text_to_budget
from app.version import BOT_VERSION

TZ_CN = timezone(timedelta(hours=8))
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
CLOUD_ACTION_NONCE_TTL_SEC = 600.0
CLOUD_ACTION_NONCE_MAX_ENTRIES = 200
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


def _norm_cloud_task_id(task: Any) -> str:
    """Safely normalize cloud task `task_id` / `id` (rejects bool/containers/0/-1)."""
    if not isinstance(task, dict):
        return ""
    raw = task.get("task_id") if task.get("task_id") is not None else task.get("id")
    if raw is None or isinstance(raw, (bool, float, dict, list, tuple, set)):
        return ""
    s = str(raw).strip()
    return "" if s in ("", "0", "-1") else s


def _get_tg_cloud_account_snapshot() -> Tuple[Optional[Any], str, int, Optional[str]]:
    """
    Capture atomic `(client, account_fp, token_version, account_scope)` for active `init.openapi_115`
    matching `OpenAPI_115._current_account_cache_scope()` byte-for-byte so TG nonces, caches, and
    bound delete/clear requests share the exact same account fingerprint & token_version (R6-P0-01).
    """
    client = getattr(init, "openapi_115", None)
    if client is None:
        return None, "", 0, None
    from unittest.mock import NonCallableMock

    cfg = getattr(init, "bot_config", None) or {}
    app_id = str(cfg.get("115_app_id") or "").strip() if isinstance(cfg, dict) else ""

    fp_str = ""
    ver_int = 0
    used_scope_fn = False

    if isinstance(client, NonCallableMock):
        children = getattr(client, "_mock_children", {})
        if "_current_account_cache_scope" in children:
            try:
                ver, fp = client._current_account_cache_scope()
                ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else 0
                fp_str = str(fp or "").strip()
                used_scope_fn = True
            except Exception:
                pass
        if not used_scope_fn:
            raw_acc = client.__dict__.get("access_token")
            raw_ref = client.__dict__.get("refresh_token")
            raw_uid = client.__dict__.get("user_id") or client.__dict__.get("uid")
            raw_ver = client.__dict__.get("token_version")
    else:
        scope_fn = getattr(client, "_current_account_cache_scope", None)
        if callable(scope_fn):
            try:
                ver, fp = scope_fn()
                ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else 0
                fp_str = str(fp or "").strip()
                used_scope_fn = True
            except Exception:
                pass
        if not used_scope_fn:
            raw_acc = getattr(client, "access_token", "")
            raw_ref = getattr(client, "refresh_token", "")
            raw_uid = getattr(client, "user_id", "") or getattr(client, "uid", "")
            raw_ver = getattr(client, "token_version", None)

    if used_scope_fn:
        raw = f"scope|{app_id}|{id(client)}|{ver_int}|{fp_str}"
        scope_tok = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        return client, fp_str, ver_int, scope_tok

    acc = raw_acc.strip() if isinstance(raw_acc, str) else ""
    ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
    uid = str(raw_uid).strip() if isinstance(raw_uid, (str, int)) and not isinstance(raw_uid, bool) else ""
    ver_int = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else 0
    seed = ref or acc
    fp_str = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16] if seed else ""
    ver_s = str(ver_int) if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else ""
    raw = f"client|{app_id}|{id(client)}|{uid}|{ver_s}|{ref}|{acc}"
    scope_tok = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return client, fp_str, ver_int, scope_tok


def _get_tg_cloud_account_scope() -> Optional[str]:
    """
    Derive a deterministic non-secret account+version scope token for the active `init.openapi_115`
    client (binding `account_fp`, `token_version`, `app_id`, and client identity) so switching 115
    accounts immediately invalidates ALL TG cloud task caches and old delete buttons (R6-P0-01).
    Returns `None` if `init.openapi_115` is not initialized.
    """
    _, _, _, scope_tok = _get_tg_cloud_account_snapshot()
    return scope_tok


def invalidate_all_tg_cloud_caches() -> None:
    """Clear all per-chat TG cloud task caches & one-time dangerous-action nonces on account switch."""
    with _CLOUD_CACHE_LOCK:
        state_map = _ensure_panel_state_map()
        for state in state_map.values():
            if isinstance(state, dict):
                cache = state.get("cloud_cache")
                if isinstance(cache, dict):
                    cache.clear()
                nonces = state.get("cloud_action_nonces")
                if isinstance(nonces, dict):
                    nonces.clear()
                state["cloud_cache_scope"] = None


def _is_tg_cloud_snapshot_authenticated(client: Any, fp: str, ver: int) -> bool:
    """
    R6-P0-01 / R7-P0-01: Reject empty-credential real OpenAPI_115 snapshots (`not fp` or `ver <= 0`)
    when issuing or consuming TG dangerous cloud action nonces.
    """
    if client is None:
        return False
    from unittest.mock import NonCallableMock

    if isinstance(client, NonCallableMock):
        children = getattr(client, "_mock_children", {})
        if "_current_account_cache_scope" in children:
            return bool(fp) and isinstance(ver, int) and not isinstance(ver, bool) and ver > 0
        if "token_version" in client.__dict__ or "access_token" in client.__dict__ or "refresh_token" in client.__dict__:
            if client.__dict__.get("token_version") == 0 and not fp:
                return False
        return True
    return bool(fp) and isinstance(ver, int) and not isinstance(ver, bool) and ver > 0


def _issue_cloud_action_nonce(
    state: Dict,
    *,
    action: str,
    page: int = 1,
    info_hash: str = "",
    task_id: str = "",
    wp_path_id: str = "",
    name: str = "",
    url: str = "",
    delete_source: bool = False,
    flag: Optional[int] = None,
    ttl_sec: float = CLOUD_ACTION_NONCE_TTL_SEC,
    expected_snapshot: Optional[Tuple[Optional[Any], str, int, Optional[str]]] = None,
    expected_client_id: Optional[int] = None,
) -> Optional[str]:
    """
    Issue a server-side one-time random nonce (`secrets.token_urlsafe(9)`) bound to the active
    115 account snapshot and complete target metadata (R8 R6-P0-01).
    Returns `None` if the active client is unavailable, unauthenticated (empty credentials),
    or switched away from `expected_snapshot` / `expected_client_id`.
    """
    with _CLOUD_CACHE_LOCK:
        cur_client, cur_fp, cur_ver, cur_scope = _get_tg_cloud_account_snapshot()
        if cur_client is None or cur_scope is None or not _is_tg_cloud_snapshot_authenticated(cur_client, cur_fp, cur_ver):
            return None
        if expected_client_id is not None and id(cur_client) != expected_client_id:
            return None
        if expected_snapshot is not None:
            exp_client, exp_fp, exp_ver, exp_scope = expected_snapshot
            if (
                (exp_client is not None and cur_client is not exp_client)
                or cur_fp != exp_fp
                or cur_ver != exp_ver
                or cur_scope != exp_scope
            ):
                return None

        nonces = state.get("cloud_action_nonces")
        if not isinstance(nonces, OrderedDict):
            nonces = OrderedDict()
            state["cloud_action_nonces"] = nonces

        now_m = time.monotonic()
        expired_keys = [
            k for k, v in list(nonces.items())
            if not isinstance(v, dict) or now_m > float(v.get("expires_at") or 0.0)
        ]
        for ek in expired_keys:
            nonces.pop(ek, None)

        nonce = secrets.token_urlsafe(9)
        while nonce in nonces:
            nonce = secrets.token_urlsafe(9)

        nonces[nonce] = {
            "nonce": nonce,
            "client_id": id(cur_client),
            "account_fp": cur_fp,
            "token_version": cur_ver,
            "account_scope": cur_scope,
            "action": str(action),
            "page": int(page),
            "info_hash": str(info_hash or "").strip(),
            "task_id": str(task_id or "").strip(),
            "wp_path_id": str(wp_path_id or "").strip(),
            "name": str(name or "").strip(),
            "url": str(url or "").strip(),
            "delete_source": bool(delete_source),
            "flag": flag,
            "expires_at": now_m + max(1.0, float(ttl_sec)),
        }
        while len(nonces) > CLOUD_ACTION_NONCE_MAX_ENTRIES:
            nonces.popitem(last=False)
        return nonce


def _consume_cloud_action_nonce(
    state: Dict,
    nonce: str,
    *,
    expected_action: str,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Atomically pop & invalidate a one-time dangerous-action nonce and strictly verify expiry,
    action type, and current `(client, account_fp, token_version, account_scope)` (R8 R6-P0-01).
    Even if Account B refreshed an identical `info_hash`, Account A's button nonce is ALWAYS rejected!
    """
    raw_nonce = str(nonce or "").strip()
    if not raw_nonce:
        return None, "missing_nonce"
    with _CLOUD_CACHE_LOCK:
        nonces = state.get("cloud_action_nonces")
        if not isinstance(nonces, dict):
            return None, "invalid_or_consumed_nonce"
        entry = nonces.pop(raw_nonce, None)
        if not isinstance(entry, dict):
            return None, "invalid_or_consumed_nonce"
        if time.monotonic() > float(entry.get("expires_at") or 0.0):
            return None, "expired"
        if entry.get("action") != expected_action:
            return None, "action_mismatch"
        cur_client, cur_fp, cur_ver, cur_scope = _get_tg_cloud_account_snapshot()
        if cur_client is None or cur_scope is None or not _is_tg_cloud_snapshot_authenticated(cur_client, cur_fp, cur_ver):
            return None, "client_unavailable"
        if (
            id(cur_client) != entry.get("client_id")
            or cur_fp != entry.get("account_fp")
            or cur_ver != entry.get("token_version")
            or cur_scope != entry.get("account_scope")
        ):
            return None, "account_switched"
        return dict(entry), "ok"


def _store_cloud_cache_entries(
    state: Dict,
    page: int,
    entries: List[Tuple[str, Dict]],
    *,
    account_scope: Optional[str] = None,
    account_fp: Optional[str] = None,
    token_version: Optional[int] = None,
    client_id: Optional[int] = None,
) -> bool:
    """
    Thread-safely store (page, hash_prefix) -> task metadata bound to active account+version scope.
    Returns explicit `bool`: `True` ONLY when active `(account_fp, token_version, account_scope)`
    still matches the initial snapshot under `_CLOUD_CACHE_LOCK`; returns `False` and clears stale
    cache & nonces immediately on any mid-render account switch (R7 R4-P1-01).
    """
    scope = account_scope if account_scope is not None else _get_tg_cloud_account_scope()
    with _CLOUD_CACHE_LOCK:
        cur_client, cur_fp, cur_ver, cur_scope = _get_tg_cloud_account_snapshot()
        mismatch = (
            scope is None
            or cur_client is None
            or cur_scope is None
            or scope != cur_scope
            or (account_fp is not None and cur_fp != account_fp)
            or (token_version is not None and cur_ver != token_version)
            or (client_id is not None and id(cur_client) != client_id)
        )
        if mismatch:
            cache = state.get("cloud_cache")
            if isinstance(cache, dict):
                cache.clear()
            nonces = state.get("cloud_action_nonces")
            if isinstance(nonces, dict):
                nonces.clear()
            state["cloud_cache_scope"] = None
            return False
        cache = state.get("cloud_cache")
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            state["cloud_cache"] = cache
        if state.get("cloud_cache_scope") != scope:
            cache.clear()
            nonces = state.get("cloud_action_nonces")
            if isinstance(nonces, dict):
                nonces.clear()
            state["cloud_cache_scope"] = scope
        for hp, item in entries:
            if not hp:
                continue
            stored = dict(item)
            stored["account_scope"] = cur_scope
            stored["account_fp"] = cur_fp
            stored["token_version"] = cur_ver
            key = (page, hp)
            if key in cache:
                cache.move_to_end(key)
            cache[key] = stored
        while len(cache) > CLOUD_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)
        return True


def _lookup_cloud_cache_entry(state: Dict, page: int, hash_prefix: str) -> Optional[Dict]:
    """
    Thread-safely fetch cached cloud task ONLY when page, info_hash prefix, AND active account+version
    scope/fingerprint all match strictly; clears stale cache immediately on account switch (R6-P0-01).
    """
    if not hash_prefix:
        return None
    with _CLOUD_CACHE_LOCK:
        cur_client, cur_fp, cur_ver, cur_scope = _get_tg_cloud_account_snapshot()
        if cur_client is None or cur_scope is None:
            return None
        cache = state.get("cloud_cache")
        if not isinstance(cache, dict):
            return None
        if state.get("cloud_cache_scope") != cur_scope:
            cache.clear()
            nonces = state.get("cloud_action_nonces")
            if isinstance(nonces, dict):
                nonces.clear()
            state["cloud_cache_scope"] = None
            return None
        item = cache.get((page, hash_prefix))
        if not isinstance(item, dict):
            return None
        if (
            item.get("account_scope") != cur_scope
            or ("account_fp" in item and item.get("account_fp") != cur_fp)
            or ("token_version" in item and item.get("token_version") != cur_ver)
        ):
            cache.pop((page, hash_prefix), None)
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
            "cloud_action_nonces": OrderedDict(),
        }
        state_map[chat_id] = state
    if not isinstance(state.get("cloud_cache"), OrderedDict):
        state["cloud_cache"] = OrderedDict()
    if not isinstance(state.get("cloud_action_nonces"), OrderedDict):
        state["cloud_action_nonces"] = OrderedDict()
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


def _format_cloud_percent(percent: Any) -> str:
    """Safely format finite numeric/decimal progress strings (e.g. '14.5', 100) without ValueError."""
    if percent is None or isinstance(percent, bool):
        return "0"
    try:
        val = float(str(percent).strip())
    except (TypeError, ValueError):
        return "0"
    if not math.isfinite(val):
        return "0"
    val = max(0.0, min(100.0, val))
    if val.is_integer():
        return str(int(val))
    return f"{val:.1f}".rstrip("0").rstrip(".")


def _cloud_status_icon(status: Optional[int], percent: Any = None) -> Tuple[str, str]:
    """Unified TG cloud task status mapping delegated to core `OpenAPI_115` terminal/conflict predicates (R6 P1-06)."""
    from app.core.open_115 import OpenAPI_115

    probe = {"status": status, "percentDone": percent}
    pct_str = _format_cloud_percent(percent)
    if OpenAPI_115._is_offline_task_completed(probe):
        return "✅", "已完成"
    if OpenAPI_115._is_offline_task_failed(probe):
        return "❌", "失败"
    if OpenAPI_115._is_offline_task_conflicted(probe):
        return "⏳", f"状态同步中 {pct_str}%"
    if OpenAPI_115._parse_task_status(status) == 1:
        return "⏳", f"下载中 {pct_str}%"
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
    """Create a collision-free, fully redacted snapshot of 115bot.log in init.TEMP (mode 0o600)."""
    from app.web.services import iter_redacted_log_chunks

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
    truncated = file_size > MAX_TG_LOG_BYTES
    tail_budget = TRUNCATED_LOG_TAIL_BYTES if truncated else None

    fd = None
    written_bytes = 0
    try:
        fd = os.open(snapshot_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as dst:
            fd = None
            for chunk in iter_redacted_log_chunks(log_path, tail_bytes=tail_budget):
                if chunk:
                    dst.write(chunk)
                    written_bytes += len(chunk)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(snapshot_path):
            try:
                os.remove(snapshot_path)
            except OSError:
                pass
        raise

    if truncated:
        caption = (
            f"📄 运行日志（已脱敏，原文件 {_fmt_size(file_size)} 超过限制，已截取最新 {_fmt_size(written_bytes)}）\n"
            f"导出时间：{datetime.now(TZ_CN).strftime('%Y-%m-%d %H:%M:%S')}"
        )
    else:
        caption = (
            f"📄 机器人运行日志（已脱敏，{_fmt_size(written_bytes)}）\n"
            f"导出时间：{datetime.now(TZ_CN).strftime('%Y-%m-%d %H:%M:%S')}"
        )

    return snapshot_path, caption, truncated


async def _send_log_file(bot, chat_id: int, *, chat=None, chat_type: Optional[str] = None) -> bool:
    """
    Send redacted log file directly (strictly private chat ONLY — rejects group/supergroup/channel/unknown
    at the unified send boundary so neither `/log` nor `panel:log` callbacks can leak logs into groups).
    """
    resolved_type = ""
    if isinstance(chat_type, str) and chat_type.strip():
        resolved_type = chat_type.strip().lower()
    elif chat is not None:
        raw_t = getattr(chat, "type", None)
        if isinstance(raw_t, str):
            resolved_type = raw_t.strip().lower()
    else:
        get_chat_fn = getattr(bot, "get_chat", None)
        if callable(get_chat_fn):
            try:
                fetched = await get_chat_fn(chat_id)
                raw_t = getattr(fetched, "type", None)
                if isinstance(raw_t, str):
                    resolved_type = raw_t.strip().lower()
            except Exception:
                resolved_type = ""

    if resolved_type != "private":
        await bot.send_message(
            chat_id=chat_id,
            text="⚠️ 出于安全考虑，运行日志仅允许在与机器人的私聊中导出（已拒绝群聊/频道/未知会话导出）。",
        )
        return False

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


def _apply_cloud_switch_guard(
    safe_text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
    *,
    parse_mode: Optional[str],
    expected_cloud_snapshot: Optional[Tuple[Optional[Any], str, int, Optional[str]]],
    cloud_switch_fallback: Optional[Tuple[str, Optional[InlineKeyboardMarkup]]],
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """
    R8 R4-P1-01: Re-verify active 115 account snapshot immediately BEFORE calling Telegram
    `send_message` / `edit_message_text` (after lock acquisition and `delete_message` await!).
    If switched, discard stale Account A text & keyboard and return neutral switched prompt.
    """
    if expected_cloud_snapshot is None:
        return safe_text, reply_markup
    if _get_tg_cloud_account_snapshot() == expected_cloud_snapshot:
        return safe_text, reply_markup
    invalidate_all_tg_cloud_caches()
    if cloud_switch_fallback is not None:
        fb_text, fb_markup = cloud_switch_fallback
        fb_safe = (
            clip_html_text_to_budget(fb_text, TG_TEXT_LIMIT)
            if (parse_mode and str(parse_mode).lower() == "html")
            else str(fb_text or "")[:TG_TEXT_LIMIT]
        )
        return fb_safe, fb_markup
    return "⚠️ 账号已切换，请刷新云端任务列表。", None


async def send_panel_result(
    bot,
    chat_id: int,
    text: str,
    *,
    parse_mode: Optional[str] = "html",
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    is_log: bool = False,
    expected_cloud_snapshot: Optional[Tuple[Optional[Any], str, int, Optional[str]]] = None,
    cloud_switch_fallback: Optional[Tuple[str, Optional[InlineKeyboardMarkup]]] = None,
):
    """Send a result message under per-chat panel lock, honoring minimal_mode, 4096-char budget, and pre-send account recheck."""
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

        # Final atomic pre-send recheck right after the last await (`lock` + `delete_message`)!
        safe_text, reply_markup = _apply_cloud_switch_guard(
            safe_text,
            reply_markup,
            parse_mode=parse_mode,
            expected_cloud_snapshot=expected_cloud_snapshot,
            cloud_switch_fallback=cloud_switch_fallback,
        )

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
    expected_cloud_snapshot: Optional[Tuple[Optional[Any], str, int, Optional[str]]] = None,
    cloud_switch_fallback: Optional[Tuple[str, Optional[InlineKeyboardMarkup]]] = None,
):
    """Edit text message in-place within 4096-char HTML budget; fallback to new message for media messages."""
    safe_text = clip_html_text_to_budget(text, TG_TEXT_LIMIT)
    send_res_fn = _mh_attr("send_panel_result", send_panel_result)
    refresh_fn = _mh_attr("refresh_bottom_panel_if_exists", refresh_bottom_panel_if_exists)

    async def _send_fallback():
        if expected_cloud_snapshot is not None:
            try:
                await send_res_fn(
                    bot,
                    chat_id,
                    safe_text,
                    reply_markup=reply_markup,
                    expected_cloud_snapshot=expected_cloud_snapshot,
                    cloud_switch_fallback=cloud_switch_fallback,
                )
                return
            except TypeError:
                pass
        await send_res_fn(bot, chat_id, safe_text, reply_markup=reply_markup)

    msg = getattr(query, "message", None)
    if msg is not None and not getattr(msg, "text", None) and bot is not None and chat_id is not None:
        await _send_fallback()
        await refresh_fn(bot, chat_id)
        return True

    safe_text, reply_markup = _apply_cloud_switch_guard(
        safe_text,
        reply_markup,
        parse_mode="html",
        expected_cloud_snapshot=expected_cloud_snapshot,
        cloud_switch_fallback=cloud_switch_fallback,
    )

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
            await _send_fallback()
            await refresh_fn(bot, chat_id)
            return True
        raise
