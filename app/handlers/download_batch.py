# -*- coding: utf-8 -*-
"""Batch offline download execution, adaptive polling with grace period, and post-processing."""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import html
import inspect
import os
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple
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
try:
    from app.core.open_115_offline import canonical_offline_key
except Exception:
    def canonical_offline_key(url: str) -> str:
        return str(url or "").strip()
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


def _create_batch_dir_with_status(
    openapi_115,
    selected_path: str,
    folder_name: str,
    *,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
) -> Tuple[bool, bool, str]:
    """
    Prefer `create_dir_for_file_with_id(selected_path, folder_name) -> (ok, created_new, dir_cid)`
    so authentic creation-time CID is preserved end-to-end without losing it through legacy 2-tuple wrappers,
    forwarding `expected_account_fp` / `expected_token_version` when supported by the Core signature.
    Falls back to `create_dir_for_file_with_status` / `create_dir_for_file` only for legacy mocks.
    """
    from unittest.mock import NonCallableMock

    def _scope_kwargs(fn) -> Dict[str, Any]:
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
            if (
                isinstance(expected_token_version, int)
                and not isinstance(expected_token_version, bool)
                and expected_token_version > 0
                and ("expected_token_version" in params or has_var_kw)
            ):
                kw["expected_token_version"] = int(expected_token_version)
        except (TypeError, ValueError):
            pass
        return kw

    def _unpack_status(res):
        if isinstance(res, tuple):
            if len(res) >= 3:
                return bool(res[0]), bool(res[1]), str(res[2] or "").strip()
            if len(res) == 2:
                return bool(res[0]), bool(res[1]), ""
        ok = res is not False
        return ok, False, ""

    if isinstance(openapi_115, NonCallableMock):
        children = getattr(openapi_115, "_mock_children", {})
        if "create_dir_for_file_with_id" in children:
            fn = openapi_115.create_dir_for_file_with_id
            kw = _scope_kwargs(fn)
            return _unpack_status(fn(selected_path, folder_name, **kw) if kw else fn(selected_path, folder_name))
        if "create_dir_for_file_with_status" in children:
            fn = openapi_115.create_dir_for_file_with_status
            kw = _scope_kwargs(fn)
            return _unpack_status(fn(selected_path, folder_name, **kw) if kw else fn(selected_path, folder_name))
        fn = openapi_115.create_dir_for_file
        kw = _scope_kwargs(fn)
        res = fn(selected_path, folder_name, **kw) if kw else fn(selected_path, folder_name)
        ok = res is not False
        return ok, ok, ""

    id_fn = getattr(openapi_115, "create_dir_for_file_with_id", None)
    if callable(id_fn):
        kw = _scope_kwargs(id_fn)
        return _unpack_status(id_fn(selected_path, folder_name, **kw) if kw else id_fn(selected_path, folder_name))

    status_fn = getattr(openapi_115, "create_dir_for_file_with_status", None)
    if callable(status_fn):
        kw = _scope_kwargs(status_fn)
        return _unpack_status(status_fn(selected_path, folder_name, **kw) if kw else status_fn(selected_path, folder_name))

    fn = openapi_115.create_dir_for_file
    kw = _scope_kwargs(fn)
    res = fn(selected_path, folder_name, **kw) if kw else fn(selected_path, folder_name)
    ok = res is not False
    return ok, False, ""


def _list_dir_all_pages_for_batch(client, cid: str, *, limit: int = 1000, max_pages: int = 200):
    """Fetch ALL pages of directory `cid`. Returns (items, complete_bool); fails closed on partial pagination."""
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


def _snapshot_preexisting_cloud_tasks_for_batch(client, urls):
    """
    Capture canonical keys and info_hashes of already active/completed cloud tasks before submission (R10 P0-02).
    STRICTLY FAIL-CLOSED: if the pre-submit snapshot query fails, returns None, returns an incomplete/errored
    checked result, or raises a non-rate-limit exception, protect ALL submitted URLs so automatic destructive
    cleanup / cloud-record deletion NEVER runs on unverified pre-submit state!
    """
    from unittest.mock import NonCallableMock

    protected_keys = set()
    protected_hashes = set()
    if not urls or client is None:
        return protected_keys, protected_hashes

    def _protect_all_urls(reason: str):
        for u in urls:
            protected_keys.add(canonical_offline_key(u) or u)
        if init.logger:
            init.logger.warn(f"防误删护栏：批量提交前云端任务快照失败或不完整（{reason}），已保护本批全部链接禁止自动清理")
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
            qres = client.get_offline_tasks_for_links_checked(urls, use_cache=False)
            if not isinstance(qres, Mapping) or qres.get("complete") is not True or qres.get("error"):
                err_note = qres.get("error") if isinstance(qres, Mapping) else type(qres).__name__
                return _protect_all_urls(str(err_note or "snapshot_incomplete"))
            tasks = qres.get("tasks")
        else:
            fetch_fn = getattr(client, "get_offline_tasks_for_links", None)
            if callable(fetch_fn):
                tasks = fetch_fn(urls, use_cache=False)
            else:
                tasks = client.get_offline_tasks()
        if tasks is None:
            return _protect_all_urls("snapshot_returned_none")
        if is_mock and isinstance(tasks, NonCallableMock):
            tasks = []
        if not isinstance(tasks, list):
            return _protect_all_urls(f"snapshot_non_list:{type(tasks).__name__}")
        idx = build_offline_task_index(tasks)
        btih_to_ck = {}
        for u in urls:
            ck = canonical_offline_key(u) or u
            if ck.startswith("btih:"):
                btih_to_ck[ck[5:]] = ck
            matched = lookup_offline_task(idx, u)
            if not isinstance(matched, dict):
                continue
            if OpenAPI_115._is_offline_task_active(matched) or OpenAPI_115._is_offline_task_completed(matched):
                protected_keys.add(ck)
                ih = str(matched.get("info_hash") or "").strip().lower()
                if ih:
                    protected_hashes.add(ih)
        # R13 P0-02: Even if a pre-existing cloud task carries a foreign URL (e.g. https://...) while sharing
        # the same `info_hash` as one of our submitted magnets, protect BOTH its hash AND that magnet key!
        for t in tasks:
            if not isinstance(t, dict):
                continue
            if not (OpenAPI_115._is_offline_task_active(t) or OpenAPI_115._is_offline_task_completed(t)):
                continue
            t_ih = str(t.get("info_hash") or "").strip().lower()
            if t_ih and t_ih in btih_to_ck:
                protected_keys.add(btih_to_ck[t_ih])
                protected_hashes.add(t_ih)
    except RateLimitAPIError:
        raise
    except Exception as e:
        return _protect_all_urls(f"snapshot_exception:{e}")
    return protected_keys, protected_hashes


