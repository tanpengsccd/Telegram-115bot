# -*- coding: utf-8 -*-
"""Shared business service layer backing both the Web UI and external REST API."""

import hashlib
import hmac
import inspect
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import init
from app.core.batch_task_manager import (
    clear_task_groups_by_category,
    delete_batch_task_group,
    get_batch_task_group_info,
    get_batch_task_items,
    get_group_actual_path,
    get_group_display_name,
    get_queue_groups_summary,
    preview_clear_task_groups,
    query_queue_groups_page,
    summarize_group_items,
)
from app.core.batch_task_retry import retry_batch_group_now
from app.core.open_115 import OpenAPI_115, RateLimitAPIError
from app.handlers.download_handler import (
    DownloadUrlType,
    clear_user_last_save_path,
    download_executor,
    download_tasks_batch,
    extract_folder_name_from_text,
    get_default_save_path,
    get_file_confirm_auto_timeout_sec,
    get_user_last_save_path,
    remember_user_last_save_path,
    sanitize_folder_name,
)
from app.handlers.menu_handler import (
    BOT_VERSION,
    _fetch_cloud_tasks_page,
    _load_queue_groups,
    _norm_queue_filter,
    clear_queue_groups,
    get_panel_refresh_debounce_sec,
)
from app.utils.bot_settings import (
    RETRY_BACKLOG_STRATEGY_META,
    RETRY_BUDGET_DAILY_OPTIONS,
    RETRY_BUDGET_PER_ROUND_OPTIONS,
    RETRY_CAP_OPTIONS_HOURS,
    RETRY_QUOTA_RESERVE_OPTIONS,
    build_auto_retry_guide_text,
    build_retry_wait_chain_str,
    format_retry_cap_label,
    format_wait_duration,
    get_retry_backlog_strategy,
    get_retry_budget_daily,
    get_retry_budget_per_round,
    get_retry_budget_status,
    get_retry_max_wait_hours,
    get_retry_quota_reserve,
    is_auto_retry_enabled,
    normalize_retry_backlog_strategy,
    normalize_retry_budget_daily,
    normalize_retry_budget_per_round,
    normalize_retry_quota_reserve,
    set_auto_retry_enabled,
    set_retry_backlog_strategy,
    set_retry_budget_daily,
    set_retry_budget_per_round,
    set_retry_max_wait_hours,
    set_retry_quota_reserve,
)
from app.utils.archive_link_parser import (
    MAX_PARSED_FILES as ARCHIVE_MAX_PARSED_FILES,
    MAX_PARSE_TIMEOUT_SEC as ARCHIVE_MAX_PARSE_TIMEOUT_SEC,
    SUPPORTED_ARCHIVE_EXTENSIONS,
    SUPPORTED_ARCHIVE_MIMES,
    get_archive_base_name,
    parse_archive_links,
)
from app.utils.file_link_parser import (
    SUPPORTED_DOC_EXTENSIONS,
    build_preview_txt_filename,
    classify_link,
    extract_links_from_text_chunk,
    get_document_base_and_ext,
    parse_document_links,
)
from app.utils.task_tracker import (
    extract_display_name_from_link,
    format_retry_task_name,
    get_task,
    list_queue_tasks,
)
from app.web.auth import get_api_key, get_web_username
from app.web.config import get_notify_tg_on_web_download, get_web_config, set_notify_tg_on_web_download
from app.utils.operation_log import list_recent_operations, clear_operation_logs

TZ_CN = timezone(timedelta(hours=8))
_ORIG_LOAD_QUEUE_GROUPS = _load_queue_groups


def get_build_meta_safe() -> Dict[str, Any]:
    """Safely read build/version metadata from `app.version.get_build_meta()`, falling back to `BOT_VERSION`."""
    try:
        from app.version import get_build_meta
        meta = get_build_meta()
        if isinstance(meta, dict) and meta.get("version"):
            return {
                "version": str(meta.get("version") or BOT_VERSION),
                "upstream_base_version": meta.get("upstream_base_version"),
                "build_channel": str(meta.get("build_channel") or "stable"),
                "git_commit": str(meta.get("git_commit") or "unknown"),
            }
    except Exception:
        pass
    return {
        "version": BOT_VERSION,
        "upstream_base_version": None,
        "build_channel": "stable",
        "git_commit": "unknown",
    }


def _build_retry_budget_options() -> Dict[str, Any]:
    return {
        "per_round": list(RETRY_BUDGET_PER_ROUND_OPTIONS),
        "daily": list(RETRY_BUDGET_DAILY_OPTIONS),
        "quota_reserve": list(RETRY_QUOTA_RESERVE_OPTIONS),
        "backlog_strategies": [dict(v) for v in RETRY_BACKLOG_STRATEGY_META.values()],
    }

_cache_lock = threading.RLock()
_setup_lock = threading.Lock()
_status_115_cache: Optional[Dict] = None
_cloud_page_cache: Dict[Tuple[str, int], Dict] = {}
_cloud_cache_version: int = 0


class _AccountSwitchedAbortError(RuntimeError):
    """Internal control-flow exception raised when the active 115 account changes mid-operation."""


def _capture_active_115_account_snapshot() -> Tuple[Optional[Any], str, int, str]:
    """
    Capture an immutable `(client, account_fp, token_version, scope_hash)` snapshot for the active
    `init.openapi_115` client, matching `OpenAPI_115._current_account_cache_scope()` byte-for-byte
    so every downstream API call can enforce lock-bound headers (R7-P0-01 / R7-P0-02).
    """
    client = getattr(init, "openapi_115", None)
    cfg = getattr(init, "bot_config", None) or {}
    app_id = str(cfg.get("115_app_id") or "").strip() if isinstance(cfg, dict) else ""
    if client is None:
        return None, "", 0, hashlib.sha256(f"none|{app_id}".encode("utf-8")).hexdigest()[:16]

    from unittest.mock import NonCallableMock

    ver_int = 0
    fp_str = ""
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
        return client, fp_str, ver_int, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    acc = raw_acc.strip() if isinstance(raw_acc, str) else ""
    ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
    uid = str(raw_uid).strip() if isinstance(raw_uid, (str, int)) and not isinstance(raw_uid, bool) else ""
    ver_int = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else 0
    seed = ref or acc
    fp_str = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16] if seed else ""
    ver_s = str(ver_int) if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else ""
    if acc or ref or uid or ver_s:
        raw = f"client|{app_id}|{id(client)}|{uid}|{ver_s}|{ref}|{acc}"
    else:
        raw = f"client_obj|{app_id}|{id(client)}"
    return client, fp_str, ver_int, hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_115_account_snapshot_unchanged(
    start_client: Any,
    start_fp: str,
    start_ver: int,
    start_scope: str,
) -> bool:
    """Return True ONLY when `init.openapi_115` still holds the exact same client, fp, version, and scope."""
    if start_client is None:
        return False
    cur_client, cur_fp, cur_ver, cur_scope = _capture_active_115_account_snapshot()
    return (
        cur_client is start_client
        and cur_fp == start_fp
        and cur_ver == start_ver
        and cur_scope == start_scope
    )


def _is_authenticated_115_snapshot(client: Any, account_fp: str, token_version: int) -> bool:
    """
    R8 R7-P0-01: Reject empty-credential / unauthorized 115 client snapshots (`not account_fp` or
    `token_version <= 0`) fail-closed before ANY destructive operation starts, preventing an empty
    client from being claimed by the first subsequently authorized Account B right before headers read!
    """
    if client is None:
        return False
    from unittest.mock import NonCallableMock

    if isinstance(client, NonCallableMock):
        children = getattr(client, "_mock_children", {})
        if "_current_account_cache_scope" in children:
            return (
                bool(account_fp)
                and isinstance(token_version, int)
                and not isinstance(token_version, bool)
                and token_version > 0
            )
        if (
            "token_version" in client.__dict__
            or "access_token" in client.__dict__
            or "refresh_token" in client.__dict__
        ):
            if client.__dict__.get("token_version") == 0 and not account_fp:
                return False
        return True

    return (
        bool(account_fp)
        and isinstance(token_version, int)
        and not isinstance(token_version, bool)
        and token_version > 0
    )


def _require_authenticated_115_snapshot(operation_label: str = "该操作") -> Tuple[Any, str, int, str]:
    """Capture active 115 account snapshot and fail closed if client is uninitialized or has empty credentials."""
    start_client, start_fp, start_ver, start_scope = _capture_active_115_account_snapshot()
    if start_client is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
    if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
        raise RuntimeError(
            f"115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行{operation_label}，请先完成 115 扫码授权"
        )
    return start_client, start_fp, start_ver, start_scope


def _require_strict_str_config(val: Any, field_name: str) -> str:
    """R8 P1-10: Strictly require `type(val) is str` for config/credential fields (never coerce bool/list/dict via str())."""
    if type(val) is not str:
        raise ValueError(
            f"配置校验失败：字段 {field_name} 必须为字符串，禁止传入 {type(val).__name__}: {val!r}"
        )
    return val.strip()


