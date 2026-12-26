# -*- coding: utf-8 -*-
"""Shared business service layer backing both the Web UI and external REST API."""

import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

import init
from app.core.batch_task_manager import (
    delete_batch_task_group,
    get_batch_task_group_info,
    get_batch_task_items,
    get_group_actual_path,
    get_group_display_name,
    summarize_group_items,
)
from app.core.batch_task_retry import retry_batch_group_now
from app.core.open_115 import RateLimitAPIError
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
    RETRY_CAP_OPTIONS_HOURS,
    build_auto_retry_guide_text,
    build_retry_wait_chain_str,
    format_retry_cap_label,
    format_wait_duration,
    get_retry_max_wait_hours,
    is_auto_retry_enabled,
    set_auto_retry_enabled,
    set_retry_max_wait_hours,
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

_cache_lock = threading.RLock()
_setup_lock = threading.Lock()
_status_115_cache: Optional[Dict] = None
_cloud_page_cache: Dict[int, Dict] = {}


def invalidate_status_cache() -> None:
    global _status_115_cache
    with _cache_lock:
        _status_115_cache = None


def invalidate_cloud_tasks_cache(page: Optional[int] = None) -> None:
    with _cache_lock:
        if page is None:
            _cloud_page_cache.clear()
        else:
            _cloud_page_cache.pop(int(page), None)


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

    payload = {
        "version": BOT_VERSION,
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


def submit_download_payload(
    *,
    links: Optional[List[str]] = None,
    raw_text: Optional[str] = None,
    save_path: Optional[str] = None,
    custom_folder_name: Optional[str] = None,
    notify_tg: Optional[bool] = None,
    remember_path: bool = True,
    force_subfolder: bool = False,
) -> Dict:
    if init.openapi_115 is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")

    normalized_links = _normalize_links_for_submit(links, raw_text)
    if not normalized_links:
        raise ValueError("未检测到有效的磁力 / 种子 / ed2k / 迅雷下载链接")

    uid = get_effective_user_id()
    target_path = (save_path or "").strip() or (get_default_save_path(uid) or "")
    if not target_path:
        raise ValueError("未指定保存路径，且系统尚未配置默认下载目录")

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
    effective_force_subfolder = bool(force_subfolder and folder)
    if effective_force_subfolder:
        download_executor.submit(
            download_tasks_batch,
            normalized_links,
            target_path,
            uid,
            folder,
            None,
            effective_notify_tg,
            tracker_id,
            force_subfolder=True,
        )
    else:
        download_executor.submit(
            download_tasks_batch,
            normalized_links,
            target_path,
            uid,
            folder,
            None,
            effective_notify_tg,
            tracker_id,
        )

    will_use_subfolder = bool(folder and (len(normalized_links) > 1 or effective_force_subfolder))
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


def list_unified_tasks_payload(filter_key: str = "all", limit: int = 100) -> Dict:
    fk = _norm_queue_filter(filter_key)
    mem_tasks = list_queue_tasks(limit=30)
    mem_running = [t for t in mem_tasks if t.get("status") == "running"]
    running_gids = {t.get("batch_group_id") for t in mem_running if t.get("batch_group_id")}
    mem_unlinked_finished = [
        t for t in mem_tasks if t.get("status") != "running" and not t.get("batch_group_id")
    ]
    groups = [g for g in _load_queue_groups(limit=limit) if g["group_id"] not in running_gids]

    entries: List[Dict] = []
    for t in mem_running:
        entries.append({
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
            "created_at": int(t.get("started_at") or time.time()),
            "created_text": _fmt_ts(int(t.get("started_at") or time.time())),
            "next_retry_at": None,
            "next_retry_text": None,
        })

    for g in groups:
        cat = g["category"]
        next_at = g.get("next_at")
        now_ts = int(time.time())
        next_text = None
        if cat == "retry":
            if not is_auto_retry_enabled():
                next_text = "自动重试已关闭"
            elif next_at and next_at > now_ts:
                next_text = f"{format_wait_duration(next_at - now_ts)}后 ({_fmt_ts(next_at)})"
            else:
                next_text = "即将执行"
        entries.append({
            "kind": "group",
            "id": g["group_id"],
            "batch_group_id": g["group_id"],
            "category": cat,
            "priority": {"run": 0, "retry": 1}.get(cat, 2),
            "title": g["display_name"],
            "stage": {"run": "进行中", "retry": "待重试", "done": "全部完成", "fail": "已失败"}[cat],
            "success": g["s"],
            "failed": g["f"],
            "dead": g["d"],
            "pending": g["p"],
            "total": g["total"],
            "attempt": g["attempt"],
            "save_path": "",
            "created_at": g.get("created_at"),
            "created_text": _fmt_ts(g.get("created_at")),
            "next_retry_at": next_at,
            "next_retry_text": next_text,
        })

    for t in mem_unlinked_finished:
        cat = "done" if t.get("status") == "completed" else "fail"
        entries.append({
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
            "created_at": int(t.get("started_at") or time.time()),
            "created_text": _fmt_ts(int(t.get("started_at") or time.time())),
            "next_retry_at": None,
            "next_retry_text": None,
        })

    entries.sort(key=lambda e: e["priority"])
    counts = {k: sum(1 for e in entries if e["category"] == k) for k in ("run", "retry", "done", "fail")}
    counts["all"] = len(entries)
    visible = [e for e in entries if fk == "all" or e["category"] == fk]

    return {
        "filter": fk,
        "counts": counts,
        "auto_retry_enabled": is_auto_retry_enabled(),
        "retry_max_wait_hours": get_retry_max_wait_hours(),
        "retry_max_wait_label": format_retry_cap_label(),
        "tasks": visible[:limit],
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

    mode = "failed" if mode == "failed" else "all"
    filtered = [it for it in items if it.get("status") in ("failed", "dead", "pending")] if mode == "failed" else items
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
        "category": summary["category"],
        "save_path": full_path,
        "created_at": group_info.get("created_at"),
        "created_text": _fmt_ts(group_info.get("created_at")),
        "attempt": summary["attempt"],
        "summary": {
            "success": summary["success"],
            "failed": summary["failed"],
            "dead": summary["dead"],
            "pending": summary["pending"],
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


def clear_groups_payload(category: str) -> Dict:
    if category not in ("done", "fail"):
        raise ValueError("category 必须为 done 或 fail")
    removed = clear_queue_groups(category)
    return {"ok": True, "category": category, "removed": removed}


def get_cloud_tasks_payload(page: int = 1, force: bool = False) -> Dict:
    page = max(1, int(page or 1))
    if not force:
        with _cache_lock:
            cached = _cloud_page_cache.get(page)
            if cached is not None:
                res = dict(cached)
                res["cached"] = True
                return res

    now_ts = int(time.time())
    now_text = datetime.fromtimestamp(now_ts, tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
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

    if tasks is None:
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
            "error": "无法获取 115 云端离线任务，请检查 115 授权状态",
        }
    items = []
    for t in tasks:
        st = t.get("status")
        pct = int(t.get("percentDone") or 0)
        if st == 2 or pct == 100:
            st_label = "已完成"
        elif st == -1:
            st_label = "失败"
        elif st == 1:
            st_label = f"下载中 {pct}%"
        else:
            st_label = "等待中"
        items.append({
            "info_hash": t.get("info_hash") or "",
            "name": str(t.get("name") or "未命名任务"),
            "status": st,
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
        _cloud_page_cache[page] = dict(payload)
    return payload


def delete_cloud_task_payload(info_hash: str, delete_source: bool = False) -> Dict:
    if init.openapi_115 is None:
        raise RuntimeError("115 客户端尚未初始化")
    ok = bool(init.openapi_115.del_faild_offline_task(info_hash, delete_source))
    if ok:
        invalidate_cloud_tasks_cache()
    return {"ok": ok, "info_hash": info_hash, "delete_source": delete_source}


def batch_delete_cloud_tasks_payload(info_hashes: List[str], delete_source: bool = False) -> Dict:
    if init.openapi_115 is None:
        raise RuntimeError("115 客户端尚未初始化")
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
    rate_limited = False
    rate_limit_error = None
    for idx, ih in enumerate(unique_hashes):
        try:
            ok = bool(init.openapi_115.del_faild_offline_task(ih, bool(delete_source)))
            if ok:
                deleted += 1
            else:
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
    if deleted > 0:
        invalidate_cloud_tasks_cache()
    return {
        "ok": deleted > 0,
        "rate_limited": rate_limited,
        "error": rate_limit_error,
        "total": len(unique_hashes),
        "deleted": deleted,
        "failed": failed,
        "delete_source": bool(delete_source),
    }


def clear_cloud_tasks_payload(flag: int) -> Dict:
    if isinstance(flag, bool) or flag not in (0, 1, 2):
        raise ValueError("flag 必须为 0(已完成任务记录)、1(全部任务记录) 或 2(失败任务)，禁止通过清空接口删除源文件")
    if init.openapi_115 is None:
        raise RuntimeError("115 客户端尚未初始化")
    ok = bool(init.openapi_115.clear_cloud_task(flag))
    if ok:
        invalidate_cloud_tasks_cache()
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
    notify_tg_on_web_download: Optional[bool] = None,
    default_save_path: Optional[str] = None,
) -> Dict:
    guide_html: Optional[str] = None
    prev_auto_retry = is_auto_retry_enabled()

    if auto_retry_enabled is not None:
        new_flag = set_auto_retry_enabled(bool(auto_retry_enabled))
        if new_flag and not prev_auto_retry:
            guide_html = build_auto_retry_guide_text()

    if retry_max_wait_hours is not None:
        set_retry_max_wait_hours(retry_max_wait_hours)

    if notify_tg_on_web_download is not None:
        set_notify_tg_on_web_download(bool(notify_tg_on_web_download))

    if default_save_path is not None:
        uid = get_effective_user_id()
        cleaned = default_save_path.strip()
        if cleaned:
            remember_user_last_save_path(uid, cleaned)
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


def iter_redacted_log_chunks(log_path: str, chunk_bytes: int = 65536):
    """Stream log file in bounded chunks with every line forced through `redact_log_secrets()`."""
    from app.web.mcp import redact_log_secrets

    buf: List[str] = []
    buf_len = 0
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            redacted = redact_log_secrets(raw_line.rstrip("\r\n")) + "\n"
            buf.append(redacted)
            buf_len += len(redacted.encode("utf-8"))
            if buf_len >= chunk_bytes:
                yield "".join(buf).encode("utf-8")
                buf.clear()
                buf_len = 0
    if buf:
        yield "".join(buf).encode("utf-8")


def export_config_yaml_payload() -> str:
    """Export versioned config.yaml while stripping ephemeral `web.session_secret` by default."""
    import yaml
    from app.core.config_store import CONFIG_VERSION, DB_SCHEMA_VERSION, export_config_yaml

    with _config_lock_ctx():
        raw_yaml = export_config_yaml()

    parsed = yaml.safe_load(raw_yaml) or {}
    if isinstance(parsed, dict):
        if isinstance(parsed.get("web"), dict):
            parsed["web"].pop("session_secret", None)
        if isinstance(parsed.get("cloud_extract"), dict):
            for secret_k in list(parsed["cloud_extract"].keys()):
                if str(secret_k).strip().lower() in (
                    "cookie", "cookies", "raw_cookie", "cookie_str", "uid", "cid", "seid", "kid", "secret"
                ):
                    parsed["cloud_extract"].pop(secret_k, None)
    db_ver = parsed.get("db_schema_version", DB_SCHEMA_VERSION) if isinstance(parsed, dict) else DB_SCHEMA_VERSION
    header = (
        f"# Telegram-115Bot Exported Configuration\n"
        f"# config_version: {CONFIG_VERSION} | db_schema_version: {db_ver}\n"
    )
    return header + yaml.safe_dump(
        parsed,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )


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

    acc = str(access_token or "").strip()
    ref = str(refresh_token or "").strip()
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

    clean_user = (username or "").strip() or "admin"
    if not password or len(password) < 6:
        raise ValueError("管理员密码长度不能少于 6 位")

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
        api_key = str(cfg["web"].get("api_key") or "").strip() or f"t115_{secrets.token_hex(20)}"

        cfg["115_app_id"] = (app_id_115 or "").strip()
        cfg["tg_enabled"] = bool(tg_enabled) and bool((bot_token or "").strip())
        cfg["bot_token"] = (bot_token or "").strip()
        cfg["allowed_user"] = normalize_allowed_users(allowed_users)
        cfg["default_save_path"] = (default_save_path or "").strip()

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
        "msgs_merge_interval": int(migrated.get("msgs_merge_interval") or 3000),
        "default_save_path": get_user_last_save_path(uid) or str(migrated.get("default_save_path") or ""),
        "category_folder": migrated.get("category_folder") or [],
        "create_strm": bool(migrated.get("create_strm", False)),
        "mount_root": str(migrated.get("mount_root") or "/CloudNAS/115"),
        "strm_root": str(migrated.get("strm_root") or "/media/115"),
        "emby_server": str(migrated.get("emby_server") or ""),
        "emby_api_key": str(migrated.get("api_key") or ""),
        "retry_max_wait_hours": get_retry_max_wait_hours(),
        "auto_retry_enabled": is_auto_retry_enabled(),
        "panel_refresh_debounce_sec": get_panel_refresh_debounce_sec(),
        "file_confirm_auto_timeout_sec": get_file_confirm_auto_timeout_sec(),
        "web": web_sec,
        "mcp": dict(migrated.get("mcp") or {
            "enabled": True,
            "mode": "full",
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
    from app.core.config_store import (
        build_default_config,
        is_config_in_active_data_dir,
        migrate_config_dict,
        normalize_allowed_users,
        save_config_atomic,
    )
    from app.utils.bot_settings import (
        AUTO_RETRY_SETTING_KEY,
        RETRY_CAP_SETTING_KEY,
        normalize_retry_cap_hours,
        set_setting,
    )
    from app.web.config import NOTIFY_TG_SETTING_KEY, VALID_MCP_MODES
    from app.web.mcp import validate_custom_mcp_token

    if not isinstance(updates, dict):
        raise ValueError("配置载荷必须为 JSON 对象")

    guide_html = None
    tokens_changed = False
    cur_115_tokens = ("", "")

    with _config_lock_ctx():
        prev_auto_retry = is_auto_retry_enabled()
        prev_115_tokens = (
            str((init.bot_config or {}).get("access_token") or ""),
            str((init.bot_config or {}).get("refresh_token") or ""),
        )

        cfg = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
        # Legacy `aria2` keys from older clients or config files are silently ignored (Aria2 removed)
        cfg.pop("aria2", None)

        simple_map = {
            "log_level": "log_level",
            "tg_enabled": "tg_enabled",
            "bot_token": "bot_token",
            "bot_name": "bot_name",
            "tg_api_id": "tg_api_id",
            "tg_api_hash": "tg_api_hash",
            "app_id_115": "115_app_id",
            "access_token": "access_token",
            "refresh_token": "refresh_token",
            "msgs_merge_interval": "msgs_merge_interval",
            "default_save_path": "default_save_path",
            "create_strm": "create_strm",
            "mount_root": "mount_root",
            "strm_root": "strm_root",
            "emby_server": "emby_server",
            "emby_api_key": "api_key",
            "panel_refresh_debounce_sec": "panel_refresh_debounce_sec",
            "file_confirm_auto_timeout_sec": "file_confirm_auto_timeout_sec",
        }
        for src_k, dst_k in simple_map.items():
            if src_k in updates and updates[src_k] is not None:
                cfg[dst_k] = updates[src_k]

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
            new_auto_retry = bool(updates["auto_retry_enabled"])
            cfg["auto_retry_enabled"] = new_auto_retry

        new_retry_hours: Optional[int] = None
        if "retry_max_wait_hours" in updates and updates["retry_max_wait_hours"] is not None:
            new_retry_hours = normalize_retry_cap_hours(updates["retry_max_wait_hours"])
            cfg["retry_max_wait_hours"] = new_retry_hours

        new_notify_tg: Optional[bool] = None
        if "web" in updates and isinstance(updates["web"], dict):
            from app.web.themes import (
                VALID_THEME_MODES,
                validate_store_url,
                validate_theme_id,
                validate_theme_options_dict,
            )
            web = cfg.setdefault("web", {})
            for wk in ("enabled", "host", "port", "notify_tg_on_web_download"):
                if wk in updates["web"] and updates["web"][wk] is not None:
                    web[wk] = updates["web"][wk]
            if "docs_enabled" in updates["web"] and updates["web"]["docs_enabled"] is not None:
                web["docs_enabled"] = bool(updates["web"]["docs_enabled"])
            if updates["web"].get("notify_tg_on_web_download") is not None:
                new_notify_tg = bool(updates["web"]["notify_tg_on_web_download"])
                web["notify_tg_on_web_download"] = new_notify_tg
            if "active_theme" in updates["web"] and updates["web"]["active_theme"] is not None:
                web["active_theme"] = validate_theme_id(str(updates["web"]["active_theme"]).strip(), allow_normalize=False)
            if "theme_mode" in updates["web"] and updates["web"]["theme_mode"] is not None:
                tm = str(updates["web"]["theme_mode"]).strip().lower()
                if tm not in VALID_THEME_MODES:
                    raise ValueError("web.theme_mode 必须为 system、dark 或 light")
                web["theme_mode"] = tm
            if "theme_store_url" in updates["web"] and updates["web"]["theme_store_url"] is not None:
                web["theme_store_url"] = validate_store_url(updates["web"]["theme_store_url"], check_dns=False)
            if "theme_options" in updates["web"] and updates["web"]["theme_options"] is not None:
                raw_opts = updates["web"]["theme_options"]
                if not isinstance(raw_opts, dict):
                    raise ValueError("web.theme_options 必须为字典对象")
                cleaned_opts = {}
                for tk, tv in raw_opts.items():
                    valid_tid = validate_theme_id(str(tk), allow_normalize=False)
                    cleaned_opts[valid_tid] = validate_theme_options_dict(tv)
                web["theme_options"] = cleaned_opts

        if "mcp" in updates and isinstance(updates["mcp"], dict):
            mcp = cfg.setdefault("mcp", {})
            if "enabled" in updates["mcp"] and updates["mcp"]["enabled"] is not None:
                mcp["enabled"] = bool(updates["mcp"]["enabled"])
            if "mode" in updates["mcp"] and updates["mcp"]["mode"] is not None:
                mm = str(updates["mcp"]["mode"]).strip().lower()
                if mm not in VALID_MCP_MODES:
                    raise ValueError("mcp.mode 必须为 read_only 或 full")
                mcp["mode"] = mm
            if "allow_destructive" in updates["mcp"] and updates["mcp"]["allow_destructive"] is not None:
                mcp["allow_destructive"] = bool(updates["mcp"]["allow_destructive"])
            if "mask_sensitive" in updates["mcp"] and updates["mcp"]["mask_sensitive"] is not None:
                mcp["mask_sensitive"] = bool(updates["mcp"]["mask_sensitive"])
            if "token" in updates["mcp"] and updates["mcp"]["token"] is not None:
                mcp["token"] = validate_custom_mcp_token(updates["mcp"]["token"])

        if "cloud_extract" in updates and isinstance(updates["cloud_extract"], dict):
            from app.core.config_store import VALID_CLOUD_EXTRACT_QR_APPS
            ce = cfg.setdefault("cloud_extract", {})
            raw_ce = updates["cloud_extract"]
            if "enabled" in raw_ce and raw_ce["enabled"] is not None:
                ce["enabled"] = bool(raw_ce["enabled"])
            if "qr_app" in raw_ce and raw_ce["qr_app"] is not None:
                qa = str(raw_ce["qr_app"]).strip().lower()
                if qa not in VALID_CLOUD_EXTRACT_QR_APPS:
                    raise ValueError(
                        f"cloud_extract.qr_app 必须为 {', '.join(VALID_CLOUD_EXTRACT_QR_APPS)} 之一"
                    )
                ce["qr_app"] = qa
            if "min_interval_seconds" in raw_ce and raw_ce["min_interval_seconds"] is not None:
                iv = raw_ce["min_interval_seconds"]
                if isinstance(iv, bool) or not isinstance(iv, int) or not (1 <= iv <= 60):
                    raise ValueError("cloud_extract.min_interval_seconds 必须为 1-60 的整数")
                ce["min_interval_seconds"] = iv

        new_default_path: Optional[str] = None
        if "default_save_path" in updates and updates["default_save_path"] is not None:
            new_default_path = str(updates["default_save_path"]).strip()
            cfg["default_save_path"] = new_default_path

        # Persist ALL merged mutations in ONE single atomic config.yaml write under lock
        if is_config_in_active_data_dir():
            save_config_atomic(cfg)
        else:
            migrated, _ = migrate_config_dict(cfg)
            init.bot_config = migrated

        # Mirror runtime caches into SQLite/bot_session without triggering redundant config.yaml writes
        if new_auto_retry is not None:
            set_setting(AUTO_RETRY_SETTING_KEY, "1" if new_auto_retry else "0")
            if new_auto_retry and not prev_auto_retry:
                guide_html = build_auto_retry_guide_text(new_retry_hours)
        if new_retry_hours is not None:
            set_setting(RETRY_CAP_SETTING_KEY, new_retry_hours)
        if new_notify_tg is not None:
            set_setting(NOTIFY_TG_SETTING_KEY, "1" if new_notify_tg else "0")
        if new_default_path is not None:
            _mirror_save_path_cache(get_effective_user_id(), new_default_path)

        cur_115_tokens = (
            str((init.bot_config or {}).get("access_token") or ""),
            str((init.bot_config or {}).get("refresh_token") or ""),
        )
        tokens_changed = cur_115_tokens != prev_115_tokens and bool(cur_115_tokens[0] and cur_115_tokens[1])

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
        RETRY_CAP_SETTING_KEY,
        normalize_retry_cap_hours,
        set_setting,
    )
    from app.web.auth import apply_imported_web_credentials
    from app.web.config import NOTIFY_TG_SETTING_KEY

    with _config_lock_ctx():
        migrated = import_config_yaml(yaml_text)
        apply_imported_web_credentials()

        # Mirror imported retry/notification/default path settings into SQLite cache without extra config.yaml writes
        set_setting(AUTO_RETRY_SETTING_KEY, "1" if bool(migrated.get("auto_retry_enabled", False)) else "0")
        set_setting(RETRY_CAP_SETTING_KEY, normalize_retry_cap_hours(migrated.get("retry_max_wait_hours", 24)))
        web_sec = migrated.get("web") or {}
        set_setting(NOTIFY_TG_SETTING_KEY, "1" if bool(web_sec.get("notify_tg_on_web_download", True)) else "0")
        dp = str(migrated.get("default_save_path") or "").strip()
        if dp:
            _mirror_save_path_cache(get_effective_user_id(), dp)

    _sync_115_tokens_live(migrated.get("access_token") or "", migrated.get("refresh_token") or "")
    invalidate_status_cache()
    invalidate_cloud_tasks_cache()
    tg_status = _apply_runtime_side_effects(sync_tg=True, refresh_115=False)
    return {
        "ok": True,
        "config_version": migrated.get("config_version"),
        "db_schema_version": migrated.get("db_schema_version"),
        "tg_status": tg_status,
        "message": "配置已校验、迁移并热生效（旧配置已自动备份为 config.yaml.bak）",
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
    from app.core.cloud_extract_115 import clear_cookie, save_cookie_without_verify, verify_cookie

    act = str(action or "save").strip().lower()
    if act not in ("save", "test", "clear"):
        raise ValueError("action 必须为 save、test 或 clear")

    if act == "clear":
        return clear_cookie(source=source)
    if act == "test" or dry_run:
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
    source: str = "Web",
) -> Dict:
    from app.core.cloud_extract_115 import start_extract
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