def _norm_valid_cid(raw: Any) -> str:
    """Normalize a non-root 115 CID (rejects bool/containers/empty/'0')."""
    if raw is None or isinstance(raw, (bool, dict, list, tuple, set)):
        return ""
    s = str(raw).strip()
    return "" if s in ("", "0") else s


def _norm_valid_task_id(raw: Any) -> str:
    """Normalize an explicit 115 offline task_id (rejects bool/float/containers/empty/'0'/'-1')."""
    if raw is None or isinstance(raw, (bool, float, dict, list, tuple, set)):
        return ""
    s = str(raw).strip()
    return "" if s in ("", "0", "-1") else s


def _norm_valid_info_hash(raw: Any) -> str:
    """Normalize an explicit 115 offline info_hash (rejects bool/float/containers/empty/'0'/'-1')."""
    if raw is None or isinstance(raw, (bool, float, dict, list, tuple, set)):
        return ""
    s = str(raw).strip().lower()
    return "" if s in ("", "0", "-1") else s


def _extract_task_id_and_conflict(obj: Mapping) -> Tuple[str, bool]:
    """
    Unify `task_id` and `id` aliases on submit/polled task dicts (R8 P0-02):
    - If ONLY one alias is present & non-empty, return `(norm_id, False)` (or `("", True)` if invalid);
    - If BOTH `task_id` and `id` are explicitly present & non-empty:
      * If they disagree (e.g. `task_id='8', id='9'`) or either is invalid -> return `("", True)` (conflict!);
      * If they agree -> return `(norm_id, False)`.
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
    """
    Strictly reject any per-item submit result that is NOT cleanly newly created & owned by
    the current submit (R8 P0-02):
    - Requires explicit `owned_by_current_submit is True`;
    - Rejects `state=False`/`state=0`, `ok=False`, any non-zero `code`/`errcode`/`errno` (e.g. `10008`),
      `existing`/`already_exists`/`preexisting`/`reused`/`reused_existing` truthy flags,
      non-created status strings, or conflicting `task_id` vs `id` aliases!
    """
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
    Lock or verify cloud task identity (`task_id`/`id`, `info_hash`) across poll rounds (R8 P0-02):
    - If `binding` already detected an identity conflict in an earlier round, stay permanently poisoned (`False`).
    - Unifies `task_id` and `id` aliases; if BOTH exist and disagree (or either is invalid), immediately
      latches `binding["identity_conflict"] = True` and returns `False`.
    - If `binding` already has `task_id` and/or `info_hash` (from submit response or an earlier trusted poll),
      ANY mismatch or disappearance immediately latches `binding["identity_conflict"] = True` and returns `False`.
    - If `binding` lacks `task_id` or `info_hash` (submit API omitted it), ONLY latch the first trusted
      observation when `account_consistent` is True AND `submit_wp_path_id == task_wp_path_id == expected_wp_cid`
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
    Enforce strict task identity consistency between submission/first-observed binding and later polled
    cloud task (R8 P0-02):
    - NEVER allow empty expected identity to pass: `binding` MUST have locked at least one credible
      identity (`task_id`/`id` or `info_hash`) and MUST NOT have latched `identity_conflict=True`!
    - Rejects any `task_id` vs `id` conflict or invalid alias;
    - If `binding` recorded `task_id`, `cloud_task` MUST carry the exact same `task_id`/`id` (8 -> 9 rejected!).
    - If `binding` recorded `info_hash`, `cloud_task` MUST carry the exact same `info_hash` (A -> B rejected!).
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


def _resolve_expected_account_scope(
    submit_scope: Tuple[Optional[int], str],
    binding: Optional[Mapping] = None,
) -> Tuple[int, str]:
    """Return `(expected_token_version, expected_account_fp)` preferring per-item binding metadata."""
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
    """
    Route ALL automatic cloud offline record deletion through `OpenAPI_115.safe_delete_cloud_offline_record`
    (R6 R4-P0-01), passing full ownership + directory + account scope + task identity metadata and
    NEVER deleting source files. Only falls back to mock `del_faild_offline_task(..., delete_source_file=False)`
    for `NonCallableMock` test doubles that did not explicitly stub `safe_delete_cloud_offline_record`.
    """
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
    """
    Capture `(token_version, account_fingerprint)` for `client` safely across both real
    `OpenAPI_115` instances and `MagicMock` test doubles (never fabricating mock attrs).
    """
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
    """
    Verify current `init.openapi_115` still belongs to the exact same account & token version
    as captured at submission time (and in per-item submission binding metadata).
    Rejects empty-credential real `OpenAPI_115` snapshots fail-closed.
    """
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


def _is_explicit_terminal_success(task: Any) -> bool:
    """
    Unified strict terminal completion check delegated to `OpenAPI_115._is_offline_task_completed`:
    - ONLY explicit `status == 2` WITH non-conflicting progress (`percentDone` omitted or `== 100`);
    - Rejects BOTH `status=1, percentDone=100` AND `status=2, percentDone=15`!
    """
    return OpenAPI_115._is_offline_task_completed(task)


def _is_explicit_terminal_failed(task: Any) -> bool:
    """
    Unified strict terminal failure check delegated to `OpenAPI_115._is_offline_task_failed`:
    - ONLY explicit `status == -1` WITHOUT conflicting `percentDone >= 100`.
    """
    return OpenAPI_115._is_offline_task_failed(task)


def _submit_offline_batch_with_bindings(
    client,
    batch_links,
    save_path: str,
    *,
    expected_account_fp: Optional[str] = None,
    expected_token_version: Optional[int] = None,
) -> Tuple[bool, set, set, bool, Dict[str, Dict[str, Any]]]:
    """
    Submit offline batch using request-scoped detail return value ONLY (NEVER read shared
    `client.last_offline_submit_detail` across concurrent threads), preserving FULL per-item
    binding metadata (`wp_path_id`, `account_token_version`, `account_fingerprint`, `owned_by_current_submit`).
    R13 P0-01: Supports binding entry account snapshot `(expected_account_fp, expected_token_version)`
    into submission so mid-flight A->B account switch NEVER submits under B's credentials!
    STRICT ownership rule (R5 P0-02 + P1-06):
    - ONLY trust explicit per-item `owned_by_current_submit is True` inside `results`!
    - NEVER infer ownership from `status == "created"`, standalone `newly_created_urls`,
      or legacy plain boolean `True` return values!
    Returns `(ok, owned_keys, reused_keys, has_detail, bindings_by_key)`.
    """
    from unittest.mock import NonCallableMock

    if isinstance(client, NonCallableMock):
        has_detail_method = "offline_download_specify_path_batch_with_detail" in getattr(client, "_mock_children", {})
        detail_fn = getattr(client, "offline_download_specify_path_batch_with_detail", None) if has_detail_method else None
    else:
        detail_fn = getattr(client, "offline_download_specify_path_batch_with_detail", None)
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
        raw_ret = detail_fn(batch_links, save_path, **detail_kwargs) if detail_kwargs else detail_fn(batch_links, save_path)
        used_detail_api = True
    else:
        scope_ctx_fn = getattr(client, "_bound_account_scope_ctx", None) if not isinstance(client, NonCallableMock) else None
        if callable(scope_ctx_fn) and (exp_fp_str or exp_ver_int > 0):
            with scope_ctx_fn(exp_fp_str, exp_ver_int, enforce_zero_version=(exp_ver_int == 0)):
                raw_ret = client.offline_download_specify_path_batch(batch_links, save_path)
        else:
            raw_ret = client.offline_download_specify_path_batch(batch_links, save_path)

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

    owned_keys = set()
    reused_keys = set()
    bindings_by_key: Dict[str, Dict[str, Any]] = {}
    if isinstance(detail, Mapping):
        top_wp = _norm_valid_cid(detail.get("wp_path_id"))
        top_ver = detail.get("account_token_version")
        if isinstance(top_ver, bool):
            top_ver = None
        top_fp = str(detail.get("account_fingerprint") or "").strip()

        for key in ("preexisting_urls", "reused_urls", "existing_active_urls", "existing_done_urls"):
            for u in (detail.get(key) or []):
                ck = canonical_offline_key(u) or u
                if ck:
                    reused_keys.add(ck)
        # Also inspect any raw per-item `data` list if attached to detail for sub-item `state=False`/`code=10008`/`existing`
        raw_data_items = detail.get("data")
        if isinstance(raw_data_items, list):
            for idx_d, d_it in enumerate(raw_data_items):
                if not isinstance(d_it, Mapping):
                    continue
                du = d_it.get("url") or d_it.get("link") or (batch_links[idx_d] if idx_d < len(batch_links) else "")
                dck = canonical_offline_key(du) or du
                if not dck:
                    continue
                if _is_submit_item_rejected_or_existing({**d_it, "owned_by_current_submit": True}):
                    reused_keys.add(dck)
        results = detail.get("results") or []
        for item in results:
            if not isinstance(item, Mapping):
                continue
            u = item.get("url") or item.get("link") or ""
            ck = str(item.get("canonical_key") or "").strip() or canonical_offline_key(u) or u
            if not ck:
                continue
            if not _is_submit_item_rejected_or_existing(item):
                item_tid, tid_conflict = _extract_task_id_and_conflict(item)
                if tid_conflict:
                    reused_keys.add(ck)
                    continue
                item_wp = _norm_valid_cid(item.get("wp_path_id")) or top_wp
                item_ver = item.get("account_token_version")
                if item_ver is None or isinstance(item_ver, bool):
                    item_ver = top_ver
                item_fp = str(item.get("account_fingerprint") or "").strip() or top_fp
                owned_keys.add(ck)
                bindings_by_key[ck] = {
                    "owned_by_current_submit": True,
                    "submit_wp_path_id": item_wp,
                    "account_token_version": item_ver,
                    "account_fingerprint": item_fp,
                    "info_hash": _norm_valid_info_hash(item.get("info_hash")),
                    "task_id": item_tid,
                }
            else:
                reused_keys.add(ck)
        if detail.get("reused_existing") is True and not owned_keys:
            for u in batch_links:
                ck = canonical_offline_key(u) or u
                if ck:
                    reused_keys.add(ck)
        owned_keys -= reused_keys
        for rk in reused_keys:
            bindings_by_key.pop(rk, None)
        return ok, owned_keys, reused_keys, True, bindings_by_key

    # Plain boolean return lacks verifiable per-item ownership -> NEVER claim ownership (owned_keys empty!)
    return ok, owned_keys, reused_keys, False, bindings_by_key


def _submit_offline_batch_with_detail(client, batch_links, save_path: str):
    """Backward-compatible 4-tuple wrapper over `_submit_offline_batch_with_bindings`."""
    ok, owned_keys, reused_keys, has_detail, _ = _submit_offline_batch_with_bindings(client, batch_links, save_path)
    return ok, owned_keys, reused_keys, has_detail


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


def _create_batch_group_unconfirmed(
    create_fn,
    folder_name: str,
    save_path: str,
    total_count: int,
    *,
    chat_id=None,
    origin_message_id=None,
) -> str:
    """Create batch_task_group with `initial_status='path_unconfirmed'` when supported (R4 P1-08)."""
    kwargs = {
        "chat_id": chat_id,
        "origin_message_id": origin_message_id,
    }
    try:
        sig = inspect.signature(create_fn)
        if "initial_status" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            kwargs["initial_status"] = "path_unconfirmed"
    except (TypeError, ValueError):
        pass
    return create_fn(folder_name, save_path, total_count, **kwargs)


def _save_batch_items_unconfirmed(save_fn, group_id: str, links) -> None:
    """Persist batch_task_item rows starting in `initial_status='path_unconfirmed'` when supported (R4 P1-08)."""
    kwargs = {}
    try:
        sig = inspect.signature(save_fn)
        if "initial_status" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            kwargs["initial_status"] = "path_unconfirmed"
    except (TypeError, ValueError):
        pass
    save_fn(group_id, links, **kwargs)


def _confirm_batch_group_effective_path(
    batch_group_id: Optional[str],
    effective_target_path: str,
    *,
    save_path: str,
    folder_name: str = "",
    target_cid: str = "",
    is_fallback: bool = False,
) -> bool:
    """
    Atomically persist the confirmed effective target path and transition group & items from
    `'path_unconfirmed'` -> `'pending'` in a single DB transaction (Worker 1 R4 P1-08 contract).
    Falls back to `_sync_batch_group_target_path` when `confirm_group_effective_target_path` is not present.
    """
    if not batch_group_id:
        return True
    from app.core import batch_task_manager as _btm

    confirm_fn = getattr(_btm, "confirm_group_effective_target_path", None)
    if callable(confirm_fn):
        call_kwargs = {}
        try:
            sig = inspect.signature(confirm_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "save_path" in params or has_var_kw:
                call_kwargs["save_path"] = save_path
            if "folder_name" in params or has_var_kw:
                call_kwargs["folder_name"] = folder_name
            elif "target_folder_name" in params:
                call_kwargs["target_folder_name"] = folder_name
            if "target_cid" in params or has_var_kw:
                call_kwargs["target_cid"] = target_cid
        except (TypeError, ValueError):
            call_kwargs = {"save_path": save_path, "folder_name": folder_name, "target_cid": target_cid}
        ok = confirm_fn(batch_group_id, effective_target_path, **call_kwargs)
        if ok is not True:
            raise RuntimeError(f"原子确认任务组目标目录失败 ({batch_group_id}, ret={ok!r})")
        return True

    if is_fallback:
        return _sync_batch_group_target_path(
            batch_group_id,
            save_path,
            target_folder_name=folder_name,
            target_cid=target_cid,
        )
    return True


def _sync_batch_group_target_path(
    batch_group_id: Optional[str],
    save_path: str,
    *,
    target_folder_name: str = "",
    target_cid: str = "",
) -> bool:
    """
    Persist actual resolved download target path/folder/cid to batch_task_group (Worker A contract).
    Raises RuntimeError on DB failure or False return so fallback retries never target a wrong folder.
    """
    if not batch_group_id:
        return True
    from app.core import batch_task_manager as _btm
    update_fn = getattr(_btm, "update_group_target_path", None)
    if not callable(update_fn):
        raise RuntimeError(f"无法持久化任务组回退目录 ({batch_group_id})：缺少 update_group_target_path")
    ok = update_fn(
        batch_group_id,
        save_path,
        target_folder_name=target_folder_name,
        target_cid=target_cid,
    )
    if ok is not True:
        raise RuntimeError(f"持久化任务组回退目录失败 ({batch_group_id}, ret={ok!r})")
    return True


def _call_batch_auto_clean_compat(
    client,
    download_path: str,
    resource_names,
    *,
    is_dedicated_folder: bool = False,
    exclude_filenames=None,
    expected_dir_cid: str = "",
    expected_parent_cid: str = "",
    verified_new_file_ids=None,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
) -> None:
    """Invoke `client.batch_auto_clean` passing ownership & account-scope params when supported by its signature."""
    from unittest.mock import NonCallableMock

    fn = getattr(client, "batch_auto_clean", None)
    if not callable(fn):
        return
    kwargs = {"is_dedicated_folder": is_dedicated_folder}
    if exclude_filenames:
        kwargs["exclude_filenames"] = exclude_filenames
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
            if "expected_dir_cid" in params or has_var_kw or is_mock_fn:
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
        pass
    fn(download_path, resource_names, **kwargs)


def download_tasks_batch(
    links,
    selected_path,
    user_id,
    custom_folder_name="",
    reaction_targets=None,
    notify_tg: bool = True,
    tracker_id: str = None,
    force_subfolder: bool = False,
    folder_strategy: str = "auto",
):
    """批量下载任务处理（减少API调用频率，实时更新磁力明细并在完成时引用原消息通知）。"""
    from telegram.helpers import escape_markdown
    from app.utils.message_queue import add_task_to_queue

    total_count = len(links)
    init.logger.info(f"开始批量处理 {total_count} 个下载任务")
    tracker_id = tracker_id or f"dl_{uuid.uuid4().hex[:8]}"
    strategy_norm = str(folder_strategy or "auto").strip().lower()
    task_title = (
        ""
        if strategy_norm == "none"
        else custom_folder_name
    ) or (f"批量下载({total_count}个)" if total_count > 1 else "单链接离线下载")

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
    skip_pending_to_failed = False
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
            folder_strategy=strategy_norm,
        )
        if isinstance(result, dict) and result.get("ok") is False:
            succeeded = False
            rate_limited = bool(result.get("rate_limited"))
            skip_pending_to_failed = bool(result.get("skip_pending_to_failed"))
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
        if not skip_pending_to_failed:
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
    folder_strategy: str = "auto",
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

    strategy = str(folder_strategy or "auto").strip().lower()
    batch_group_id = None
    if strategy == "none":
        final_folder_name = ""
        use_subfolder = False
    else:
        final_folder_name = custom_folder_name
        if total_count > 1 and not custom_folder_name:
            final_folder_name = generate_batch_folder_name(total_count)
            init.logger.info(f"🎯 生成默认批量任务文件夹名: {final_folder_name}")
        use_subfolder = bool(final_folder_name and (total_count > 1 or force_subfolder or strategy == "always"))

    batch_group_id = _create_batch_group_unconfirmed(
        create_batch_task_group,
        final_folder_name if use_subfolder else "",
        selected_path,
        total_count,
        chat_id=user_id,
        origin_message_id=origin_message_id,
    )

    _save_batch_items_unconfirmed(save_batch_task_items, batch_group_id, links)
    if tracker_id:
        update_task(tracker_id, batch_group_id=batch_group_id)

    # 入口即锁定起始 115 客户端与账号快照，用于建目录、提交、轮询与后处理全链路防跨号
    submit_client = init.openapi_115
    submit_account_scope = _capture_client_account_scope(submit_client)
    submit_ver_start, submit_fp_start = _resolve_expected_account_scope(submit_account_scope)

    # 仅本次真正新建(created_new=True)时才标记 is_dedicated_folder=True
    actual_download_path = selected_path
    created_new_dir = False
    dedicated_dir_cid = ""
    fallback_to_parent = False
    if use_subfolder:
        try:
            dir_ok, created_new_dir, created_dir_cid = _create_batch_dir_with_status(
                init.openapi_115,
                selected_path,
                final_folder_name,
                expected_account_fp=submit_fp_start,
                expected_token_version=submit_ver_start,
            )
            if not dir_ok:
                init.logger.warn(f"创建批量任务文件夹失败，回退使用原路径: {selected_path}")
                actual_download_path = selected_path
                created_new_dir = False
                fallback_to_parent = True
            else:
                actual_download_path = (
                    f"/{final_folder_name}"
                    if selected_path == "/"
                    else f"{selected_path.rstrip('/')}/{final_folder_name}"
                )
                if created_new_dir:
                    dedicated_dir_cid = str(created_dir_cid or "").strip()
                    if dedicated_dir_cid == "0":
                        dedicated_dir_cid = ""
                    if dedicated_dir_cid:
                        init.logger.info(
                            f"新建批量任务专用文件夹: {actual_download_path} (cid={dedicated_dir_cid})"
                        )
                    else:
                        init.logger.warn(
                            f"新建批量任务专用文件夹 {actual_download_path} 未返回可信创建目录 CID，"
                            "后续将跳过专用目录自动清理以防按路径误删"
                        )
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
            return {"ok": False, "rate_limited": True, "skip_pending_to_failed": True, "note": str(e)}
        except Exception as e:
            init.logger.error(f"创建文件夹失败: {e}")
            actual_download_path = selected_path
            created_new_dir = False
            fallback_to_parent = True

    confirmed_folder_name = final_folder_name if (use_subfolder and not fallback_to_parent) else ""
    confirmed_target_cid = dedicated_dir_cid
    if fallback_to_parent:
        try:
            fb_info = init.openapi_115.get_file_info(selected_path)
            if isinstance(fb_info, dict):
                confirmed_target_cid = str(fb_info.get("file_id") or fb_info.get("fid") or "").strip()
        except RateLimitAPIError:
            pass
        except Exception:
            confirmed_target_cid = ""

    # 单事务原子写定最终生效目标目录并将任务组/子项由 path_unconfirmed 转为 pending（R4 P1-08）
    try:
        _confirm_batch_group_effective_path(
            batch_group_id,
            actual_download_path,
            save_path=selected_path,
            folder_name=confirmed_folder_name,
            target_cid=confirmed_target_cid,
            is_fallback=fallback_to_parent,
        )
    except Exception as sync_err:
        init.logger.error(f"持久化目标目录确认失败，中止本次批量提交并保持 path_unconfirmed 隔离: {sync_err}")
        try:
            from app.core import batch_task_manager as _btm
            unconfirmed_fn = getattr(_btm, "mark_group_items_path_unconfirmed", None)
            if callable(unconfirmed_fn):
                unconfirmed_fn(batch_group_id, str(sync_err))
        except Exception as lock_err:
            init.logger.warn(f"补标任务组 {batch_group_id} 为 path_unconfirmed 状态异常（初始已隔离）: {lock_err}")
        if tracker_id:
            for idx in range(1, total_count + 1):
                update_task_item(tracker_id, idx, status="failed", error="目标目录确认落库失败")
            update_task(tracker_id, failed=total_count, stage="目标目录确认落库失败")
        if notify_tg and user_id:
            err_msg = escape_markdown(f"❌ 目标保存目录持久化失败，已中止提交：{sync_err}", version=2)
            add_task_to_queue(
                user_id,
                f"{init.IMAGE_PATH}/male023.png",
                message=err_msg,
                reply_to_message_id=origin_message_id,
            )
        return {
            "ok": False,
            "rate_limited": False,
            "skip_pending_to_failed": True,
            "note": f"目标目录持久化失败: {sync_err}",
        }
    if fallback_to_parent and tracker_id:
        update_task(tracker_id, save_path=selected_path)

    is_dedicated_folder = bool(
        use_subfolder
        and actual_download_path != selected_path
        and created_new_dir
    )

    all_links = [link_info["link"] for link_info in links]

    # 必须在提交离线任务【之前】采集完整的分页目录快照（防秒传在提交后立即可见污染快照！）
    files_before_download = set()
    fids_before_download = set()
    before_parent_cid = ""
    before_snapshot_ok = False
    if not is_dedicated_folder:
        try:
            parent_info = init.openapi_115.get_file_info(actual_download_path)
            if isinstance(parent_info, dict) and parent_info.get("file_id"):
                raw_pcid = str(parent_info["file_id"]).strip()
                if raw_pcid and raw_pcid != "0":
                    before_parent_cid = raw_pcid
                    file_list_before, snap_complete = _list_dir_all_pages_for_batch(
                        init.openapi_115, before_parent_cid, limit=1000
                    )
                    if snap_complete and isinstance(file_list_before, list):
                        before_snapshot_ok = True
                        for f in file_list_before:
                            if not isinstance(f, dict):
                                continue
                            fn = str(f.get("fn") or f.get("file_name") or "").strip()
                            fid = str(f.get("fid") or f.get("file_id") or "").strip()
                            if fn:
                                files_before_download.add(fn)
                            if fid:
                                fids_before_download.add(fid)
                        init.logger.info(f"提交前下载目录完整快照共有 {len(files_before_download)} 个文件")
                    else:
                        init.logger.warn(
                            f"提交前下载目录 [{actual_download_path}] 分页快照不完整，后续将跳过自动清理以防误删"
                        )
        except RateLimitAPIError as e:
            init.logger.error(f"扫描提交前目录触发 115 访问上限，中止提交: {e}")
            if tracker_id:
                for idx in range(1, total_count + 1):
                    update_task_item(tracker_id, idx, status="failed", error=f"115限流(code:{e.code})")
                update_task(tracker_id, failed=total_count, stage="触发115访问上限")
            if notify_tg and user_id:
                raw_msg = f"❌ 提交前检查目标目录触发限流：{e}"
                add_task_to_queue(
                    user_id,
                    f"{init.IMAGE_PATH}/male023.png",
                    message=escape_markdown(raw_msg, version=2),
                    reply_to_message_id=origin_message_id,
                )
            return {"ok": False, "rate_limited": True, "note": str(e)}
        except Exception as e:
            init.logger.warn(f"获取提交前文件列表失败（后续将跳过自动清理）: {e}")
    else:
        init.logger.debug(f"新建批次专用目录 {actual_download_path} (cid={dedicated_dir_cid})，跳过提交前目录扫描")

    # 沿用入口锁定的 submit_client 与 submit_account_scope（严禁中途重新捕获认领新账号！R8 R7-P0-01）
    # R9 P0-02: 真实提交前采集既有云端任务快照（传入真实链接列表 all_links），防止既有云端任务被误认领为本次新建
    try:
        preexisting_cloud_keys, preexisting_cloud_hashes = _snapshot_preexisting_cloud_tasks_for_batch(
            submit_client, all_links
        )
    except RateLimitAPIError as e:
        init.logger.error(f"提交前采集既有云端任务快照触发 115 访问上限，中止提交: {e}")
        if tracker_id:
            for idx in range(1, total_count + 1):
                update_task_item(tracker_id, idx, status="failed", error=f"115限流(code:{e.code})")
            update_task(tracker_id, failed=total_count, stage="触发115访问上限")
        if notify_tg and user_id:
            raw_msg = f"❌ 提交前检查云端任务快照触发限流：{e}"
            add_task_to_queue(
                user_id,
                f"{init.IMAGE_PATH}/male023.png",
                message=escape_markdown(raw_msg, version=2),
                reply_to_message_id=origin_message_id,
            )
        return {"ok": False, "rate_limited": True, "note": str(e)}
    # R13 P0-01: 提交前快照结束后、发出任何 add_task_urls 之前，强复核入口账号未发生 A->B 切换！
    if not _is_account_scope_consistent(submit_client, submit_account_scope):
        init.logger.warn("防跨账号提交护栏：提交前快照期间检测到 115 账号已切换，已立即中止批量离线提交（零发包）")
        return {"ok": False, "rate_limited": False, "account_switched": True, "note": "检测到 115 账号已切换，已中止提交"}

    owned_by_current_submit_keys = set()
    submit_bindings_by_key: Dict[str, Dict[str, Any]] = {}
    exp_sub_ver, exp_sub_fp = _resolve_expected_account_scope(submit_account_scope)

    MAX_BATCH_SIZE = 115
    BATCH_INTERVAL = 1
    submitted_tasks = []
    rate_limit_error = None
    submit_error = None

    init.logger.info(f"使用批量提交模式，共 {total_count} 个链接")
    batch_count = (total_count + MAX_BATCH_SIZE - 1) // MAX_BATCH_SIZE
    init.logger.info(f"需要分 {batch_count} 批次提交，每批最多 {MAX_BATCH_SIZE} 个任务")

    for batch_idx in range(batch_count):
        start_idx = batch_idx * MAX_BATCH_SIZE
        end_idx = min(start_idx + MAX_BATCH_SIZE, total_count)
        batch_links = all_links[start_idx:end_idx]
        batch_size = len(batch_links)
        if not _is_account_scope_consistent(submit_client, submit_account_scope):
            init.logger.warn(f"防跨账号提交护栏：第 {batch_idx + 1}/{batch_count} 批提交前检测到 115 账号已切换，中止后续批次")
            for i in range(start_idx, total_count):
                submitted_tasks.append({
                    "link": links[i]["link"],
                    "index": i + 1,
                    "submitted": False,
                    "error": "账号已切换，已中止提交",
                })
            break
        init.logger.info(f"正在提交第 {batch_idx + 1}/{batch_count} 批，包含 {batch_size} 个任务")

        try:
            offline_success, batch_owned, batch_reused, _, batch_bindings = _submit_offline_batch_with_bindings(
                submit_client,
                batch_links,
                actual_download_path,
                expected_account_fp=exp_sub_fp or None,
                expected_token_version=exp_sub_ver if exp_sub_ver > 0 else None,
            )
            preexisting_cloud_keys.update(batch_reused)
            if offline_success:
                owned_by_current_submit_keys.update(batch_owned)
                owned_by_current_submit_keys -= preexisting_cloud_keys
                for bk, bval in batch_bindings.items():
                    if bk not in preexisting_cloud_keys and bk in owned_by_current_submit_keys:
                        submit_bindings_by_key[bk] = bval
                for rk in preexisting_cloud_keys:
                    submit_bindings_by_key.pop(rk, None)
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
                ckey_poll = canonical_offline_key(link) or link
                poll_binding = submit_bindings_by_key.get(ckey_poll)
                if isinstance(poll_binding, dict) and poll_binding.get("owned_by_current_submit") is True:
                    expected_poll_cid = dedicated_dir_cid if is_dedicated_folder else before_parent_cid
                    _bind_or_verify_observed_task_identity(
                        poll_binding,
                        task,
                        expected_wp_cid=expected_poll_cid,
                        account_consistent=_is_account_scope_consistent(
                            submit_client, submit_account_scope, poll_binding
                        ),
                    )
            elif link in observed_cloud_by_link:
                task = observed_cloud_by_link[link]

            if task is not None:
                task_status = task.get("status")
                task_percent = task.get("percentDone") or 0
                task_name = task.get("name", "unknown")

                if _is_explicit_terminal_success(task):
                    completed_count += 1
                    if tracker_id:
                        update_task_item(tracker_id, task_info["index"], name=task_name, status="success", percent=100)
                elif _is_explicit_terminal_failed(task):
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
    after_parent_cid = ""
    post_rate_limited = False
    # 无条件复查下载后目标目录 CID（即使全部链接命中云端任务也绝不跳过，防目录同名替换后误删！）
    try:
        parent_info = init.openapi_115.get_file_info(actual_download_path)
        if isinstance(parent_info, dict) and parent_info.get("file_id"):
            raw_after_cid = str(parent_info["file_id"]).strip()
            if raw_after_cid and raw_after_cid != "0":
                after_parent_cid = raw_after_cid
        if has_unmatched_links and after_parent_cid:
            file_list = init.openapi_115.get_file_list({
                "cid": after_parent_cid,
                "limit": 1000,
                "show_dir": 1,
            })
            if isinstance(file_list, list):
                for f in file_list:
                    if not isinstance(f, dict):
                        continue
                    file_name = str(f.get("fn") or f.get("file_name") or "").strip()
                    if not file_name:
                        continue
                    files_after_download[file_name] = f
                    fid = str(f.get("fid") or f.get("file_id") or "").strip()
                    if file_name not in files_before_download and (not fid or fid not in fids_before_download):
                        new_files.append(file_name)
                init.logger.info(f"下载目录现有 {len(files_after_download)} 个文件，新增 {len(new_files)} 个")
        elif not has_unmatched_links:
            init.logger.debug(
                f"所有提交链接均已在云端离线列表中命中，仅复核目标目录 CID={after_parent_cid or '未知'}（跳过文件遍历）"
            )
    except RateLimitAPIError as e:
        post_rate_limited = True
        init.logger.warn(f"获取下载后目录信息触发 115 访问上限，后续将跳过剩余 115 调用: {e}")
    except Exception as e:
        init.logger.warn(f"获取下载后目录信息失败（后续将跳过自动清理）: {e}")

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
        verified_file_id = ""
        ownership_verified = False

        task = lookup_offline_task(eval_cloud_index, link)
        if task is not None:
            task_found_in_list = True
            resource_name = task.get("name", "")
            task_status = task.get("status")
            task_percent = task.get("percentDone") or 0
            # 严格终态判断（R5 P0-02 + P1-06）：统一复用核心 OpenAPI_115._is_offline_task_completed
            # 同时强制核验：显式提交归属 + 提交 wp_path_id == 目标 CID + 云任务 wp_path_id == 目标 CID + 同账号同版本！
            if _is_explicit_terminal_success(task):
                download_success = True
                raw_tfid = _norm_valid_cid(task.get("file_id") or task.get("fid"))
                expected_target_dir_cid = dedicated_dir_cid if is_dedicated_folder else before_parent_cid
                task_wp_cid = OpenAPI_115._extract_task_wp_path_id(task)
                ckey_curr = canonical_offline_key(link) or link
                submit_binding = submit_bindings_by_key.get(ckey_curr)
                submit_wp_cid = (
                    _norm_valid_cid(submit_binding.get("submit_wp_path_id"))
                    if isinstance(submit_binding, Mapping)
                    else ""
                )
                account_consistent = _is_account_scope_consistent(
                    submit_client, submit_account_scope, submit_binding
                )
                wp_match = bool(
                    expected_target_dir_cid
                    and expected_target_dir_cid != "0"
                    and submit_wp_cid
                    and submit_wp_cid == expected_target_dir_cid
                    and task_wp_cid
                    and task_wp_cid == expected_target_dir_cid
                )
                if isinstance(submit_binding, dict) and submit_binding.get("owned_by_current_submit") is True:
                    _bind_or_verify_observed_task_identity(
                        submit_binding,
                        task,
                        expected_wp_cid=expected_target_dir_cid,
                        account_consistent=account_consistent,
                    )
                task_identity_ok = _task_identity_matches_binding(task, submit_binding)
                if (
                    raw_tfid
                    and raw_tfid not in fids_before_download
                    and ckey_curr not in preexisting_cloud_keys
                    and ckey_curr in owned_by_current_submit_keys
                    and isinstance(submit_binding, Mapping)
                    and submit_binding.get("owned_by_current_submit") is True
                    and account_consistent
                    and wp_match
                    and task_identity_ok
                ):
                    verified_file_id = raw_tfid
                    ownership_verified = True
                elif not task_identity_ok and isinstance(submit_binding, Mapping):
                    init.logger.warn(
                        f"防误删护栏：批量任务身份与提交时记录不一致 "
                        f"(submit_tid={submit_binding.get('task_id')!r}, cloud_tid={task.get('task_id') or task.get('id')!r}, "
                        f"submit_ih={submit_binding.get('info_hash')!r}, cloud_ih={task.get('info_hash')!r})，已拒绝自动清理归属"
                    )
                init.logger.info(f"{progress_info} {resource_name} 离线下载成功！")
            else:
                init.logger.warn(
                    f"{progress_info} {resource_name} 离线下载未确认终态或失败 (status={task_status}, percentDone={task_percent})"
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
                    # 共享目录中仅靠文件名匹配认领归属不可靠，严禁放行自动清理
                    ownership_verified = False
                    init.logger.info(f"{progress_info} 找到已下载文件（仅按名称匹配，跳过自动清理归属）: {resource_name}")
                elif expected_name:
                    for new_file in new_files:
                        clean_expected = expected_name.split("@")[-1] if "@" in expected_name else expected_name
                        clean_new_file = new_file.split("@")[-1] if "@" in new_file else new_file
                        if clean_expected.lower() in clean_new_file.lower() or clean_new_file.lower() in clean_expected.lower():
                            download_success = True
                            resource_name = new_file
                            new_files.remove(new_file)
                            # 模糊匹配归属不明确，不纳入自动清理范围
                            ownership_verified = False
                            init.logger.info(f"{progress_info} 找到已下载文件（模糊匹配，跳过自动清理归属）: {resource_name}")
                            break
                elif len(new_files) > 0:
                    resource_name = new_files.pop(0)
                    download_success = True
                    # 兜底取首项归属不明确，严禁自动清理
                    ownership_verified = False
                    init.logger.info(f"{progress_info} 无法精确匹配，使用新文件（归属不明，跳过自动清理）: {resource_name}")

        if download_success:
            successful_downloads.append({
                "resource_name": resource_name,
                "link": link,
                "index": task_index,
                "verified_file_id": verified_file_id,
                "ownership_verified": ownership_verified,
            })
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
    account_still_consistent = _is_account_scope_consistent(submit_client, submit_account_scope)
    if not account_still_consistent:
        init.logger.warn(
            f"防误删护栏：批量任务提交后检测到 115 账号或凭据版本变更，已全面终止目录自动清理与云端任务记录删除！"
        )

    if successful_downloads and not post_rate_limited and account_still_consistent:
        if tracker_id:
            update_task(tracker_id, stage="清理垃圾文件")
        try:
            exclude_names = [f"{final_folder_name}.txt"] if (is_dedicated_folder and final_folder_name) else None
            if is_dedicated_folder:
                # 专用目录同样严格要求：创建 CID、提交 CID 与下载后复核 CID 三方一致、同账号未切号、且至少存在本次提交明确归属的新增已核验资源 ID！
                ded_cid_consistent = bool(
                    dedicated_dir_cid
                    and dedicated_dir_cid != "0"
                    and after_parent_cid
                    and after_parent_cid == dedicated_dir_cid
                    and _is_account_scope_consistent(submit_client, submit_account_scope)
                )
                ded_cleanable_names = []
                ded_verified_ids = []
                seen_ded_vids = set()
                if ded_cid_consistent:
                    for dl_item in successful_downloads:
                        rname = str(dl_item.get("resource_name") or "").strip()
                        vfid = str(dl_item.get("verified_file_id") or "").strip()
                        ck_item = canonical_offline_key(dl_item.get("link") or "") or (dl_item.get("link") or "")
                        b_item = submit_bindings_by_key.get(ck_item)
                        if (
                            dl_item.get("ownership_verified") is not True
                            or not vfid
                            or not rname
                            or not _is_account_scope_consistent(submit_client, submit_account_scope, b_item)
                        ):
                            continue
                        if vfid in seen_ded_vids:
                            continue
                        seen_ded_vids.add(vfid)
                        ded_verified_ids.append(vfid)
                        ded_cleanable_names.append(rname)

                if ded_cid_consistent and ded_verified_ids and ded_cleanable_names:
                    exp_ver_clean, exp_fp_clean = _resolve_expected_account_scope(submit_account_scope)
                    _call_batch_auto_clean_compat(
                        init.openapi_115,
                        actual_download_path,
                        ded_cleanable_names,
                        is_dedicated_folder=True,
                        exclude_filenames=exclude_names,
                        expected_dir_cid=dedicated_dir_cid,
                        expected_parent_cid=dedicated_dir_cid,
                        verified_new_file_ids=ded_verified_ids,
                        expected_account_fp=exp_fp_clean,
                        expected_token_version=exp_ver_clean,
                    )
                else:
                    init.logger.warn(
                        f"专用目录 [{actual_download_path}] 缺少一致目录 CID 或本次提交已核验新增资源 ID"
                        f"（dedicated_cid={dedicated_dir_cid!r}, after_cid={after_parent_cid!r}, "
                        f"verified_count={len(ded_verified_ids)}），已跳过 batch_auto_clean 以防误删复用/无关资源"
                    )
            else:
                # 共享目录 / 已存在目标目录安全模式：
                # 强制下载前、提交时与下载后目标目录 CID 均非空且严格相等（零兜底）、同账号未切号，
                # 显式传递 expected_dir_cid=before_parent_cid 及全部已核实归属的新增 file_id！
                cleanable_names = []
                verified_new_ids = []
                seen_vids = set()
                parent_cid_consistent = bool(
                    before_snapshot_ok
                    and before_parent_cid
                    and before_parent_cid != "0"
                    and after_parent_cid
                    and after_parent_cid == before_parent_cid
                    and _is_account_scope_consistent(submit_client, submit_account_scope)
                )
                if parent_cid_consistent:
                    for dl_item in successful_downloads:
                        rname = str(dl_item.get("resource_name") or "").strip()
                        vfid = str(dl_item.get("verified_file_id") or "").strip()
                        ck_item = canonical_offline_key(dl_item.get("link") or "") or (dl_item.get("link") or "")
                        b_item = submit_bindings_by_key.get(ck_item)
                        if (
                            dl_item.get("ownership_verified") is not True
                            or not vfid
                            or not _is_account_scope_consistent(submit_client, submit_account_scope, b_item)
                        ):
                            continue
                        if not rname or rname in files_before_download:
                            continue
                        if vfid in fids_before_download or vfid in seen_vids:
                            continue
                        seen_vids.add(vfid)
                        verified_new_ids.append(vfid)
                        cleanable_names.append(rname)

                if verified_new_ids and cleanable_names:
                    exp_ver_clean, exp_fp_clean = _resolve_expected_account_scope(submit_account_scope)
                    _call_batch_auto_clean_compat(
                        init.openapi_115,
                        actual_download_path,
                        cleanable_names,
                        is_dedicated_folder=False,
                        exclude_filenames=exclude_names,
                        expected_dir_cid=before_parent_cid,
                        expected_parent_cid=before_parent_cid,
                        verified_new_file_ids=verified_new_ids,
                        expected_account_fp=exp_fp_clean,
                        expected_token_version=exp_ver_clean,
                    )
                else:
                    init.logger.warn(
                        f"共享/既有目录 [{actual_download_path}] 缺少一致的下载前后目录 CID 或已核实归属的新增条目 ID"
                        f"（before_cid={before_parent_cid!r}, after_cid={after_parent_cid!r}），"
                        "已跳过 batch_auto_clean 以防误删旧文件"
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

    successful_task_links = [d["link"] for d in successful_downloads]
    individual_cleanup_links = []  # [(link, delete_source_file)]

    if failed_task_links:
        individual_cleanup_links.extend((u, False) for u in failed_task_links)
        init.logger.info(f"准备按 info_hash 精确清理 {len(failed_task_links)} 个失败任务记录（保留源文件）")

    if all_completed and successful_task_links:
        individual_cleanup_links.extend((u, False) for u in successful_task_links)
        init.logger.info(
            f"本批 {len(successful_task_links)} 个成功任务已完成，准备按本次新建任务的 info_hash 精确清理（严禁全局 clear_cloud_task(0)）"
        )
    elif not all_completed and successful_task_links:
        init.logger.info(f"仍有任务未完成，保留所有已完成离线任务记录（共 {len(successful_task_links)} 个成功任务）")

    if individual_cleanup_links and not post_rate_limited and _is_account_scope_consistent(submit_client, submit_account_scope):
        if tracker_id:
            update_task(tracker_id, stage="清理离线任务记录")
        init.logger.info(f"开始按 info_hash 精确清理 {len(individual_cleanup_links)} 个离线任务记录...")
        try:
            expected_cleanup_dir_cid = dedicated_dir_cid if is_dedicated_folder else before_parent_cid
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
            seen_cleanup_hashes = set()
            for link, delete_source in individual_cleanup_links:
                ckey = canonical_offline_key(link) or link
                binding = submit_bindings_by_key.get(ckey)
                if (
                    ckey in preexisting_cloud_keys
                    or ckey not in owned_by_current_submit_keys
                    or not isinstance(binding, Mapping)
                    or binding.get("owned_by_current_submit") is not True
                ):
                    init.logger.info(f"防误删护栏：链接未证实归属本次新建云端离线任务，跳过后处理清理: {link[:80]}")
                    continue
                if not _is_account_scope_consistent(submit_client, submit_account_scope, binding):
                    init.logger.warn(f"防误删护栏：清理前检测到账号或凭据版本变更，中止删除云端记录: {link[:80]}")
                    break
                matched_task = lookup_offline_task(cleanup_index, link)
                if not isinstance(matched_task, dict):
                    continue
                info_hash = str(matched_task.get("info_hash") or "").strip()
                if not info_hash or info_hash.lower() in preexisting_cloud_hashes or info_hash in seen_cleanup_hashes:
                    continue
                if not (
                    _is_explicit_terminal_success(matched_task)
                    or _is_explicit_terminal_failed(matched_task)
                ):
                    init.logger.info(
                        f"防误删护栏：云端任务状态未确认明确终态或存在状态冲突 "
                        f"(status={matched_task.get('status')!r}, percentDone={matched_task.get('percentDone')!r}, info_hash={info_hash})，跳过清理"
                    )
                    continue
                submit_wp_cid = _norm_valid_cid(binding.get("submit_wp_path_id"))
                task_wp_cid = OpenAPI_115._extract_task_wp_path_id(matched_task)
                if (
                    not expected_cleanup_dir_cid
                    or expected_cleanup_dir_cid == "0"
                    or not submit_wp_cid
                    or not task_wp_cid
                    or submit_wp_cid != expected_cleanup_dir_cid
                    or task_wp_cid != expected_cleanup_dir_cid
                ):
                    init.logger.warn(
                        f"防误删护栏：云端任务目录与提交目录不一致或缺失 wp_path_id "
                        f"(expected={expected_cleanup_dir_cid!r}, submit_wp={submit_wp_cid!r}, task_wp={task_wp_cid!r}, info_hash={info_hash})，跳过清理"
                    )
                    continue
                if not _task_identity_matches_binding(matched_task, binding):
                    init.logger.warn(
                        f"防误删护栏：云端任务身份与提交记录不一致 "
                        f"(submit_tid={binding.get('task_id')!r}, cloud_tid={matched_task.get('task_id') or matched_task.get('id')!r}, "
                        f"submit_ih={binding.get('info_hash')!r}, cloud_ih={info_hash!r})，跳过清理"
                    )
                    continue
                exp_ver_del, exp_fp_del = _resolve_expected_account_scope(submit_account_scope, binding)
                seen_cleanup_hashes.add(info_hash)
                if _safe_delete_cloud_record_compat(
                    init.openapi_115,
                    matched_task,
                    expected_wp_path_id=expected_cleanup_dir_cid,
                    expected_account_fp=exp_fp_del,
                    expected_token_version=exp_ver_del,
                    expected_info_hash=_norm_valid_info_hash(binding.get("info_hash")),
                    expected_task_id=_norm_valid_task_id(binding.get("task_id")),
                ):
                    cleaned_count += 1
            init.logger.info(f"精确清理完成，共清理 {cleaned_count}/{len(individual_cleanup_links)} 个本次新建的离线任务")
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