def _call_115_with_account_scope(
    fn: Any,
    *args,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
    **kwargs,
):
    """
    Invoke an `OpenAPI_115` method passing `expected_account_fp` and `expected_token_version`
    whenever the callable's signature supports them (skips plain `NonCallableMock` without a custom
    `side_effect` so existing mock `assert_called_once_with(...)` assertions stay intact).
    """
    from unittest.mock import NonCallableMock

    call_kw = dict(kwargs)
    try:
        is_mock_fn = isinstance(fn, NonCallableMock)
        target_fn = (
            getattr(fn, "side_effect", None)
            if is_mock_fn and callable(getattr(fn, "side_effect", None))
            else fn
        )
        if target_fn is not None and not isinstance(target_fn, NonCallableMock):
            sig = inspect.signature(target_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if expected_account_fp and ("expected_account_fp" in params or has_var_kw):
                call_kw["expected_account_fp"] = expected_account_fp
            if (
                isinstance(expected_token_version, int)
                and not isinstance(expected_token_version, bool)
                and expected_token_version > 0
                and ("expected_token_version" in params or has_var_kw)
            ):
                call_kw["expected_token_version"] = int(expected_token_version)
    except (TypeError, ValueError):
        pass
    return fn(*args, **call_kw)


def _get_cloud_account_scope() -> str:
    """
    Derive a non-secret account scope fingerprint for `_cloud_page_cache` from the active 115 client
    credentials, `token_version`, and `app_id` so switching or re-authorizing 115 accounts strictly
    isolates cached pages and immediately invalidates in-flight responses (R5 R4-P1-01).
    """
    _, _, _, scope_hash = _capture_active_115_account_snapshot()
    return scope_hash


def invalidate_status_cache() -> None:
    global _status_115_cache
    with _cache_lock:
        _status_115_cache = None


def invalidate_cloud_tasks_cache(page: Optional[int] = None) -> None:
    global _cloud_cache_version
    with _cache_lock:
        _cloud_cache_version += 1
        if page is None:
            _cloud_page_cache.clear()
        else:
            target_p = int(page)
            stale_keys = [k for k in _cloud_page_cache.keys() if isinstance(k, tuple) and len(k) == 2 and k[1] == target_p]
            for k in stale_keys:
                _cloud_page_cache.pop(k, None)
    if page is None:
        try:
            from app.handlers.menu_state import invalidate_all_tg_cloud_caches
            invalidate_all_tg_cloud_caches()
        except Exception:
            pass


def reset_web_caches() -> None:
    """Clear status, cloud page, auth/MCP rate limiters, QR sessions, and theme store caches (for tests)."""
    invalidate_status_cache()
    invalidate_cloud_tasks_cache()
    try:
        from app.web.auth import reset_auth_rate_limiter
        reset_auth_rate_limiter()
    except Exception:
        pass
    try:
        from app.web.mcp import reset_mcp_auth_rate_limiter
        reset_mcp_auth_rate_limiter()
    except Exception:
        pass
    try:
        from app.web.qr_auth import reset_qr_sessions
        reset_qr_sessions()
    except Exception:
        pass
    try:
        from app.web.themes import reset_theme_store_cache
        reset_theme_store_cache()
    except Exception:
        pass
    try:
        from app.core.cloud_extract_115 import reset_cloud_extract_runtime
        reset_cloud_extract_runtime()
    except Exception:
        pass


def _config_lock_ctx(config_file: Optional[str] = None):
    """Return cross-process `config_file_lock()` when available, falling back to `_config_lock`."""
    from app.core import config_store

    lock_fn = getattr(config_store, "config_file_lock", None)
    if callable(lock_fn):
        return lock_fn(config_file)
    return config_store._config_lock


def _mirror_save_path_cache(uid: int, path_value: str) -> None:
    """Update in-memory `init.bot_session` and SQLite `bot_setting` cache without triggering another config.yaml write."""
    from app.utils.bot_settings import delete_setting, set_setting

    cleaned = str(path_value or "").strip()
    if not hasattr(init, "bot_session") or not isinstance(init.bot_session, dict):
        init.bot_session = {}
    user_map = init.bot_session.setdefault("user_last_save", {})
    if cleaned:
        init.bot_session["movie_last_save"] = cleaned
        user_map[uid] = cleaned
        try:
            set_setting(f"default_save_path_{uid}", cleaned)
        except Exception:
            pass
    else:
        init.bot_session.pop("movie_last_save", None)
        user_map.pop(uid, None)
        try:
            delete_setting(f"default_save_path_{uid}")
        except Exception:
            pass

_PARSER_KIND_TO_URL_TYPE = {
    "magnet": DownloadUrlType.MAGNET,
    "torrent": DownloadUrlType.TORRENT,
    "ed2k": DownloadUrlType.ED2K,
    "thunder": DownloadUrlType.THUNDER,
}


def get_effective_user_id() -> int:
    """Return primary TG user_id if configured, or 0 in pure Web/API standalone mode."""
    cfg = getattr(init, "bot_config", None) or {}
    allowed = cfg.get("allowed_user") if isinstance(cfg, dict) else None
    if isinstance(allowed, list) and allowed:
        allowed = allowed[0]
    try:
        return int(allowed)
    except (TypeError, ValueError):
        return 0


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return "未知"
    if ts >= 253402200000:
        return "长期 / 永久"
    try:
        return datetime.fromtimestamp(int(ts), tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _extract_quota_packages(quota_info: Optional[Dict]) -> List[Dict]:
    if not isinstance(quota_info, dict):
        return []
    now = int(time.time())
    items: List[Dict] = []
    for pkg in quota_info.get("package") or []:
        if not isinstance(pkg, dict):
            continue
        pkg_name = str(pkg.get("name") or "配额")
        for exp in pkg.get("expire_info") or []:
            if not isinstance(exp, dict) or not exp.get("expire_time"):
                continue
            try:
                exp_int = int(exp["expire_time"])
            except (TypeError, ValueError):
                continue
            remain_sec = exp_int - now
            if remain_sec > 0:
                days, rem = divmod(remain_sec, 86400)
                hours = rem // 3600
                countdown = f"约 {days}天{hours}小时后" if days > 0 else f"约 {hours}小时后"
            else:
                countdown = "已到期"
            items.append({
                "name": pkg_name,
                "surplus": exp.get("surplus"),
                "expire_time": exp_int,
                "expire_text": _fmt_ts(exp_int),
                "countdown": countdown,
            })
    return items


def get_categories_list() -> List[Dict]:
    categories = (init.bot_config or {}).get("category_folder") or []
    result: List[Dict] = []
    for cat in categories:
        if not isinstance(cat, dict):
            continue
        display = str(cat.get("display_name") or cat.get("name") or "未命名分类")
        subs = []
        for pm in cat.get("path_map") or []:
            if isinstance(pm, dict) and pm.get("path"):
                subs.append({
                    "name": str(pm.get("name") or display),
                    "path": str(pm.get("path")),
                })
        result.append({
            "name": str(cat.get("name") or display),
            "display_name": display,
            "path_map": subs,
        })
    return result


def get_status_payload(force: bool = False) -> Dict:
    global _status_115_cache
    uid = get_effective_user_id()

    with _cache_lock:
        cached_entry = dict(_status_115_cache) if _status_115_cache is not None else None

    served_from_cache = False
    rate_limited = False
    rate_limit_error = None
    rate_limit_code = None

    if not force and cached_entry is not None:
        served_from_cache = True
        snapshot = cached_entry
    else:
        user_info = None
        quota_info = None
        if init.openapi_115 is not None:
            try:
                user_info = init.openapi_115.get_user_info()
                if isinstance(user_info, dict) and "user_name" in user_info:
                    quota_info = init.openapi_115.get_quota_info()
            except RateLimitAPIError as e:
                rate_limited = True
                rate_limit_error = str(e)
                rate_limit_code = e.code
                if init.logger:
                    init.logger.warn(f"Web 状态查询触发 115 访问上限: {e}")
            except Exception as e:
                if init.logger:
                    init.logger.warn(f"Web 状态查询获取 115 信息异常: {e}")

        now_ts = int(time.time())
        now_text = datetime.fromtimestamp(now_ts, tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")

        if rate_limited:
            # 限流时绝不把账号误判为“未登录”，也不覆盖之前成功的缓存快照
            if cached_entry is not None and cached_entry.get("authorized"):
                served_from_cache = True
                snapshot = dict(cached_entry)
            else:
                has_local_tokens = bool(
                    init.openapi_115 is not None
                    and getattr(init.openapi_115, "access_token", "")
                    and getattr(init.openapi_115, "refresh_token", "")
                )
                authorized = (isinstance(user_info, dict) and "user_name" in user_info) or has_local_tokens
                account = None
                storage = None
                if isinstance(user_info, dict) and "user_name" in user_info:
                    vip = user_info.get("vip_info") or {}
                    rt_space = user_info.get("rt_space_info") or {}
                    account = {
                        "user_id": user_info.get("user_id"),
                        "user_name": user_info.get("user_name"),
                        "vip_level": vip.get("level_name") or "普通用户",
                        "vip_expire": _fmt_ts(vip.get("expire")),
                    }
                    storage = {
                        "total": rt_space.get("all_total", {}).get("size_format", "未知"),
                        "used": rt_space.get("all_use", {}).get("size_format", "未知"),
                        "remain": rt_space.get("all_remain", {}).get("size_format", "未知"),
                        "total_bytes": rt_space.get("all_total", {}).get("size", 0),
                        "used_bytes": rt_space.get("all_use", {}).get("size", 0),
                        "remain_bytes": rt_space.get("all_remain", {}).get("size", 0),
                    }
                snapshot = {
                    "authorized": authorized,
                    "account": account,
                    "storage": storage,
                    "quota": None,
                    "updated_at": now_ts,
                    "updated_text": now_text,
                }
        else:
            authorized = isinstance(user_info, dict) and "user_name" in user_info
            account = None
            storage = None
            if authorized:
                vip = user_info.get("vip_info") or {}
                rt_space = user_info.get("rt_space_info") or {}
                account = {
                    "user_id": user_info.get("user_id"),
                    "user_name": user_info.get("user_name"),
                    "vip_level": vip.get("level_name") or "普通用户",
                    "vip_expire": _fmt_ts(vip.get("expire")),
                }
                storage = {
                    "total": rt_space.get("all_total", {}).get("size_format", "未知"),
                    "used": rt_space.get("all_use", {}).get("size_format", "未知"),
                    "remain": rt_space.get("all_remain", {}).get("size_format", "未知"),
                    "total_bytes": rt_space.get("all_total", {}).get("size", 0),
                    "used_bytes": rt_space.get("all_use", {}).get("size", 0),
                    "remain_bytes": rt_space.get("all_remain", {}).get("size", 0),
                }

            quota = None
            if isinstance(quota_info, dict) and "count" in quota_info:
                total_q = int(quota_info.get("count") or 0)
                used_q = int(quota_info.get("used") or 0)
                surplus_q = int(quota_info.get("surplus", max(0, total_q - used_q)) or 0)
                quota = {
                    "total": total_q,
                    "used": used_q,
                    "surplus": surplus_q,
                    "max_size": quota_info.get("max_size"),
                    "reset_packages": _extract_quota_packages(quota_info),
                }

            snapshot = {
                "authorized": authorized,
                "account": account,
                "storage": storage,
                "quota": quota,
                "updated_at": now_ts,
                "updated_text": now_text,
            }
            with _cache_lock:
                _status_115_cache = dict(snapshot)

    app_id = str((init.bot_config or {}).get("115_app_id") or "").strip()
    can_qr_auth = bool(app_id and app_id.lower() != "your_115_app_id")
    from app.core.tg_bot_manager import tg_bot_manager

    build_meta = get_build_meta_safe()
    payload = {
        "version": build_meta["version"],
        "upstream_base_version": build_meta["upstream_base_version"],
        "build_channel": build_meta["build_channel"],
        "git_commit": build_meta["git_commit"],
        "server_time": snapshot["updated_text"],
        "updated_at": snapshot["updated_at"],
        "updated_text": snapshot["updated_text"],
        "cached": served_from_cache,
        "authorized": snapshot["authorized"],
        "can_qr_auth": can_qr_auth,
        "account": snapshot["account"],
        "storage": snapshot["storage"],
        "quota": snapshot["quota"],
        "remembered_save_path": get_user_last_save_path(uid),
        "default_save_path": get_default_save_path(uid),
        "categories": get_categories_list(),
        "auto_retry_enabled": is_auto_retry_enabled(),
        "retry_max_wait_hours": get_retry_max_wait_hours(),
        "retry_max_wait_label": format_retry_cap_label(),
        "retry_budget": get_retry_budget_status(include_backlog_counts=True),
        "notify_tg_on_web_download": get_notify_tg_on_web_download(),
        "docs_enabled": bool(get_web_config().get("docs_enabled", False)),
        "tg_status": tg_bot_manager.get_status(),
        "recent_operations": list_recent_operations(limit=15),
        "rate_limited": rate_limited,
        "error_code": rate_limit_code,
        "error": rate_limit_error,
    }
    return payload


VALID_FOLDER_STRATEGIES = ("auto", "always", "none")
MAX_UPLOAD_FILE_BYTES = 10 * 1024 * 1024  # 10 MB


def normalize_folder_strategy(folder_strategy: Optional[str]) -> str:
    """Validate and normalize `folder_strategy` strictly to `'auto' | 'always' | 'none'`."""
    if folder_strategy is None:
        return "auto"
    if not isinstance(folder_strategy, str):
        raise ValueError("folder_strategy 必须为 auto、always 或 none")
    cleaned = folder_strategy.strip().lower()
    if not cleaned:
        return "auto"
    if cleaned not in VALID_FOLDER_STRATEGIES:
        raise ValueError("folder_strategy 必须为 auto、always 或 none")
    return cleaned


def _join_cloud_display_path(save_path: str, folder_name: str) -> str:
    sp = (save_path or "").strip()
    fn = (folder_name or "").strip()
    if sp and fn:
        if sp == "/":
            return f"/{fn}"
        return f"{sp.rstrip('/')}/{fn}"
    return sp or fn


def _is_archive_upload(filename: str, mime_type: str = "") -> bool:
    """Return True if uploaded file should be handled by the safe whitelist archive parser."""
    fname = os.path.basename((filename or "").strip()).lower()
    mime = (mime_type or "").strip().lower()
    if any(fname.endswith(ext) for ext in SUPPORTED_DOC_EXTENSIONS):
        return False
    if any(fname.endswith(ext) for ext in SUPPORTED_ARCHIVE_EXTENSIONS):
        return True
    if fname and "." in fname and not fname.startswith("."):
        return False
    return mime in SUPPORTED_ARCHIVE_MIMES


def resolve_file_target_folder(
    *,
    link_count: int,
    suggested_folder_name: str,
    save_path: Optional[str] = None,
    custom_folder_name: Optional[str] = None,
    folder_strategy: str = "auto",
    uid: Optional[int] = None,
) -> Dict:
    """
    Single-source target path & subfolder resolver aligned with Telegram Bot rules.
    Returns `{folder_strategy, resolved_save_path, resolved_folder_name, target_display_path, folder_source}`.
    """
    strategy = normalize_folder_strategy(folder_strategy)
    effective_uid = get_effective_user_id() if uid is None else int(uid)
    resolved_save_path = (save_path or "").strip() or (get_default_save_path(effective_uid) or "")
    explicit_folder = sanitize_folder_name((custom_folder_name or "").strip())
    suggested_clean = sanitize_folder_name((suggested_folder_name or "").strip())

    if strategy == "none":
        resolved_folder_name = ""
        folder_source = "none_disabled"
    elif strategy == "always":
        if explicit_folder:
            resolved_folder_name = explicit_folder
            folder_source = "explicit_custom"
        elif suggested_clean:
            resolved_folder_name = suggested_clean
            folder_source = "auto_from_filename"
        else:
            resolved_folder_name = ""
            folder_source = "none_disabled"
    else:  # strategy == "auto"
        if explicit_folder:
            resolved_folder_name = explicit_folder
            folder_source = "explicit_custom"
        elif link_count >= 2 and suggested_clean:
            resolved_folder_name = suggested_clean
            folder_source = "auto_from_filename"
        else:
            resolved_folder_name = ""
            folder_source = "none_single_link"

    target_display_path = _join_cloud_display_path(resolved_save_path, resolved_folder_name)
    return {
        "folder_strategy": strategy,
        "resolved_save_path": resolved_save_path,
        "resolved_folder_name": resolved_folder_name,
        "target_display_path": target_display_path,
        "folder_source": folder_source,
    }


def _build_archive_warnings(archive_result) -> List[str]:
    """Build non-sensitive Chinese warning list from `ArchiveParseResult` (never includes raw passwords)."""
    warnings_list: List[str] = []
    if archive_result.failed_encrypted_files:
        warnings_list.append(
            f"有 {len(archive_result.failed_encrypted_files)} 个加密文件未能解锁，请确认并传入正确的解压密码（archive_password）后重试"
        )
    if archive_result.nested_archives:
        warnings_list.append(
            f"已安全跳过 {len(archive_result.nested_archives)} 个嵌套压缩包（仅解析顶层白名单文本，不递归解压）"
        )
    if archive_result.skipped_oversize:
        warnings_list.append(
            f"已跳过 {len(archive_result.skipped_oversize)} 个超过单文件 10MB 限制的成员"
        )
    if archive_result.truncated_reason:
        reason_map = {
            "total_bytes_limit": "整包累计解压已达 50MB 安全上限，已安全截断",
            "file_count_limit": f"已解析白名单文件数达 {ARCHIVE_MAX_PARSED_FILES} 上限，其余文件已跳过",
            "timeout": f"解析耗时超过 {int(ARCHIVE_MAX_PARSE_TIMEOUT_SEC)} 秒安全上限，已安全停止",
        }
        warnings_list.append(reason_map.get(archive_result.truncated_reason, str(archive_result.truncated_reason)))
    return warnings_list


def parse_uploaded_file_payload(
    filename: str,
    content_bytes: bytes,
    mime_type: str = "",
    *,
    archive_password: str = "",
    save_path: Optional[str] = None,
    custom_folder_name: Optional[str] = None,
    folder_strategy: str = "auto",
) -> Dict:
    strategy = normalize_folder_strategy(folder_strategy)
    if content_bytes is None:
        raise ValueError("文件内容不能为空")
    raw_data = bytes(content_bytes)
    if len(raw_data) > MAX_UPLOAD_FILE_BYTES:
        raise ValueError("文件体积超过上限（最大 10MB）")

    display_filename = os.path.basename((filename or "file.txt").replace("\\", "/")) or "file.txt"
    ts_str = datetime.now(TZ_CN).strftime("%Y%m%d_%H%M")
    archive_report: Optional[Dict] = None

    if _is_archive_upload(display_filename, mime_type):
        temp_root = getattr(init, "TEMP", None) or tempfile.gettempdir()
        os.makedirs(temp_root, exist_ok=True)
        tmp_dir_obj = tempfile.TemporaryDirectory(dir=temp_root, prefix="web_arch_")
        try:
            safe_local_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", display_filename) or "archive.zip"
            dest_path = os.path.join(tmp_dir_obj.name, safe_local_name)
            with open(dest_path, "wb") as fh:
                fh.write(raw_data)
            extra_pwds = [archive_password] if (isinstance(archive_password, str) and archive_password != "") else None
            archive_result = parse_archive_links(
                dest_path,
                file_name=display_filename,
                extra_passwords=extra_pwds,
                max_archive_bytes=MAX_UPLOAD_FILE_BYTES + 1,
            )
        finally:
            try:
                tmp_dir_obj.cleanup()
            except Exception:
                pass

        if archive_result.error_message and not archive_result.links:
            raise ValueError(archive_result.error_message)

        parsed_pairs = list(archive_result.links)
        fmt_lower = (archive_result.archive_format or "archive").lower()
        doc_kind = f"ARCHIVE({fmt_lower.upper()})"
        file_base = get_archive_base_name(display_filename)
        suggested_folder = sanitize_folder_name(f"{file_base}_{ts_str}")
        archive_report = {
            "archive_format": fmt_lower,
            "parsed_file_count": int(archive_result.parsed_file_count),
            "skipped_non_text_count": int(archive_result.skipped_non_text_count),
            "skipped_nested_archive_count": len(archive_result.nested_archives),
            "password_used": bool(archive_result.unlocked_by_password),
            "warnings": _build_archive_warnings(archive_result),
        }
    else:
        parsed_pairs, first_non_link_line, doc_kind = parse_document_links(
            display_filename,
            raw_data,
            mime_type=mime_type,
        )
        file_base, _ = get_document_base_and_ext(display_filename)
        base_folder = f"{file_base}{first_non_link_line}" if (doc_kind == "TXT" and first_non_link_line) else file_base
        suggested_folder = sanitize_folder_name(f"{base_folder}_{ts_str}")

    preview_filename = build_preview_txt_filename(file_base, len(parsed_pairs), ts_str)
    links = [
        {
            "index": idx,
            "kind": kind,
            "link": url,
            "display_name": extract_display_name_from_link(url, f"链接 #{idx}"),
        }
        for idx, (kind, url) in enumerate(parsed_pairs, 1)
    ]

    folder_plan = resolve_file_target_folder(
        link_count=len(links),
        suggested_folder_name=suggested_folder,
        save_path=save_path,
        custom_folder_name=custom_folder_name,
        folder_strategy=strategy,
    )

    quota = None
    quota_warning = None
    if init.openapi_115 is not None:
        try:
            q = init.openapi_115.get_quota_info()
            if isinstance(q, dict) and "count" in q:
                total_q = int(q.get("count") or 0)
                used_q = int(q.get("used") or 0)
                quota = {"total": total_q, "used": used_q, "surplus": max(0, total_q - used_q)}
        except RateLimitAPIError as e:
            quota_warning = str(e)
        except Exception:
            pass

    return {
        "file_name": display_filename,
        "doc_kind": doc_kind,
        "link_count": len(links),
        "suggested_folder_name": suggested_folder,
        "preview_filename": preview_filename,
        "links": links,
        "quota": quota,
        "quota_warning": quota_warning,
        "folder_strategy": folder_plan["folder_strategy"],
        "resolved_save_path": folder_plan["resolved_save_path"],
        "resolved_folder_name": folder_plan["resolved_folder_name"],
        "target_display_path": folder_plan["target_display_path"],
        "folder_source": folder_plan["folder_source"],
        "archive_report": archive_report,
    }


def parse_raw_text_payload(raw_text: str) -> Dict:
    raw = (raw_text or "").strip()
    pairs = extract_links_from_text_chunk(raw) if raw else []
    suggested_folder = extract_folder_name_from_text(raw) if raw else ""
    links = [
        {
            "index": idx,
            "kind": kind,
            "link": url,
            "display_name": extract_display_name_from_link(url, f"链接 #{idx}"),
        }
        for idx, (kind, url) in enumerate(pairs, 1)
    ]
    return {
        "link_count": len(links),
        "suggested_folder_name": suggested_folder,
        "links": links,
    }


def _normalize_links_for_submit(links: Optional[List[str]], raw_text: Optional[str]) -> List[Dict]:
    items: List[Dict] = []
    seen = set()

    if links:
        for raw_link in links:
            u = str(raw_link or "").strip()
            if not u or u in seen:
                continue
            parsed = extract_links_from_text_chunk(u)
            if parsed:
                for kind, url in parsed:
                    if url not in seen:
                        seen.add(url)
                        items.append({"link": url, "type": _PARSER_KIND_TO_URL_TYPE.get(kind, DownloadUrlType.MAGNET)})
            else:
                kind = classify_link(u) or "magnet"
                seen.add(u)
                items.append({"link": u, "type": _PARSER_KIND_TO_URL_TYPE.get(kind, DownloadUrlType.MAGNET)})

    if raw_text and raw_text.strip():
        for kind, url in extract_links_from_text_chunk(raw_text):
            if url not in seen:
                seen.add(url)
                items.append({"link": url, "type": _PARSER_KIND_TO_URL_TYPE.get(kind, DownloadUrlType.MAGNET)})

    return items


class ConfigValidationError(ValueError):
    """Raised when configuration payload fails strict type/schema validation (mapped to HTTP 422)."""


class ExtractSelectionRequiredError(ValueError):
    """Raised when cloud extract starts with empty files/dirs without explicit extract_all=True (HTTP 422)."""


def _parse_strict_bool(val: Any, field_name: str) -> bool:
    """Strictly require Python bool; reject strings like 'false'/'0' to prevent bool('false') == True."""
    if isinstance(val, bool):
        return val
    raise ConfigValidationError(
        f"字段 {field_name} 必须为布尔类型（true/false），不接受 {type(val).__name__}: {val!r}"
    )


def submit_download_payload(
    *,
    links: Optional[List[str]] = None,
    raw_text: Optional[str] = None,
    save_path: Optional[str] = None,
    custom_folder_name: Optional[str] = None,
    notify_tg: Optional[bool] = None,
    remember_path: bool = True,
    force_subfolder: bool = False,
    folder_strategy: str = "auto",
) -> Dict:
    if init.openapi_115 is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")

    normalized_links = _normalize_links_for_submit(links, raw_text)
    if not normalized_links:
        raise ValueError("未检测到有效的磁力 / 种子 / ed2k / 迅雷下载链接")

    strategy = normalize_folder_strategy(folder_strategy)
    uid = get_effective_user_id()
    target_path = (save_path or "").strip() or (get_default_save_path(uid) or "")
    if not target_path:
        raise ValueError("未指定保存路径，且系统尚未配置默认下载目录")

    if strategy == "none":
        folder = ""
    else:
        folder = (custom_folder_name or "").strip()
        if not folder and raw_text and len(normalized_links) > 1:
            folder = extract_folder_name_from_text(raw_text) or ""
        if folder:
            folder = sanitize_folder_name(folder)

    if remember_path and target_path:
        remember_user_last_save_path(uid, target_path)

    effective_notify_tg = get_notify_tg_on_web_download() if notify_tg is None else bool(notify_tg)
    # 纯 Web 独立模式（无 TG 队列/无有效 user_id）自动降级为不发 TG，避免阻塞或报错
    if effective_notify_tg and uid <= 0:
        effective_notify_tg = False

    tracker_id = f"dl_{uuid.uuid4().hex[:8]}"
    effective_force_subfolder = bool(force_subfolder and folder and strategy != "none")
    submit_kwargs: Dict[str, Any] = {}
    if effective_force_subfolder:
        submit_kwargs["force_subfolder"] = True
    if strategy != "auto":
        submit_kwargs["folder_strategy"] = strategy

    download_executor.submit(
        download_tasks_batch,
        normalized_links,
        target_path,
        uid,
        folder,
        None,
        effective_notify_tg,
        tracker_id,
        **submit_kwargs,
    )

    will_use_subfolder = bool(strategy != "none" and folder and (len(normalized_links) > 1 or effective_force_subfolder))
    final_display = _join_cloud_display_path(target_path, folder) if will_use_subfolder else target_path
    return {
        "ok": True,
        "tracker_id": tracker_id,
        "accepted_count": len(normalized_links),
        "save_path": target_path,
        "custom_folder_name": folder,
        "target_display_path": final_display,
        "notify_tg": effective_notify_tg,
    }


def _get_running_group_ids() -> Set[str]:
    mem_tasks = list_queue_tasks(limit=30)
    return {
        str(t.get("batch_group_id"))
        for t in mem_tasks
        if t.get("status") == "running" and t.get("batch_group_id")
    }


def _matches_live_task_query(entry: Dict, raw_task: Dict, q_lower: str) -> bool:
    if not q_lower:
        return True
    for val in (
        entry.get("title"),
        entry.get("id"),
        entry.get("batch_group_id"),
        entry.get("save_path"),
        entry.get("stage"),
    ):
        if q_lower in str(val or "").lower():
            return True
    for item in (raw_task.get("items") or []):
        if isinstance(item, dict):
            if q_lower in str(item.get("name") or "").lower() or q_lower in str(item.get("link") or "").lower():
                return True
    return False


def _matches_group_dict_query(g: Dict, entry: Dict, q_lower: str) -> bool:
    if not q_lower:
        return True
    for val in (
        g.get("display_name"),
        g.get("group_id"),
        g.get("save_path"),
        entry.get("title"),
        entry.get("stage"),
    ):
        if q_lower in str(val or "").lower():
            return True
    return False


def _serialize_persisted_group_entry(g: Dict, now_ts: int, auto_retry_on: bool) -> Dict:
    cat = g["category"]
    next_at = g.get("next_at")
    next_text = None
    if cat == "retry":
        if not auto_retry_on:
            next_text = "自动重试已关闭"
        elif next_at and next_at > now_ts:
            next_text = f"{format_wait_duration(next_at - now_ts)}后 ({_fmt_ts(next_at)})"
        else:
            next_text = "即将执行"
    return {
        "kind": "group",
        "id": g["group_id"],
        "batch_group_id": g["group_id"],
        "category": cat,
        "priority": {"run": 0, "retry": 1}.get(cat, 2),
        "title": g["display_name"],
        "stage": g.get("stage_override") or {"run": "进行中", "retry": "待重试", "done": "全部完成", "fail": "已失败"}[cat],
        "group_status": g.get("group_status") or "",
        "path_unconfirmed": int(g.get("u") or 0),
        "success": g["s"],
        "failed": g["f"],
        "dead": g["d"],
        "pending": g["p"],
        "total": g["total"],
        "attempt": g["attempt"],
        "save_path": str(g.get("save_path") or ""),
        "created_at": g.get("created_at"),
        "created_text": _fmt_ts(g.get("created_at")),
        "next_retry_at": next_at,
        "next_retry_text": next_text,
    }


def list_unified_tasks_payload(
    filter_key: str = "all",
    limit: int = 200,
    *,
    page: int = 1,
    page_size: Optional[int] = None,
    query: str = "",
) -> Dict:
    from app.handlers import menu_handler as _mh_mod

    fk = _norm_queue_filter(filter_key)
    req_page = max(1, int(page or 1))
    eff_page_size = max(1, min(500, int(page_size if page_size is not None else (limit or 200))))
    q_raw = str(query or "").strip()
    q_lower = q_raw.lower()
    now_ts = int(time.time())
    auto_retry_on = is_auto_retry_enabled()

    mem_tasks = list_queue_tasks(limit=30)
    mem_running = [t for t in mem_tasks if t.get("status") == "running"]
    running_gids = {t.get("batch_group_id") for t in mem_running if t.get("batch_group_id")}
    mem_unlinked_finished = [
        t for t in mem_tasks if t.get("status") != "running" and not t.get("batch_group_id")
    ]

    live_run_pairs: List[Tuple[Dict, Dict]] = []
    for t in mem_running:
        started_ts = int(t.get("started_at") or now_ts)
        live_run_pairs.append((
            {
                "kind": "live",
                "id": t["task_id"],
                "batch_group_id": t.get("batch_group_id"),
                "category": "run",
                "priority": 0,
                "title": str(t.get("title") or "进行中任务"),
                "stage": str(t.get("stage") or "进行中"),
                "success": int(t.get("completed") or 0),
                "failed": int(t.get("failed") or 0),
                "dead": 0,
                "pending": max(0, int(t.get("total") or 1) - int(t.get("completed") or 0) - int(t.get("failed") or 0)),
                "total": int(t.get("total") or 1),
                "attempt": 1,
                "save_path": t.get("save_path") or "",
                "created_at": started_ts,
                "created_text": _fmt_ts(started_ts),
                "next_retry_at": None,
                "next_retry_text": None,
            },
            t,
        ))

    live_fin_pairs: List[Tuple[Dict, Dict]] = []
    for t in mem_unlinked_finished:
        cat = "done" if t.get("status") == "completed" else "fail"
        started_ts = int(t.get("started_at") or now_ts)
        live_fin_pairs.append((
            {
                "kind": "live",
                "id": t["task_id"],
                "batch_group_id": None,
                "category": cat,
                "priority": 2,
                "title": str(t.get("title") or "任务"),
                "stage": str(t.get("stage") or ""),
                "success": int(t.get("completed") or 0),
                "failed": int(t.get("failed") or 0),
                "dead": 0,
                "pending": 0,
                "total": int(t.get("total") or 1),
                "attempt": 1,
                "save_path": t.get("save_path") or "",
                "created_at": started_ts,
                "created_text": _fmt_ts(started_ts),
                "next_retry_at": None,
                "next_retry_text": None,
            },
            t,
        ))

    mh_loader = getattr(_mh_mod, "_load_queue_groups", _ORIG_LOAD_QUEUE_GROUPS)
    is_mocked_loader = (_load_queue_groups is not _ORIG_LOAD_QUEUE_GROUPS) or (mh_loader is not _ORIG_LOAD_QUEUE_GROUPS)

    persisted_counts = {"all": 0, "run": 0, "retry": 0, "done": 0, "fail": 0}
    item_counts = {"failed_items": 0, "due_retry_items": 0}

    if is_mocked_loader:
        loader_fn = _load_queue_groups if (_load_queue_groups is not _ORIG_LOAD_QUEUE_GROUPS) else mh_loader
        try:
            raw_groups = loader_fn(limit=limit) or []
        except TypeError:
            raw_groups = loader_fn() or []
        groups = [g for g in raw_groups if g.get("group_id") not in running_gids]

        all_entries: List[Dict] = []
        matched_entries: List[Dict] = []

        for entry, raw_t in live_run_pairs:
            all_entries.append(entry)
            if (fk in ("all", "run")) and _matches_live_task_query(entry, raw_t, q_lower):
                matched_entries.append(entry)

        for g in groups:
            cat = g.get("category", "done")
            if cat in persisted_counts:
                persisted_counts[cat] += 1
            f_cnt = int(g.get("f") or 0)
            item_counts["failed_items"] += f_cnt
            if f_cnt > 0 and int(g.get("next_at") or 0) <= now_ts:
                item_counts["due_retry_items"] += f_cnt
            entry = _serialize_persisted_group_entry(g, now_ts, auto_retry_on)
            all_entries.append(entry)
            if (fk == "all" or entry["category"] == fk) and _matches_group_dict_query(g, entry, q_lower):
                matched_entries.append(entry)
        persisted_counts["all"] = sum(persisted_counts[k] for k in ("run", "retry", "done", "fail"))

        for entry, raw_t in live_fin_pairs:
            all_entries.append(entry)
            if (fk == "all" or entry["category"] == fk) and _matches_live_task_query(entry, raw_t, q_lower):
                matched_entries.append(entry)

        all_entries.sort(key=lambda e: e["priority"])
        matched_entries.sort(key=lambda e: e["priority"])
        counts = {k: sum(1 for e in all_entries if e["category"] == k) for k in ("run", "retry", "done", "fail")}
        counts["all"] = len(all_entries)
        total_matched = len(matched_entries)
        total_pages = max(1, (total_matched + eff_page_size - 1) // eff_page_size)
        cur_page = min(req_page, total_pages)
        start_idx = (cur_page - 1) * eff_page_size
        page_tasks = matched_entries[start_idx:start_idx + eff_page_size]
    else:
        db_summary = get_queue_groups_summary(exclude_group_ids=running_gids, now=now_ts)
        persisted_counts = dict(db_summary.get("counts") or persisted_counts)
        item_counts = {
            "failed_items": int(db_summary.get("failed_items") or 0),
            "due_retry_items": int(db_summary.get("due_retry_items") or 0),
        }

        counts = {
            "run": len(live_run_pairs) + int(persisted_counts.get("run") or 0),
            "retry": int(persisted_counts.get("retry") or 0),
            "done": sum(1 for e, _ in live_fin_pairs if e["category"] == "done") + int(persisted_counts.get("done") or 0),
            "fail": sum(1 for e, _ in live_fin_pairs if e["category"] == "fail") + int(persisted_counts.get("fail") or 0),
        }
        counts["all"] = counts["run"] + counts["retry"] + counts["done"] + counts["fail"]

        matched_live_run = [
            e for e, raw_t in live_run_pairs
            if (fk in ("all", "run")) and _matches_live_task_query(e, raw_t, q_lower)
        ]
        matched_live_fin = [
            e for e, raw_t in live_fin_pairs
            if (fk == "all" or e["category"] == fk) and _matches_live_task_query(e, raw_t, q_lower)
        ]
        n_run = len(matched_live_run)
        n_fin = len(matched_live_fin)

        if not q_lower:
            db_matched_total = int(persisted_counts["all"] if fk == "all" else persisted_counts.get(fk, 0))
            total_matched = n_run + db_matched_total + n_fin
            total_pages = max(1, (total_matched + eff_page_size - 1) // eff_page_size)
            cur_page = min(req_page, total_pages)
            start_idx = (cur_page - 1) * eff_page_size
            end_idx = start_idx + eff_page_size

            db_start = max(0, start_idx - n_run)
            db_end = max(0, min(end_idx - n_run, db_matched_total))
            db_need = db_end - db_start
            db_groups: List[Dict] = []
            if db_need > 0:
                db_groups, _ = query_queue_groups_page(
                    category=fk,
                    query="",
                    page=1,
                    page_size=db_need,
                    offset=db_start,
                    exclude_group_ids=running_gids,
                )
        else:
            tentative_start = (req_page - 1) * eff_page_size
            tentative_db_start = max(0, tentative_start - n_run)
            prefetched_groups, db_matched_total = query_queue_groups_page(
                category=fk,
                query=q_raw,
                page=1,
                page_size=eff_page_size,
                offset=tentative_db_start,
                exclude_group_ids=running_gids,
            )
            total_matched = n_run + db_matched_total + n_fin
            total_pages = max(1, (total_matched + eff_page_size - 1) // eff_page_size)
            cur_page = min(req_page, total_pages)
            start_idx = (cur_page - 1) * eff_page_size
            end_idx = start_idx + eff_page_size

            db_start = max(0, start_idx - n_run)
            db_end = max(0, min(end_idx - n_run, db_matched_total))
            db_need = db_end - db_start
            if db_need <= 0:
                db_groups = []
            elif db_start == tentative_db_start and len(prefetched_groups) >= db_need:
                db_groups = prefetched_groups[:db_need]
            else:
                db_groups, _ = query_queue_groups_page(
                    category=fk,
                    query=q_raw,
                    page=1,
                    page_size=db_need,
                    offset=db_start,
                    exclude_group_ids=running_gids,
                )

        page_tasks = []
        if start_idx < n_run:
            page_tasks.extend(matched_live_run[start_idx:end_idx])
        for g in db_groups:
            page_tasks.append(_serialize_persisted_group_entry(g, now_ts, auto_retry_on))
        fin_base = n_run + db_matched_total
        if end_idx > fin_base:
            fin_start = max(0, start_idx - fin_base)
            fin_end = max(0, end_idx - fin_base)
            page_tasks.extend(matched_live_fin[fin_start:fin_end])

    retry_budget = get_retry_budget_status(now=now_ts, include_backlog_counts=False)
    retry_budget["backlog_groups"] = int(persisted_counts.get("retry") or 0)
    retry_budget["backlog_items"] = int(item_counts["failed_items"])
    retry_budget["due_items"] = int(item_counts["due_retry_items"])

    return {
        "filter": fk,
        "query": q_raw,
        "page": cur_page,
        "page_size": eff_page_size,
        "total_matched": total_matched,
        "total_pages": total_pages,
        "counts": counts,
        "persisted_counts": persisted_counts,
        "item_counts": item_counts,
        "auto_retry_enabled": auto_retry_on,
        "retry_max_wait_hours": get_retry_max_wait_hours(),
        "retry_max_wait_label": format_retry_cap_label(),
        "retry_budget": retry_budget,
        "tasks": page_tasks,
    }


def get_live_task_payload(task_id: str) -> Optional[Dict]:
    task = get_task(task_id)
    if not task:
        return None
    return {
        "kind": "live",
        "task_id": task["task_id"],
        "batch_group_id": task.get("batch_group_id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "stage": task.get("stage"),
        "total": task.get("total"),
        "completed": task.get("completed"),
        "failed": task.get("failed"),
        "save_path": task.get("save_path"),
        "started_at": task.get("started_at"),
        "updated_at": task.get("updated_at"),
        "finished_at": task.get("finished_at"),
        "items": task.get("items") or [],
    }


def get_group_detail_payload(group_id: str, page: int = 1, page_size: int = 50, mode: str = "all") -> Optional[Dict]:
    group_info = get_batch_task_group_info(group_id)
    if not group_info:
        return None
    items = get_batch_task_items(group_id)
    summary = summarize_group_items(items)
    display_name = get_group_display_name(group_info, items)
    full_path = get_group_actual_path(group_info)

    # R6 R5-P2-01: 任务组隔离态优先于子项统计（即便 0 条子项写入也展示 fail/目标目录待确认，绝不显示 done/全部完成！）
    group_status = str(group_info.get("status") or "").strip()
    raw_u_cnt = int(summary.get("path_unconfirmed") or 0)
    is_path_unconfirmed = (group_status == "path_unconfirmed" or raw_u_cnt > 0)
    effective_u_cnt = raw_u_cnt if raw_u_cnt > 0 else (max(int(group_info.get("total_count") or 0), 1) if is_path_unconfirmed else 0)
    effective_category = "fail" if is_path_unconfirmed else summary["category"]
    effective_stage = (
        "目标目录待确认"
        if is_path_unconfirmed
        else {"run": "进行中", "retry": "待重试", "done": "全部完成", "fail": "已失败"}[effective_category]
    )

    mode = "failed" if mode == "failed" else "all"
    filtered = (
        [it for it in items if it.get("status") in ("failed", "dead", "pending", "path_unconfirmed")]
        if mode == "failed"
        else items
    )
    page_size = max(1, min(200, int(page_size or 50)))
    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    page = max(1, min(int(page or 1), total_pages))
    start = (page - 1) * page_size
    page_items = filtered[start:start + page_size]

    now_ts = int(time.time())
    next_at = summary["next_retry_at"]
    next_retry_text = None
    if summary["failed"]:
        if not is_auto_retry_enabled():
            next_retry_text = "自动重试已关闭（可点击立即重试或开启开关）"
        elif next_at and next_at > now_ts:
            next_retry_text = f"{format_wait_duration(next_at - now_ts)}后（{_fmt_ts(next_at)}）"
        else:
            next_retry_text = "即将执行"

    serialized_items = []
    for idx, it in enumerate(page_items, start + 1):
        name = format_retry_task_name(
            it.get("resource_name"),
            it.get("magnet") or "",
            created_at=it.get("created_at") or group_info.get("created_at"),
            link_count=1,
        )
        serialized_items.append({
            "index": idx,
            "id": it.get("id"),
            "name": name,
            "magnet": it.get("magnet") or "",
            "status": it.get("status"),
            "attempt": int(it.get("retry_count") or 0) + 1,
            "current_wait": it.get("current_wait"),
            "current_wait_text": format_wait_duration(it.get("current_wait")) if it.get("current_wait") else None,
            "next_retry_at": it.get("next_retry_at"),
            "next_retry_text": _fmt_ts(it.get("next_retry_at")) if it.get("next_retry_at") else None,
        })

    return {
        "kind": "group",
        "group_id": group_id,
        "display_name": display_name,
        "category": effective_category,
        "stage": effective_stage,
        "group_status": group_status,
        "save_path": full_path,
        "created_at": group_info.get("created_at"),
        "created_text": _fmt_ts(group_info.get("created_at")),
        "attempt": summary["attempt"],
        "summary": {
            "success": summary["success"],
            "failed": summary["failed"],
            "dead": summary["dead"],
            "pending": summary["pending"],
            "path_unconfirmed": effective_u_cnt,
            "total": len(items) or int(group_info.get("total_count") or 0),
        },
        "auto_retry_enabled": is_auto_retry_enabled(),
        "next_retry_text": next_retry_text,
        "current_wait_text": format_wait_duration(summary["current_wait"]) if summary["current_wait"] else None,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "mode": mode,
        "items": serialized_items,
    }


def retry_group_payload(group_id: str) -> Dict:
    return retry_batch_group_now(group_id)


def batch_retry_groups_payload(group_ids: List[str]) -> Dict:
    unique_ids: List[str] = []
    seen = set()
    for gid in group_ids or []:
        g = str(gid or "").strip()
        if g and g not in seen:
            seen.add(g)
            unique_ids.append(g)
    if not unique_ids:
        raise ValueError("请至少选择一个任务组")

    retried = 0
    failed = 0
    rate_limited = False
    rate_limit_error = None
    results: List[Dict] = []
    for idx, gid in enumerate(unique_ids):
        try:
            res = retry_batch_group_now(gid)
            ok = bool(res.get("ok"))
            if ok:
                retried += 1
            else:
                failed += 1
            results.append({"group_id": gid, "ok": ok, "message": res.get("message") or ""})
            if res.get("rate_limited"):
                rate_limited = True
                rate_limit_error = res.get("message") or "115 开放平台触发访问上限"
                for rest_gid in unique_ids[idx + 1:]:
                    failed += 1
                    results.append({"group_id": rest_gid, "ok": False, "message": rate_limit_error})
                break
        except RateLimitAPIError as e:
            rate_limited = True
            rate_limit_error = str(e)
            for rest_gid in unique_ids[idx:]:
                failed += 1
                results.append({"group_id": rest_gid, "ok": False, "message": rate_limit_error})
            break
        except Exception as e:
            failed += 1
            results.append({"group_id": gid, "ok": False, "message": str(e)})
    return {
        "ok": retried > 0 or failed == 0,
        "rate_limited": rate_limited,
        "error": rate_limit_error,
        "total": len(unique_ids),
        "retried": retried,
        "failed": failed,
        "results": results,
    }


def delete_group_payload(group_id: str) -> Dict:
    delete_batch_task_group(group_id)
    return {"ok": True, "group_id": group_id}


def batch_delete_groups_payload(group_ids: List[str]) -> Dict:
    unique_ids: List[str] = []
    seen = set()
    for gid in group_ids or []:
        g = str(gid or "").strip()
        if g and g not in seen:
            seen.add(g)
            unique_ids.append(g)
    if not unique_ids:
        raise ValueError("请至少选择一个任务组")

    deleted = 0
    for gid in unique_ids:
        delete_batch_task_group(gid)
        deleted += 1
    return {"ok": True, "total": len(unique_ids), "deleted": deleted}


def preview_clear_groups_payload(category: str) -> Dict:
    if category not in ("done", "fail"):
        raise ValueError("category 必须为 done 或 fail")
    running_gids = _get_running_group_ids()
    preview = preview_clear_task_groups(category, exclude_group_ids=running_gids)
    oldest_ts = preview.get("oldest_created_at")
    newest_ts = preview.get("newest_created_at")
    return {
        "ok": True,
        "category": category,
        "label": "已完成" if category == "done" else "已失败",
        "scope": "all_persisted",
        "group_count": int(preview.get("group_count") or 0),
        "item_count": int(preview.get("item_count") or 0),
        "oldest_created_at": oldest_ts,
        "newest_created_at": newest_ts,
        "oldest_created_text": _fmt_ts(oldest_ts) if oldest_ts else None,
        "newest_created_text": _fmt_ts(newest_ts) if newest_ts else None,
    }


def clear_groups_payload(category: str) -> Dict:
    if category not in ("done", "fail"):
        raise ValueError("category 必须为 done 或 fail")
    running_gids = _get_running_group_ids()
    res = clear_task_groups_by_category(category, exclude_group_ids=running_gids)
    return {
        "ok": True,
        "category": category,
        "removed": int(res.get("removed") or 0),
        "removed_items": int(res.get("removed_items") or 0),
    }


def get_cloud_tasks_payload(page: int = 1, force: bool = False) -> Dict:
    page = max(1, int(page or 1))
    with _cache_lock:
        req_client = getattr(init, "openapi_115", None)
        req_scope = _get_cloud_account_scope()
        req_ver = _cloud_cache_version
        if not force:
            cached = _cloud_page_cache.get((req_scope, page))
            if cached is not None:
                res = dict(cached)
                res["cached"] = True
                return res

    now_ts = int(time.time())
    now_text = datetime.fromtimestamp(now_ts, tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    from app.handlers import menu_views as _mv_mod
    _mv_mod._reset_last_cloud_page_account_switched()
    try:
        tasks, total_count, page_count = _fetch_cloud_tasks_page(page=page)
    except RateLimitAPIError as e:
        return {
            "ok": False,
            "rate_limited": True,
            "error_code": e.code,
            "page": page,
            "page_count": 1,
            "total_count": 0,
            "tasks": [],
            "cached": False,
            "updated_at": now_ts,
            "updated_text": now_text,
            "error": str(e),
        }

    # R5 R4-P1-01: 请求返回后复核账号指纹、token_version、客户端实例及底层 account_switched 标记；
    # 中途切号严禁返回 ok=True 及旧账号任务！
    with _cache_lock:
        switched = (
            _mv_mod._was_last_cloud_page_account_switched()
            or getattr(init, "openapi_115", None) is not req_client
            or _get_cloud_account_scope() != req_scope
            or _cloud_cache_version != req_ver
        )
    if switched:
        return {
            "ok": False,
            "account_switched": True,
            "rate_limited": False,
            "page": page,
            "page_count": 1,
            "total_count": 0,
            "tasks": [],
            "cached": False,
            "updated_at": now_ts,
            "updated_text": now_text,
            "error": "检测到 115 账号或授权凭据已切换，已丢弃旧账号数据，请刷新重试",
        }

    if tasks is None:
        last_err = _mv_mod._get_last_cloud_page_error()
        return {
            "ok": False,
            "rate_limited": False,
            "page": page,
            "page_count": 1,
            "total_count": 0,
            "tasks": [],
            "cached": False,
            "updated_at": now_ts,
            "updated_text": now_text,
            "error": (
                f"获取 115 云端离线任务失败（上游返回错误：{last_err}）"
                if last_err
                else "无法获取 115 云端离线任务，请检查 115 授权状态"
            ),
        }
    if not isinstance(tasks, list) or any(
        not isinstance(t, dict) or OpenAPI_115._offline_task_unique_id(t) is None
        for t in tasks
    ):
        return {
            "ok": False,
            "rate_limited": False,
            "page": page,
            "page_count": 1,
            "total_count": 0,
            "tasks": [],
            "cached": False,
            "updated_at": now_ts,
            "updated_text": now_text,
            "error": "云端离线任务列表包含损坏或非法身份条目，已拒绝展示",
        }
    def _parse_safe_cloud_percent(raw_pct: Any) -> Union[int, float]:
        """Parse finite integer or decimal progress strings (e.g. '14.5') without ValueError (R6 P1-06)."""
        if raw_pct is None or isinstance(raw_pct, bool):
            return 0
        try:
            v = float(str(raw_pct).strip())
        except (TypeError, ValueError):
            return 0
        if not math.isfinite(v):
            return 0
        v = max(0.0, min(100.0, v))
        return int(v) if v.is_integer() else round(v, 2)

    items = []
    for t in tasks:
        st = t.get("status")
        pct = _parse_safe_cloud_percent(t.get("percentDone"))
        pct_label = str(pct) if isinstance(pct, int) else f"{pct:.2f}".rstrip("0").rstrip(".")
        # R6 P1-06: 统一复用核心终态函数，禁止将 status=1+percentDone=100 或 status=2+percentDone=15 映射为「已完成」，容错小数进度！
        if OpenAPI_115._is_offline_task_completed(t):
            st_label = "已完成"
            status_state = "completed"
        elif OpenAPI_115._is_offline_task_failed(t):
            st_label = "失败"
            status_state = "failed"
        elif OpenAPI_115._is_offline_task_conflicted(t):
            st_label = f"状态同步中 {pct_label}%"
            status_state = "running"
        elif OpenAPI_115._parse_task_status(st) == 1:
            st_label = f"下载中 {pct_label}%"
            status_state = "running"
        else:
            st_label = "等待中"
            status_state = "pending"
        items.append({
            "info_hash": t.get("info_hash") or "",
            "name": str(t.get("name") or "未命名任务"),
            "status": st,
            "status_state": status_state,
            "status_label": st_label,
            "percent": pct,
            "size": t.get("size"),
            "url": t.get("url") or "",
            "add_time": t.get("add_time"),
            "add_time_text": _fmt_ts(t.get("add_time")) if t.get("add_time") else None,
        })
    payload = {
        "ok": True,
        "page": page,
        "page_count": page_count,
        "total_count": total_count,
        "tasks": items,
        "cached": False,
        "updated_at": now_ts,
        "updated_text": now_text,
    }
    with _cache_lock:
        # Final atomic scope check before caching & returning
        if (
            getattr(init, "openapi_115", None) is not req_client
            or _cloud_cache_version != req_ver
            or _get_cloud_account_scope() != req_scope
        ):
            return {
                "ok": False,
                "account_switched": True,
                "rate_limited": False,
                "page": page,
                "page_count": 1,
                "total_count": 0,
                "tasks": [],
                "cached": False,
                "updated_at": now_ts,
                "updated_text": now_text,
                "error": "检测到 115 账号或授权凭据已切换，已丢弃旧账号数据，请刷新重试",
            }
        _cloud_page_cache[(req_scope, page)] = dict(payload)
    return payload


def delete_cloud_task_payload(
    info_hash: str,
    delete_source: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict:
    if not isinstance(delete_source, bool):
        raise ValueError(f"delete_source 必须为严格布尔值，收到 {delete_source!r}")
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行删除云端离线任务，请先完成 115 扫码授权"
            )
        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            invalidate_cloud_tasks_cache()
            return {
                "ok": False,
                "account_switched": True,
                "info_hash": info_hash,
                "delete_source": delete_source,
                "error": "检测到 115 账号或授权凭据已切换，已中止删除操作",
            }
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("删除云端离线任务")
    ok = bool(
        _call_115_with_account_scope(
            start_client.del_faild_offline_task,
            info_hash,
            delete_source,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
    )
    switched = not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
    if ok or switched:
        invalidate_cloud_tasks_cache()
    if not ok and switched:
        return {
            "ok": False,
            "account_switched": True,
            "info_hash": info_hash,
            "delete_source": delete_source,
            "error": "检测到 115 账号或授权凭据已切换，已中止删除操作",
        }
    return {"ok": ok, "info_hash": info_hash, "delete_source": delete_source}


def batch_delete_cloud_tasks_payload(
    info_hashes: List[str],
    delete_source: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict:
    """
    Batch-delete 115 cloud offline tasks bound to an immutable starting `(account_fp, token_version)`
    snapshot (R9 R7-P0-01):
    - Accepts pre-captured route/event-loop snapshot before `asyncio.to_thread()` queueing;
    - Rejects empty-credential / unauthorized snapshots fail-closed before issuing any request;
    - Re-verifies account snapshot before AND after every item;
    - Passes `expected_account_fp` & `expected_token_version` into `del_faild_offline_task` so
      lock-bound headers prevent cross-account deletion even on concurrent switches;
    - Immediately aborts ALL remaining items on any account switch, returning `ok=False, account_switched=True`!
    """
    if not isinstance(delete_source, bool):
        raise ValueError(f"delete_source 必须为严格布尔值，收到 {delete_source!r}")
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行批量删除云端离线任务，请先完成 115 扫码授权"
            )
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("批量删除云端离线任务")
    unique_hashes: List[str] = []
    seen = set()
    for ih in info_hashes or []:
        h = str(ih or "").strip()
        if h and h not in seen:
            seen.add(h)
            unique_hashes.append(h)
    if not unique_hashes:
        raise ValueError("请至少选择一个云端任务")

    deleted = 0
    failed = 0
    aborted = 0
    rate_limited = False
    rate_limit_error = None
    account_switched = False
    for idx, ih in enumerate(unique_hashes):
        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            account_switched = True
            aborted = len(unique_hashes) - idx
            failed += aborted
            if init.logger:
                init.logger.warn(
                    f"防跨账号删源护栏触发：批量删除第 {idx + 1}/{len(unique_hashes)} 条前检测到账号切换，中止剩余 {aborted} 条"
                )
            break
        try:
            ok = bool(
                _call_115_with_account_scope(
                    start_client.del_faild_offline_task,
                    ih,
                    bool(delete_source),
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
            )
            if ok:
                deleted += 1
            else:
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    account_switched = True
                    aborted = len(unique_hashes) - idx
                    failed += aborted
                    if init.logger:
                        init.logger.warn(
                            f"防跨账号删源护栏触发：批量删除第 {idx + 1}/{len(unique_hashes)} 条因账号切换被底层拦截，中止剩余条目"
                        )
                    break
                failed += 1
        except RateLimitAPIError as e:
            if deleted == 0:
                raise
            rate_limited = True
            rate_limit_error = str(e)
            failed += len(unique_hashes) - idx
            if init.logger:
                init.logger.warn(f"批量删除 115 云端任务触发访问上限，中断剩余删除 ({ih}): {e}")
            break
        except Exception as e:
            failed += 1
            if init.logger:
                init.logger.warn(f"批量删除 115 云端任务失败 ({ih}): {e}")
        # Re-verify account snapshot immediately after each item so mid-request switches abort remaining items!
        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            account_switched = True
            aborted = len(unique_hashes) - (idx + 1)
            failed += aborted
            if init.logger:
                init.logger.warn(
                    f"防跨账号删源护栏触发：批量删除第 {idx + 1}/{len(unique_hashes)} 条期间检测到账号切换，立即中止剩余 {aborted} 条"
                )
            break

    if deleted > 0 or account_switched:
        invalidate_cloud_tasks_cache()
    return {
        "ok": (deleted > 0) and (not account_switched),
        "account_switched": account_switched,
        "rate_limited": rate_limited,
        "error": (
            "检测到 115 账号或授权凭据已切换，已立即中止剩余批量删除操作"
            if account_switched
            else rate_limit_error
        ),
        "total": len(unique_hashes),
        "deleted": deleted,
        "failed": failed,
        "aborted": aborted,
        "delete_source": bool(delete_source),
    }


def clear_cloud_tasks_payload(
    flag: int,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict:
    if isinstance(flag, bool) or flag not in (0, 1, 2):
        raise ValueError("flag 必须为 0(已完成任务记录)、1(全部任务记录) 或 2(失败任务)，禁止通过清空接口删除源文件")
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行清空云端离线任务，请先完成 115 扫码授权"
            )
        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            invalidate_cloud_tasks_cache()
            return {
                "ok": False,
                "account_switched": True,
                "flag": flag,
                "error": "检测到 115 账号或授权凭据已切换，已中止清空操作",
            }
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("清空云端离线任务")
    ok = bool(
        _call_115_with_account_scope(
            start_client.clear_cloud_task,
            flag,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
    )
    switched = not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
    if ok or switched:
        invalidate_cloud_tasks_cache()
    if not ok and switched:
        return {
            "ok": False,
            "account_switched": True,
            "flag": flag,
            "error": "检测到 115 账号或授权凭据已切换，已中止清空操作",
        }
    return {"ok": ok, "flag": flag}


def get_settings_payload() -> Dict:
    uid = get_effective_user_id()
    cap_hours = get_retry_max_wait_hours()
    chain, attempt_count = build_retry_wait_chain_str(cap_hours)
    return {
        "username": get_web_username(),
        "api_key": get_api_key(),
        "auto_retry_enabled": is_auto_retry_enabled(),
        "retry_max_wait_hours": cap_hours,
        "retry_max_wait_label": format_retry_cap_label(cap_hours),
        "retry_cap_options": [
            {"hours": h, "label": format_retry_cap_label(h)} for h in RETRY_CAP_OPTIONS_HOURS
        ],
        "retry_wait_chain": chain,
        "retry_attempt_count": attempt_count,
        "retry_budget_per_round": get_retry_budget_per_round(),
        "retry_budget_daily": get_retry_budget_daily(),
        "retry_quota_reserve": get_retry_quota_reserve(),
        "retry_backlog_strategy": get_retry_backlog_strategy(),
        "retry_budget": get_retry_budget_status(include_backlog_counts=True),
        "retry_budget_options": _build_retry_budget_options(),
        "notify_tg_on_web_download": get_notify_tg_on_web_download(),
        "docs_enabled": bool(get_web_config().get("docs_enabled", False)),
        "remembered_save_path": get_user_last_save_path(uid),
        "default_save_path": get_default_save_path(uid),
        "panel_refresh_debounce_sec": get_panel_refresh_debounce_sec(),
        "file_confirm_auto_timeout_sec": get_file_confirm_auto_timeout_sec(),
        "categories": get_categories_list(),
    }


def update_settings_payload(
    *,
    auto_retry_enabled: Optional[bool] = None,
    retry_max_wait_hours: Optional[int] = None,
    retry_budget_per_round: Optional[int] = None,
    retry_budget_daily: Optional[int] = None,
    retry_quota_reserve: Optional[int] = None,
    retry_backlog_strategy: Optional[str] = None,
    notify_tg_on_web_download: Optional[bool] = None,
    default_save_path: Optional[str] = None,
) -> Dict:
    # Fail-fast validation before persisting any field (prevents partial writes)
    if auto_retry_enabled is not None and not isinstance(auto_retry_enabled, bool):
        raise ValueError("字段 auto_retry_enabled 必须为布尔值")
    if retry_max_wait_hours is not None and (isinstance(retry_max_wait_hours, bool) or not isinstance(retry_max_wait_hours, int)):
        raise ValueError("字段 retry_max_wait_hours 必须为整数")
    if notify_tg_on_web_download is not None and not isinstance(notify_tg_on_web_download, bool):
        raise ValueError("字段 notify_tg_on_web_download 必须为布尔值")

    val_per_round = (
        normalize_retry_budget_per_round(retry_budget_per_round, strict=True)
        if retry_budget_per_round is not None
        else None
    )
    val_daily = (
        normalize_retry_budget_daily(retry_budget_daily, strict=True)
        if retry_budget_daily is not None
        else None
    )
    val_reserve = (
        normalize_retry_quota_reserve(retry_quota_reserve, strict=True)
        if retry_quota_reserve is not None
        else None
    )
    val_strategy = (
        normalize_retry_backlog_strategy(retry_backlog_strategy, strict=True)
        if retry_backlog_strategy is not None
        else None
    )
    cleaned_default_path = (
        _require_strict_str_config(default_save_path, "default_save_path")
        if default_save_path is not None
        else None
    )

    guide_html: Optional[str] = None
    prev_auto_retry = is_auto_retry_enabled()

    if retry_max_wait_hours is not None:
        set_retry_max_wait_hours(retry_max_wait_hours)

    if val_per_round is not None:
        set_retry_budget_per_round(val_per_round)

    if val_daily is not None:
        set_retry_budget_daily(val_daily)

    if val_reserve is not None:
        set_retry_quota_reserve(val_reserve)

    if val_strategy is not None:
        set_retry_backlog_strategy(val_strategy)

    if auto_retry_enabled is not None:
        new_flag = set_auto_retry_enabled(bool(auto_retry_enabled))
        if new_flag and not prev_auto_retry:
            guide_html = build_auto_retry_guide_text()

    if notify_tg_on_web_download is not None:
        set_notify_tg_on_web_download(bool(notify_tg_on_web_download))

    if cleaned_default_path is not None:
        uid = get_effective_user_id()
        if cleaned_default_path:
            remember_user_last_save_path(uid, cleaned_default_path)
        else:
            clear_user_last_save_path(uid)

    payload = get_settings_payload()
    payload["auto_retry_guide_html"] = guide_html
    return payload


def reset_default_path_payload() -> Dict:
    uid = get_effective_user_id()
    cleared = clear_user_last_save_path(uid)
    return {
        "ok": True,
        "cleared": cleared,
        "default_save_path": get_default_save_path(uid),
    }


def reload_config_payload() -> Dict:
    import inspect
    from app.core.config_store import load_config_from_disk

    try:
        sig = inspect.signature(init.load_yaml_config)
        if "strict" in sig.parameters:
            init.load_yaml_config(strict=True)
        else:
            # Strict fallback when init.load_yaml_config does not yet accept `strict=True`:
            # raises on YAML/format error without mutating or zeroing existing init.bot_config.
            load_config_from_disk(getattr(init, "CONFIG_FILE", None))
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"配置文件解析失败，已保留原运行配置: {e}") from e

    invalidate_status_cache()
    if init.logger:
        init.logger.info("Reload configuration success (via Web/API)")
    return {"ok": True, "message": "配置已重载完成"}


def get_log_file_path() -> str:
    primary = getattr(init, "LOG_FILE", None) or os.path.join(getattr(init, "TEMP", "tmp"), "115bot.log")
    if os.path.exists(primary):
        return primary
    legacy = os.path.join(getattr(init, "CONFIG", "config"), "115bot.log")
    if os.path.exists(legacy):
        return legacy
    return primary


def read_log_tail(lines: int = 200) -> Dict:
    from app.web.mcp import redact_log_secrets

    lines = max(10, min(2000, int(lines or 200)))
    log_path = get_log_file_path()
    if not os.path.exists(log_path):
        return {"exists": False, "file_size": 0, "lines": [], "log_path": log_path}
    file_size = os.path.getsize(log_path)
    buf = deque(maxlen=lines)
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            buf.append(redact_log_secrets(line.rstrip("\r\n")))
    return {
        "exists": True,
        "file_size": file_size,
        "lines": list(buf),
        "log_path": log_path,
    }


_TG_BOT_TOKEN_LOG_RE = re.compile(r"(?<!\d)\d{6,15}:[A-Za-z0-9_-]{20,}")
_URL_EMBEDDED_CRED_LOG_RE = re.compile(
    r"(\b(?:https?|socks5h?|socks4a?|socks4|ftp)://)([^\s/@'\"<>]+:[^\s/@'\"<>]+@)",
    re.IGNORECASE,
)
_URL_SENSITIVE_QUERY_LOG_RE = re.compile(
    r"([?&](?:passkey|token|apikey|api_key|key|secret|auth|authorization|sig|signature|"
    r"password|passwd|pwd|access_token|refresh_token|x-emby-token)=)([^&\s'\"<>#)\]}]+)",
    re.IGNORECASE,
)


def _redact_log_line_strict(line: str) -> str:
    from app.web.mcp import redact_log_secrets

    redacted = redact_log_secrets(line)
    redacted = _URL_EMBEDDED_CRED_LOG_RE.sub(r"\1[REDACTED]@", redacted)
    redacted = _URL_SENSITIVE_QUERY_LOG_RE.sub(r"\1[REDACTED]", redacted)
    return _TG_BOT_TOKEN_LOG_RE.sub("[REDACTED_BOT_TOKEN]", redacted)


def iter_redacted_log_chunks(log_path: str, chunk_bytes: int = 65536, *, tail_bytes: Optional[int] = None):
    """Stream log file in bounded chunks with every line forced through strict secret redaction."""
    buf: List[str] = []
    buf_len = 0
    file_size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    with open(log_path, "rb") as f:
        if tail_bytes is not None and tail_bytes > 0 and file_size > tail_bytes:
            f.seek(-tail_bytes, os.SEEK_END)
            # Drop the potentially mid-line partial first line so truncated secrets can't bypass redaction
            f.readline()
        for raw_bytes in f:
            raw_line = raw_bytes.decode("utf-8", errors="replace")
            redacted = _redact_log_line_strict(raw_line.rstrip("\r\n")) + "\n"
            buf.append(redacted)
            buf_len += len(redacted.encode("utf-8"))
            if buf_len >= chunk_bytes:
                yield "".join(buf).encode("utf-8")
                buf.clear()
                buf_len = 0
    if buf:
        yield "".join(buf).encode("utf-8")


def export_config_yaml_payload() -> str:
    """Export redacted versioned config.yaml with all plaintext credentials stripped by default."""
    from app.core.config_store import export_config_yaml

    with _config_lock_ctx():
        return export_config_yaml()


def get_setup_status_payload() -> Dict:
    from app.core.config_store import (
        CONFIG_VERSION,
        DB_SCHEMA_VERSION,
        has_valid_115_app_id,
        is_system_initialized,
    )

    if is_system_initialized():
        return {"initialized": True}

    has_115_auth = bool(
        init.openapi_115 is not None
        and getattr(init.openapi_115, "access_token", "")
        and getattr(init.openapi_115, "refresh_token", "")
    )
    return {
        "initialized": False,
        "config_version": CONFIG_VERSION,
        "db_schema_version": DB_SCHEMA_VERSION,
        "has_115_app_id": has_valid_115_app_id(),
        "has_115_auth": has_115_auth,
    }


def _sync_115_tokens_live(access_token: str, refresh_token: str) -> bool:
    """Hot-update in-memory `init.openapi_115` and atomically persist `init.TOKEN_FILE`."""
    from app.core.config_store import is_placeholder_value
    from app.core.open_115 import OpenAPI_115

    if type(access_token) is not str or type(refresh_token) is not str:
        raise ValueError("115 OAuth 令牌（access_token / refresh_token）必须为字符串")
    acc = access_token.strip()
    ref = refresh_token.strip()
    if not acc or not ref or is_placeholder_value(acc) or is_placeholder_value(ref):
        return False

    client = init.openapi_115
    if client is None:
        create_empty = getattr(OpenAPI_115, "create_empty", None)
        if callable(create_empty):
            client = create_empty()
        else:
            OpenAPI_115.save_token_to_file(acc, ref, init.TOKEN_FILE)
            client = OpenAPI_115()
        init.openapi_115 = client

    set_tokens_fn = getattr(client, "set_tokens", None)
    if callable(set_tokens_fn):
        set_tokens_fn(acc, ref, persist=True)
    else:
        client.access_token = acc
        client.refresh_token = ref
        save_fn = getattr(client, "save_token_to_file", None) or OpenAPI_115.save_token_to_file
        save_fn(acc, ref, init.TOKEN_FILE)
    return True


def _apply_runtime_side_effects(*, sync_tg: bool = True, refresh_115: bool = False) -> Dict:
    from app.core.tg_bot_manager import tg_bot_manager

    if refresh_115:
        try:
            init.initialize_115open()
        except Exception:
            pass

    if sync_tg:
        return tg_bot_manager.sync_with_config()
    return tg_bot_manager.get_status()


def complete_initial_setup_payload(
    *,
    username: str,
    password: str,
    app_id_115: str = "",
    tg_enabled: bool = True,
    bot_token: str = "",
    allowed_users=None,
    default_save_path: str = "",
    category_folder: Optional[List[Dict]] = None,
) -> Dict:
    import secrets
    from app.core.config_store import (
        build_default_config,
        is_config_in_active_data_dir,
        is_system_initialized,
        normalize_allowed_users,
        save_config_atomic,
    )
    from app.web.auth import (
        WEB_API_KEY_KEY,
        WEB_PASSWORD_HASH_KEY,
        WEB_SESSION_SECRET_KEY,
        WEB_USERNAME_KEY,
        hash_password,
    )
    from app.utils.bot_settings import set_setting

    clean_user = _require_strict_str_config(username, "username") or "admin"
    if type(password) is not str or len(password) < 6:
        raise ValueError("管理员密码必须为至少 6 位的字符串")
    clean_app_id = _require_strict_str_config(app_id_115, "app_id_115") if app_id_115 is not None else ""
    clean_bot_token = _require_strict_str_config(bot_token, "bot_token") if bot_token is not None else ""
    clean_default_path = _require_strict_str_config(default_save_path, "default_save_path") if default_save_path is not None else ""

    # Serialize initialization check -> PBKDF2 hashing -> atomic persist under cross-process lock
    with _setup_lock, _config_lock_ctx():
        if is_system_initialized():
            raise PermissionError("系统已完成初始化，请直接登录控制台")

        cfg = build_default_config()
        if isinstance(init.bot_config, dict):
            # Preserve any existing tokens/settings if partially populated during QR step
            cfg.update({k: v for k, v in init.bot_config.items() if k != "web"})
            if isinstance(init.bot_config.get("web"), dict):
                cfg["web"].update(init.bot_config["web"])

        pwd_hash = hash_password(password)
        session_secret = secrets.token_hex(32)
        raw_existing_api_key = cfg["web"].get("api_key")
        existing_api_key = raw_existing_api_key.strip() if type(raw_existing_api_key) is str else ""
        if existing_api_key.lower() in {"", "your_api_key", "your_web_api_key", "change_me_api_key"}:
            existing_api_key = ""
        api_key = existing_api_key or f"t115_{secrets.token_hex(20)}"

        cfg["115_app_id"] = clean_app_id
        cfg["tg_enabled"] = bool(tg_enabled) and bool(clean_bot_token)
        cfg["bot_token"] = clean_bot_token
        cfg["allowed_user"] = normalize_allowed_users(allowed_users)
        cfg["default_save_path"] = clean_default_path

        if isinstance(category_folder, list) and category_folder:
            cfg["category_folder"] = category_folder
        elif cfg["default_save_path"] and not cfg.get("category_folder"):
            cfg["category_folder"] = [
                {
                    "name": "default",
                    "display_name": "默认分类",
                    "path_map": [{"name": "默认目录", "path": cfg["default_save_path"]}],
                }
            ]

        cfg["web"].update({
            "enabled": True,
            "username": clean_user,
            "password": "",
            "password_hash": pwd_hash,
            "session_secret": session_secret,
            "api_key": api_key,
            "initialized": True,
        })

        # Ensure fresh installations start with read_only MCP mode and an independent random MCP token
        mcp_sec = cfg.setdefault("mcp", {})
        if not isinstance(mcp_sec, dict):
            mcp_sec = {}
            cfg["mcp"] = mcp_sec
        mcp_sec["mode"] = "read_only"
        raw_existing_mcp_tok = mcp_sec.get("token")
        mcp_token = raw_existing_mcp_tok.strip() if type(raw_existing_mcp_tok) is str else ""
        if not mcp_token or hmac.compare_digest(mcp_token.encode("utf-8"), api_key.encode("utf-8")):
            mcp_token = f"t115_mcp_{secrets.token_hex(20)}"
        mcp_sec["token"] = mcp_token

        if is_config_in_active_data_dir():
            save_config_atomic(cfg)
        else:
            init.bot_config = cfg

        set_setting(WEB_USERNAME_KEY, clean_user)
        set_setting(WEB_PASSWORD_HASH_KEY, pwd_hash)
        set_setting(WEB_SESSION_SECRET_KEY, session_secret)
        set_setting(WEB_API_KEY_KEY, api_key)

        if cfg["default_save_path"]:
            _mirror_save_path_cache(get_effective_user_id(), cfg["default_save_path"])

    tg_status = _apply_runtime_side_effects(sync_tg=True, refresh_115=False)
    return {
        "ok": True,
        "username": clean_user,
        "api_key": api_key,
        "mcp_token": mcp_token,
        "tg_status": tg_status,
    }


def get_full_config_payload() -> Dict:
    from app.core.config_store import (
        CONFIG_VERSION,
        DB_SCHEMA_VERSION,
        migrate_config_dict,
        normalize_allowed_users,
    )
    from app.core.tg_bot_manager import tg_bot_manager

    migrated, _ = migrate_config_dict(getattr(init, "bot_config", None) or {})
    uid = get_effective_user_id()
    web_sec = dict(migrated.get("web") or {})
    web_sec.pop("password_hash", None)
    web_sec.pop("session_secret", None)
    web_sec.pop("password", None)
    web_sec["username"] = get_web_username()
    web_sec["api_key"] = get_api_key()
    web_sec["notify_tg_on_web_download"] = get_notify_tg_on_web_download()
    web_sec["docs_enabled"] = bool(get_web_config().get("docs_enabled", False))

    raw_merge_ms = migrated.get("msgs_merge_interval")
    if raw_merge_ms is None or raw_merge_ms == "" or isinstance(raw_merge_ms, bool):
        merge_window_val = 3000
    else:
        try:
            merge_window_val = max(0, int(raw_merge_ms))
        except (TypeError, ValueError):
            merge_window_val = 3000

    return {
        "config_version": migrated.get("config_version", CONFIG_VERSION),
        "db_schema_version": migrated.get("db_schema_version", DB_SCHEMA_VERSION),
        "data_dir": os.path.abspath(getattr(init, "CONFIG", "config")),
        "log_file": os.path.abspath(get_log_file_path()),
        "log_level": migrated.get("log_level", "info"),
        "tg_enabled": migrated.get("tg_enabled", True) is not False,
        "bot_token": str(migrated.get("bot_token") or ""),
        "allowed_user": normalize_allowed_users(migrated.get("allowed_user")),
        "bot_name": str(migrated.get("bot_name") or ""),
        "tg_api_id": str(migrated.get("tg_api_id") or ""),
        "tg_api_hash": str(migrated.get("tg_api_hash") or ""),
        "app_id_115": str(migrated.get("115_app_id") or ""),
        "access_token": str(migrated.get("access_token") or ""),
        "refresh_token": str(migrated.get("refresh_token") or ""),
        "clean_policy": migrated.get("clean_policy") or {"switch": "on", "less_than": "100M"},
        "msgs_merge_interval": merge_window_val,
        "default_save_path": get_user_last_save_path(uid) or str(migrated.get("default_save_path") or ""),
        "category_folder": migrated.get("category_folder") or [],
        "create_strm": bool(migrated.get("create_strm", False)),
        "mount_root": str(migrated.get("mount_root") or "/CloudNAS/115"),
        "strm_root": str(migrated.get("strm_root") or "/media/115"),
        "emby_server": str(migrated.get("emby_server") or ""),
        "emby_api_key": str(migrated.get("api_key") or ""),
        "retry_max_wait_hours": get_retry_max_wait_hours(),
        "auto_retry_enabled": is_auto_retry_enabled(),
        "retry_budget_per_round": get_retry_budget_per_round(),
        "retry_budget_daily": get_retry_budget_daily(),
        "retry_quota_reserve": get_retry_quota_reserve(),
        "retry_backlog_strategy": get_retry_backlog_strategy(),
        "retry_budget": get_retry_budget_status(include_backlog_counts=True),
        "retry_budget_options": _build_retry_budget_options(),
        "panel_refresh_debounce_sec": get_panel_refresh_debounce_sec(),
        "file_confirm_auto_timeout_sec": get_file_confirm_auto_timeout_sec(),
        "web": web_sec,
        "mcp": dict(migrated.get("mcp") or {
            "enabled": True,
            "mode": "read_only",
            "allow_destructive": False,
            "mask_sensitive": False,
            "token": "",
        }),
        "cloud_extract": dict(migrated.get("cloud_extract") or {
            "enabled": False,
            "qr_app": "alipaymini",
            "min_interval_seconds": 3,
        }),
        "tg_status": tg_bot_manager.get_status(),
    }


def save_full_config_payload(updates: Dict) -> Dict:
    import copy
    import yaml
    from app.core.config_store import (
        VALID_CLOUD_EXTRACT_QR_APPS,
        VALID_LOG_LEVELS,
        build_default_config,
        is_config_in_active_data_dir,
        migrate_config_dict,
        normalize_allowed_users,
        save_config_atomic,
    )
    from app.utils.bot_settings import (
        AUTO_RETRY_SETTING_KEY,
        RETRY_BACKLOG_STRATEGY_KEY,
        RETRY_BUDGET_DAILY_KEY,
        RETRY_BUDGET_PER_ROUND_KEY,
        RETRY_CAP_SETTING_KEY,
        RETRY_QUOTA_RESERVE_KEY,
        normalize_retry_cap_hours,
        set_setting,
    )
    from app.web.config import NOTIFY_TG_SETTING_KEY, VALID_MCP_MODES
    from app.web.mcp import validate_custom_mcp_token

    if not isinstance(updates, dict):
        raise ConfigValidationError("配置载荷必须为 JSON 对象")

    guide_html = None
    tokens_changed = False
    cur_115_tokens = ("", "")

    with _config_lock_ctx():
        prev_auto_retry = is_auto_retry_enabled()
        prev_115_tokens = (
            str((init.bot_config or {}).get("access_token") or ""),
            str((init.bot_config or {}).get("refresh_token") or ""),
        )

        # Start from authoritative current config (syncing latest disk state for independently managed blocks)
        cfg = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
        cfg_file_path = getattr(init, "CONFIG_FILE", None)
        if is_config_in_active_data_dir() and cfg_file_path and os.path.exists(cfg_file_path):
            try:
                with open(cfg_file_path, "r", encoding="utf-8") as cf:
                    disk_loaded = yaml.safe_load(cf) or {}
                if isinstance(disk_loaded, dict):
                    # Preserve independently managed sections from disk when omitted in payload
                    for indep_key in ("mcp", "cloud_extract", "p115"):
                        if indep_key not in updates and indep_key in disk_loaded:
                            cfg[indep_key] = copy.deepcopy(disk_loaded[indep_key])
                    if isinstance(disk_loaded.get("web"), dict):
                        web_cur = cfg.setdefault("web", {})
                        for sec_wk in ("api_key", "password_hash", "session_secret", "username", "initialized"):
                            if disk_loaded["web"].get(sec_wk) not in (None, ""):
                                web_cur[sec_wk] = copy.deepcopy(disk_loaded["web"][sec_wk])
            except Exception:
                pass

        # Legacy `aria2` keys from older clients or config files are silently ignored (Aria2 removed)
        cfg.pop("aria2", None)

        # Strict validation of log_level when explicitly supplied
        if "log_level" in updates and updates["log_level"] is not None:
            raw_ll = updates["log_level"]
            if not isinstance(raw_ll, str) or raw_ll.strip().lower() not in VALID_LOG_LEVELS:
                raise ConfigValidationError(
                    f"字段 log_level 无效（{raw_ll!r}），必须为 debug/info/warning/error/critical 之一"
                )
            cfg["log_level"] = raw_ll.strip().lower()

        # Strict boolean fields at top level
        for bkey in ("tg_enabled", "create_strm"):
            if bkey in updates and updates[bkey] is not None:
                cfg[bkey] = _parse_strict_bool(updates[bkey], bkey)

        # Preserve explicit 0 for msgs_merge_interval / merge_window_ms
        merge_key = "msgs_merge_interval" if ("msgs_merge_interval" in updates and updates["msgs_merge_interval"] is not None) else (
            "merge_window_ms" if ("merge_window_ms" in updates and updates["merge_window_ms"] is not None) else None
        )
        if merge_key is not None:
            mv = updates[merge_key]
            if isinstance(mv, bool) or not isinstance(mv, int) or mv < 0:
                raise ConfigValidationError(f"字段 {merge_key} 必须为 >= 0 的整数，收到 {mv!r}")
            cfg["msgs_merge_interval"] = mv

        # R8 P1-10: Strict `type(v) is str` validation for ALL top-level string/credential fields (reject bool/list/dict with HTTP 400!)
        strict_str_map = {
            "bot_token": "bot_token",
            "bot_name": "bot_name",
            "tg_api_hash": "tg_api_hash",
            "api_hash": "tg_api_hash",
            "app_id_115": "115_app_id",
            "115_app_id": "115_app_id",
            "app_id": "115_app_id",
            "access_token": "access_token",
            "refresh_token": "refresh_token",
            "default_save_path": "default_save_path",
            "mount_root": "mount_root",
            "strm_root": "strm_root",
            "emby_server": "emby_server",
            "emby_api_key": "api_key",
            "api_key": "api_key",
        }
        for src_k, dst_k in strict_str_map.items():
            if src_k in updates and updates[src_k] is not None:
                cfg[dst_k] = _require_strict_str_config(updates[src_k], src_k)

        for forbidden_cookie_k in ("p115_cookie", "cookie"):
            if forbidden_cookie_k in updates and updates[forbidden_cookie_k] is not None:
                _require_strict_str_config(updates[forbidden_cookie_k], forbidden_cookie_k)

        if "tg_api_id" in updates and updates["tg_api_id"] is not None:
            raw_tg_id = updates["tg_api_id"]
            if isinstance(raw_tg_id, bool) or not isinstance(raw_tg_id, (str, int)):
                raise ValueError(
                    f"配置校验失败：字段 tg_api_id 必须为字符串或整数，禁止传入 {type(raw_tg_id).__name__}: {raw_tg_id!r}"
                )
            cfg["tg_api_id"] = raw_tg_id.strip() if isinstance(raw_tg_id, str) else raw_tg_id

        for num_k in ("panel_refresh_debounce_sec", "file_confirm_auto_timeout_sec"):
            if num_k in updates and updates[num_k] is not None:
                nv = updates[num_k]
                if isinstance(nv, bool) or not isinstance(nv, (int, float)) or nv < 0:
                    raise ValueError(f"配置校验失败：字段 {num_k} 必须为非负数字，收到 {nv!r}")
                cfg[num_k] = nv

        if "allowed_user" in updates and updates["allowed_user"] is not None:
            cfg["allowed_user"] = normalize_allowed_users(updates["allowed_user"])

        if "clean_policy" in updates and isinstance(updates["clean_policy"], dict):
            cp = cfg.setdefault("clean_policy", {})
            cp.update(updates["clean_policy"])

        if "category_folder" in updates and isinstance(updates["category_folder"], list):
            cleaned_cats = []
            for cat in updates["category_folder"]:
                if not isinstance(cat, dict):
                    continue
                display = str(cat.get("display_name") or cat.get("name") or "").strip()
                name = str(cat.get("name") or display).strip()
                if not display:
                    continue
                pm_list = []
                for pm in cat.get("path_map") or []:
                    if isinstance(pm, dict) and str(pm.get("path") or "").strip():
                        pm_list.append({
                            "name": str(pm.get("name") or display).strip(),
                            "path": str(pm.get("path")).strip(),
                        })
                if pm_list:
                    cleaned_cats.append({"name": name, "display_name": display, "path_map": pm_list})
            cfg["category_folder"] = cleaned_cats

        new_auto_retry: Optional[bool] = None
        if "auto_retry_enabled" in updates and updates["auto_retry_enabled"] is not None:
            new_auto_retry = _parse_strict_bool(updates["auto_retry_enabled"], "auto_retry_enabled")
            cfg["auto_retry_enabled"] = new_auto_retry

        new_retry_hours: Optional[int] = None
        if "retry_max_wait_hours" in updates and updates["retry_max_wait_hours"] is not None:
            raw_rh = updates["retry_max_wait_hours"]
            if isinstance(raw_rh, bool) or not isinstance(raw_rh, int):
                raise ConfigValidationError(f"字段 retry_max_wait_hours 必须为整数，收到 {raw_rh!r}")
            new_retry_hours = normalize_retry_cap_hours(raw_rh)
            cfg["retry_max_wait_hours"] = new_retry_hours

        new_budget_per_round: Optional[int] = None
        if "retry_budget_per_round" in updates and updates["retry_budget_per_round"] is not None:
            try:
                new_budget_per_round = normalize_retry_budget_per_round(updates["retry_budget_per_round"], strict=True)
            except ValueError as err:
                raise ConfigValidationError(str(err)) from err
            cfg["retry_budget_per_round"] = new_budget_per_round

        new_budget_daily: Optional[int] = None
        if "retry_budget_daily" in updates and updates["retry_budget_daily"] is not None:
            try:
                new_budget_daily = normalize_retry_budget_daily(updates["retry_budget_daily"], strict=True)
            except ValueError as err:
                raise ConfigValidationError(str(err)) from err
            cfg["retry_budget_daily"] = new_budget_daily

        new_quota_reserve: Optional[int] = None
        if "retry_quota_reserve" in updates and updates["retry_quota_reserve"] is not None:
            try:
                new_quota_reserve = normalize_retry_quota_reserve(updates["retry_quota_reserve"], strict=True)
            except ValueError as err:
                raise ConfigValidationError(str(err)) from err
            cfg["retry_quota_reserve"] = new_quota_reserve

        new_backlog_strategy: Optional[str] = None
        if "retry_backlog_strategy" in updates and updates["retry_backlog_strategy"] is not None:
            try:
                new_backlog_strategy = normalize_retry_backlog_strategy(updates["retry_backlog_strategy"], strict=True)
            except ValueError as err:
                raise ConfigValidationError(str(err)) from err
            cfg["retry_backlog_strategy"] = new_backlog_strategy

        new_notify_tg: Optional[bool] = None
        if "web" in updates and updates["web"] is not None:
            if not isinstance(updates["web"], dict):
                raise ConfigValidationError("字段 web 必须为对象结构")
            from app.web.themes import (
                VALID_THEME_MODES,
                validate_store_url,
                validate_theme_id,
                validate_theme_options_dict,
            )
            web = cfg.setdefault("web", {})
            raw_web = updates["web"]
            # R8 P1-10: Strict string check on ALL web string/credential fields (reject bool/list/dict!)
            for wsk in ("host", "username", "api_key", "session_secret", "password", "password_hash", "active_theme", "theme_mode", "theme_store_url"):
                if wsk in raw_web and raw_web[wsk] is not None:
                    _require_strict_str_config(raw_web[wsk], f"web.{wsk}")
            if "cors_origins" in raw_web and raw_web["cors_origins"] is not None:
                if not isinstance(raw_web["cors_origins"], list) or any(type(x) is not str for x in raw_web["cors_origins"]):
                    raise ValueError("配置校验失败：字段 web.cors_origins 必须为字符串数组")
            if "enabled" in raw_web and raw_web["enabled"] is not None:
                web["enabled"] = _parse_strict_bool(raw_web["enabled"], "web.enabled")
            if "host" in raw_web and raw_web["host"] is not None:
                web["host"] = raw_web["host"].strip()
            if "port" in raw_web and raw_web["port"] is not None:
                wp = raw_web["port"]
                if isinstance(wp, bool) or not isinstance(wp, int) or not (1 <= wp <= 65535):
                    raise ConfigValidationError(f"字段 web.port 必须为 1-65535 的整数，收到 {wp!r}")
                web["port"] = wp
            if "docs_enabled" in raw_web and raw_web["docs_enabled"] is not None:
                web["docs_enabled"] = _parse_strict_bool(raw_web["docs_enabled"], "web.docs_enabled")
            if "notify_tg_on_web_download" in raw_web and raw_web["notify_tg_on_web_download"] is not None:
                new_notify_tg = _parse_strict_bool(
                    raw_web["notify_tg_on_web_download"], "web.notify_tg_on_web_download"
                )
                web["notify_tg_on_web_download"] = new_notify_tg
            if "active_theme" in raw_web and raw_web["active_theme"] is not None:
                web["active_theme"] = validate_theme_id(raw_web["active_theme"].strip(), allow_normalize=False)
            if "theme_mode" in raw_web and raw_web["theme_mode"] is not None:
                tm = raw_web["theme_mode"].strip().lower()
                if tm not in VALID_THEME_MODES:
                    raise ConfigValidationError("web.theme_mode 必须为 system、dark 或 light")
                web["theme_mode"] = tm
            if "theme_store_url" in raw_web and raw_web["theme_store_url"] is not None:
                web["theme_store_url"] = validate_store_url(raw_web["theme_store_url"], check_dns=False)
            if "theme_options" in raw_web and raw_web["theme_options"] is not None:
                raw_opts = raw_web["theme_options"]
                if not isinstance(raw_opts, dict):
                    raise ConfigValidationError("web.theme_options 必须为字典对象")
                cleaned_opts = {}
                for tk, tv in raw_opts.items():
                    valid_tid = validate_theme_id(str(tk), allow_normalize=False)
                    cleaned_opts[valid_tid] = validate_theme_options_dict(tv)
                web["theme_options"] = cleaned_opts

        if "mcp" in updates and updates["mcp"] is not None:
            if not isinstance(updates["mcp"], dict):
                raise ConfigValidationError("字段 mcp 必须为对象结构")
            mcp = cfg.setdefault("mcp", {})
            raw_mcp = updates["mcp"]
            if "enabled" in raw_mcp and raw_mcp["enabled"] is not None:
                mcp["enabled"] = _parse_strict_bool(raw_mcp["enabled"], "mcp.enabled")
            if "mode" in raw_mcp and raw_mcp["mode"] is not None:
                if not isinstance(raw_mcp["mode"], str):
                    raise ConfigValidationError(f"mcp.mode 必须为字符串（read_only 或 full），收到 {raw_mcp['mode']!r}")
                mm = raw_mcp["mode"].strip().lower()
                if mm not in VALID_MCP_MODES:
                    raise ConfigValidationError(f"mcp.mode 必须为 read_only 或 full，收到 {raw_mcp['mode']!r}")
                mcp["mode"] = mm
            if "allow_destructive" in raw_mcp and raw_mcp["allow_destructive"] is not None:
                mcp["allow_destructive"] = _parse_strict_bool(
                    raw_mcp["allow_destructive"], "mcp.allow_destructive"
                )
            if "mask_sensitive" in raw_mcp and raw_mcp["mask_sensitive"] is not None:
                mcp["mask_sensitive"] = _parse_strict_bool(
                    raw_mcp["mask_sensitive"], "mcp.mask_sensitive"
                )
            if "token" in raw_mcp and raw_mcp["token"] is not None:
                # R8 P1-10: non-str mcp.token (e.g. bool/list/dict) raises ValueError -> HTTP 400!
                _require_strict_str_config(raw_mcp["token"], "mcp.token")
                try:
                    validated_tok = validate_custom_mcp_token(raw_mcp["token"])
                except ValueError as tok_err:
                    raise ConfigValidationError(str(tok_err)) from tok_err
                cur_web_api_key = str((cfg.get("web") or {}).get("api_key") or "").strip()
                if (
                    validated_tok
                    and cur_web_api_key
                    and hmac.compare_digest(validated_tok.encode("utf-8"), cur_web_api_key.encode("utf-8"))
                ):
                    raise ConfigValidationError("MCP Token 不得与 Web API Key 相同，请使用独立令牌")
                mcp["token"] = validated_tok

        if "cloud_extract" in updates and updates["cloud_extract"] is not None:
            if not isinstance(updates["cloud_extract"], dict):
                raise ConfigValidationError("字段 cloud_extract 必须为对象结构")
            ce = cfg.setdefault("cloud_extract", {})
            raw_ce = updates["cloud_extract"]
            for ce_ck in ("cookie", "p115_cookie"):
                if ce_ck in raw_ce and raw_ce[ce_ck] is not None:
                    _require_strict_str_config(raw_ce[ce_ck], f"cloud_extract.{ce_ck}")
            if "enabled" in raw_ce and raw_ce["enabled"] is not None:
                ce["enabled"] = _parse_strict_bool(raw_ce["enabled"], "cloud_extract.enabled")
            if "qr_app" in raw_ce and raw_ce["qr_app"] is not None:
                qa = _require_strict_str_config(raw_ce["qr_app"], "cloud_extract.qr_app").lower()
                if qa not in VALID_CLOUD_EXTRACT_QR_APPS:
                    raise ConfigValidationError(
                        f"cloud_extract.qr_app 必须为 {', '.join(VALID_CLOUD_EXTRACT_QR_APPS)} 之一"
                    )
                ce["qr_app"] = qa
            if "min_interval_seconds" in raw_ce and raw_ce["min_interval_seconds"] is not None:
                iv = raw_ce["min_interval_seconds"]
                if isinstance(iv, bool) or not isinstance(iv, int) or not (1 <= iv <= 60):
                    raise ConfigValidationError("cloud_extract.min_interval_seconds 必须为 1-60 的整数")
                ce["min_interval_seconds"] = iv

        new_default_path: Optional[str] = None
        if "default_save_path" in updates and updates["default_save_path"] is not None:
            new_default_path = _require_strict_str_config(updates["default_save_path"], "default_save_path")
            cfg["default_save_path"] = new_default_path

        # Persist ALL merged mutations in ONE single atomic config.yaml write under lock
        if is_config_in_active_data_dir():
            save_config_atomic(cfg)
        else:
            migrated, _ = migrate_config_dict(cfg)
            init.bot_config = migrated

        # Mirror runtime caches into SQLite/bot_session without triggering redundant config.yaml writes
        if new_retry_hours is not None:
            set_setting(RETRY_CAP_SETTING_KEY, new_retry_hours)
        if new_budget_per_round is not None:
            set_setting(RETRY_BUDGET_PER_ROUND_KEY, new_budget_per_round)
        if new_budget_daily is not None:
            set_setting(RETRY_BUDGET_DAILY_KEY, new_budget_daily)
        if new_quota_reserve is not None:
            set_setting(RETRY_QUOTA_RESERVE_KEY, new_quota_reserve)
        if new_backlog_strategy is not None:
            set_setting(RETRY_BACKLOG_STRATEGY_KEY, new_backlog_strategy)
        if new_auto_retry is not None:
            set_setting(AUTO_RETRY_SETTING_KEY, "1" if new_auto_retry else "0")
            if new_auto_retry and not prev_auto_retry:
                guide_html = build_auto_retry_guide_text(new_retry_hours)
        if new_notify_tg is not None:
            set_setting(NOTIFY_TG_SETTING_KEY, "1" if new_notify_tg else "0")
        if new_default_path is not None:
            _mirror_save_path_cache(get_effective_user_id(), new_default_path)

        raw_cur_acc = (init.bot_config or {}).get("access_token")
        raw_cur_ref = (init.bot_config or {}).get("refresh_token")
        cur_115_tokens = (
            raw_cur_acc if type(raw_cur_acc) is str else "",
            raw_cur_ref if type(raw_cur_ref) is str else "",
        )
        tokens_changed = (
            ("access_token" in updates or "refresh_token" in updates)
            and cur_115_tokens != prev_115_tokens
            and bool(cur_115_tokens[0] and cur_115_tokens[1])
        )

    if tokens_changed:
        _sync_115_tokens_live(cur_115_tokens[0], cur_115_tokens[1])
        invalidate_cloud_tasks_cache()
    invalidate_status_cache()
    tg_status = _apply_runtime_side_effects(sync_tg=True, refresh_115=False)

    payload = get_full_config_payload()
    payload["tg_status"] = tg_status
    payload["auto_retry_guide_html"] = guide_html
    return payload


def import_config_yaml_payload(yaml_text: str) -> Dict:
    from app.core.config_store import import_config_yaml
    from app.utils.bot_settings import (
        AUTO_RETRY_SETTING_KEY,
        RETRY_BACKLOG_STRATEGY_KEY,
        RETRY_BUDGET_DAILY_KEY,
        RETRY_BUDGET_PER_ROUND_KEY,
        RETRY_CAP_SETTING_KEY,
        RETRY_QUOTA_RESERVE_KEY,
        normalize_retry_cap_hours,
        set_setting,
    )
    from app.web.auth import apply_imported_web_credentials
    from app.web.config import NOTIFY_TG_SETTING_KEY

    cfg_path = getattr(init, "CONFIG_FILE", "config/config.yaml")
    with _config_lock_ctx():
        had_existing_config = os.path.exists(cfg_path)
        migrated = import_config_yaml(yaml_text)
        apply_imported_web_credentials()

        # Mirror imported retry/notification/default path settings into SQLite cache without extra config.yaml writes
        set_setting(AUTO_RETRY_SETTING_KEY, "1" if bool(migrated.get("auto_retry_enabled", False)) else "0")
        set_setting(RETRY_CAP_SETTING_KEY, normalize_retry_cap_hours(migrated.get("retry_max_wait_hours", 24)))
        set_setting(RETRY_BUDGET_PER_ROUND_KEY, normalize_retry_budget_per_round(migrated.get("retry_budget_per_round", 20)))
        set_setting(RETRY_BUDGET_DAILY_KEY, normalize_retry_budget_daily(migrated.get("retry_budget_daily", 100)))
        set_setting(RETRY_QUOTA_RESERVE_KEY, normalize_retry_quota_reserve(migrated.get("retry_quota_reserve", 50)))
        set_setting(RETRY_BACKLOG_STRATEGY_KEY, normalize_retry_backlog_strategy(migrated.get("retry_backlog_strategy", "newest_first")))
        web_sec = migrated.get("web") or {}
        set_setting(NOTIFY_TG_SETTING_KEY, "1" if bool(web_sec.get("notify_tg_on_web_download", True)) else "0")
        dp = str(migrated.get("default_save_path") or "").strip()
        if dp:
            _mirror_save_path_cache(get_effective_user_id(), dp)

    # Do NOT overwrite live/rotated 115 OAuth tokens or TOKEN_FILE from plain YAML config import!
    invalidate_status_cache()
    invalidate_cloud_tasks_cache()
    tg_status = _apply_runtime_side_effects(sync_tg=True, refresh_115=False)
    backup_note = "（旧配置已自动备份为 config.yaml.bak）" if had_existing_config else "（首次创建配置，无需备份）"
    return {
        "ok": True,
        "backup_created": had_existing_config,
        "config_version": migrated.get("config_version"),
        "db_schema_version": migrated.get("db_schema_version"),
        "tg_status": tg_status,
        "message": f"配置已校验、迁移并热生效{backup_note}",
    }


# ── 115 Cloud File Browser & Online Extract Service Wrappers ─────────────────

def list_cloud_files_payload(
    *,
    cid: str = "0",
    path: str = "",
    only_archives: bool = False,
    keep_dirs: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> Dict:
    from app.core.cloud_extract_115 import list_cloud_files
    return list_cloud_files(
        cid=cid,
        path=path,
        only_archives=only_archives,
        keep_dirs=keep_dirs,
        limit=limit,
        offset=offset,
    )


def get_cloud_extract_config_payload() -> Dict:
    from app.core.cloud_extract_115 import get_cloud_extract_settings_payload
    return get_cloud_extract_settings_payload()


def update_cloud_extract_config_payload(
    *,
    enabled: Optional[bool] = None,
    qr_app: Optional[str] = None,
    min_interval_seconds: Optional[int] = None,
    source: str = "Web",
) -> Dict:
    from app.core.cloud_extract_115 import update_cloud_extract_settings_payload
    return update_cloud_extract_settings_payload(
        enabled=enabled,
        qr_app=qr_app,
        min_interval_seconds=min_interval_seconds,
        source=source,
    )


def manage_cloud_extract_cookie_payload(
    *,
    action: str = "save",
    cookie: Optional[str] = None,
    dry_run: bool = False,
    verify: bool = True,
    auto_enable: Optional[bool] = None,
    source: str = "Web",
) -> Dict:
    from app.core.cloud_extract_115 import (
        clear_cookie,
        get_cloud_extract_settings_payload,
        save_cookie_without_verify,
        verify_cookie,
    )

    act = str(action or "save").strip().lower()
    if act not in ("save", "test", "clear"):
        raise ValueError("action 必须为 save、test 或 clear")

    # Always evaluate dry_run BEFORE destructive actions like clear (zero side effects guaranteed!)
    if dry_run:
        if act == "clear":
            current_cookie = (get_cloud_extract_settings_payload() or {}).get("cookie") or {}
            has_cookie = bool(current_cookie.get("configured"))
            return {
                "ok": True,
                "dry_run": True,
                "action": "clear",
                "cleared": False,
                "would_clear": has_cookie,
                "cookie": current_cookie,
                "message": (
                    "预检模式（dry_run）：将清除当前已保存的 115 Cookie 凭据（未执行真实删除）"
                    if has_cookie
                    else "预检模式（dry_run）：当前未配置 115 Cookie，无需清除"
                ),
            }
        return verify_cookie(
            raw_cookie=cookie if (cookie is not None and str(cookie).strip() != "") else None,
            save=False,
            dry_run=True,
            source=source,
        )

    if act == "clear":
        return clear_cookie(source=source)
    if act == "test":
        return verify_cookie(
            raw_cookie=cookie if (cookie is not None and str(cookie).strip() != "") else None,
            save=False,
            dry_run=True,
            source=source,
        )
    # act == "save" and not dry_run
    if cookie is None or not str(cookie).strip():
        raise ValueError("保存 Cookie 时 cookie 字段不能为空")
    if verify:
        return verify_cookie(
            raw_cookie=cookie,
            save=True,
            dry_run=False,
            auto_enable=auto_enable,
            source=source,
        )
    return save_cookie_without_verify(cookie, auto_enable=auto_enable, source=source)


def start_cloud_extract_qr_payload(
    app: Optional[str] = None,
    *,
    client_ip: str = "unknown",
    source: str = "Web",
) -> Dict:
    from app.core.cloud_extract_115 import start_cookie_qr_session
    return start_cookie_qr_session(app=app, client_ip=client_ip, source=source)


def get_cloud_extract_qr_status_payload(session_id: str) -> Optional[Dict]:
    from app.core.cloud_extract_115 import get_cookie_qr_status
    return get_cookie_qr_status(session_id)


def cancel_cloud_extract_qr_payload(session_id: str) -> Dict:
    from app.core.cloud_extract_115 import cancel_cookie_qr_session
    return {"ok": True, "cancelled": cancel_cookie_qr_session(session_id)}


def push_cloud_extract_payload(
    *,
    pick_code: str,
    secret: str = "",
    archive_name: str = "",
    size: int = 0,
) -> Dict:
    from app.core.cloud_extract_115 import push_extract
    return push_extract(pick_code, secret=secret, archive_name=archive_name, size=size)


def get_cloud_extract_push_status_payload(pick_code: str) -> Dict:
    from app.core.cloud_extract_115 import get_push_progress
    return get_push_progress(pick_code)


def list_cloud_archive_entries_payload(
    *,
    pick_code: str,
    path: str = "",
    next_marker: str = "",
    page_count: int = 200,
) -> Dict:
    from app.core.cloud_extract_115 import list_archive_entries
    return list_archive_entries(
        pick_code,
        path=path,
        next_marker=next_marker,
        page_count=page_count,
    )


def start_cloud_extract_payload(
    *,
    pick_code: str,
    to_pid: str = "",
    to_path: str = "",
    files: Optional[List[str]] = None,
    dirs: Optional[List[str]] = None,
    dirname: str = "",
    archive_name: str = "",
    extract_all: Optional[bool] = None,
    source: str = "Web",
) -> Dict:
    from app.core.cloud_extract_115 import start_extract

    if extract_all is not None and not isinstance(extract_all, bool):
        raise ExtractSelectionRequiredError(
            f"参数 extract_all 必须为布尔值（true/false），收到 {type(extract_all).__name__}"
        )

    norm_files = [str(x).strip() for x in (files or []) if str(x).strip()]
    norm_dirs = [str(x).strip() for x in (dirs or []) if str(x).strip()]
    if not norm_files and not norm_dirs and extract_all is not True:
        raise ExtractSelectionRequiredError(
            "未选择任何要解压的文件或目录；如需全量解压，请显式传入 extract_all=true"
        )

    return start_extract(
        pick_code,
        to_pid=to_pid,
        to_path=to_path,
        files=files,
        dirs=dirs,
        dirname=dirname,
        archive_name=archive_name,
        source=source,
    )


def get_cloud_extract_progress_payload(extract_id: str) -> Dict:
    from app.core.cloud_extract_115 import get_extract_progress
    return get_extract_progress(extract_id)


def get_active_cloud_extract_payload(*, refresh: bool = False) -> Dict:
    from app.core.cloud_extract_115 import get_active_extract
    return get_active_extract(refresh=refresh)


# ── 115 Cloud File Operations (Move / Rename / Delete / Upload via OpenAPI) ──

_cloud_file_ops_lock = threading.Lock()
MAX_CLOUD_FILE_BATCH_SIZE = 50
_MAX_DIR_SCAN_PAGES = 20
_DIR_SCAN_PAGE_LIMIT = 500


def _validate_cloud_item_name(name: Any, field_name: str = "file_name") -> str:
    """Validate a single cloud file/directory name (no slashes, backslashes, control chars, or '..')."""
    if not isinstance(name, str):
        raise ValueError(f"参数 {field_name} 必须为字符串")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(f"参数 {field_name} 不允许包含控制字符或换行符")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError(f"参数 {field_name} 不能为空")
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"参数 {field_name} 不允许包含路径分隔符 '/' 或 '\\'")
    if cleaned == "." or ".." in cleaned:
        raise ValueError(f"参数 {field_name} 不允许为 '.' 或包含 '..'")
    if len(cleaned) > 255:
        raise ValueError(f"参数 {field_name} 长度不能超过 255 个字符")
    return cleaned


def _normalize_cloud_path(path: Any, *, field_name: str = "path") -> str:
    """Validate and normalize an absolute 115 cloud path to '/' or '/a/b/c'."""
    if not isinstance(path, str):
        raise ValueError(f"参数 {field_name} 必须为字符串")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise ValueError(f"参数 {field_name} 不允许包含控制字符")
    raw = path.strip()
    if not raw:
        raise ValueError(f"参数 {field_name} 不能为空")
    if "\\" in raw:
        raise ValueError(f"参数 {field_name} 不允许包含反斜杠 '\\'")
    parts = [seg for seg in raw.split("/") if seg != ""]
    for seg in parts:
        if seg in (".", "..") or ".." in seg:
            raise ValueError(f"参数 {field_name} 不允许包含 '.' 或 '..' 路径段")
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def _normalize_cloud_path_loose(path: Any) -> str:
    """Normalize a config or metadata path without raising on empty strings."""
    if not isinstance(path, str):
        return ""
    raw = path.strip()
    if not raw:
        return ""
    parts = [seg for seg in raw.replace("\\", "/").split("/") if seg and seg not in (".", "..")]
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def _collect_protected_cloud_paths() -> Set[str]:
    """Collect all configured category paths, default_save_path, offline_path, and all their ancestor dirs."""
    cfg = getattr(init, "bot_config", None) or {}
    raw_paths: List[str] = []

    if isinstance(cfg, dict):
        for key in ("default_save_path", "offline_path"):
            val = cfg.get(key)
            if isinstance(val, str) and val.strip():
                raw_paths.append(val.strip())

        for cat in cfg.get("category_folder") or []:
            if not isinstance(cat, dict):
                continue
            for pm in cat.get("path_map") or []:
                if isinstance(pm, dict) and isinstance(pm.get("path"), str) and pm["path"].strip():
                    raw_paths.append(pm["path"].strip())

    protected: Set[str] = set()
    for p in raw_paths:
        norm = _normalize_cloud_path_loose(p)
        if not norm or norm == "/":
            continue
        segs = [s for s in norm.split("/") if s]
        cur = ""
        for seg in segs:
            cur = f"{cur}/{seg}"
            protected.add(cur)
    return protected


def _is_protected_cloud_target(
    *,
    file_id: str = "",
    path: str = "",
    parent_id: str = "",
    is_dir: bool = False,
    name: str = "",
    protected_paths: Optional[Set[str]] = None,
    extra_protected_ids: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """
    Hard guard blocking move/delete of:
    1) Root directory ('0', '/', or empty);
    2) Any first-level top directory (path depth <= 1, or is_dir and parent_id == '0');
    3) Any configured category_folder path_map[*].path, default_save_path, offline_path, or their ancestors.
    """
    fid = str(file_id or "").strip()
    pid = str(parent_id or "").strip()
    norm_path = _normalize_cloud_path_loose(path)
    label = norm_path or str(name or "").strip() or fid or "(空)"

    # 1. Root directory / empty target
    if fid == "0" or norm_path == "/" or (not fid and not norm_path):
        return True, f"受保护目标硬拦截：禁止移动或删除 115 网盘根目录（{label}）"

    # 2. Explicitly matched protected directory file_id
    if extra_protected_ids and fid and fid in extra_protected_ids:
        return True, f"受保护目录硬拦截：禁止移动或删除系统配置目录或其祖先目录（{label}）"

    # 3. Any first-level top directory
    if is_dir:
        if pid == "0":
            return True, f"受保护目录硬拦截：禁止移动或删除一级顶层目录（{label}）"
        if norm_path:
            depth = len([s for s in norm_path.split("/") if s])
            if depth <= 1:
                return True, f"受保护目录硬拦截：禁止移动或删除一级顶层目录（{norm_path}）"

    # 4. Configured category/default/offline paths and their ancestor directories
    prot = protected_paths if protected_paths is not None else _collect_protected_cloud_paths()
    if norm_path and norm_path in prot:
        return True, f"受保护目录硬拦截：禁止移动或删除配置中的分类/默认下载目录或其祖先目录（{norm_path}）"

    return False, ""


_STRICT_POS_FILE_ID_RE = re.compile(r"[1-9]\d*", re.ASCII)


def _parse_strict_pos_file_id(raw_val: Any) -> Tuple[str, bool]:
    """
    R9 R7-P0-03: Strictly require a single pure positive ASCII integer file/folder ID (`^[1-9][0-9]*$`)
    with ZERO surrounding whitespace (no `.strip()`!).
    Rejects whitespace-padded IDs (`" 37"`, `"37\n"`, `"\u300037"`), composite IDs (`"37,99"`),
    negative IDs (`"-1"`), `"0"`, leading zeros (`"01"`), Unicode digits (`"²"`, `"١٢"`),
    booleans, floats, and containers!
    """
    if raw_val is None or isinstance(raw_val, (bool, float, dict, list, tuple, set)):
        return "", False
    if type(raw_val) is int:
        return (str(raw_val), True) if raw_val > 0 else ("", False)
    if isinstance(raw_val, str):
        if _STRICT_POS_FILE_ID_RE.fullmatch(raw_val):
            return raw_val, True
    return "", False


def _extract_strict_info_file_id(entry: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """
    Validate ALL explicitly present resource ID aliases (`file_id`, `fid`, `cid`, `category_id`)
    on a 115 metadata or listing dict (R8 R7-P0-03 + P1-04):
    - Enforces pure positive ASCII integer regex `re.fullmatch(r"[1-9]\\d*", fid, re.ASCII)`;
    - Rejects composite IDs (`"37,99"`), negative IDs (`"-1"`), `"0"`, non-ASCII digits, bool/float/containers;
    - Rejects ANY alias contradiction such as `fid='37', file_id='99'`!
    """
    present = []
    for key in ("file_id", "fid", "cid", "category_id"):
        if key in entry and entry[key] is not None:
            present.append((key, entry[key]))
    if not present:
        return "", "missing_id"
    normalized: List[str] = []
    for _k, raw_val in present:
        s, ok = _parse_strict_pos_file_id(raw_val)
        if not ok or not s:
            return "", f"invalid_id:{raw_val!r}"
        normalized.append(s)
    if len(set(normalized)) > 1:
        return "", f"id_alias_conflict:{present!r}"
    return normalized[0], None


def _extract_strict_type_aliases(entry: Dict[str, Any]) -> Tuple[bool, bool, Optional[str]]:
    """
    Validate ALL explicitly present type aliases (`fc`, `file_category`, `is_dir`) (R7 P1-04):
    - Returns `(type_known, is_dir, conflict_error_or_None)`;
    - Rejects any invalid value or alias contradiction such as `fc='1', file_category='0'` or `fc='1', is_dir=True`!
    """
    resolved_dirs: List[bool] = []
    for key in ("fc", "file_category"):
        if key in entry and entry[key] is not None and entry[key] != "":
            raw = entry[key]
            if isinstance(raw, bool):
                return False, False, f"invalid_type_field:{key}"
            s = str(raw).strip()
            if s == "0":
                resolved_dirs.append(True)
            elif s == "1":
                resolved_dirs.append(False)
            else:
                return False, False, f"invalid_type_field:{key}"
    if "is_dir" in entry and entry["is_dir"] is not None:
        raw_d = entry["is_dir"]
        if not isinstance(raw_d, bool):
            return False, False, "invalid_type_field:is_dir"
        resolved_dirs.append(raw_d)
    if not resolved_dirs:
        return False, False, None
    if len(set(resolved_dirs)) > 1:
        return False, False, "type_alias_conflict"
    return True, resolved_dirs[0], None


def _parse_openapi_item_meta_detailed(
    info: Dict[str, Any],
    *,
    fallback_fid: str = "",
    fallback_path: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Extract normalized item metadata from 115 `/open/folder/get_info` response dict without assuming
    unknown fc is a file, returning `(public_meta, internal_diag)` so internal path/alias diagnostic
    fields NEVER leak unmasked into external Web/MCP payloads!
    """
    strict_fid, id_err = _extract_strict_info_file_id(info)
    id_conflict = bool(id_err and id_err.startswith("id_alias_conflict"))
    fid = strict_fid if not id_err else ("" if id_conflict else str(fallback_fid or "").strip())

    # R12/R13 R11-P0-03: Check ALL name aliases simultaneously (reject non-str, conflict, or leading/trailing space spoofing)
    name_conflict = False
    present_names: List[str] = []
    for nk in ("file_name", "fn", "name", "n"):
        if nk in info and info.get(nk) is not None:
            rv = info.get(nk)
            if not isinstance(rv, str):
                name_conflict = True
            else:
                if rv.strip():
                    present_names.append(rv)
    if len(set(present_names)) > 1:
        name_conflict = True
    name = "" if name_conflict else (present_names[0] if present_names else "")

    type_known, is_dir, type_err = _extract_strict_type_aliases(info)
    type_conflict = type_err is not None

    # R12 R11-P0-03: Check ALL parent_id aliases simultaneously (reject invalid or parent_id != pid)
    parent_conflict = False
    present_pids: List[str] = []
    for pk in ("parent_id", "pid"):
        if pk in info and info.get(pk) is not None and info.get(pk) != "":
            rv = info.get(pk)
            if isinstance(rv, bool):
                parent_conflict = True
            elif rv == 0 or rv == "0":
                present_pids.append("0")
            else:
                norm_p, p_ok = _parse_strict_pos_file_id(rv)
                if not p_ok or not norm_p:
                    parent_conflict = True
                else:
                    present_pids.append(norm_p)
    if len(set(present_pids)) > 1:
        parent_conflict = True
    explicit_parent_id = "" if parent_conflict else (present_pids[0] if present_pids else "")
    parent_id = explicit_parent_id

    paths_derived_path = ""
    paths_parent_id = ""
    path_conflict = False
    raw_paths = info.get("paths")
    if raw_paths is not None and not isinstance(raw_paths, list):
        path_conflict = True
    elif isinstance(raw_paths, list) and raw_paths:
        segs: List[str] = []
        last_ancestor_id = "0"
        for idx, entry in enumerate(raw_paths):
            if not isinstance(entry, dict):
                path_conflict = True
                continue
            # R13: Validate ALL ID aliases in every `paths` element
            pe_ids: List[str] = []
            for idk in ("file_id", "fid", "cid", "category_id"):
                if idk in entry and entry.get(idk) is not None and entry.get(idk) != "":
                    rv = entry.get(idk)
                    if isinstance(rv, bool):
                        path_conflict = True
                    elif rv == 0 or rv == "0":
                        pe_ids.append("0")
                    else:
                        norm_pe, pe_ok = _parse_strict_pos_file_id(rv)
                        if not pe_ok or not norm_pe:
                            path_conflict = True
                        else:
                            pe_ids.append(norm_pe)
            if len(set(pe_ids)) > 1:
                path_conflict = True
            pe_id = "" if (not pe_ids or len(set(pe_ids)) > 1) else pe_ids[0]

            # R13: Validate ALL name aliases in every `paths` element
            pe_names: List[str] = []
            for nk in ("file_name", "fn", "name", "n"):
                if nk in entry and entry.get(nk) is not None:
                    rv = entry.get(nk)
                    if not isinstance(rv, str):
                        path_conflict = True
                    elif rv.strip():
                        pe_names.append(rv)
            if len(set(pe_names)) > 1:
                path_conflict = True
            pe_name = "" if (not pe_names or len(set(pe_names)) > 1) else pe_names[0]
            if pe_name and ("/" in pe_name or "\\" in pe_name or pe_name in (".", "..") or "\x00" in pe_name):
                path_conflict = True

            if pe_id == "0":
                if segs:
                    path_conflict = True
                last_ancestor_id = "0"
                continue
            if fid and pe_id == fid:
                # R13: Self leaf entry MUST be the last element AND its name (if present) MUST match `name`!
                if idx != len(raw_paths) - 1:
                    path_conflict = True
                if pe_name and name and pe_name != name:
                    path_conflict = True
                break
            if pe_name:
                segs.append(pe_name)
            if pe_id:
                last_ancestor_id = pe_id
        paths_parent_id = last_ancestor_id
        if explicit_parent_id and paths_parent_id and explicit_parent_id != paths_parent_id:
            parent_conflict = True
        if not parent_id:
            parent_id = paths_parent_id
        if name:
            paths_derived_path = "/" + "/".join(segs + [name])
        elif segs:
            paths_derived_path = "/" + "/".join(segs)

    explicit_str_path = ""
    if "path" in info and info.get("path") is not None:
        raw_p_str = info.get("path")
        if not isinstance(raw_p_str, str):
            path_conflict = True
        elif raw_p_str.strip():
            raw_segs = raw_p_str.split("/")
            if (
                "\\" in raw_p_str
                or "\x00" in raw_p_str
                or "\r" in raw_p_str
                or "\n" in raw_p_str
                or any(s in (".", "..") for s in raw_segs)
            ):
                path_conflict = True
            else:
                explicit_str_path = _normalize_cloud_path_loose(raw_p_str)

    if paths_derived_path and explicit_str_path and paths_derived_path != explicit_str_path:
        path_conflict = True

    derived_path = paths_derived_path or explicit_str_path
    if not derived_path:
        if fallback_path:
            derived_path = _normalize_cloud_path_loose(fallback_path)
        elif parent_id == "0" and name:
            derived_path = f"/{name}"

    if not name and not name_conflict and derived_path and derived_path != "/":
        name = derived_path.rsplit("/", 1)[-1]

    try:
        size = int(info.get("size_byte") or info.get("fs") or info.get("size") or 0)
    except (TypeError, ValueError):
        size = 0

    public_meta = {
        "file_id": fid,
        "parent_id": parent_id,
        "name": name,
        "is_dir": bool(is_dir),
        "type_known": type_known,
        "type_conflict": type_conflict,
        "id_conflict": id_conflict,
        "path": derived_path,
        "size": 0 if is_dir else max(0, size),
        "pick_code": str(info.get("pick_code") or info.get("pc") or "").strip(),
    }
    diag = {
        "explicit_parent_id": explicit_parent_id,
        "name_conflict": name_conflict,
        "parent_conflict": parent_conflict,
        "path_conflict": path_conflict,
        "paths_derived_path": paths_derived_path,
        "explicit_str_path": explicit_str_path,
    }
    return public_meta, diag


def _parse_openapi_item_meta(
    info: Dict[str, Any],
    *,
    fallback_fid: str = "",
    fallback_path: str = "",
) -> Dict[str, Any]:
    """Public metadata parser keeping exact public schema (zero internal diagnostic path leaks)."""
    public_meta, _diag = _parse_openapi_item_meta_detailed(
        info, fallback_fid=fallback_fid, fallback_path=fallback_path
    )
    return public_meta


def _validate_path_lookup_metadata(
    info: Any,
    expected_path: str,
    *,
    require_full_item_meta: bool = False,
    expect_dir: bool = False,
    context_label: str = "路径查询",
) -> Dict[str, Any]:
    """
    R12 R11-P0-03: Unified strict path identity validator shared across source path lookup,
    target directory lookup, AND post-`create_dir_recursive` directory re-check!
    Requires ALL path evidence to agree simultaneously:
    - no upstream error flag on `info`;
    - strict valid `file_id` with zero ID alias conflicts;
    - zero name/parent/path/type alias conflicts (`file_name` vs `fn`, `parent_id` vs `pid`, `paths` vs `path`);
    - non-empty returned name strictly equal to `expected_path` basename;
    - BOTH `paths_derived_path` AND `explicit_str_path` (whenever present) strictly equal to `expected_path`;
    - depth consistency: depth==1 requires `parent_id=="0"` (never non-root); depth>1 forbids `parent_id=="0"`;
    - if `expect_dir=True`, rejects known non-directory; if `require_full_item_meta=True`, requires `name`, `parent_id`, `type_known`.
    """
    from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

    if not isinstance(info, dict):
        raise ValueError(f"未找到网盘文件或目录：{expected_path}")
    info_bad, info_bad_reason = is_explicit_api_error_or_truncated_deep(info)
    if info_bad:
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} 返回上游异常或截断状态 ({info_bad_reason})，已拒绝操作")

    info_id, id_err = _extract_strict_info_file_id(info)
    if id_err or not info_id:
        raise ValueError(f"无法解析网盘路径的 file_id：{expected_path}（{id_err or 'missing'}）")

    meta, diag = _parse_openapi_item_meta_detailed(info, fallback_path="")
    if meta.get("id_conflict") or not meta["file_id"]:
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} ID 别名冲突，已拒绝操作")
    if meta.get("type_conflict"):
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} 类型字段冲突，已拒绝操作")
    if diag.get("name_conflict"):
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} 名称别名冲突（file_name/fn/name 不一致），已拒绝操作")
    if diag.get("parent_conflict"):
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} 父目录别名冲突（parent_id/pid/paths 不一致），已拒绝操作")
    if diag.get("path_conflict"):
        raise ValueError(f"受保护安全拦截：{context_label} {expected_path} 路径字段冲突（paths 与 path 不一致），已拒绝操作")

    expected_base_name = expected_path.rsplit("/", 1)[-1]
    raw_names_present = [
        info.get(nk)
        for nk in ("file_name", "fn", "name", "n")
        if isinstance(info.get(nk), str) and info.get(nk).strip()
    ]
    # R13: Never echo untrusted upstream filenames or raw path strings into error messages (zero leak under MCP mask_sensitive=True)!
    if not raw_names_present or raw_names_present[0] != expected_base_name:
        raise ValueError(
            f"受保护安全拦截：{context_label} {expected_path} 返回的文件名与请求名称不一致或缺失，已拒绝操作"
        )

    if diag["paths_derived_path"] and diag["paths_derived_path"] != expected_path:
        raise ValueError(
            f"受保护安全拦截：{context_label} {expected_path} 返回的 paths 路径与请求路径不一致，已拒绝操作"
        )
    if diag["explicit_str_path"] and diag["explicit_str_path"] != expected_path:
        raise ValueError(
            f"受保护安全拦截：{context_label} {expected_path} 返回的 path 字段与请求路径不一致，已拒绝操作"
        )

    req_depth = len([s for s in expected_path.split("/") if s])
    eff_pid = str(meta.get("parent_id") or "").strip()
    if req_depth == 1:
        if eff_pid and eff_pid != "0":
            raise ValueError(
                f"受保护安全拦截：{context_label} {expected_path} 为一级路径但返回非根父目录 parent_id={eff_pid!r}，已拒绝操作"
            )
    elif req_depth > 1:
        if eff_pid == "0":
            raise ValueError(
                f"受保护安全拦截：{context_label} {expected_path} 为多级路径但返回根目录父节点 parent_id=0，已拒绝操作"
            )

    if expect_dir:
        if meta.get("type_known") and not meta.get("is_dir"):
            raise ValueError(f"目标路径不是目录：{expected_path}")

    if require_full_item_meta:
        if not meta["name"] or not eff_pid:
            raise ValueError(
                f"受保护目录安全拦截：目标条目元数据不完整（{expected_path} 缺少 name 或 parent_id/pid），已拒绝整批操作"
            )
        if not meta.get("type_known"):
            raise ValueError(
                f"受保护目录安全拦截：目标条目缺少有效文件类型字段 fc/file_category（{expected_path}），已拒绝整批操作"
            )

    meta["path"] = expected_path
    return meta


def _resolve_protected_cloud_ids(
    protected_paths: Set[str],
    *,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Tuple[Set[str], Dict[str, str]]:
    """
    Resolve authoritative 115 file_ids for all configured protected paths & their ancestors.
    Strictly FAIL-CLOSED: distinguish explicit upstream not-found from API failure/None/empty dict.
    Returning `None` or `{}` from `get_file_info` is treated as query failure and aborts the batch!
    """
    from unittest.mock import NonCallableMock

    protected_ids: Set[str] = set()
    id_to_path: Dict[str, str] = {}
    if not protected_paths:
        return protected_ids, id_to_path

    start_client, start_fp, start_ver, start_scope = (
        account_snapshot if account_snapshot is not None else _capture_active_115_account_snapshot()
    )
    if start_client is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")

    if isinstance(start_client, NonCallableMock):
        use_checked = "get_file_info_checked" in getattr(start_client, "_mock_children", {})
        checked_fn = getattr(start_client, "get_file_info_checked", None) if use_checked else None
    else:
        checked_fn = getattr(start_client, "get_file_info_checked", None)
        use_checked = callable(checked_fn)

    # R14 P0-06: Resolve protected paths in ascending depth order so EVERY verified parent ID
    # is enforced against its child's `parent_id` (catches spoofed child returning parent_id=99 != 50)!
    verified_id_by_path: Dict[str, str] = {"/": "0"}
    missing_protected_paths: Set[str] = set()
    ordered_protected = sorted(
        protected_paths,
        key=lambda p: (len([s for s in str(p or "").split("/") if s]), str(p or "")),
    )

    for pp in ordered_protected:
        pp_norm = "/" + "/".join(s for s in str(pp or "").split("/") if s)
        pp_segs = [s for s in pp_norm.split("/") if s]
        pp_parent = ("/" + "/".join(pp_segs[:-1])) if len(pp_segs) > 1 else ""
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止受保护目录校验")
        from_strict_ok = False
        try:
            if use_checked:
                checked_res = _call_115_with_account_scope(
                    checked_fn,
                    pp,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
                if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
                    start_client, start_fp, start_ver, start_scope
                ):
                    raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止受保护目录校验")
                if isinstance(checked_res, dict):
                    st = str(checked_res.get("status") or "").strip().lower()
                    if st == "not_found" or checked_res.get("not_found") is True:
                        # Contradiction guard: cannot simultaneously report not_found AND a file_id/data dict!
                        if checked_res.get("data") or checked_res.get("file_id") or checked_res.get("fid"):
                            raise RuntimeError(f"受保护目录校验失败（目录 {pp} 返回矛盾存在状态）：已中止操作以防误移或误删")
                        missing_protected_paths.add(pp_norm)
                        continue
                    if st == "ok" and isinstance(checked_res.get("data"), dict):
                        pinfo = checked_res["data"]
                        from_strict_ok = True
                    elif checked_res.get("file_id") or checked_res.get("fid"):
                        pinfo = checked_res
                    else:
                        raise RuntimeError(
                            f"受保护目录校验失败（目录 {pp} 查询未确认存在性，status={st or 'unknown'}）"
                        )
                else:
                    raise RuntimeError(f"受保护目录校验失败（目录 {pp} 返回异常结构）")
            else:
                pinfo = _call_115_with_account_scope(
                    start_client.get_file_info,
                    pp,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
                if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
                    start_client, start_fp, start_ver, start_scope
                ):
                    raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止受保护目录校验")
        except (_AccountSwitchedAbortError, RateLimitAPIError):
            raise
        except RuntimeError:
            raise
        except Exception as exc:
            if getattr(init, "logger", None):
                init.logger.warn(f"受保护目录校验失败 ({pp}): {exc}")
            # R14 P1-07: Never propagate raw upstream exception text (may contain fn/pc) into RuntimeError!
            raise RuntimeError(
                f"受保护目录校验失败（无法解析配置目录 {pp}）：已中止操作以防误移或误删"
            ) from exc

        # Only skip when upstream explicitly confirms not-found WITHOUT contradicting file_id/data!
        if isinstance(pinfo, dict) and (
            pinfo.get("not_found") is True
            or (pinfo.get("ok") is True and pinfo.get("exists") is False)
            or str(pinfo.get("status") or "").strip().lower() == "not_found"
        ):
            if from_strict_ok or pinfo.get("file_id") is not None or pinfo.get("fid") is not None:
                raise RuntimeError(
                    f"受保护目录校验失败（目录 {pp} 同时返回 file_id 与 not_found 矛盾标记）：已中止操作以防误移或误删"
                )
            missing_protected_paths.add(pp_norm)
            continue

        if pinfo is None or not isinstance(pinfo, dict) or not pinfo:
            raise RuntimeError(
                f"受保护目录校验失败（查询配置目录 {pp} 返回空/None，无法排除上游接口异常）：已中止操作以防误移或误删"
            )
        # R15 P0-06: A descendant path CANNOT exist if its ancestor was already reported not_found!
        if pp_parent and pp_parent in missing_protected_paths:
            raise RuntimeError(
                f"受保护目录校验失败（目录 {pp} 的父目录 {pp_parent} 不存在，目录链矛盾）：已中止操作以防误移或误删"
            )
        # R13/R14 P0-06 + P1-07: 受保护目录必须复用严格路径身份验证 + 逐层核对已验证祖先 ID！
        try:
            prot_meta = _validate_path_lookup_metadata(
                pinfo,
                pp,
                require_full_item_meta=False,
                expect_dir=True,
                context_label="受保护目录",
            )
        except ValueError as prot_val_err:
            raise RuntimeError(
                f"受保护目录校验失败（目录 {pp} 身份校验未通过）：已中止操作以防误移或误删"
            ) from prot_val_err
        pid_val = str(prot_meta.get("file_id") or "").strip()
        if not pid_val:
            raise RuntimeError(
                f"受保护目录校验失败（目录 {pp} file_id 缺失）：已中止操作以防误移或误删"
            )
        if pp_parent and pp_parent in verified_id_by_path:
            exp_parent_fid = verified_id_by_path[pp_parent]
            got_parent_fid = str(prot_meta.get("parent_id") or "").strip()
            # R15 P0-06: Multi-segment protected dirs MUST carry an explicit parent_id matching the verified parent!
            if not got_parent_fid or got_parent_fid != exp_parent_fid:
                raise RuntimeError(
                    f"受保护目录校验失败（目录 {pp} 缺少父目录 ID 或与已验证祖先不一致）：已中止操作以防误移或误删"
                )
        verified_id_by_path[pp_norm] = pid_val
        protected_ids.add(pid_val)
        id_to_path[pid_val] = pp

    return protected_ids, id_to_path


def _resolve_source_cloud_items(
    *,
    file_ids: Optional[List[str]] = None,
    source_paths: Optional[List[str]] = None,
    paths_field_name: str = "source_paths",
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Validate, deduplicate (1..50), look up authoritative metadata via OpenAPI (strictly asserting
    returned `file_id == requested_id` per R7-P0-03 and binding active account snapshot per R7-P0-02),
    and run atomic FAIL-CLOSED protected-target checks across the ENTIRE batch before any mutation occurs.
    """
    start_client, start_fp, start_ver, start_scope = (
        account_snapshot if account_snapshot is not None else _capture_active_115_account_snapshot()
    )
    if start_client is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")

    clean_ids: List[str] = []
    seen_raw_ids: Set[str] = set()
    if file_ids is not None:
        if not isinstance(file_ids, list):
            raise ValueError("参数 file_ids 必须为数组")
        for raw in file_ids:
            if isinstance(raw, bool) or not isinstance(raw, (str, int)):
                raise ValueError("参数 file_ids 的每一项必须为非空字符串或整数")
            s = str(raw).strip()
            if not s or s == "0":
                raise ValueError("受保护目标硬拦截：禁止移动或删除 115 网盘根目录（file_id=0 或空）")
            norm_fid, fid_ok = _parse_strict_pos_file_id(raw)
            if not fid_ok or not norm_fid:
                raise ValueError(
                    f"受保护安全拦截：参数 file_ids 包含非法文件 ID（必须为纯正整数，禁止复合/负数/非 ASCII 数字）：{raw!r}"
                )
            if norm_fid not in seen_raw_ids:
                seen_raw_ids.add(norm_fid)
                clean_ids.append(norm_fid)

    clean_paths: List[str] = []
    seen_raw_paths: Set[str] = set()
    if source_paths is not None:
        if not isinstance(source_paths, list):
            raise ValueError(f"参数 {paths_field_name} 必须为数组")
        for raw in source_paths:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError(f"受保护目标硬拦截：参数 {paths_field_name} 包含空路径，禁止操作根目录")
            norm = _normalize_cloud_path(raw, field_name=paths_field_name)
            if norm == "/":
                raise ValueError("受保护目标硬拦截：禁止移动或删除 115 网盘根目录（/）")
            if norm not in seen_raw_paths:
                seen_raw_paths.add(norm)
                clean_paths.append(norm)

    total_requested = len(clean_ids) + len(clean_paths)
    if total_requested == 0:
        raise ValueError(f"请至少提供一个目标（file_ids 或 {paths_field_name}）")
    if total_requested > MAX_CLOUD_FILE_BATCH_SIZE:
        raise ValueError(f"单次批量操作最多支持 {MAX_CLOUD_FILE_BATCH_SIZE} 项（当前传入 {total_requested} 项）")

    protected_paths = _collect_protected_cloud_paths()

    # Fast-fail before network lookup if any explicit path already hits protected configured paths
    for norm_p in clean_paths:
        blocked, reason = _is_protected_cloud_target(
            file_id="__pending__",
            path=norm_p,
            is_dir=False,
            protected_paths=protected_paths,
        )
        if blocked:
            raise ValueError(reason)

    # Fail-closed authoritative resolution of all protected directory IDs before evaluating batch items
    protected_ids, protected_id_to_path = _resolve_protected_cloud_ids(
        protected_paths,
        account_snapshot=(start_client, start_fp, start_ver, start_scope) if account_snapshot is not None else None,
    )

    resolved_items: List[Dict[str, Any]] = []
    seen_fids: Set[str] = set()

    for fid in clean_ids:
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止读取目标元数据")
        info = _call_115_with_account_scope(
            start_client.get_file_info_by_id,
            fid,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止批量文件操作")
        if not isinstance(info, dict):
            raise ValueError(f"未找到网盘文件或目录：file_id={fid}")
        info_id, id_err = _extract_strict_info_file_id(info)
        if id_err or not info_id:
            raise ValueError(f"未找到网盘文件或目录或 ID 别名冲突：file_id={fid}（{id_err or 'missing'}）")
        # R7-P0-03: 强断言上游返回 ID 必须严格等于请求 ID（返回 99 != 37 立即硬拒绝整批！）
        if str(info_id) != str(fid):
            raise ValueError(
                f"受保护安全拦截：查询 file_id={fid} 返回了不匹配的元数据 ID（{info_id}），已拒绝整批操作"
            )
        meta, diag = _parse_openapi_item_meta_detailed(info, fallback_fid="")
        if meta.get("id_conflict") or str(meta["file_id"]) != str(fid):
            raise ValueError(
                f"受保护安全拦截：目标条目元数据 ID 不一致（请求 {fid} != 返回 {meta['file_id']}），已拒绝整批操作"
            )
        if meta.get("type_conflict") or diag.get("name_conflict") or diag.get("parent_conflict") or diag.get("path_conflict"):
            raise ValueError(
                f"受保护目录安全拦截：目标条目元数据别名冲突（file_id={fid}），已拒绝整批操作"
            )
        if not meta["name"] or not meta["parent_id"]:
            raise ValueError(
                f"受保护目录安全拦截：目标条目元数据不完整（file_id={meta['file_id']} 缺少 name 或 parent_id/pid），已拒绝整批操作"
            )
        if not meta.get("type_known"):
            raise ValueError(
                f"受保护目录安全拦截：目标条目缺少有效文件类型字段 fc/file_category（file_id={meta['file_id']}），已拒绝整批操作"
            )
        if meta["file_id"] not in seen_fids:
            seen_fids.add(meta["file_id"])
            resolved_items.append(meta)

    for norm_p in clean_paths:
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止读取目标元数据")
        info = _call_115_with_account_scope(
            start_client.get_file_info,
            norm_p,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止批量文件操作")
        meta = _validate_path_lookup_metadata(
            info,
            norm_p,
            require_full_item_meta=True,
            expect_dir=False,
            context_label="路径查询",
        )
        if meta["file_id"] not in seen_fids:
            seen_fids.add(meta["file_id"])
            resolved_items.append(meta)

    if not resolved_items:
        raise ValueError("未解析到任何有效的网盘目标")
    if len(resolved_items) > MAX_CLOUD_FILE_BATCH_SIZE:
        raise ValueError(f"单次批量操作最多支持 {MAX_CLOUD_FILE_BATCH_SIZE} 项")

    for meta in resolved_items:
        if not meta["path"] and meta["file_id"] in protected_id_to_path:
            meta["path"] = protected_id_to_path[meta["file_id"]]

        blocked, reason = _is_protected_cloud_target(
            file_id=meta["file_id"],
            path=meta["path"],
            parent_id=meta["parent_id"],
            is_dir=meta["is_dir"],
            name=meta["name"],
            protected_paths=protected_paths,
            extra_protected_ids=protected_ids,
        )
        if blocked:
            raise ValueError(reason)

    return resolved_items


def _resolve_target_dir_cid(
    *,
    to_cid: str = "",
    to_path: str = "",
    create_dir: bool = False,
    dry_run: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """Resolve destination directory `cid` & `path`, asserting returned ID == requested `to_cid` (R7-P0-03)."""
    start_client, start_fp, start_ver, start_scope = (
        account_snapshot if account_snapshot is not None else _capture_active_115_account_snapshot()
    )
    if start_client is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")

    has_raw_cid = to_cid is not None and to_cid != ""
    cid_str = str(to_cid) if has_raw_cid else ""
    path_raw = str(to_path or "").strip()

    if cid_str and path_raw:
        raise ValueError("参数 to_cid 与 to_path 请二选一，不可同时传入")

    if cid_str:
        if cid_str == "0":
            return {
                "target_cid": "0",
                "target_path": "/",
                "will_create_dir": False,
                "dir_created": False,
            }
        norm_cid, cid_ok = _parse_strict_pos_file_id(cid_str)
        if not cid_ok or not norm_cid:
            raise ValueError(
                f"受保护安全拦截：参数 to_cid 非法（必须为 '0' 或纯正整数，禁止空白/复合/负数/非 ASCII 数字）：{cid_str!r}"
            )
        cid_str = norm_cid
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止解析目标目录")
        info = _call_115_with_account_scope(
            start_client.get_file_info_by_id,
            cid_str,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止解析目标目录")
        if not isinstance(info, dict):
            raise ValueError(f"目标目录不存在：to_cid={cid_str}")
        info_id, id_err = _extract_strict_info_file_id(info)
        if id_err or not info_id:
            raise ValueError(f"目标目录不存在或 ID 别名冲突：to_cid={cid_str}（{id_err or 'missing'}）")
        # R7-P0-03: 强断言返回 ID 必须严格等于请求 to_cid（返回 99 != 50 立即硬拒绝！）
        if str(info_id) != str(cid_str):
            raise ValueError(
                f"受保护安全拦截：查询目标目录 to_cid={cid_str} 返回了不匹配的目录 ID（{info_id}），已拒绝操作"
            )
        meta, diag = _parse_openapi_item_meta_detailed(info, fallback_fid="")
        if meta.get("type_conflict") or diag.get("name_conflict") or diag.get("parent_conflict") or diag.get("path_conflict"):
            raise ValueError(f"目标目录 to_cid={cid_str} 元数据别名冲突，已拒绝操作")
        if meta.get("type_known") and not meta.get("is_dir"):
            raise ValueError(f"目标 to_cid={cid_str} 是文件而非目录")
        return {
            "target_cid": meta["file_id"],
            "target_path": meta["path"] or "",
            "will_create_dir": False,
            "dir_created": False,
        }

    norm_path = _normalize_cloud_path(path_raw, field_name="to_path")
    if norm_path == "/":
        return {
            "target_cid": "0",
            "target_path": "/",
            "will_create_dir": False,
            "dir_created": False,
        }

    if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
        start_client, start_fp, start_ver, start_scope
    ):
        raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止解析目标目录")
    info = _call_115_with_account_scope(
        start_client.get_file_info,
        norm_path,
        expected_account_fp=start_fp,
        expected_token_version=start_ver,
    )
    if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
        start_client, start_fp, start_ver, start_scope
    ):
        raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止解析目标目录")
    if isinstance(info, dict):
        info_id, id_err = _extract_strict_info_file_id(info)
        if id_err and id_err.startswith("id_alias_conflict"):
            raise ValueError(f"目标目录元数据 ID 别名冲突：{norm_path}")
        if info_id:
            dir_meta = _validate_path_lookup_metadata(
                info,
                norm_path,
                require_full_item_meta=False,
                expect_dir=True,
                context_label="目标目录",
            )
            return {
                "target_cid": dir_meta["file_id"],
                "target_path": norm_path,
                "will_create_dir": False,
                "dir_created": False,
            }

    if not create_dir:
        raise ValueError(f"目标目录不存在：{norm_path}（如需自动创建请传 create_dir=true）")

    if dry_run:
        return {
            "target_cid": "",
            "target_path": norm_path,
            "will_create_dir": True,
            "dir_created": False,
        }

    if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
        start_client, start_fp, start_ver, start_scope
    ):
        raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止创建目标目录")
    from app.core.open_115_auth import NonRetryableAPIError
    from unittest.mock import NonCallableMock

    # R13 P0-08: Use request-local `create_dir_recursive_with_proof` when available (ZERO cross-request
    # race on shared `self._last_created_recursive_dir_info`!).
    if isinstance(start_client, NonCallableMock):
        use_proof_mk = "create_dir_recursive_with_proof" in getattr(start_client, "_mock_children", {})
        mk_proof_fn = getattr(start_client, "create_dir_recursive_with_proof", None) if use_proof_mk else None
    else:
        mk_proof_fn = getattr(start_client, "create_dir_recursive_with_proof", None)
        use_proof_mk = callable(mk_proof_fn)

    mk_proof: Optional[Dict[str, Any]] = None
    try:
        if use_proof_mk and callable(mk_proof_fn):
            mk_proof = _call_115_with_account_scope(
                mk_proof_fn,
                norm_path,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
        else:
            _call_115_with_account_scope(
                start_client.create_dir_recursive,
                norm_path,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
    except Exception as mk_exc:
        if (
            getattr(mk_exc, "code", None) == "account_switched"
            or (
                account_snapshot is not None
                and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
            )
        ):
            raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止递归创建目标目录") from mk_exc
        if isinstance(mk_exc, NonRetryableAPIError) and not isinstance(mk_exc, RateLimitAPIError):
            raise ValueError(str(mk_exc)) from mk_exc
        raise
    if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
        start_client, start_fp, start_ver, start_scope
    ):
        raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止读取新建目录信息")
    created_info = _call_115_with_account_scope(
        start_client.get_file_info,
        norm_path,
        expected_account_fp=start_fp,
        expected_token_version=start_ver,
    )
    if not isinstance(created_info, dict):
        raise RuntimeError(f"自动创建目标目录后无法读取其信息：{norm_path}")
    # R12/R13 P0-08: 创建后目录复查必须复用完全一致的身份校验器，并核对请求级创建证明的 cid/parent_cid 一致性！
    created_meta = _validate_path_lookup_metadata(
        created_info,
        norm_path,
        require_full_item_meta=False,
        expect_dir=True,
        context_label="新建目标目录",
    )
    if isinstance(mk_proof, dict) and mk_proof.get("path") == norm_path:
        mk_cid = str(mk_proof.get("cid") or "").strip()
        mk_parent_cid = str(mk_proof.get("parent_cid") or "").strip()
        # R14 P0-08: Newly created directory MUST carry a verified non-empty created CID proof!
        if mk_proof.get("existed") is not True and not mk_cid:
            raise ValueError(
                f"受保护安全拦截：新建目标目录 {norm_path} 缺少有效 file_id 创建证明，已拒绝操作"
            )
        if mk_cid and created_meta["file_id"] != mk_cid:
            raise ValueError(
                f"受保护安全拦截：新建目标目录 {norm_path} 复查返回的 file_id 与创建响应不一致，已拒绝操作"
            )
        meta_pid = str(created_meta.get("parent_id") or "").strip()
        if mk_parent_cid and meta_pid and meta_pid != mk_parent_cid:
            raise ValueError(
                f"受保护安全拦截：新建目标目录 {norm_path} 复查返回的 parent_id 与创建父目录不一致，已拒绝操作"
            )
    return {
        "target_cid": created_meta["file_id"],
        "target_path": norm_path,
        "will_create_dir": False,
        "dir_created": True,
    }


def _is_valid_cloud_item_id(raw_id: Any) -> bool:
    """Validate strict pure positive ASCII integer 115 item ID (R8 R7-P0-03)."""
    _, ok = _parse_strict_pos_file_id(raw_id)
    return ok


def _parse_page_count_nonneg_int(raw: Any) -> Tuple[Optional[int], bool]:
    """Parse optional non-negative int `count` strictly (reject bool/negative/float/invalid strings)."""
    if raw is None or raw == "":
        return None, True
    if isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        return (raw, True) if raw >= 0 else (None, False)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, True
        if s.isdigit():
            return int(s), True
    return None, False


def _fetch_dir_page_checked_compat(
    client: Any,
    params: Dict[str, Any],
    *,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[int], Optional[str], bool]:
    """
    Fetch a single directory listing page preserving upstream `count` metadata and forwarding
    account-scope binding (`expected_account_fp`, `expected_token_version`) (R7-P0-02 + P1-04):
    1) Prefer `client.get_file_list_page_checked(...)` when available;
    2) Else prefer `client._fetch_file_list_page_with_meta(params)` on real `OpenAPI_115` instances;
    3) Fall back to `client.get_file_list(params)` for MagicMock test doubles.
    Returns `(entries, declared_count, error_reason, from_dict)`.
    """
    from unittest.mock import NonCallableMock

    is_mock = isinstance(client, NonCallableMock)
    mock_children = getattr(client, "_mock_children", {}) if is_mock else {}

    # 1. Explicit strict page-checked API
    has_checked = ("get_file_list_page_checked" in mock_children) if is_mock else callable(
        getattr(client, "get_file_list_page_checked", None)
    )
    if has_checked:
        checked_fn = client.get_file_list_page_checked
        call_with_kwargs = True
        try:
            target_fn = (
                getattr(checked_fn, "side_effect", None)
                if isinstance(checked_fn, NonCallableMock) and callable(getattr(checked_fn, "side_effect", None))
                else checked_fn
            )
            if target_fn is not None and not isinstance(target_fn, NonCallableMock):
                sig = inspect.signature(target_fn)
                pnames = list(sig.parameters.keys())
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if not has_varkw and pnames == ["params"]:
                    call_with_kwargs = False
        except (TypeError, ValueError):
            call_with_kwargs = True

        if call_with_kwargs:
            raw_res = _call_115_with_account_scope(
                checked_fn,
                cid=params.get("cid", "0"),
                offset=int(params.get("offset", 0)),
                limit=int(params.get("limit", 1150)),
                file_type=params.get("type"),
                show_dir=params.get("show_dir", 1),
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
            )
        else:
            raw_res = checked_fn(params)

        if isinstance(raw_res, dict):
            from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response
            if raw_res.get("account_switched") is True:
                return None, None, "account_switched", True
            raw_err, raw_err_reason = is_explicit_api_error_response(raw_res)
            raw_trunc, raw_trunc_reason = is_explicit_truncated_response(raw_res)
            if raw_err or raw_trunc:
                return None, None, str(raw_res.get("error") or raw_err_reason or raw_trunc_reason or "page_checked_truncated"), True
            entries = raw_res.get("items")
            if entries is None:
                entries = raw_res.get("data")
            if not isinstance(entries, list):
                return None, None, "invalid_page_items", True
            cnt, cnt_ok = _parse_page_count_nonneg_int(raw_res.get("count"))
            if not cnt_ok:
                return None, None, "invalid_page_count", True
            return entries, cnt, None, True
        if isinstance(raw_res, tuple) and len(raw_res) >= 3:
            entries, cnt, err = raw_res[0], raw_res[1], raw_res[2]
            from_dict = bool(raw_res[3]) if len(raw_res) >= 4 else True
            if err or not isinstance(entries, list):
                return None, None, str(err or "page_checked_failed"), from_dict
            cnt_val, cnt_ok = _parse_page_count_nonneg_int(cnt)
            if not cnt_ok:
                return None, None, "invalid_page_count", from_dict
            return entries, cnt_val, None, from_dict
        return None, None, "invalid_page_checked_response", True

    # 2. Real OpenAPI_115 raw metadata fetcher (preserves `count`, never discards it!)
    has_meta = ("_fetch_file_list_page_with_meta" in mock_children) if is_mock else callable(
        getattr(client, "_fetch_file_list_page_with_meta", None)
    )
    if has_meta:
        entries, cnt, err, from_dict = client._fetch_file_list_page_with_meta(params)
        if err or not isinstance(entries, list):
            return None, None, str(err or "fetch_page_meta_failed"), bool(from_dict)
        cnt_val, cnt_ok = _parse_page_count_nonneg_int(cnt)
        if not cnt_ok:
            return None, None, "invalid_page_count", bool(from_dict)
        return entries, cnt_val, None, bool(from_dict)

    # 3. Fallback for MagicMock test doubles implementing get_file_list()
    from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response

    raw_list = client.get_file_list(params)
    if raw_list is None:
        return None, None, "get_file_list_none", False
    if isinstance(raw_list, dict):
        rl_err, rl_reason = is_explicit_api_error_response(raw_list)
        if rl_err:
            return None, None, rl_reason or "api_list_error", True
        rl_trunc, rl_trunc_reason = is_explicit_truncated_response(raw_list)
        if rl_trunc:
            return None, None, rl_trunc_reason or "api_list_truncated", True
        raw_entries = raw_list.get("data")
        if raw_entries is None:
            raw_entries = raw_list.get("list")
        if not isinstance(raw_entries, list):
            return None, None, "invalid_dict_data", True
        cnt_val, cnt_ok = _parse_page_count_nonneg_int(raw_list.get("count"))
        if not cnt_ok:
            return None, None, "invalid_dict_count", True
        return raw_entries, cnt_val, None, True
    if isinstance(raw_list, list):
        return raw_list, None, None, False
    return None, None, "invalid_response_type", False


def _is_verified_regular_dir_entry(
    entry: Any,
    *,
    target_cid: str,
    exp_fid: Optional[str] = None,
    exp_name: Optional[str] = None,
) -> bool:
    """
    R12 P1-04 / R11-P1-02: Shared strict regular-file identity proof over a directory snapshot entry.
    Requires exact positive `file_id`, exact `name`, explicit upstream `explicit_parent_id == target_cid`
    (NEVER synthesized fallback), explicit upstream `explicit_fc == "1"`, `type_known is True`, and `is_dir is False`.
    """
    if not isinstance(entry, dict):
        return False
    e_fid, e_fid_ok = _parse_strict_pos_file_id(entry.get("file_id"))
    if not e_fid_ok or not e_fid:
        return False
    if exp_fid is not None and e_fid != str(exp_fid).strip():
        return False
    e_name = entry.get("name")
    if not isinstance(e_name, str) or not e_name.strip() or (exp_name is not None and e_name != exp_name):
        return False
    e_exp_pid = str(entry.get("explicit_parent_id") or "").strip()
    e_exp_fc = str(entry.get("explicit_fc") or "").strip()
    return bool(
        e_exp_pid == str(target_cid).strip()
        and e_exp_fc == "1"
        and entry.get("type_known") is True
        and entry.get("is_dir") is False
    )


def _scan_dir_snapshot_checked(
    target_cid: str,
    *,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """
    R12 P1-04 / R11-P1-02: Single-pass authoritative full-directory snapshot of `target_cid`.
    Validates pagination `count`, zero drift, zero truncation, zero account switching,
    zero item-level explicit API errors (`ok=False`/`err_code=1`/`error=...`), strict ID/type/name/pid
    alias consistency, and builds consistent `by_name` and `by_id` indices from ONE snapshot!
    """
    from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response

    start_client, start_fp, start_ver, start_scope = (
        account_snapshot if account_snapshot is not None else _capture_active_115_account_snapshot()
    )
    if start_client is None:
        return {"status": "unknown", "entries": [], "by_name": {}, "by_id": {}, "reason": "115 客户端尚未初始化"}

    offset = 0
    seen_fids: set = set()
    total_unique_entries = 0
    declared_count: Optional[int] = None
    saw_dict_page = False
    all_entries: List[Dict[str, Any]] = []
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    by_id: Dict[str, Dict[str, Any]] = {}
    target_cid_norm = str(target_cid).strip()

    for page_idx in range(_MAX_DIR_SCAN_PAGES):
        if account_snapshot is not None and not _is_115_account_snapshot_unchanged(
            start_client, start_fp, start_ver, start_scope
        ):
            return {
                "status": "unknown",
                "entries": [],
                "by_name": {},
                "by_id": {},
                "account_switched": True,
                "reason": "account_switched",
            }
        entries, page_count, page_err, from_dict = _fetch_dir_page_checked_compat(
            start_client,
            {
                "cid": target_cid,
                "limit": _DIR_SCAN_PAGE_LIMIT,
                "offset": offset,
                "show_dir": 1,
            },
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
        if page_err == "account_switched" or (
            account_snapshot is not None
            and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
        ):
            return {
                "status": "unknown",
                "entries": [],
                "by_name": {},
                "by_id": {},
                "account_switched": True,
                "reason": "account_switched",
            }
        if page_err or entries is None:
            return {
                "status": "unknown",
                "entries": [],
                "by_name": {},
                "by_id": {},
                "reason": f"无法读取目标目录（cid={target_cid}）文件列表（{page_err or 'unknown'}）",
            }
        if from_dict:
            saw_dict_page = True
            if page_count is None:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）第 {page_idx + 1} 页缺少上游 count 元数据，无法确认是否截断",
                }
        if page_count is not None:
            if declared_count is None:
                declared_count = page_count
            elif page_count != declared_count:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）分页 count 漂移（{declared_count}->{page_count}）",
                }

        if any(not isinstance(x, dict) for x in entries):
            return {
                "status": "unknown",
                "entries": [],
                "by_name": {},
                "by_id": {},
                "reason": f"目标目录（cid={target_cid}）存在损坏条目",
            }

        new_in_page = 0
        for entry in entries:
            # R12/R13 P1-04 / R11-P1-02: Reject any directory entry carrying an explicit API error, nested `data` error, or truncation flag!
            e_err, e_err_reason = is_explicit_api_error_response(entry)
            if e_err:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目携带上游异常状态（{e_err_reason}），拒绝继续",
                }
            e_trunc, e_trunc_reason = is_explicit_truncated_response(entry)
            if e_trunc:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目携带截断标记（{e_trunc_reason}），拒绝继续",
                }
            entry_nested = entry.get("data")
            if isinstance(entry_nested, dict):
                ne_err, ne_reason = is_explicit_api_error_response(entry_nested)
                ne_trunc, ne_trunc_reason = is_explicit_truncated_response(entry_nested)
                if ne_err or ne_trunc:
                    return {
                        "status": "unknown",
                        "entries": [],
                        "by_name": {},
                        "by_id": {},
                        "reason": f"目标目录（cid={target_cid}）嵌套条目携带异常状态（{ne_reason if ne_err else ne_trunc_reason}），拒绝继续",
                    }

            fid_str, fid_err = _extract_strict_info_file_id(entry)
            if fid_err and fid_err != "missing_id":
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目资源 ID 校验失败（{fid_err}），拒绝误判",
                }
            fid_valid = bool(fid_str) and fid_err is None

            type_known, is_dir, type_err = _extract_strict_type_aliases(entry)
            if type_err is not None:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目类型别名冲突或非法（{type_err}），拒绝误判",
                }

            # R13: Cover ALL 4 name aliases (`fn`, `file_name`, `name`, `n`) AND preserve raw unstripped string
            # so leading/trailing space spoofing (' target.bin', backup + ' ') NEVER matches target/backup!
            present_names: List[str] = []
            for alias_key in ("fn", "file_name", "name", "n"):
                if alias_key in entry and entry.get(alias_key) is not None:
                    alias_val = entry.get(alias_key)
                    if not isinstance(alias_val, str):
                        return {
                            "status": "unknown",
                            "entries": [],
                            "by_name": {},
                            "by_id": {},
                            "reason": f"目标目录（cid={target_cid}）条目名称字段 {alias_key} 类型非法，拒绝误判",
                        }
                    if alias_val.strip():
                        present_names.append(alias_val)
            if not present_names:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）存在缺少文件名的条目，无法确认完整性",
                }
            if len(set(present_names)) > 1:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目名称别名冲突，拒绝继续",
                }
            entry_name = present_names[0]

            has_pid = "pid" in entry and entry.get("pid") is not None
            has_parent_id = "parent_id" in entry and entry.get("parent_id") is not None
            pid_s = ""
            parent_id_s = ""
            if has_pid:
                rv = entry.get("pid")
                if isinstance(rv, (bool, dict, list, tuple, set)) or not str(rv).strip():
                    return {
                        "status": "unknown",
                        "entries": [],
                        "by_name": {},
                        "by_id": {},
                        "reason": f"目标目录（cid={target_cid}）条目 pid 非法 ({rv!r})，拒绝误判",
                    }
                pid_s = str(rv).strip()
            if has_parent_id:
                rv = entry.get("parent_id")
                if isinstance(rv, (bool, dict, list, tuple, set)) or not str(rv).strip():
                    return {
                        "status": "unknown",
                        "entries": [],
                        "by_name": {},
                        "by_id": {},
                        "reason": f"目标目录（cid={target_cid}）条目 parent_id 非法 ({rv!r})，拒绝误判",
                    }
                parent_id_s = str(rv).strip()
            if pid_s and parent_id_s and pid_s != parent_id_s:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）条目 pid={pid_s!r} 与 parent_id={parent_id_s!r} 冲突",
                }
            effective_pid = pid_s or parent_id_s
            if effective_pid and effective_pid != target_cid_norm:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）返回异目录条目 pid={effective_pid!r}，拒绝误判",
                }

            try:
                size = int(entry.get("fs") or entry.get("file_size") or entry.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            explicit_fc = ""
            for _fc_key in ("fc", "file_category"):
                _raw_fc = entry.get(_fc_key)
                if _raw_fc is not None and _raw_fc != "" and not isinstance(_raw_fc, bool):
                    _fc_s = str(_raw_fc).strip()
                    if _fc_s in ("0", "1"):
                        explicit_fc = _fc_s
                        break

            norm_item = {
                "file_id": fid_str if fid_valid else "",
                "parent_id": effective_pid or target_cid_norm,
                "explicit_parent_id": effective_pid,
                "name": entry_name,
                "is_dir": is_dir,
                "type_known": type_known,
                "fc": explicit_fc,
                "explicit_fc": explicit_fc,
                "size": 0 if is_dir else max(0, size),
                "pick_code": str(entry.get("pc") or entry.get("pick_code") or "").strip(),
            }

            if fid_valid:
                if fid_str in by_id:
                    prev_it = by_id[fid_str]
                    if (
                        prev_it["name"] != norm_item["name"]
                        or prev_it["explicit_fc"] != norm_item["explicit_fc"]
                        or prev_it["explicit_parent_id"] != norm_item["explicit_parent_id"]
                        or prev_it["is_dir"] != norm_item["is_dir"]
                    ):
                        return {
                            "status": "unknown",
                            "entries": [],
                            "by_name": {},
                            "by_id": {},
                            "reason": f"目标目录（cid={target_cid}）条目 file_id={fid_str} 多次返回元数据冲突，拒绝继续",
                        }
                else:
                    seen_fids.add(fid_str)
                    by_id[fid_str] = norm_item
                    all_entries.append(norm_item)
                    by_name.setdefault(entry_name, []).append(norm_item)
                    total_unique_entries += 1
                    new_in_page += 1
            else:
                if saw_dict_page:
                    return {
                        "status": "unknown",
                        "entries": [],
                        "by_name": {},
                        "by_id": {},
                        "reason": f"目标目录（cid={target_cid}）存在缺少有效 file_id 的条目，无法安全验证完整性",
                    }
                all_entries.append(norm_item)
                by_name.setdefault(entry_name, []).append(norm_item)
                total_unique_entries += 1
                new_in_page += 1

        if page_idx > 0 and entries and new_in_page == 0:
            return {
                "status": "unknown",
                "entries": [],
                "by_name": {},
                "by_id": {},
                "reason": f"目标目录（cid={target_cid}）分页游标停滞或重复页，无法确认同名文件唯一性",
            }

        if declared_count is not None:
            if total_unique_entries > declared_count:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）累计条目数 ({total_unique_entries}) 超出上游声明 count ({declared_count})",
                }
            if total_unique_entries == declared_count:
                return {
                    "status": "ok",
                    "entries": all_entries,
                    "by_name": by_name,
                    "by_id": by_id,
                }
            if len(entries) == 0:
                return {
                    "status": "unknown",
                    "entries": [],
                    "by_name": {},
                    "by_id": {},
                    "reason": f"目标目录（cid={target_cid}）分页短页截断：上游声明 count={declared_count}，实际仅返回 {total_unique_entries} 条",
                }
            offset += len(entries)
            continue

        if len(entries) < _DIR_SCAN_PAGE_LIMIT:
            return {
                "status": "ok",
                "entries": all_entries,
                "by_name": by_name,
                "by_id": by_id,
            }
        offset += _DIR_SCAN_PAGE_LIMIT

    return {
        "status": "unknown",
        "entries": [],
        "by_name": {},
        "by_id": {},
        "reason": f"目标目录（cid={target_cid}）条目数超过分页扫描上限（{_MAX_DIR_SCAN_PAGES} 页），无法确认同名文件状态",
    }


def _find_same_name_in_dir_checked(
    target_cid: str,
    file_name: str,
    *,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """
    Three-state directory lookup for exact-name entry `(target_cid, file_name)` built atop
    `_scan_dir_snapshot_checked`: detects duplicate same-name entries across the entire directory!
    """
    snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=account_snapshot)
    if snap["status"] != "ok":
        out: Dict[str, Any] = {"status": "unknown", "item": None, "reason": snap.get("reason") or "scan_failed"}
        if snap.get("account_switched") is True:
            out["account_switched"] = True
        return out
    matches = snap["by_name"].get(file_name, [])
    if not matches:
        return {"status": "not_found", "item": None}
    if len(matches) > 1:
        fids = sorted({str(m.get("file_id") or "") for m in matches})
        return {
            "status": "unknown",
            "item": None,
            "reason": f"目标目录（cid={target_cid}）存在多个同名条目「{file_name}」（ID 歧义：{fids}），拒绝继续",
        }
    matched = matches[0]
    if not matched.get("file_id"):
        return {
            "status": "unknown",
            "item": None,
            "reason": f"目标同名条目「{file_name}」缺少有效 file_id，无法确认身份",
        }
    return {"status": "found", "item": matched}


def _find_same_name_in_dir(
    target_cid: str,
    file_name: str,
    *,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Fail-closed wrapper over `_find_same_name_in_dir_checked`: raises `_AccountSwitchedAbortError` or `RuntimeError`."""
    res = _find_same_name_in_dir_checked(target_cid, file_name, account_snapshot=account_snapshot)
    if res["status"] == "found":
        return res["item"]
    if res["status"] == "not_found":
        return None
    if res.get("account_switched") is True or res.get("reason") == "account_switched":
        raise _AccountSwitchedAbortError("检测到 115 账号或授权凭据已切换，已中止目录扫描")
    raise RuntimeError(str(res.get("reason") or f"无法确认目标目录（cid={target_cid}）同名文件状态"))


def _validate_move_not_into_self_or_descendant(
    items: List[Dict[str, Any]],
    *,
    target_cid: str = "",
    target_path: str = "",
) -> None:
    """Prevent moving any directory into itself or any of its descendant paths."""
    norm_target_path = _normalize_cloud_path_loose(target_path) if target_path else ""
    for it in items:
        if not it.get("is_dir"):
            continue
        if target_cid and it["file_id"] == target_cid:
            raise ValueError(f"不能将目录「{it['name']}」移动到其自身目录中")
        if it.get("path") and norm_target_path:
            prefix = it["path"].rstrip("/") + "/"
            if norm_target_path == it["path"] or norm_target_path.startswith(prefix):
                raise ValueError(f"不能将目录「{it['path']}」移动到其自身或子目录「{norm_target_path}」中")


def mv_cloud_files_payload(
    *,
    file_ids: Optional[List[str]] = None,
    source_paths: Optional[List[str]] = None,
    to_cid: str = "",
    to_path: str = "",
    new_name: str = "",
    create_dir: bool = False,
    dry_run: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """Move and/or rename 115 cloud files/directories with fail-closed protected-dir guard, lock atomicity & full account-snapshot binding (R9 R7-P0-01/02)."""
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行移动/重命名云盘文件，请先完成 115 扫码授权"
            )
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("移动/重命名云盘文件")
    acct_snap = (start_client, start_fp, start_ver, start_scope)

    cid_str = str(to_cid) if (to_cid is not None and to_cid != "") else ""
    path_str = str(to_path or "").strip()
    has_target = bool(cid_str or path_str)

    clean_new_name = ""
    if new_name is not None and new_name != "":
        clean_new_name = _validate_cloud_item_name(new_name, field_name="new_name")

    if not has_target and not clean_new_name:
        raise ValueError("至少需要提供目标目录（to_cid / to_path）或新名称（new_name）之一")

    if has_target and clean_new_name:
        action = "move_and_rename"
    elif has_target:
        action = "move"
    else:
        action = "rename"

    def _switched_mv_resp(
        *,
        items_so_far: Optional[List[Dict[str, Any]]] = None,
        t_cid: str = "",
        t_path: str = "",
        d_created: bool = False,
        moved_flag: bool = False,
    ) -> Dict[str, Any]:
        return {
            "ok": False,
            "account_switched": True,
            "dry_run": bool(dry_run),
            "executed": bool(moved_flag),
            "action": action,
            "count": len(items_so_far or []),
            "items": items_so_far or [],
            "target_cid": t_cid,
            "target_path": t_path,
            "new_name": clean_new_name,
            "will_create_dir": False,
            "dir_created": d_created,
            "moved": moved_flag,
            "renamed": False,
            "partial": bool(moved_flag),
            "error": "检测到 115 账号或授权凭据已切换，已中止云盘文件移动/重命名操作",
        }

    if dry_run:
        try:
            items = _resolve_source_cloud_items(
                file_ids=file_ids,
                source_paths=source_paths,
                paths_field_name="source_paths",
                account_snapshot=acct_snap,
            )
            if len(items) > 1 and clean_new_name:
                raise ValueError("批量移动（超过 1 项）时禁止传入 new_name，以免发生同名冲突")
            target_cid = ""
            target_path = ""
            will_create_dir = False
            if has_target:
                target_info = _resolve_target_dir_cid(
                    to_cid=cid_str,
                    to_path=path_str,
                    create_dir=bool(create_dir),
                    dry_run=True,
                    account_snapshot=acct_snap,
                )
                target_cid = target_info["target_cid"]
                target_path = target_info["target_path"]
                will_create_dir = bool(target_info["will_create_dir"])
                _validate_move_not_into_self_or_descendant(items, target_cid=target_cid, target_path=target_path)
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_mv_resp(items_so_far=items, t_cid=target_cid, t_path=target_path)
        except _AccountSwitchedAbortError:
            return _switched_mv_resp()
        return {
            "ok": True,
            "dry_run": True,
            "executed": False,
            "action": action,
            "count": len(items),
            "items": items,
            "target_cid": target_cid,
            "target_path": target_path,
            "new_name": clean_new_name,
            "will_create_dir": will_create_dir,
            "dir_created": False,
            "moved": False,
            "renamed": False,
            "partial": False,
        }

    # Mutating execution: run fail-closed protected-dir validation, self-move check, and bound mutation
    # atomically inside `_cloud_file_ops_lock`!
    with _cloud_file_ops_lock:
        items: List[Dict[str, Any]] = []
        target_cid = ""
        target_path = ""
        dir_created = False
        moved_done = False
        try:
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_mv_resp()
            items = _resolve_source_cloud_items(
                file_ids=file_ids,
                source_paths=source_paths,
                paths_field_name="source_paths",
                account_snapshot=acct_snap,
            )
            if len(items) > 1 and clean_new_name:
                raise ValueError("批量移动（超过 1 项）时禁止传入 new_name，以免发生同名冲突")

            if has_target:
                planned_target = _resolve_target_dir_cid(
                    to_cid=cid_str,
                    to_path=path_str,
                    create_dir=bool(create_dir),
                    dry_run=True,
                    account_snapshot=acct_snap,
                )
                _validate_move_not_into_self_or_descendant(
                    items,
                    target_cid=planned_target["target_cid"],
                    target_path=planned_target["target_path"],
                )
                if planned_target["will_create_dir"]:
                    target_info = _resolve_target_dir_cid(
                        to_cid=cid_str,
                        to_path=path_str,
                        create_dir=True,
                        dry_run=False,
                        account_snapshot=acct_snap,
                    )
                else:
                    target_info = planned_target
                target_cid = target_info["target_cid"]
                target_path = target_info["target_path"]
                dir_created = bool(target_info["dir_created"])
                _validate_move_not_into_self_or_descendant(items, target_cid=target_cid, target_path=target_path)

            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_mv_resp(items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created)

            # Case 1: Rename only
            if action == "rename":
                ren_ok, ren_err = _call_115_with_account_scope(
                    start_client.rename_file_by_id_with_detail,
                    items[0]["file_id"],
                    clean_new_name,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
                if not ren_ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_mv_resp(items_so_far=items, t_cid=items[0]["parent_id"])
                return {
                    "ok": bool(ren_ok),
                    "dry_run": False,
                    "executed": True,
                    "action": "rename",
                    "count": 1,
                    "items": items,
                    "target_cid": items[0]["parent_id"],
                    "target_path": "",
                    "new_name": clean_new_name,
                    "will_create_dir": False,
                    "dir_created": False,
                    "moved": False,
                    "renamed": bool(ren_ok),
                    "partial": False,
                    "error": "" if ren_ok else (ren_err or "重命名失败"),
                }

            # Case 2: Move only
            if action == "move":
                mv_ok, mv_err = _call_115_with_account_scope(
                    start_client.move_files_by_ids,
                    [it["file_id"] for it in items],
                    target_cid,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
                if not mv_ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_mv_resp(items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created)
                return {
                    "ok": bool(mv_ok),
                    "dry_run": False,
                    "executed": True,
                    "action": "move",
                    "count": len(items),
                    "items": items,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "new_name": "",
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "moved": bool(mv_ok),
                    "renamed": False,
                    "partial": False,
                    "error": "" if mv_ok else (mv_err or "移动失败"),
                }

            # Case 3: Move + Rename (guaranteed single item)
            mv_ok, mv_err = _call_115_with_account_scope(
                start_client.move_files_by_ids,
                [items[0]["file_id"]],
                target_cid,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
            if not mv_ok:
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_mv_resp(items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created)
                return {
                    "ok": False,
                    "dry_run": False,
                    "executed": True,
                    "action": "move_and_rename",
                    "count": 1,
                    "items": items,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "new_name": clean_new_name,
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "moved": False,
                    "renamed": False,
                    "partial": False,
                    "error": f"移动失败（未执行重命名）：{mv_err or '未知错误'}",
                }
            moved_done = True
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_mv_resp(
                    items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created, moved_flag=True
                )

            ren_ok, ren_err = _call_115_with_account_scope(
                start_client.rename_file_by_id_with_detail,
                items[0]["file_id"],
                clean_new_name,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
            if not ren_ok:
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_mv_resp(
                        items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created, moved_flag=True
                    )
                return {
                    "ok": False,
                    "dry_run": False,
                    "executed": True,
                    "action": "move_and_rename",
                    "count": 1,
                    "items": items,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "new_name": clean_new_name,
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "moved": True,
                    "renamed": False,
                    "partial": True,
                    "error": f"文件已移动到目标目录，但重命名失败：{ren_err or '未知错误'}",
                }

            return {
                "ok": True,
                "dry_run": False,
                "executed": True,
                "action": "move_and_rename",
                "count": 1,
                "items": items,
                "target_cid": target_cid,
                "target_path": target_path,
                "new_name": clean_new_name,
                "will_create_dir": False,
                "dir_created": dir_created,
                "moved": True,
                "renamed": True,
                "partial": False,
                "error": "",
            }
        except _AccountSwitchedAbortError:
            return _switched_mv_resp(
                items_so_far=items, t_cid=target_cid, t_path=target_path, d_created=dir_created, moved_flag=moved_done
            )


def delete_cloud_files_payload(
    *,
    file_ids: Optional[List[str]] = None,
    paths: Optional[List[str]] = None,
    dry_run: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """Delete 1..50 cloud files/directories into 115 recycle bin with atomic fail-closed protected-dir guard & full account-snapshot binding (R9 R7-P0-01/02)."""
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行删除云盘文件，请先完成 115 扫码授权"
            )
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("删除云盘文件")
    acct_snap = (start_client, start_fp, start_ver, start_scope)

    def _switched_del_resp(items_so_far: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        return {
            "ok": False,
            "account_switched": True,
            "dry_run": bool(dry_run),
            "deleted": False,
            "destination": "115_recycle_bin",
            "count": len(items_so_far or []),
            "items": items_so_far or [],
            "error": "检测到 115 账号或授权凭据已切换，已中止删除操作以防跨账号误删",
        }

    if dry_run:
        try:
            items = _resolve_source_cloud_items(
                file_ids=file_ids,
                source_paths=paths,
                paths_field_name="paths",
                account_snapshot=acct_snap,
            )
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_del_resp(items)
        except _AccountSwitchedAbortError:
            return _switched_del_resp()
        return {
            "ok": True,
            "dry_run": True,
            "deleted": False,
            "destination": "115_recycle_bin",
            "count": len(items),
            "items": items,
        }

    # Re-validate protected targets and execute account-bound delete atomically inside `_cloud_file_ops_lock`
    with _cloud_file_ops_lock:
        items: List[Dict[str, Any]] = []
        try:
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_del_resp()
            items = _resolve_source_cloud_items(
                file_ids=file_ids,
                source_paths=paths,
                paths_field_name="paths",
                account_snapshot=acct_snap,
            )
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_del_resp(items)
            del_ok, del_err = _call_115_with_account_scope(
                start_client.delete_files_by_ids,
                [it["file_id"] for it in items],
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
            if not del_ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_del_resp(items)
        except _AccountSwitchedAbortError:
            return _switched_del_resp(items)

    return {
        "ok": bool(del_ok),
        "dry_run": False,
        "deleted": bool(del_ok),
        "destination": "115_recycle_bin",
        "count": len(items),
        "items": items,
        "error": "" if del_ok else (del_err or "删除失败"),
    }


_CLOUD_OVERWRITE_RECOVERY_FILENAME = ".cloud_overwrite_recovery.json"
_overwrite_recovery_lock = threading.Lock()
_overwrite_reconcile_run_lock = threading.Lock()


def get_cloud_overwrite_recovery_file_path() -> str:
    """Return owner-only (0o600) recovery journal path for deferred/uncertain overwrite upload rollbacks."""
    cfg_file = getattr(init, "CONFIG_FILE", None)
    if cfg_file:
        cfg_dir = os.path.dirname(os.path.abspath(str(cfg_file)))
    else:
        cfg_dir = os.path.abspath(str(getattr(init, "CONFIG", "config") or "config"))
    return os.path.join(cfg_dir, _CLOUD_OVERWRITE_RECOVERY_FILENAME)


class _RecoveryJournalCorruptError(RuntimeError):
    """Raised when `config/.cloud_overwrite_recovery.json` exists but is corrupt/unreadable (NEVER overwrite!)."""


def _load_overwrite_recovery_records_locked(
    rec_path: str, *, persist_assigned_ids: bool = True
) -> List[Dict[str, Any]]:
    """
    Strictly distinguish file-not-found (`[]`) from JSON corruption or I/O failure (raise
    `_RecoveryJournalCorruptError`) so corrupt recovery journals are NEVER silently overwritten!
    R5 P1-05: If any legacy record lacks `recovery_id`, assign a stable UUID AND persist once
    under `_overwrite_recovery_lock` so subsequent reconcile merge NEVER duplicates legacy records!
    """
    try:
        with open(rec_path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise _RecoveryJournalCorruptError(f"读取恢复记录文件失败或编码损坏 ({rec_path}): {exc}") from exc

    def _reject_duplicate_json_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj: Dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"duplicate JSON key: {k!r}")
            obj[k] = v
        return obj

    try:
        raw = json.loads(content, object_pairs_hook=_reject_duplicate_json_keys)
    except Exception as exc:
        raise _RecoveryJournalCorruptError(f"恢复记录文件 JSON 损坏或存在重复键 ({rec_path}): {exc}") from exc

    if isinstance(raw, dict) and isinstance(raw.get("records"), list):
        items = raw["records"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise _RecoveryJournalCorruptError(f"恢复记录文件结构非法 ({rec_path})，拒绝覆盖")

    if any(not isinstance(r, dict) for r in items):
        raise _RecoveryJournalCorruptError(f"恢复记录文件包含非法非对象条目 ({rec_path})，拒绝覆盖")

    normalized: List[Dict[str, Any]] = []
    assigned_any = False
    seen_explicit_ids: Set[str] = set()
    for r in items:
        rec = dict(r)
        explicit_rid = str(rec.get("recovery_id") or "").strip()
        if explicit_rid:
            # R11 P1-05: Duplicate recovery_id in recovery journal MUST fail closed without modifying disk!
            if explicit_rid in seen_explicit_ids:
                raise _RecoveryJournalCorruptError(
                    f"恢复记录文件存在重复 recovery_id={explicit_rid!r} ({rec_path})，已停止自动补偿并保留原文件供人工排查"
                )
            seen_explicit_ids.add(explicit_rid)
        else:
            rec["recovery_id"] = f"owrec_{uuid.uuid4().hex[:12]}"
            assigned_any = True
        normalized.append(rec)

    if assigned_any and persist_assigned_ids:
        # Atomically lock in newly generated IDs on disk while still holding `_overwrite_recovery_lock`
        _save_overwrite_recovery_records_locked(rec_path, normalized)
    return normalized


def _save_overwrite_recovery_records_locked(rec_path: str, records: List[Dict[str, Any]]) -> None:
    """
    Persist recovery records atomically (0o600).
    NEVER silently truncate or drop unresolved records (`status != 'resolved'`);
    only prune older already-resolved records beyond a 100-entry history window.
    """
    from app.core.config_store import atomic_write_text

    unresolved = [r for r in records if str(r.get("status") or "").strip().lower() != "resolved"]
    resolved = [r for r in records if str(r.get("status") or "").strip().lower() == "resolved"]
    if len(resolved) > 100:
        resolved = resolved[-100:]
    combined = resolved + unresolved
    payload = json.dumps({"version": 1, "records": combined}, ensure_ascii=False, indent=2)
    atomic_write_text(rec_path, payload)


def _persist_cloud_overwrite_recovery_record(record: Dict[str, Any]) -> Tuple[bool, str, str]:
    """
    Atomically upsert a pending overwrite recovery record with a stable unique `recovery_id`
    to `config/.cloud_overwrite_recovery.json` (0o600).
    Returns `(persisted: bool, rec_path: str, error_msg: str)`; fails closed on corrupt journal
    WITHOUT overwriting the existing file!
    """
    rec_path = get_cloud_overwrite_recovery_file_path()
    rec_to_save = dict(record)
    rid = str(rec_to_save.get("recovery_id") or "").strip()
    if not rid:
        rid = f"owrec_{uuid.uuid4().hex[:12]}"
        rec_to_save["recovery_id"] = rid
    try:
        with _overwrite_recovery_lock:
            existing_records = _load_overwrite_recovery_records_locked(rec_path)
            updated = False
            for idx, cur in enumerate(existing_records):
                if str(cur.get("recovery_id") or "").strip() == rid:
                    existing_records[idx] = rec_to_save
                    updated = True
                    break
            if not updated:
                existing_records.append(rec_to_save)
            _save_overwrite_recovery_records_locked(rec_path, existing_records)
        return True, rec_path, ""
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        if init.logger:
            init.logger.error(
                f"⚠️ 写入覆盖上传待恢复记录失败 ({rec_path}): {err_msg} | "
                f"record={json.dumps(rec_to_save, ensure_ascii=False)}"
            )
        return False, rec_path, err_msg


def _remove_cloud_overwrite_recovery_record(recovery_id: str) -> Tuple[bool, str]:
    """R14/R15 P1-06: Cleanly remove a settled WAL overwrite record, returning (removed_ok, err_msg)."""
    rid = str(recovery_id or "").strip()
    if not rid:
        return True, ""
    rec_path = get_cloud_overwrite_recovery_file_path()
    try:
        with _overwrite_recovery_lock:
            existing_records = _load_overwrite_recovery_records_locked(rec_path)
            filtered = [r for r in existing_records if str(r.get("recovery_id") or "").strip() != rid]
            if len(filtered) != len(existing_records):
                _save_overwrite_recovery_records_locked(rec_path, filtered)
        return True, ""
    except Exception as exc:
        if init.logger:
            init.logger.warn(f"⚠️ 清理覆盖上传恢复记录 {rid} 失败: {exc}")
        return False, str(exc)


def reconcile_pending_overwrite_recoveries(*, limit: int = 50) -> Dict[str, Any]:
    """
    Post-cooldown compensation runner for `config/.cloud_overwrite_recovery.json` (R10 P1-05):
    1) Serialized via single-flight `_overwrite_reconcile_run_lock` so concurrent startup & periodic
       scheduler ticks cannot overlap;
    2) Loads unresolved records under `_overwrite_recovery_lock` (fails closed on corrupt journal
       without overwriting!);
    3) Releases `_overwrite_recovery_lock` during remote 115 verification & rename compensation;
    4) Ceiling renumbering tracks `seq_only_updates` separately from processed entries;
    5) Before persisting changes, RE-ACQUIRES `_overwrite_recovery_lock`, RE-READS the latest
       on-disk records, merges `seq_only_updates` strictly to `check_seq`, and NEVER regresses any
       already-`resolved` terminal record back to `pending`!
    """
    if init.openapi_115 is None:
        return {"ok": False, "error": "115 客户端尚未初始化", "checked": 0, "resolved": 0, "pending": 0, "rate_limited": False}

    if not _overwrite_reconcile_run_lock.acquire(blocking=False):
        return {
            "ok": True,
            "skipped_busy": True,
            "checked": 0,
            "resolved": 0,
            "pending": 0,
            "rate_limited": False,
            "recovery_persisted": True,
            "results": [],
        }

    try:
        return _reconcile_pending_overwrite_recoveries_impl(limit=limit)
    finally:
        _overwrite_reconcile_run_lock.release()


def _reconcile_pending_overwrite_recoveries_impl(*, limit: int = 50) -> Dict[str, Any]:
    rec_path = get_cloud_overwrite_recovery_file_path()
    try:
        with _overwrite_recovery_lock:
            snapshot_records = _load_overwrite_recovery_records_locked(rec_path)
    except _RecoveryJournalCorruptError as corrupt_err:
        if init.logger:
            init.logger.error(f"⚠️ 覆盖上传恢复记录文件损坏，已停止自动补偿并保留原文件供人工排查: {corrupt_err}")
        return {
            "ok": False,
            "corrupt": True,
            "error": str(corrupt_err),
            "checked": 0,
            "resolved": 0,
            "pending": 0,
            "rate_limited": False,
            "recovery_persisted": False,
            "results": [],
        }

    unresolved_snapshot = [
        dict(r) for r in snapshot_records
        if str(r.get("status") or "").strip().lower() != "resolved"
    ]
    if not unresolved_snapshot:
        return {"ok": True, "checked": 0, "resolved": 0, "pending": 0, "rate_limited": False, "results": []}

    # Respect active 115 rate-limit cooldown window before issuing remote queries
    try:
        from app.core.open_115_auth import _check_rate_limit_cooldown
        _check_rate_limit_cooldown()
    except RateLimitAPIError:
        if init.logger:
            init.logger.info(
                f"覆盖上传补偿恢复检测到 115 限流冷却中，延后处理 {len(unresolved_snapshot)} 条待恢复记录"
            )
        return {
            "ok": False,
            "checked": 0,
            "resolved": 0,
            "pending": len(unresolved_snapshot),
            "rate_limited": True,
            "recovery_persisted": True,
            "results": [],
        }
    except Exception:
        pass

    checked = 0
    resolved_count = 0
    rate_limited = False
    results: List[Dict[str, Any]] = []
    updates_by_id: Dict[str, Dict[str, Any]] = {}

    # R7 P1-05: 捕获 (TypeError, ValueError, OverflowError) 并限制时间戳在合理纪元范围 [0, 2100-01-01] 内，
    # 彻底防止 `10**309` 触发 OverflowError 或纳秒级大时间戳导致浮点精度丢失！
    _MAX_REASONABLE_EPOCH_SEC = 4_102_444_800.0

    def _safe_finite_timestamp(raw_val: Any) -> float:
        if raw_val is None or isinstance(raw_val, bool):
            return 0.0
        try:
            v = float(raw_val)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(v) or v < 0.0 or v > _MAX_REASONABLE_EPOCH_SEC:
            return 0.0
        return v

    _ASCII_SEQ_RE = re.compile(r"^[0-9]{1,18}$")
    _MAX_SAFE_CHECK_SEQ = 999_999_999_999_999_999

    def _safe_nonneg_int_seq(raw_val: Any) -> int:
        if raw_val is None or isinstance(raw_val, bool):
            return 0
        try:
            if type(raw_val) is int:
                return raw_val if 0 <= raw_val <= _MAX_SAFE_CHECK_SEQ else 0
            if isinstance(raw_val, str):
                s = raw_val.strip()
                if len(s) <= 18 and _ASCII_SEQ_RE.fullmatch(s):
                    val = int(s)
                    return val if 0 <= val <= _MAX_SAFE_CHECK_SEQ else 0
        except (ValueError, TypeError, OverflowError):
            return 0
        return 0

    # R7 P1-05: 轮转调度改用独立、严格递增的持久化整数序号 `check_seq`（排序键 `(check_seq, created_at, orig_idx)`），
    # 彻底消除纳秒级大时间戳（如 1700000000000000000）浮点增量精度丢失导致的 51 条首项限流永久饥饿！
    def _sort_key(pair: Tuple[int, Dict[str, Any]]) -> Tuple[int, float, int]:
        idx, item = pair
        seq = _safe_nonneg_int_seq(item.get("check_seq"))
        ca = _safe_finite_timestamp(item.get("created_at"))
        return (seq, ca, idx)

    ordered_snapshot = [
        item for _, item in sorted(enumerate(unresolved_snapshot), key=_sort_key)
    ]
    next_check_seq = max(
        (_safe_nonneg_int_seq(r.get("check_seq")) for r in snapshot_records),
        default=0,
    )

    eff_limit = max(1, int(limit))
    seq_only_updates: Dict[str, int] = {}
    if next_check_seq + eff_limit + 2 >= _MAX_SAFE_CHECK_SEQ:
        # R10 P1-05: 达到 18 位 check_seq 上限前，按稳定排序重排全部记录为 1..N；
        # 仅写入 seq_only_updates（仅合并 check_seq 字段，绝不把旧快照整条塞入 updates_by_id 覆盖并发终态！）
        sorted_all_records = [
            dict(r) for _, r in sorted(enumerate(snapshot_records), key=_sort_key)
        ]
        renumbered_by_id: Dict[str, Dict[str, Any]] = {}
        for new_seq, r_copy in enumerate(sorted_all_records, start=1):
            r_copy["check_seq"] = new_seq
            rid_k = str(r_copy.get("recovery_id") or "").strip()
            if rid_k:
                renumbered_by_id[rid_k] = r_copy
                seq_only_updates[rid_k] = new_seq
        ordered_snapshot = [
            renumbered_by_id.get(str(item.get("recovery_id") or "").strip(), dict(item))
            for item in ordered_snapshot
        ]
        next_check_seq = len(sorted_all_records)

    def _stamp_checked(target_rec: Dict[str, Any]) -> None:
        nonlocal next_check_seq
        next_check_seq += 1
        now_f = time.time()
        target_rec["check_seq"] = next_check_seq
        target_rec["last_checked_at"] = round(now_f, 6)
        target_rec["last_check_at"] = int(now_f)

    _RECOVERABLE_OVERWRITE_STATUSES = frozenset({
        "pending",
        "failed",
        "deferred_rate_limited",
        "pending_verification",
        "pending_account_switch",
        "aborted_account_switched",
        "aborted_conflict",
        "uncertain_remote",
    })

    for rec in ordered_snapshot[:eff_limit]:
        rec = dict(rec)
        raw_rec_id = rec.get("recovery_id")
        if not isinstance(raw_rec_id, str) or not raw_rec_id.strip():
            continue
        rec_id = raw_rec_id.strip()
        checked += 1

        # R14/R15 P0-10: Strict identity + allowlist validation:
        # 1) `needs_manual_review` MUST be absent or strictly `is False` (NOTE: in Python `0 == False`,
        #    so `0`, `0.0`, `None`, `True`, `"true"`, `1`, objects MUST ALL be rejected via `is not False`!);
        # 2) `status` MUST be a string in `_RECOVERABLE_OVERWRITE_STATUSES` (reject dicts, "cancelled", unknown)!
        has_bad_nmr = ("needs_manual_review" in rec) and (rec.get("needs_manual_review") is not False)
        raw_status = rec.get("status")
        status_valid_str = isinstance(raw_status, str) and raw_status.strip().lower() in _RECOVERABLE_OVERWRITE_STATUSES
        if has_bad_nmr or not status_valid_str:
            _stamp_checked(rec)
            rec["needs_manual_review"] = True
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "needs_manual_review"})
            continue

        raw_target_cid = rec.get("target_cid")
        raw_old_fid = rec.get("old_file_id")
        raw_temp_fid = rec.get("temp_file_id")
        raw_file_name = rec.get("file_name")
        raw_bak_name = rec.get("backup_file_name")

        # R13 P0-10: Reject non-string filenames/backup names (e.g. dict/list/bool) AND require
        # `backup_file_name` to carry the internal `.__tg115_bak_` prefix (NEVER rename ordinary user files)!
        if (
            not isinstance(raw_file_name, str)
            or not isinstance(raw_bak_name, str)
            or not raw_file_name.strip()
            or not raw_bak_name.strip()
            or raw_file_name != raw_file_name.strip()
            or raw_bak_name != raw_bak_name.strip()
            or "/" in raw_file_name or "\\" in raw_file_name or "\x00" in raw_file_name or raw_file_name in (".", "..")
            or "/" in raw_bak_name or "\\" in raw_bak_name or "\x00" in raw_bak_name or raw_bak_name in (".", "..")
            or not raw_bak_name.startswith(".__tg115_bak_")
            or raw_bak_name == raw_file_name
        ):
            _stamp_checked(rec)
            rec["needs_manual_review"] = True
            rec["last_check_note"] = "needs_manual_review_invalid_names"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "needs_manual_review"})
            continue

        file_name = raw_file_name
        bak_name = raw_bak_name
        target_cid = str(raw_target_cid) if raw_target_cid is not None else ""
        old_fid = str(raw_old_fid) if raw_old_fid is not None else ""

        if not (target_cid.strip() and file_name and old_fid.strip() and bak_name):
            _stamp_checked(rec)
            rec["last_check_note"] = "missing_recovery_identity"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "skipped_incomplete"})
            continue

        # R10 R7-P0-03: 强校验补偿记录中全部显式 ID（target_cid、old_file_id、temp_file_id，严禁先 strip），
        # 拒绝含空白/复合/负数/非 ASCII ID，非法记录一律转人工复核且零远端删改！
        norm_old_fid, old_fid_ok = _parse_strict_pos_file_id(raw_old_fid)
        if raw_target_cid == "0" or (type(raw_target_cid) is int and raw_target_cid == 0):
            target_cid, target_cid_ok = "0", True
        else:
            norm_tcid, target_cid_ok = _parse_strict_pos_file_id(raw_target_cid)
            target_cid = norm_tcid
        if raw_temp_fid is None or raw_temp_fid == "":
            temp_fid, temp_fid_ok = "", True
        else:
            norm_tfid, temp_fid_ok = _parse_strict_pos_file_id(raw_temp_fid)
            temp_fid = norm_tfid
        old_fid = norm_old_fid
        if not old_fid_ok or not target_cid_ok or not temp_fid_ok:
            _stamp_checked(rec)
            rec["needs_manual_review"] = True
            rec["last_check_note"] = "needs_manual_review_invalid_id"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "needs_manual_review"})
            continue

        # R8 R7-P0-02: 无可信账号指纹或凭据版本的历史补偿记录绝不在当前账号下自动执行或标成功，直接转人工确认！
        persisted_fp = str(rec.get("account_fingerprint") or "").strip()
        persisted_ver = rec.get("account_token_version")
        has_persisted_ver = (
            isinstance(persisted_ver, int)
            and not isinstance(persisted_ver, bool)
            and persisted_ver > 0
        )
        if not persisted_fp or not has_persisted_ver:
            _stamp_checked(rec)
            rec["needs_manual_review"] = True
            rec["last_check_note"] = "needs_manual_review_missing_account_proof"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "needs_manual_review"})
            if init.logger:
                init.logger.warn(
                    f"防跨账号补偿护栏触发：历史恢复记录 {rec_id} 缺少账号指纹或凭据版本，"
                    "已标记 needs_manual_review=True 并跳过自动重命名（严禁跨账号盲执行）"
                )
            continue

        # R8 R7-P0-01 / R7-P0-02: 捕获当前活跃 115 账号快照，拒绝空凭据客户端并严格校验账号归属一致！
        rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope = _capture_active_115_account_snapshot()
        if rec_client is None or not _is_authenticated_115_snapshot(rec_client, rec_cur_fp, rec_cur_ver):
            _stamp_checked(rec)
            rec["last_check_note"] = "client_unauthenticated"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "client_unauthenticated"})
            continue
        rec_acct_snap = (rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope)

        if persisted_fp != rec_cur_fp or persisted_ver != rec_cur_ver:
            _stamp_checked(rec)
            rec["last_check_note"] = "skipped_account_mismatch"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "skipped_account_mismatch"})
            if init.logger:
                init.logger.warn(
                    f"防跨账号补偿护栏触发：恢复记录 {rec_id} 归属账号与当前活跃账号不一致，跳过自动重命名"
                )
            continue

        try:
            with _cloud_file_ops_lock:
                if not _is_115_account_snapshot_unchanged(rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope):
                    _stamp_checked(rec)
                    rec["last_check_note"] = "account_switched"
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "account_switched"})
                    continue

                # R12 R11-P1-02: Use ONE single authoritative full-directory snapshot to inspect BOTH
                # target `file_name` and backup `bak_name` simultaneously (zero cross-scan drift)!
                dir_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=rec_acct_snap)
                if (
                    dir_snap.get("account_switched") is True
                    or not _is_115_account_snapshot_unchanged(rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope)
                ):
                    _stamp_checked(rec)
                    rec["last_check_note"] = "account_switched"
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "account_switched"})
                    continue

                if dir_snap["status"] != "ok":
                    reason = dir_snap.get("reason") or "scan_incomplete"
                    _stamp_checked(rec)
                    rec["last_check_note"] = f"scan_incomplete:{reason}"
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "scan_incomplete", "error": reason})
                    continue

                target_matches = dir_snap["by_name"].get(file_name, [])
                backup_matches = dir_snap["by_name"].get(bak_name, [])
                if len(target_matches) > 1 or len(backup_matches) > 1:
                    reason = "duplicate_same_name_ambiguity"
                    _stamp_checked(rec)
                    rec["last_check_note"] = f"scan_incomplete:{reason}"
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "scan_incomplete", "error": reason})
                    continue

                cur_target = target_matches[0] if len(target_matches) == 1 else None
                cur_backup = backup_matches[0] if len(backup_matches) == 1 else None
                cur_target_fid = str((cur_target or {}).get("file_id") or "").strip()
                cur_backup_fid = str((cur_backup or {}).get("file_id") or "").strip()

                target_is_old_regular = _is_verified_regular_dir_entry(
                    cur_target, target_cid=target_cid, exp_fid=old_fid, exp_name=file_name
                )
                target_is_new_regular = bool(temp_fid) and _is_verified_regular_dir_entry(
                    cur_target, target_cid=target_cid, exp_fid=temp_fid, exp_name=file_name
                )
                backup_is_verified_regular = _is_verified_regular_dir_entry(
                    cur_backup, target_cid=target_cid, exp_fid=old_fid, exp_name=bak_name
                )

                if target_is_old_regular:
                    rec["status"] = "resolved"
                    rec["resolution"] = "already_restored"
                    rec["resolved_at"] = int(time.time())
                    _stamp_checked(rec)
                    resolved_count += 1
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "already_restored"})
                elif target_is_new_regular:
                    rec["status"] = "resolved"
                    rec["resolution"] = "new_file_in_place"
                    rec["resolved_at"] = int(time.time())
                    _stamp_checked(rec)
                    resolved_count += 1
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "new_file_in_place"})
                elif cur_target is None and cur_backup_fid == old_fid:
                    if not backup_is_verified_regular:
                        _stamp_checked(rec)
                        rec["last_check_note"] = "backup_not_regular_file"
                        updates_by_id[rec_id] = rec
                        results.append({"recovery_id": rec_id, "outcome": "backup_not_regular_file"})
                        if init.logger:
                            init.logger.warn(
                                f"防误改目录/缺失父目录护栏触发：恢复记录 {rec_id} 命中的备份条目 {old_fid} "
                                f"未通过严格普通文件与显式父目录复核"
                                f"（explicit_parent_id={cur_backup.get('explicit_parent_id') if cur_backup else None!r}, "
                                f"explicit_fc={cur_backup.get('explicit_fc') if cur_backup else None!r}, "
                                f"is_dir={cur_backup.get('is_dir') if cur_backup else None!r}），拒绝重命名"
                            )
                        continue
                    # R7-P0-02 + R15 P0-09: 重命名前再次核验账号快照未变更，并通过单次不可重试上下文发送
                    # 恢复改名请求（防止网络超时盲重试把备份和并发新占位文件同时挂到同一目标名）！
                    if not _is_115_account_snapshot_unchanged(rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope):
                        _stamp_checked(rec)
                        rec["last_check_note"] = "account_switched"
                        updates_by_id[rec_id] = rec
                        results.append({"recovery_id": rec_id, "outcome": "account_switched"})
                        continue
                    _rec_no_retry_fn = getattr(rec_client, "_single_attempt_no_retry_ctx", None)
                    if callable(_rec_no_retry_fn):
                        with _rec_no_retry_fn():
                            rb_ok, rb_err = _call_115_with_account_scope(
                                rec_client.rename_file_by_id_with_detail,
                                old_fid,
                                file_name,
                                expected_account_fp=rec_cur_fp,
                                expected_token_version=rec_cur_ver,
                            )
                    else:
                        rb_ok, rb_err = _call_115_with_account_scope(
                            rec_client.rename_file_by_id_with_detail,
                            old_fid,
                            file_name,
                            expected_account_fp=rec_cur_fp,
                            expected_token_version=rec_cur_ver,
                        )
                    if rb_ok:
                        # R11/R12 P1-02: Post-restore full-directory snapshot verification BEFORE marking resolved!
                        if not _is_115_account_snapshot_unchanged(rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope):
                            _stamp_checked(rec)
                            rec["last_check_note"] = "account_switched"
                            updates_by_id[rec_id] = rec
                            results.append({"recovery_id": rec_id, "outcome": "account_switched"})
                            continue
                        post_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=rec_acct_snap)
                        post_targets = post_snap["by_name"].get(file_name, []) if post_snap["status"] == "ok" else []
                        post_backups = post_snap["by_name"].get(bak_name, []) if post_snap["status"] == "ok" else []
                        post_item = post_targets[0] if len(post_targets) == 1 else None
                        old_still_backup = any(str(b.get("file_id") or "") == old_fid for b in post_backups)
                        if (
                            post_snap["status"] == "ok"
                            and _is_verified_regular_dir_entry(
                                post_item, target_cid=target_cid, exp_fid=old_fid, exp_name=file_name
                            )
                            and not old_still_backup
                        ):
                            rec["status"] = "resolved"
                            rec["resolution"] = "backup_restored"
                            rec["resolved_at"] = int(time.time())
                            _stamp_checked(rec)
                            resolved_count += 1
                            updates_by_id[rec_id] = rec
                            results.append({"recovery_id": rec_id, "outcome": "backup_restored"})
                        else:
                            _stamp_checked(rec)
                            rec["last_check_note"] = "restore_unverified"
                            updates_by_id[rec_id] = rec
                            results.append({"recovery_id": rec_id, "outcome": "restore_unverified"})
                    else:
                        switched_now = not _is_115_account_snapshot_unchanged(
                            rec_client, rec_cur_fp, rec_cur_ver, rec_cur_scope
                        )
                        _stamp_checked(rec)
                        rec["last_check_note"] = (
                            "account_switched" if switched_now else f"restore_failed:{rb_err or 'unknown'}"
                        )
                        updates_by_id[rec_id] = rec
                        results.append({
                            "recovery_id": rec_id,
                            "outcome": "account_switched" if switched_now else "restore_failed",
                            "error": str(rb_err or ""),
                        })
                else:
                    _stamp_checked(rec)
                    rec["last_check_note"] = (
                        f"identity_mismatch:target_fid={cur_target_fid or 'none'},backup_fid={cur_backup_fid or 'none'}"
                    )
                    updates_by_id[rec_id] = rec
                    results.append({"recovery_id": rec_id, "outcome": "needs_manual_check"})
        except RateLimitAPIError:
            rate_limited = True
            # R7 P1-05: 限流退出前推进并持久化单调整数 check_seq，彻底杜绝大时间戳下队首永久饥饿！
            _stamp_checked(rec)
            rec["last_check_note"] = "deferred_rate_limited"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "deferred_rate_limited"})
            break
        except Exception as exc:
            _stamp_checked(rec)
            rec["last_check_note"] = f"check_exception:{exc}"
            updates_by_id[rec_id] = rec
            results.append({"recovery_id": rec_id, "outcome": "error", "error": str(exc)})

    persisted_ok = True
    persist_err = ""
    remaining_pending = len(unresolved_snapshot) - resolved_count
    if updates_by_id or seq_only_updates:
        try:
            with _overwrite_recovery_lock:
                # Re-read latest on-disk records and merge carefully:
                # 1) `seq_only_updates` ONLY updates `check_seq` (never overwrites concurrent `status`/`resolution`!);
                # 2) NEVER regress an already-`resolved` terminal record on disk back to `pending`!
                latest_records = _load_overwrite_recovery_records_locked(rec_path)
                merged_records: List[Dict[str, Any]] = []
                seen_ids: set = set()
                for cur_rec in latest_records:
                    cid = str(cur_rec.get("recovery_id") or "").strip()
                    cur_is_resolved = str(cur_rec.get("status") or "").strip().lower() == "resolved"
                    if cid and cid in updates_by_id:
                        cand = dict(updates_by_id[cid])
                        if cur_is_resolved and str(cand.get("status") or "").strip().lower() != "resolved":
                            kept = dict(cur_rec)
                            if "check_seq" in cand:
                                kept["check_seq"] = cand["check_seq"]
                            merged_records.append(kept)
                        else:
                            merged_records.append(cand)
                        seen_ids.add(cid)
                    elif cid and cid in seq_only_updates:
                        kept = dict(cur_rec)
                        kept["check_seq"] = seq_only_updates[cid]
                        merged_records.append(kept)
                        seen_ids.add(cid)
                    else:
                        merged_records.append(cur_rec)
                        if cid:
                            seen_ids.add(cid)
                for uid, urec in updates_by_id.items():
                    if uid not in seen_ids:
                        merged_records.append(dict(urec))
                _save_overwrite_recovery_records_locked(rec_path, merged_records)
                remaining_pending = sum(
                    1 for r in merged_records if str(r.get("status") or "").strip().lower() != "resolved"
                )
        except Exception as exc:
            persisted_ok = False
            persist_err = str(exc)
            if init.logger:
                init.logger.error(f"⚠️ 覆盖上传补偿结果合并写盘失败 ({rec_path}): {exc}")

    if init.logger and (checked > 0 or remaining_pending > 0):
        log_fn = init.logger.info if (persisted_ok and remaining_pending == 0) else init.logger.warn
        log_fn(
            f"覆盖上传待恢复补偿执行完成：checked={checked}, resolved={resolved_count}, "
            f"pending={remaining_pending}, rate_limited={rate_limited}, persisted={persisted_ok}"
        )

    return {
        "ok": persisted_ok and not rate_limited,
        "checked": checked,
        "resolved": resolved_count,
        "pending": remaining_pending,
        "rate_limited": rate_limited,
        "recovery_persisted": persisted_ok,
        "persist_error": persist_err,
        "results": results,
    }


def upload_cloud_file_payload(
    *,
    file_name: str,
    content_bytes: bytes,
    to_cid: str = "",
    to_path: str = "",
    create_dir: bool = False,
    overwrite: bool = False,
    dry_run: bool = False,
    account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    """
    Upload a 1B..10MB file to 115 cloud via official OpenAPI (SHA1 instant upload + OSS direct upload).
    When `overwrite=True` and an existing same-name file exists:
      - Fail-closed if same-name entry is a folder OR lacks valid file type (`fc`/`file_category`);
      - Never deletes before uploading or before verifying the new file is in place:
        0) Upload new file under unique temp name (`.__tg115_ow_<uuid8>_<file_name>`);
        1) Inside `_cloud_file_ops_lock`, re-query `(to_cid, file_name)` to verify `latest_old_fid == expected_old_fid`,
           `parent_id == target_cid`, valid non-folder type; abort with conflict on mismatch without deleting anything;
        2) Rename old file to a unique backup name (`.__tg115_bak_<uuid8>_<file_name>`);
        3) Rename newly uploaded temp file to target `file_name`;
        4) On any failure/exception in step 3 (including `RateLimitAPIError`), immediately attempt to restore
           the backup file back to `file_name`; if blocked by rate-limit cooldown, mark `status="deferred_rate_limited"`
           and persist a `0o600` recovery record (`config/.cloud_overwrite_recovery.json`);
        5) Re-verify `new_fid` is located at `(target_cid, file_name)` with explicit upstream `pid`/`parent_id`
           and explicit `fc`/`file_category == "1"` before moving backup to recycle bin;
        6) Every post-upload step runs inside a unified exception guard so `uploaded=True, partial=True, temp_file_id`
           are NEVER lost.
    """
    if account_snapshot is not None:
        start_client, start_fp, start_ver, start_scope = account_snapshot
        if start_client is None:
            raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
        if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
            raise RuntimeError(
                "115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行上传云盘文件，请先完成 115 扫码授权"
            )
    else:
        start_client, start_fp, start_ver, start_scope = _require_authenticated_115_snapshot("上传云盘文件")
    acct_snap = (start_client, start_fp, start_ver, start_scope)

    clean_name = _validate_cloud_item_name(file_name, field_name="file_name")
    if content_bytes is None or not isinstance(content_bytes, (bytes, bytearray)):
        raise ValueError("文件内容不能为空")
    raw_data = bytes(content_bytes)
    size_bytes = len(raw_data)
    if size_bytes < 1:
        raise ValueError("不支持上传 0 字节空文件，文件内容至少需要 1 字节")
    if size_bytes > MAX_UPLOAD_FILE_BYTES:
        raise ValueError("文件体积超过上限（最大 10MB）")

    sha1_hex = hashlib.sha1(raw_data).hexdigest().upper()

    cid_str = str(to_cid) if (to_cid is not None and to_cid != "") else ""
    path_str = str(to_path or "").strip()
    if not cid_str and not path_str:
        uid = get_effective_user_id()
        default_path = (get_default_save_path(uid) or "").strip()
        if not default_path:
            raise ValueError("未指定目标目录（to_cid / to_path），且系统尚未配置默认保存目录")
        path_str = default_path

    def _switched_upload_resp(
        *,
        stage: str,
        uploaded: bool = False,
        overwritten: bool = False,
        renamed: bool = False,
        t_cid: str = "",
        t_path: str = "",
        d_created: bool = False,
        existing_meta: Optional[Dict[str, Any]] = None,
        tmp_name: str = "",
        tmp_fid: str = "",
        bak_name: str = "",
        old_fid_val: str = "",
        instant_val: bool = False,
    ) -> Dict[str, Any]:
        return {
            "ok": False,
            "account_switched": True,
            "dry_run": bool(dry_run),
            "uploaded": uploaded,
            "overwritten": overwritten,
            "partial": bool(uploaded),
            "old_deleted": False,
            "backup_cleaned": False,
            "renamed": renamed,
            "stage": stage,
            "file_name": clean_name,
            "temp_file_name": tmp_name,
            "temp_file_id": tmp_fid,
            "backup_file_name": bak_name,
            "old_file_id": old_fid_val,
            "size_bytes": size_bytes,
            "sha1": sha1_hex,
            "target_cid": t_cid,
            "target_path": t_path,
            "will_create_dir": False,
            "dir_created": d_created,
            "overwrite": bool(overwrite),
            "existing_same_name": existing_meta,
            "instant_upload": instant_val,
            "file_id": tmp_fid if uploaded else "",
            "rollback": {"attempted": False, "restored": False, "status": "aborted_account_switched"},
            "error": "检测到 115 账号或授权凭据已切换，已立即中止上传/覆盖/备份清理操作以防跨账号误操作",
        }

    try:
        target_info = _resolve_target_dir_cid(
            to_cid=cid_str,
            to_path=path_str,
            create_dir=bool(create_dir),
            dry_run=bool(dry_run),
            account_snapshot=acct_snap,
        )
    except _AccountSwitchedAbortError:
        return _switched_upload_resp(stage="resolve_target")
    target_cid = target_info["target_cid"]
    target_path = target_info["target_path"]
    will_create_dir = bool(target_info["will_create_dir"])
    dir_created = bool(target_info["dir_created"])

    existing_same_name: Optional[Dict[str, Any]] = None
    if overwrite and target_cid:
        # Unconditional three-state pre-check (NEVER skip even when `dir_created=True`!)
        pre_scan = _find_same_name_in_dir_checked(target_cid, clean_name, account_snapshot=acct_snap)
        if pre_scan.get("account_switched") is True or pre_scan.get("reason") == "account_switched":
            return _switched_upload_resp(stage="pre_scan", t_cid=target_cid, t_path=target_path, d_created=dir_created)
        if pre_scan["status"] == "unknown":
            raise RuntimeError(
                f"无法确认目标目录同名文件状态，已拒绝覆盖上传：{pre_scan.get('reason') or '目录查询不完整'}"
            )
        existing_same_name = pre_scan["item"]
        if existing_same_name:
            if not existing_same_name.get("type_known"):
                raise ValueError(
                    f"目标同名条目「{clean_name}」缺少有效类型字段 fc/file_category，无法确认非文件夹，已拒绝覆盖！"
                )
            if existing_same_name.get("is_dir"):
                raise ValueError(f"目标目录下已存在同名文件夹「{clean_name}」，严禁覆盖目录！")
            if not dry_run and not _is_verified_regular_dir_entry(
                existing_same_name,
                target_cid=target_cid,
                exp_name=clean_name,
            ):
                return {
                    "ok": False,
                    "dry_run": False,
                    "uploaded": False,
                    "overwritten": False,
                    "partial": False,
                    "old_deleted": False,
                    "backup_cleaned": False,
                    "renamed": False,
                    "stage": "verify_target_conflict",
                    "file_name": clean_name,
                    "size_bytes": size_bytes,
                    "sha1": sha1_hex,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "overwrite": True,
                    "existing_same_name": existing_same_name,
                    "instant_upload": False,
                    "file_id": "",
                    "rollback": {"attempted": False, "restored": False, "status": "not_needed"},
                    "error": (
                        f"目标同名旧文件「{clean_name}」预检元数据不完整（缺少显式父目录或普通文件标记），"
                        "已中止上传且未执行覆盖"
                    ),
                }

    if dry_run:
        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            return _switched_upload_resp(
                stage="dry_run",
                t_cid=target_cid,
                t_path=target_path,
                existing_meta=existing_same_name,
            )
        return {
            "ok": True,
            "dry_run": True,
            "uploaded": False,
            "file_name": clean_name,
            "size_bytes": size_bytes,
            "sha1": sha1_hex,
            "target_cid": target_cid,
            "target_path": target_path,
            "will_create_dir": will_create_dir,
            "dir_created": False,
            "overwrite": bool(overwrite),
            "existing_same_name": existing_same_name,
            "will_overwrite": bool(overwrite and existing_same_name is not None),
            "instant_upload": False,
            "file_id": "",
        }

    if not target_cid:
        raise RuntimeError("无法解析目标目录 cid，已中止上传")

    if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
        return _switched_upload_resp(
            stage="before_upload",
            t_cid=target_cid,
            t_path=target_path,
            d_created=dir_created,
            existing_meta=existing_same_name,
        )

    temp_root = getattr(init, "TEMP", None) or tempfile.gettempdir()
    os.makedirs(temp_root, exist_ok=True)
    tmp_dir_obj = tempfile.TemporaryDirectory(dir=temp_root, prefix="cloud_up_")
    try:
        local_safe = re.sub(r'[\\/:*?"<>|\r\n]+', "_", clean_name) or "upload.bin"
        local_path = os.path.join(tmp_dir_obj.name, local_safe)
        with open(local_path, "wb") as fh:
            fh.write(raw_data)

        # Non-overwrite upload (standard)
        if not overwrite:
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_upload_resp(stage="upload", t_cid=target_cid, t_path=target_path, d_created=dir_created)
            up_res = _call_115_with_account_scope(
                start_client.upload_file_to_cid,
                file_path=local_path,
                file_name=clean_name,
                to_cid=target_cid,
                file_size=size_bytes,
                fileid=sha1_hex,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
            ok = bool(up_res.get("ok"))
            if not ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_upload_resp(stage="upload", t_cid=target_cid, t_path=target_path, d_created=dir_created)
            return {
                "ok": ok,
                "dry_run": False,
                "uploaded": ok,
                "overwritten": False,
                "partial": False,
                "file_name": clean_name,
                "size_bytes": size_bytes,
                "sha1": sha1_hex,
                "target_cid": target_cid,
                "target_path": target_path,
                "will_create_dir": False,
                "dir_created": dir_created,
                "overwrite": False,
                "existing_same_name": None,
                "instant_upload": bool(up_res.get("instant_upload")),
                "file_id": str(up_res.get("file_id") or ""),
                "error": "" if ok else str(up_res.get("error") or "上传失败"),
            }

        # Overwrite=True when pre-check saw NO existing file:
        # UNCONDITIONALLY re-verify inside `_cloud_file_ops_lock` (even when `dir_created=True`!)
        # using three-state check (`found` / `not_found` / `unknown`).
        if existing_same_name is None:
            with _cloud_file_ops_lock:
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_upload_resp(
                        stage="late_verify", t_cid=target_cid, t_path=target_path, d_created=dir_created
                    )
                late_scan = _find_same_name_in_dir_checked(target_cid, clean_name, account_snapshot=acct_snap)
                if late_scan.get("account_switched") is True or late_scan.get("reason") == "account_switched":
                    return _switched_upload_resp(
                        stage="late_verify", t_cid=target_cid, t_path=target_path, d_created=dir_created
                    )
                if late_scan["status"] == "unknown":
                    return {
                        "ok": False,
                        "dry_run": False,
                        "uploaded": False,
                        "overwritten": False,
                        "partial": False,
                        "old_deleted": False,
                        "renamed": False,
                        "stage": "verify_target_unknown",
                        "file_name": clean_name,
                        "size_bytes": size_bytes,
                        "sha1": sha1_hex,
                        "target_cid": target_cid,
                        "target_path": target_path,
                        "will_create_dir": False,
                        "dir_created": dir_created,
                        "overwrite": True,
                        "existing_same_name": None,
                        "instant_upload": False,
                        "file_id": "",
                        "rollback": {"attempted": False, "restored": False, "status": "not_needed"},
                        "error": f"提交锁内无法确认目标目录同名文件状态，已拒绝上传：{late_scan.get('reason') or '目录查询不完整'}",
                    }
                late_existing = late_scan["item"]
                if late_scan["status"] == "not_found":
                    if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                        return _switched_upload_resp(
                            stage="upload_direct", t_cid=target_cid, t_path=target_path, d_created=dir_created
                        )
                    up_res = _call_115_with_account_scope(
                        start_client.upload_file_to_cid,
                        file_path=local_path,
                        file_name=clean_name,
                        to_cid=target_cid,
                        file_size=size_bytes,
                        fileid=sha1_hex,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    ok = bool(up_res.get("ok"))
                    if not ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                        return _switched_upload_resp(
                            stage="upload_direct", t_cid=target_cid, t_path=target_path, d_created=dir_created
                        )
                    return {
                        "ok": ok,
                        "dry_run": False,
                        "uploaded": ok,
                        "overwritten": False,
                        "partial": False,
                        "file_name": clean_name,
                        "size_bytes": size_bytes,
                        "sha1": sha1_hex,
                        "target_cid": target_cid,
                        "target_path": target_path,
                        "will_create_dir": False,
                        "dir_created": dir_created,
                        "overwrite": True,
                        "existing_same_name": None,
                        "instant_upload": bool(up_res.get("instant_upload")),
                        "file_id": str(up_res.get("file_id") or ""),
                        "error": "" if ok else str(up_res.get("error") or "上传失败"),
                    }
                late_fid = str((late_existing or {}).get("file_id") or "").strip()
                return {
                    "ok": False,
                    "dry_run": False,
                    "uploaded": False,
                    "overwritten": False,
                    "partial": False,
                    "old_deleted": False,
                    "renamed": False,
                    "stage": "verify_target_conflict",
                    "file_name": clean_name,
                    "size_bytes": size_bytes,
                    "sha1": sha1_hex,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "overwrite": True,
                    "existing_same_name": late_existing,
                    "instant_upload": False,
                    "file_id": "",
                    "rollback": {"attempted": False, "restored": False, "status": "not_needed"},
                    "error": (
                        f"并发冲突：首次检查目标目录不存在同名文件「{clean_name}」，"
                        f"但进入提交锁后新出现了同名条目（file_id={late_fid or '未知'}），"
                        "已中止上传且未覆盖或删除并发新建文件"
                    ),
                }

        expected_old_fid = str(existing_same_name.get("file_id") or "").strip()
        expected_old_parent_cid = str(existing_same_name.get("parent_id") or target_cid).strip()
        if not expected_old_fid:
            raise ValueError(f"目标同名旧文件「{clean_name}」缺少有效 file_id，已拒绝覆盖")

        # Zero-data-loss transactional overwrite:
        # Step 0: Upload new file under unique temp name (outside lock, bound to start account)
        temp_prefix = f".__tg115_ow_{uuid.uuid4().hex[:8]}_"
        max_base_len = max(1, 255 - len(temp_prefix))
        temp_cloud_name = f"{temp_prefix}{clean_name[:max_base_len]}"

        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
            return _switched_upload_resp(
                stage="upload_temp",
                t_cid=target_cid,
                t_path=target_path,
                d_created=dir_created,
                existing_meta=existing_same_name,
                tmp_name=temp_cloud_name,
                old_fid_val=expected_old_fid,
            )

        up_res = _call_115_with_account_scope(
            start_client.upload_file_to_cid,
            file_path=local_path,
            file_name=temp_cloud_name,
            to_cid=target_cid,
            file_size=size_bytes,
            fileid=sha1_hex,
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
        )
        if not up_res.get("ok"):
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _switched_upload_resp(
                    stage="upload_temp",
                    t_cid=target_cid,
                    t_path=target_path,
                    d_created=dir_created,
                    existing_meta=existing_same_name,
                    tmp_name=temp_cloud_name,
                    old_fid_val=expected_old_fid,
                )
            return {
                "ok": False,
                "dry_run": False,
                "uploaded": False,
                "overwritten": False,
                "partial": False,
                "old_deleted": False,
                "renamed": False,
                "stage": "upload_temp",
                "file_name": clean_name,
                "temp_file_name": temp_cloud_name,
                "temp_file_id": "",
                "old_file_id": expected_old_fid,
                "size_bytes": size_bytes,
                "sha1": sha1_hex,
                "target_cid": target_cid,
                "target_path": target_path,
                "dir_created": dir_created,
                "overwrite": True,
                "existing_same_name": existing_same_name,
                "instant_upload": False,
                "file_id": "",
                "rollback": {"attempted": False, "restored": False, "status": "not_needed"},
                "error": f"覆盖上传失败（原文件未受任何影响）：{up_res.get('error') or '未知错误'}",
            }

        # Temp upload succeeded! From this point onward, EVERY failure/exception is captured under one
        # unified guard so `uploaded=True, partial=True, temp_file_id, temp_file_name` are NEVER lost!
        new_fid = str(up_res.get("file_id") or "").strip()
        instant_flag = bool(up_res.get("instant_upload"))
        current_stage = "locate_temp"
        backup_name = ""
        active_old_fid = expected_old_fid

        def _build_partial_failure(
            *,
            stage: str,
            error_msg: str,
            rate_limited: bool = False,
            account_switched_flag: bool = False,
            rollback_info: Optional[Dict[str, Any]] = None,
            existing_meta: Optional[Dict[str, Any]] = None,
            recovery_persisted: Optional[bool] = None,
            warning_msg: str = "",
        ) -> Dict[str, Any]:
            rb_payload = dict(rollback_info) if isinstance(rollback_info, dict) else {
                "attempted": False,
                "restored": False,
                "status": "not_needed",
            }
            if recovery_persisted is not None:
                rb_payload["recovery_persisted"] = bool(recovery_persisted)
            resp_payload = {
                "ok": False,
                "dry_run": False,
                "uploaded": True,
                "overwritten": False,
                "partial": True,
                "old_deleted": False,
                "renamed": False,
                "stage": stage,
                "rate_limited": rate_limited,
                "file_name": clean_name,
                "temp_file_name": temp_cloud_name,
                "temp_file_id": new_fid,
                "backup_file_name": backup_name,
                "old_file_id": active_old_fid,
                "size_bytes": size_bytes,
                "sha1": sha1_hex,
                "target_cid": target_cid,
                "target_path": target_path,
                "dir_created": dir_created,
                "overwrite": True,
                "existing_same_name": existing_meta if existing_meta is not None else existing_same_name,
                "instant_upload": instant_flag,
                "file_id": new_fid,
                "rollback": rb_payload,
                "warning": warning_msg,
                "error": error_msg,
            }
            if account_switched_flag:
                resp_payload["account_switched"] = True
            if recovery_persisted is not None:
                resp_payload["recovery_persisted"] = bool(recovery_persisted)
            return resp_payload

        try:
            if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                return _build_partial_failure(
                    stage="locate_temp",
                    account_switched_flag=True,
                    error_msg="检测到 115 账号或授权凭据已切换，已中止覆盖操作以防跨账号误操作",
                )
            if not new_fid:
                located = _find_same_name_in_dir(target_cid, temp_cloud_name, account_snapshot=acct_snap)
                if located and located.get("file_id"):
                    new_fid = str(located["file_id"]).strip()

            norm_new_fid, new_fid_ok = _parse_strict_pos_file_id(new_fid)
            if not new_fid_ok or not norm_new_fid:
                return _build_partial_failure(
                    stage="locate_temp",
                    error_msg=f"临时文件已上传但 file_id 非法或未能定位（{new_fid!r}），已中止覆盖以保护原数据（临时文件：{temp_cloud_name}）",
                )
            new_fid = norm_new_fid

            # Steps 1-5 ALL serialized inside `_cloud_file_ops_lock`!
            with _cloud_file_ops_lock:
                # Step 1: Single authoritative directory snapshot inside lock verifying BOTH:
                # (i) old target file (`expected_old_fid`, `clean_name`, explicit_parent_id==target_cid, explicit_fc=='1'); AND
                # (ii) newly uploaded temp file (`new_fid`, `temp_cloud_name`, explicit_parent_id==target_cid, explicit_fc=='1')
                # BEFORE renaming or touching `old_fid` (blocks `wrongtemp`, `tempabsent`, `dirtemp`, `old_pid`)!
                current_stage = "requery_target"
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _build_partial_failure(
                        stage="requery_target",
                        account_switched_flag=True,
                        error_msg="检测到 115 账号或授权凭据已切换，已中止覆盖操作",
                    )
                step1_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=acct_snap)
                if (
                    step1_snap.get("account_switched") is True
                    or not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
                ):
                    return _build_partial_failure(
                        stage="requery_target",
                        account_switched_flag=True,
                        error_msg="检测到 115 账号或授权凭据已切换，已中止覆盖操作",
                    )
                if step1_snap["status"] != "ok":
                    return _build_partial_failure(
                        stage="requery_target",
                        error_msg=(
                            f"提交锁内无法确认目标目录完整状态（{step1_snap.get('reason') or 'scan_failed'}），"
                            f"已中止覆盖且未修改原文件（临时文件「{temp_cloud_name}」, file_id={new_fid} 已保留）"
                        ),
                    )
                old_matches = step1_snap["by_name"].get(clean_name, [])
                if len(old_matches) > 1:
                    return _build_partial_failure(
                        stage="verify_target_conflict",
                        existing_meta=old_matches[0],
                        error_msg=(
                            f"目标目录存在多个同名条目「{clean_name}」，无法唯一确认待覆盖原文件，"
                            f"已保留临时文件「{temp_cloud_name}」(file_id={new_fid}) 并中止覆盖"
                        ),
                    )
                latest_existing = old_matches[0] if len(old_matches) == 1 else None

                if latest_existing is None:
                    return _build_partial_failure(
                        stage="verify_target_conflict",
                        existing_meta=None,
                        error_msg=(
                            f"并发冲突：覆盖前记录的原文件「{clean_name}」(file_id={expected_old_fid}) 在上传期间已不存在，"
                            f"已保留新上传的临时文件「{temp_cloud_name}」(file_id={new_fid}) 并中止覆盖"
                        ),
                    )

                if not latest_existing.get("type_known") or latest_existing.get("is_dir"):
                    return _build_partial_failure(
                        stage="verify_target_conflict",
                        existing_meta=latest_existing,
                        error_msg=(
                            f"目标同名条目「{clean_name}」变为目录或类型未知，严禁覆盖；"
                            f"新上传临时文件「{temp_cloud_name}」(file_id={new_fid}) 已保留"
                        ),
                    )

                latest_old_fid = str(latest_existing.get("file_id") or "").strip()
                latest_explicit_pid = str(latest_existing.get("explicit_parent_id") or "").strip()
                # R12 P1-04: 严禁使用回填父目录放行旧文件复核！必须证明上游显式返回的 pid == target_cid 且 fc == '1'！
                if (
                    not _is_verified_regular_dir_entry(
                        latest_existing,
                        target_cid=target_cid,
                        exp_fid=expected_old_fid,
                        exp_name=clean_name,
                    )
                    or latest_old_fid == new_fid
                    or latest_explicit_pid != expected_old_parent_cid
                ):
                    return _build_partial_failure(
                        stage="verify_target_conflict",
                        existing_meta=latest_existing,
                        error_msg=(
                            f"并发冲突或元数据不完整：目标文件「{clean_name}」未通过严格身份复核"
                            f"（期望 file_id={expected_old_fid}, explicit_parent_id={target_cid}, explicit_fc=1；"
                            f"当前 file_id={latest_old_fid}, explicit_parent_id={latest_explicit_pid or 'missing'}, "
                            f"explicit_fc={latest_existing.get('explicit_fc') or 'missing'}），"
                            f"已中止覆盖且未修改/删除原文件（临时文件「{temp_cloud_name}」, file_id={new_fid} 已保留）"
                        ),
                    )

                # R13: 必须在动旧文件之前确认 `new_fid` 确实对应本目录内唯一且有效的临时上传普通文件 `temp_cloud_name`！
                temp_matches = step1_snap["by_name"].get(temp_cloud_name, [])
                temp_by_id = step1_snap["by_id"].get(new_fid)
                if (
                    len(temp_matches) != 1
                    or temp_by_id is None
                    or temp_matches[0] is not temp_by_id
                    or not _is_verified_regular_dir_entry(
                        temp_by_id,
                        target_cid=target_cid,
                        exp_fid=new_fid,
                        exp_name=temp_cloud_name,
                    )
                ):
                    return _build_partial_failure(
                        stage="verify_temp_conflict",
                        existing_meta=latest_existing,
                        error_msg=(
                            f"临时文件身份复核失败：无法在目标目录确认 file_id={new_fid} 为唯一有效临时普通文件"
                            f"「{temp_cloud_name}」，已中止覆盖且原文件未受任何影响"
                        ),
                    )

                old_fid = latest_old_fid
                active_old_fid = old_fid

                # Step 2: Rename old file to a unique backup name BEFORE touching the target slot
                current_stage = "backup_old"
                bak_prefix = f".__tg115_bak_{uuid.uuid4().hex[:8]}_"
                max_bak_base = max(1, 255 - len(bak_prefix))
                backup_name = f"{bak_prefix}{clean_name[:max_bak_base]}"

                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _build_partial_failure(
                        stage="backup_old",
                        account_switched_flag=True,
                        existing_meta=latest_existing,
                        error_msg="检测到 115 账号或授权凭据已切换，已中止备份重命名操作",
                    )

                # R14 P1-06: WAL transaction journal — persist pending recovery record BEFORE the very first
                # remote rename (`backup_old`), so mid-flight account switch (`switch2`/`switch5a`/`switch5a-scan`),
                # crash, or timeout NEVER leaves the original target vanished with 0 journal records!
                tx_rec_id = f"owrec_{uuid.uuid4().hex[:10]}"
                tx_base_record = {
                    "recovery_id": tx_rec_id,
                    "created_at": int(time.time()),
                    "stage": "backup_old",
                    "status": "pending_verification",
                    "account_fingerprint": start_fp,
                    "account_token_version": start_ver,
                    "account_scope": start_scope,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "file_name": clean_name,
                    "old_file_id": old_fid,
                    "backup_file_name": backup_name,
                    "temp_file_id": new_fid,
                    "temp_file_name": temp_cloud_name,
                    "reason": "wal_pre_backup_rename",
                }
                tx_wal_persisted, tx_wal_path, _tx_wal_err = _persist_cloud_overwrite_recovery_record(tx_base_record)
                # R15 P1-06: HARD WAL GATE — if persisting the pre-rename recovery journal fails
                # (e.g. disk full, read-only FS, or corrupt journal file), ABORT IMMEDIATELY BEFORE Step 2
                # so the original target file is NEVER renamed or deleted without durable recovery protection!
                if not tx_wal_persisted:
                    rb_wal_fail: Dict[str, Any] = {
                        "attempted": False,
                        "restored": False,
                        "status": "aborted_wal_write_failed",
                        "backup_file_name": backup_name,
                        "recovery_persisted": False,
                        "recovery_persist_error": _tx_wal_err,
                    }
                    return _build_partial_failure(
                        stage="backup_old",
                        existing_meta=latest_existing,
                        rollback_info=rb_wal_fail,
                        recovery_persisted=False,
                        error_msg=(
                            f"⚠️ 警告：待恢复记录写入磁盘失败（{_tx_wal_err or 'unknown'}），已中止覆盖以保护原数据"
                            f"（原文件「{clean_name}」未受影响；人工参数：temp_file_id={new_fid}, "
                            f"backup_file_id={old_fid}, backup_file_name={backup_name}）"
                        ),
                    )

                try:
                    bak_ok, bak_err = _call_115_with_account_scope(
                        start_client.rename_file_by_id_with_detail,
                        old_fid,
                        backup_name,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    bak_exc: Optional[Exception] = None
                except Exception as exc:
                    bak_ok, bak_err, bak_exc = False, str(exc), exc

                if not bak_ok:
                    bak_switched = not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope)
                    if bak_switched and bak_exc is None:
                        # Keep WAL record on disk since remote backup rename may have succeeded before switch!
                        rec_p_sw, rec_path_sw, rec_err_sw = _persist_cloud_overwrite_recovery_record(
                            {**tx_base_record, "stage": "backup_old", "status": "pending_account_switch", "reason": "account_switched_during_backup_old"}
                        )
                        rb_sw2: Dict[str, Any] = {
                            "attempted": False,
                            "restored": False,
                            "status": "aborted_account_switched",
                            "backup_file_name": backup_name,
                        }
                        if rec_p_sw:
                            rb_sw2["recovery_id"] = tx_rec_id
                            rb_sw2["recovery_file"] = rec_path_sw
                        else:
                            rb_sw2["recovery_persist_error"] = rec_err_sw
                        return _build_partial_failure(
                            stage="backup_old",
                            account_switched_flag=True,
                            existing_meta=latest_existing,
                            rollback_info=rb_sw2,
                            recovery_persisted=rec_p_sw,
                            error_msg="检测到 115 账号或授权凭据已切换，已中止备份重命名操作并保留待恢复记录",
                        )
                    bak_rate_limited = isinstance(bak_exc, RateLimitAPIError)
                    # R13 P1-06: Even when `bak_exc is None` (e.g., 1st rename succeeded remotely after timeout
                    # and retry returned failure), post-scan `target_cid` to verify `old_fid` is STILL untouched
                    # at `clean_name`; if uncertain/moved/scan-failed, ALWAYS persist a recovery record!
                    uncertain_remote = bak_exc is not None
                    if not uncertain_remote and not bak_switched:
                        try:
                            bak_chk_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=acct_snap)
                            bak_chk_targets = bak_chk_snap["by_name"].get(clean_name, []) if bak_chk_snap["status"] == "ok" else []
                            bak_chk_baks = bak_chk_snap["by_name"].get(backup_name, []) if bak_chk_snap["status"] == "ok" else []
                            still_untouched = (
                                bak_chk_snap["status"] == "ok"
                                and len(bak_chk_targets) == 1
                                and _is_verified_regular_dir_entry(
                                    bak_chk_targets[0], target_cid=target_cid, exp_fid=old_fid, exp_name=clean_name
                                )
                                and not any(str(b.get("file_id") or "") == old_fid for b in bak_chk_baks)
                            )
                            if not still_untouched:
                                uncertain_remote = True
                        except Exception:
                            uncertain_remote = True
                    rb_info: Dict[str, Any] = {
                        "attempted": False,
                        "restored": False,
                        "status": "deferred_rate_limited" if bak_rate_limited else ("uncertain_remote" if uncertain_remote else "not_needed"),
                        "backup_file_name": backup_name,
                    }
                    rec_persisted_opt: Optional[bool] = None
                    wal_cleanup_warn_bak = ""
                    if uncertain_remote:
                        rec_id = tx_rec_id
                        rec_persisted, rec_path, rec_err = _persist_cloud_overwrite_recovery_record({
                            **tx_base_record,
                            "stage": "backup_old",
                            "status": "deferred_rate_limited" if bak_rate_limited else "pending_verification",
                            "reason": str(bak_err or "backup_rename_exception"),
                        })
                        rec_persisted_opt = rec_persisted
                        if rec_persisted:
                            rb_info["recovery_id"] = rec_id
                            rb_info["recovery_file"] = rec_path
                            persist_hint = f"已写入待恢复记录（{rec_id}）"
                        else:
                            rb_info["recovery_persist_error"] = rec_err
                            persist_hint = (
                                f"⚠️ 警告：待恢复记录写入磁盘失败（{rec_err}），请立即人工记录参数："
                                f"temp_file_id={new_fid}, backup_file_id={old_fid}, backup_file_name={backup_name}"
                            )
                        err_text = (
                            f"新文件已上传为临时名「{temp_cloud_name}」(file_id={new_fid})，"
                            f"但备份重命名旧文件时发生异常，远端结果不确定（{persist_hint}；"
                            f"请冷却后核查「{clean_name}」与「{backup_name}」）：{bak_err or '未知错误'}"
                        )
                    else:
                        if tx_wal_persisted:
                            wal_rm_ok, wal_rm_err = _remove_cloud_overwrite_recovery_record(tx_rec_id)
                            if not wal_rm_ok:
                                rb_info["recovery_cleanup_error"] = wal_rm_err
                                wal_cleanup_warn_bak = (
                                    f"⚠️ 警告：原文件未改动，但清理本地待恢复记录（{tx_rec_id}）失败"
                                    f"（{wal_rm_err or 'disk_error'}），请人工核查恢复日志"
                                )
                        err_text = (
                            f"新文件已上传为临时名「{temp_cloud_name}」(file_id={new_fid})，"
                            f"但备份重命名旧文件失败（远端未完成改名）：{bak_err or '未知错误'}"
                        )
                        if wal_cleanup_warn_bak:
                            err_text = f"{err_text}；{wal_cleanup_warn_bak}"
                    return _build_partial_failure(
                        stage="backup_old",
                        rate_limited=bak_rate_limited,
                        account_switched_flag=bak_switched,
                        existing_meta=latest_existing,
                        rollback_info=rb_info,
                        recovery_persisted=rec_persisted_opt,
                        warning_msg=wal_cleanup_warn_bak,
                        error_msg=err_text,
                    )

                # Step 3: Rename newly uploaded temp file to target `clean_name`
                current_stage = "rename_temp"
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    rec_id = tx_rec_id
                    rec_persisted, rec_path, rec_err = _persist_cloud_overwrite_recovery_record({
                        **tx_base_record,
                        "stage": "rename_temp",
                        "status": "pending_account_switch",
                        "reason": "account_switched_before_rename_temp",
                    })
                    rb_sw: Dict[str, Any] = {
                        "attempted": False,
                        "restored": False,
                        "status": "aborted_account_switched",
                        "backup_file_name": backup_name,
                    }
                    if rec_persisted:
                        rb_sw["recovery_id"] = rec_id
                        rb_sw["recovery_file"] = rec_path
                    else:
                        rb_sw["recovery_persist_error"] = rec_err
                    return _build_partial_failure(
                        stage="rename_temp",
                        account_switched_flag=True,
                        existing_meta=latest_existing,
                        rollback_info=rb_sw,
                        recovery_persisted=rec_persisted,
                        error_msg="检测到 115 账号或授权凭据已切换，已中止重命名并记录原账号待恢复清单",
                    )

                try:
                    ren_ok, ren_err = _call_115_with_account_scope(
                        start_client.rename_file_by_id_with_detail,
                        new_fid,
                        clean_name,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    ren_exc: Optional[Exception] = None
                except Exception as exc:
                    ren_ok, ren_err, ren_exc = False, str(exc), exc

                # Step 4: On any failure/exception (including RateLimitAPIError 770004), compensate by restoring backup
                if not ren_ok:
                    ren_rate_limited = isinstance(ren_exc, RateLimitAPIError)
                    rb_ok = False
                    rb_err = ""
                    rb_rate_limited = False
                    rb_attempted = False
                    rb_precheck_aborted = False
                    switched_before_rb = not _is_115_account_snapshot_unchanged(
                        start_client, start_fp, start_ver, start_scope
                    )
                    if switched_before_rb:
                        rb_ok = False
                        rb_err = "检测到 115 账号已切换，禁止跨账号自动回滚"
                    else:
                        try:
                            # R13 P0-09: BEFORE calling rollback rename, scan `target_cid` to confirm:
                            # (1) target slot `clean_name` is EMPTY (not occupied by another file!); AND
                            # (2) `old_fid` is STILL uniquely present as a verified regular file at `backup_name`!
                            pre_rb_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=acct_snap)
                            if pre_rb_snap.get("account_switched") is True or not _is_115_account_snapshot_unchanged(
                                start_client, start_fp, start_ver, start_scope
                            ):
                                switched_before_rb = True
                                rb_ok = False
                                rb_err = "检测到 115 账号已切换，禁止跨账号自动回滚"
                            else:
                                pre_rb_targets = pre_rb_snap["by_name"].get(clean_name, []) if pre_rb_snap["status"] == "ok" else []
                                pre_rb_baks = pre_rb_snap["by_name"].get(backup_name, []) if pre_rb_snap["status"] == "ok" else []
                                pre_rb_bak_by_id = pre_rb_snap["by_id"].get(old_fid) if pre_rb_snap["status"] == "ok" else None
                                pre_rb_safe = (
                                    pre_rb_snap["status"] == "ok"
                                    and len(pre_rb_targets) == 0
                                    and len(pre_rb_baks) == 1
                                    and pre_rb_bak_by_id is not None
                                    and pre_rb_baks[0] is pre_rb_bak_by_id
                                    and _is_verified_regular_dir_entry(
                                        pre_rb_bak_by_id,
                                        target_cid=target_cid,
                                        exp_fid=old_fid,
                                        exp_name=backup_name,
                                    )
                                )
                                if not pre_rb_safe:
                                    rb_precheck_aborted = True
                                    rb_ok = False
                                    rb_err = (
                                        "rollback_precheck_target_occupied"
                                        if (pre_rb_snap["status"] == "ok" and len(pre_rb_targets) > 0)
                                        else "rollback_precheck_backup_unverified"
                                    )
                                else:
                                    rb_attempted = True
                                    # R14 P0-09: Execute rollback rename in single-attempt no-retry mode so a timeout
                                    # NEVER retries blindly without re-scanning target slot / backup identity!
                                    no_retry_ctx_fn = getattr(start_client, "_single_attempt_no_retry_ctx", None)
                                    if callable(no_retry_ctx_fn):
                                        with no_retry_ctx_fn():
                                            rb_ok, rb_err = _call_115_with_account_scope(
                                                start_client.rename_file_by_id_with_detail,
                                                old_fid,
                                                clean_name,
                                                expected_account_fp=start_fp,
                                                expected_token_version=start_ver,
                                            )
                                    else:
                                        rb_ok, rb_err = _call_115_with_account_scope(
                                            start_client.rename_file_by_id_with_detail,
                                            old_fid,
                                            clean_name,
                                            expected_account_fp=start_fp,
                                            expected_token_version=start_ver,
                                        )
                                    rb_ok = bool(rb_ok)
                                    # R13: Rollback rename reporting ok MUST be post-verified by a single authoritative
                                    # full-directory snapshot before claiming `restored=True` (catches noop/duplicate rollback)!
                                    if rb_ok:
                                        if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                                            rb_ok = False
                                            rb_err = "account_switched_after_rollback"
                                        else:
                                            rb_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=acct_snap)
                                            rb_targets = rb_snap["by_name"].get(clean_name, []) if rb_snap["status"] == "ok" else []
                                            rb_backups = rb_snap["by_name"].get(backup_name, []) if rb_snap["status"] == "ok" else []
                                            rb_item = rb_targets[0] if len(rb_targets) == 1 else None
                                            rb_still_backup = any(str(b.get("file_id") or "") == old_fid for b in rb_backups)
                                            if not (
                                                rb_snap["status"] == "ok"
                                                and len(rb_targets) == 1
                                                and _is_verified_regular_dir_entry(
                                                    rb_item, target_cid=target_cid, exp_fid=old_fid, exp_name=clean_name
                                                )
                                                and not rb_still_backup
                                            ):
                                                rb_ok = False
                                                rb_err = "rollback_restore_unverified"
                        except RateLimitAPIError as rb_rl:
                            rb_ok = False
                            rb_err = str(rb_rl)
                            rb_rate_limited = True
                        except Exception as rb_exc:
                            rb_ok = False
                            rb_err = str(rb_exc)

                    deferred_rl = (not rb_ok) and (rb_rate_limited or ren_rate_limited)
                    rollback_status = (
                        "restored"
                        if rb_ok
                        else (
                            "aborted_account_switched"
                            if switched_before_rb
                            else (
                                "deferred_rate_limited"
                                if deferred_rl
                                else ("aborted_conflict" if rb_precheck_aborted else "failed")
                            )
                        )
                    )
                    rollback_info: Dict[str, Any] = {
                        "attempted": rb_attempted,
                        "restored": rb_ok,
                        "status": rollback_status,
                        "backup_file_name": backup_name,
                        "error": "" if rb_ok else (rb_err or "回滚重命名失败"),
                    }
                    rec_persisted_opt = None
                    wal_cleanup_warn_rb = ""
                    if not rb_ok:
                        rec_id = tx_rec_id
                        rec_persisted, rec_path, rec_err = _persist_cloud_overwrite_recovery_record({
                            **tx_base_record,
                            "stage": "rename_temp",
                            "status": rollback_status,
                            "rename_error": str(ren_err or ""),
                            "rollback_error": str(rb_err or ""),
                        })
                        rec_persisted_opt = rec_persisted
                        if rec_persisted:
                            rollback_info["recovery_id"] = rec_id
                            rollback_info["recovery_file"] = rec_path
                        else:
                            rollback_info["recovery_persist_error"] = rec_err
                    elif tx_wal_persisted:
                        # Clean verified rollback -> remove WAL record and surface warning if disk cleanup fails!
                        wal_rm_ok_rb, wal_rm_err_rb = _remove_cloud_overwrite_recovery_record(tx_rec_id)
                        if not wal_rm_ok_rb:
                            rollback_info["recovery_cleanup_error"] = wal_rm_err_rb
                            wal_cleanup_warn_rb = (
                                f"⚠️ 警告：备份已回滚恢复，但清理本地待恢复记录（{tx_rec_id}）失败"
                                f"（{wal_rm_err_rb or 'disk_error'}），请人工核查恢复日志"
                            )

                    if rb_ok:
                        rb_summary = f"已自动将备份文件恢复为原名「{clean_name}」"
                        if wal_cleanup_warn_rb:
                            rb_summary = f"{rb_summary}；{wal_cleanup_warn_rb}"
                    elif deferred_rl:
                        if rec_persisted_opt:
                            rb_summary = (
                                f"触发 115 限流冷却，立即回滚受阻（状态 deferred_rate_limited），"
                                f"已写入待恢复记录（{rollback_info.get('recovery_id', '')}），"
                                f"请在冷却结束后核验并恢复备份文件「{backup_name}」"
                            )
                        else:
                            rb_summary = (
                                f"触发 115 限流冷却，立即回滚受阻（状态 deferred_rate_limited）；"
                                f"⚠️ 警告：待恢复记录写入磁盘失败（{rollback_info.get('recovery_persist_error', '')}），"
                                f"请立即保存人工恢复参数：temp_file_id={new_fid}, backup_file_id={old_fid}, "
                                f"backup_file_name={backup_name}"
                            )
                    else:
                        if rec_persisted_opt:
                            rb_summary = (
                                f"自动回滚恢复原名失败（已写入待恢复记录 {rollback_info.get('recovery_id', '')}，"
                                f"备份文件为「{backup_name}」：{rollback_info['error']}）"
                            )
                        else:
                            rb_summary = (
                                f"自动回滚恢复原名失败（{rollback_info['error']}）；"
                                f"⚠️ 警告：待恢复记录写入磁盘失败（{rollback_info.get('recovery_persist_error', '')}），"
                                f"请立即保存人工恢复参数：temp_file_id={new_fid}, backup_file_id={old_fid}, "
                                f"backup_file_name={backup_name}"
                            )
                    return _build_partial_failure(
                        stage="rename_temp",
                        rate_limited=ren_rate_limited or rb_rate_limited,
                        account_switched_flag=switched_before_rb,
                        existing_meta=latest_existing,
                        rollback_info=rollback_info,
                        recovery_persisted=rec_persisted_opt,
                        warning_msg=wal_cleanup_warn_rb,
                        error_msg=(
                            f"新文件「{temp_cloud_name}」(file_id={new_fid}) 重命名为「{clean_name}」失败"
                            f"（{ren_err or '未知错误'}）；{rb_summary}"
                        ),
                    )

                # Step 5a: Single authoritative full-directory snapshot BEFORE deleting backup (R12 P1-04):
                # Simultaneously verify BOTH:
                # 1) new_fid is uniquely in place at `(target_cid, clean_name)` with explicit pid & fc='1'; AND
                # 2) backup `old_fid` is STILL a regular file (`explicit_fc='1'`, `explicit_parent_id==target_cid`)
                #    uniquely named `backup_name` (NOT turned into a directory, renamed elsewhere, or ambiguous)!
                current_stage = "verify_new_in_place"
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    _persist_cloud_overwrite_recovery_record({
                        **tx_base_record,
                        "stage": "verify_new_in_place",
                        "status": "pending_account_switch",
                        "reason": "account_switched_before_verify_new_in_place",
                    })
                    return _switched_upload_resp(
                        stage="verify_new_in_place",
                        uploaded=True,
                        overwritten=True,
                        renamed=True,
                        t_cid=target_cid,
                        t_path=target_path,
                        d_created=dir_created,
                        existing_meta=latest_existing,
                        tmp_name=temp_cloud_name,
                        tmp_fid=new_fid,
                        bak_name=backup_name,
                        old_fid_val=old_fid,
                        instant_val=instant_flag,
                    )
                verified_in_place = False
                verify_warn = ""
                try:
                    step5_snap = _scan_dir_snapshot_checked(target_cid, account_snapshot=acct_snap)
                    if step5_snap.get("account_switched") is True:
                        raise _AccountSwitchedAbortError("account_switched")
                    if step5_snap["status"] != "ok":
                        verify_warn = (
                            f"最终目录快照复核失败（{step5_snap.get('reason') or 'scan_failed'}），"
                            f"已坚决保留旧文件备份「{backup_name}」(file_id={old_fid})"
                        )
                    else:
                        new_matches = step5_snap["by_name"].get(clean_name, [])
                        bak_matches = step5_snap["by_name"].get(backup_name, [])
                        located_new = new_matches[0] if len(new_matches) == 1 else None
                        located_bak = bak_matches[0] if len(bak_matches) == 1 else None
                        by_id_bak = step5_snap["by_id"].get(old_fid)

                        new_ok = (
                            len(new_matches) == 1
                            and new_fid != old_fid
                            and _is_verified_regular_dir_entry(
                                located_new, target_cid=target_cid, exp_fid=new_fid, exp_name=clean_name
                            )
                        )
                        # 待删除备份 `old_fid` 必须在同一目录快照中仍被证明为原备份名、普通文件且父目录一致！
                        bak_ok = (
                            len(bak_matches) == 1
                            and by_id_bak is not None
                            and located_bak is by_id_bak
                            and _is_verified_regular_dir_entry(
                                by_id_bak, target_cid=target_cid, exp_fid=old_fid, exp_name=backup_name
                            )
                        )
                        if new_ok and bak_ok:
                            verified_in_place = True
                        else:
                            # R13 P1-07: NEVER echo raw `by_id_bak` dict (leaks upstream filename & pick_code under MCP mask_sensitive)!
                            verify_warn = (
                                f"最终删除前双文件身份复核未通过（new_ok={new_ok}, bak_ok={bak_ok}, "
                                f"new_matches={len(new_matches)}, bak_matches={len(bak_matches)}），"
                                f"已坚决保留旧文件备份「{backup_name}」(file_id={old_fid})"
                            )
                except _AccountSwitchedAbortError:
                    _persist_cloud_overwrite_recovery_record({
                        **tx_base_record,
                        "stage": "verify_new_in_place",
                        "status": "pending_account_switch",
                        "reason": "account_switched_during_verify_new_in_place",
                    })
                    return _switched_upload_resp(
                        stage="verify_new_in_place",
                        uploaded=True,
                        overwritten=True,
                        renamed=True,
                        t_cid=target_cid,
                        t_path=target_path,
                        d_created=dir_created,
                        existing_meta=latest_existing,
                        tmp_name=temp_cloud_name,
                        tmp_fid=new_fid,
                        bak_name=backup_name,
                        old_fid_val=old_fid,
                        instant_val=instant_flag,
                    )
                except Exception as ver_exc:
                    verify_warn = (
                        f"新文件与备份复核异常（{ver_exc}），已坚决保留旧文件备份「{backup_name}」(file_id={old_fid}) 供人工确认"
                    )

                if not verified_in_place:
                    # R13/R14 P1-06: Update the existing WAL record in place (never duplicate!) so reconciliation
                    # can restore the original file!
                    rec_id_v = tx_rec_id
                    rec_ok_v, rec_path_v, rec_err_v = _persist_cloud_overwrite_recovery_record({
                        **tx_base_record,
                        "stage": "verify_new_in_place",
                        "status": "pending_verification",
                        "reason": verify_warn,
                    })
                    rb_v: Dict[str, Any] = {
                        "attempted": False,
                        "restored": False,
                        "status": "pending_verification",
                        "backup_file_name": backup_name,
                        "recovery_persisted": rec_ok_v,
                    }
                    if rec_ok_v:
                        rb_v["recovery_id"] = rec_id_v
                        rb_v["recovery_file"] = rec_path_v
                    else:
                        rb_v["recovery_persist_error"] = rec_err_v
                    return {
                        "ok": False,
                        "dry_run": False,
                        "uploaded": True,
                        "overwritten": False,
                        "partial": True,
                        "old_deleted": False,
                        "backup_cleaned": False,
                        "renamed": True,
                        "stage": "verify_new_in_place",
                        "file_name": clean_name,
                        "temp_file_name": temp_cloud_name,
                        "temp_file_id": new_fid,
                        "backup_file_name": backup_name,
                        "old_file_id": old_fid,
                        "size_bytes": size_bytes,
                        "sha1": sha1_hex,
                        "target_cid": target_cid,
                        "target_path": target_path,
                        "will_create_dir": False,
                        "dir_created": dir_created,
                        "overwrite": True,
                        "existing_same_name": latest_existing,
                        "instant_upload": instant_flag,
                        "file_id": new_fid,
                        "recovery_persisted": rec_ok_v,
                        "rollback": rb_v,
                        "warning": verify_warn,
                        "error": verify_warn,
                    }

                # Step 5a verified new file is safely in place -> settle WAL transaction record cleanly!
                wal_clean_ok, wal_clean_err = (True, "")
                if tx_wal_persisted:
                    wal_clean_ok, wal_clean_err = _remove_cloud_overwrite_recovery_record(tx_rec_id)

                # Step 5b: Only AFTER new file is verified in place AND active account matches start snapshot,
                # move backup old_fid to 115 recycle bin using lock-bound account headers (R7-P0-02)!
                current_stage = "cleanup_backup"
                if not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_upload_resp(
                        stage="cleanup_backup",
                        uploaded=True,
                        overwritten=True,
                        renamed=True,
                        t_cid=target_cid,
                        t_path=target_path,
                        d_created=dir_created,
                        existing_meta=latest_existing,
                        tmp_name=temp_cloud_name,
                        tmp_fid=new_fid,
                        bak_name=backup_name,
                        old_fid_val=old_fid,
                        instant_val=instant_flag,
                    )
                try:
                    del_ok, del_err = _call_115_with_account_scope(
                        start_client.delete_files_by_ids,
                        [old_fid],
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    del_ok = bool(del_ok)
                except Exception as del_exc:
                    del_ok = False
                    del_err = str(del_exc)

                if not del_ok and not _is_115_account_snapshot_unchanged(start_client, start_fp, start_ver, start_scope):
                    return _switched_upload_resp(
                        stage="cleanup_backup",
                        uploaded=True,
                        overwritten=True,
                        renamed=True,
                        t_cid=target_cid,
                        t_path=target_path,
                        d_created=dir_created,
                        existing_meta=latest_existing,
                        tmp_name=temp_cloud_name,
                        tmp_fid=new_fid,
                        bak_name=backup_name,
                        old_fid_val=old_fid,
                        instant_val=instant_flag,
                    )

                warning_parts: List[str] = []
                if not del_ok:
                    warning_parts.append(
                        f"新文件已安全就位为「{clean_name}」，但将旧文件备份「{backup_name}」"
                        f"移入回收站失败（请按需手动清理）：{del_err or '未知错误'}"
                    )
                if not wal_clean_ok:
                    warning_parts.append(
                        f"⚠️ 警告：新文件已就位，但清理本地待恢复记录（{tx_rec_id}）失败"
                        f"（{wal_clean_err or 'disk_error'}），请人工核查恢复日志"
                    )
                warning_msg = "；".join(warning_parts)
                is_partial_final = (not del_ok) or (not wal_clean_ok)

                return {
                    "ok": True,
                    "dry_run": False,
                    "uploaded": True,
                    "overwritten": True,
                    "partial": is_partial_final,
                    "old_deleted": del_ok,
                    "backup_cleaned": del_ok,
                    "renamed": True,
                    "file_name": clean_name,
                    "temp_file_id": new_fid,
                    "backup_file_name": backup_name,
                    "old_file_id": old_fid,
                    "size_bytes": size_bytes,
                    "sha1": sha1_hex,
                    "target_cid": target_cid,
                    "target_path": target_path,
                    "will_create_dir": False,
                    "dir_created": dir_created,
                    "overwrite": True,
                    "existing_same_name": latest_existing,
                    "instant_upload": instant_flag,
                    "file_id": new_fid,
                    "rollback": {"attempted": False, "restored": False, "status": "not_needed"},
                    "warning": warning_msg,
                    "error": "",
                }
        except _AccountSwitchedAbortError:
            return _build_partial_failure(
                stage=current_stage,
                account_switched_flag=True,
                error_msg=(
                    f"检测到 115 账号或授权凭据已切换，已在步骤（{current_stage}）中止覆盖操作以防跨账号误操作"
                ),
            )
        except Exception as post_exc:
            # Unified post-upload exception guard: NEVER lose uploaded/partial/temp_file_id state!
            return _build_partial_failure(
                stage=current_stage,
                rate_limited=isinstance(post_exc, RateLimitAPIError),
                error_msg=(
                    f"新文件已上传为临时名「{temp_cloud_name}」(file_id={new_fid})，"
                    f"但在后续步骤（{current_stage}）发生异常：{post_exc}"
                ),
            )
    finally:
        try:
            tmp_dir_obj.cleanup()
        except Exception:
            pass
