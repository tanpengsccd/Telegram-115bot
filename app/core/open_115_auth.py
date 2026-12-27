# -*- coding: utf-8 -*-
"""115 OpenAPI auth, rate-limit cooldown, HTTP session/transport, and token lifecycle mixin."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

import qrcode
import requests
from requests.adapters import HTTPAdapter
from telegram.helpers import escape_markdown

import init
from app.utils.logger import redact_secret_text
from app.utils.message_queue import add_task_to_queue

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_ORIG_TIME_SLEEP = time.sleep

DEFAULT_HTTP_TIMEOUT = (10, 30)
RATE_LIMIT_COOLDOWN_SECONDS = 60.0
RATE_LIMIT_ERROR_CODES = (770004, 429)
RATE_LIMIT_MESSAGE_HINTS = ("已达到当前访问上限",)

_rate_limit_cooldown_lock = threading.Lock()
_rate_limited_until: float = 0.0
_rate_limit_last_code: int = 770004
_rate_limit_last_message: str = ""


def _get_facade_attr(name: str, default):
    """允许测试通过 patch('app.core.open_115.<name>') 无缝拦截子模块调用。"""
    facade = sys.modules.get("app.core.open_115")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


class NonRetryableAPIError(Exception):
    """无需由 handle_token_expiry 重复重试的业务错误（如已处理过的 10008 重复任务错误）。"""

    def __init__(self, message: str, code=None, response=None):
        super().__init__(message)
        self.code = code
        self.response = response


class AccountSwitchedError(NonRetryableAPIError):
    """在持锁读取请求头或发包前检测到账号已切换/凭据版本变更时抛出，阻断跨账号发包与重试。"""

    def __init__(self, message: str = "账号已切换，中止请求 (account_switched)", reason: str = "account_switched"):
        super().__init__(message, code="account_switched")
        self.reason = str(reason or "account_switched")


class RateLimitAPIError(NonRetryableAPIError):
    """115 开放平台触发访问上限 / 限流错误（如 code=770004 或 HTTP 429），严禁重试。"""

    DEFAULT_CODE = 770004

    def __init__(self, message: str = None, code=DEFAULT_CODE, api_message: str = "", response=None):
        self.api_message = str(api_message or "")
        effective_code = self.DEFAULT_CODE if code is None else code
        if not message:
            message = (
                f"115 开放平台触发访问上限（code: {effective_code}），"
                "请稍后再试或排查同账号其他 115 应用的调用频率"
            )
        super().__init__(message, code=effective_code, response=response)


_API_ERROR_CODE_KEYS = (
    "code",
    "errcode",
    "errno",
    "errNo",
    "err_code",
    "error_code",
    "errorCode",
    "ret_code",
    "retcode",
)
_STRICT_API_CODE_INT_RE = re.compile(r"\A-?[0-9]+\Z", re.ASCII)


def _parse_api_code(raw_code):
    if isinstance(raw_code, bool) or raw_code is None:
        return None
    if type(raw_code) is int:
        return raw_code
    if isinstance(raw_code, float):
        if math.isfinite(raw_code) and raw_code.is_integer():
            return int(raw_code)
        return None
    if isinstance(raw_code, str):
        s = raw_code.strip()
        if 0 < len(s) <= 64 and _STRICT_API_CODE_INT_RE.fullmatch(s):
            return int(s)
    return None


def _is_positive_api_flag(raw_val: Any) -> bool:
    """Strict positive allowlist for upstream `state` / `ok` success flags: ONLY True, int 1, or 'true'/'1'."""
    if raw_val is True:
        return True
    if type(raw_val) is int and raw_val == 1:
        return True
    if isinstance(raw_val, str) and raw_val.strip().lower() in ("true", "1"):
        return True
    return False


def _is_falsy_api_flag(raw_val: Any) -> bool:
    """R11 P1-07/P1-04: Anything outside the strict positive allowlist (False, 0, 0.0, None, '', 'false', '0', etc.) is failure!"""
    return not _is_positive_api_flag(raw_val)


def is_explicit_api_error_response(resp: Any) -> Tuple[bool, str]:
    """
    R11 P1-07 / P1-04 / P0-02: Unified fail-first upstream API response error detector shared
    across offline single-page, full-list, submit, file info, file ops, upload init, and directory
    listing responses. Returns `(is_error, reason)`.
    - Uses strict positive allowlist for `state` & `ok` (rejecting False, 0, 0.0, None, '', 'false', '0', etc.);
    - Rejects ANY truthy `error` (including `error=True`, non-empty str/dict/list, nonzero int/float);
    - Rejects ANY nonzero or unparseable code across ALL aliases in `_API_ERROR_CODE_KEYS`
      (`code`, `errcode`, `errno`, `errNo`, `err_code`, `error_code`, `errorCode`, `ret_code`, `retcode`);
    - Rejects explicit failure `status` strings — EVEN when `code == 0` or `state == True`!
    """
    if not isinstance(resp, dict):
        return True, "non_dict_response"
    if "state" in resp and _is_falsy_api_flag(resp.get("state")):
        return True, str(resp.get("error") or resp.get("message") or "upstream_state_false")
    if "ok" in resp and _is_falsy_api_flag(resp.get("ok")):
        return True, str(resp.get("error") or resp.get("message") or "upstream_ok_false")
    if "error" in resp and resp.get("error"):
        err_v = resp.get("error")
        return True, "upstream_error_true" if err_v is True else str(err_v)
    for k in _API_ERROR_CODE_KEYS:
        if k in resp and resp.get(k) is not None and resp.get(k) != "":
            c = _parse_api_code(resp.get(k))
            if c is None:
                return True, f"invalid_{k}"
            if c != 0:
                return True, f"upstream_{k}_{c}"
    raw_st = resp.get("status")
    if isinstance(raw_st, str) and raw_st.strip().lower() in ("failed", "error", "rejected", "invalid"):
        return True, f"upstream_status_{raw_st.strip().lower()}"
    return False, ""


def _is_truthy_truncation_flag(raw_val: Any) -> bool:
    """Detect any truthy truncation/partial flag (True, 1, 1.0, 'true', '1', 'yes', etc.)."""
    if raw_val is None or raw_val is False:
        return False
    if type(raw_val) is int:
        return raw_val != 0
    if isinstance(raw_val, float):
        return (not math.isfinite(raw_val)) or raw_val != 0.0
    if isinstance(raw_val, str):
        s = raw_val.strip().lower()
        if s in ("", "false", "0", "0.0", "no", "none", "null"):
            return False
        return True
    return bool(raw_val)


def is_explicit_truncated_response(resp: Any) -> Tuple[bool, str]:
    """R12/R14 P0-05/P1-04/P1-05: Reject upstream responses explicitly flagged as truncated/partial/incomplete."""
    if not isinstance(resp, dict):
        return False, ""
    for k in ("truncated", "is_truncated", "partial", "is_partial", "incomplete", "is_incomplete"):
        if k in resp and _is_truthy_truncation_flag(resp.get(k)):
            return True, f"upstream_{k}"
    if "complete" in resp and _is_falsy_api_flag(resp.get("complete")):
        return True, "upstream_incomplete"
    return False, ""


def is_explicit_api_error_or_truncated_deep(resp: Any, *, max_depth: int = 8) -> Tuple[bool, str]:
    """
    R14 P0-02/P0-05/P1-04/P1-05: Recursively inspect an upstream payload and ALL nested dicts/lists
    (including `data`, `result`, `tasks`, `paths`, nested lists `[[...]]`, etc.) for ANY explicit
    API error or truncation/partial/incomplete flag. Fails CLOSED (`nested_depth_exceeded`) if
    nested containers exceed `max_depth`!
    """
    if not isinstance(resp, dict):
        return True, "non_dict_response"

    def _walk(node: Any, depth: int) -> Tuple[bool, str]:
        if isinstance(node, dict):
            err, err_reason = is_explicit_api_error_response(node)
            if err:
                return True, err_reason
            trunc, trunc_reason = is_explicit_truncated_response(node)
            if trunc:
                return True, trunc_reason
            for v in node.values():
                if isinstance(v, (dict, list, tuple)):
                    if depth <= 0:
                        return True, "nested_depth_exceeded"
                    bad, reason = _walk(v, depth - 1)
                    if bad:
                        return True, f"nested_{reason}"
            return False, ""
        if isinstance(node, (list, tuple)):
            for item in node:
                if isinstance(item, (dict, list, tuple)):
                    if depth <= 0:
                        return True, "nested_depth_exceeded"
                    bad, reason = _walk(item, depth - 1)
                    if bad:
                        return True, f"nested_{reason}"
            return False, ""
        return False, ""

    return _walk(resp, max_depth)


def _is_rate_limit_response(result, status_code=None) -> bool:
    """统一判定 115 API 响应是否命中访问上限 / 频率限制（code=770004、HTTP 429 或特定文案）。"""
    if status_code == 429:
        return True
    if not isinstance(result, dict):
        return False

    code = _parse_api_code(result.get("code"))
    if code is None:
        code = _parse_api_code(result.get("errno"))
    if code in RATE_LIMIT_ERROR_CODES:
        return True

    if result.get("state") is True and (code is None or code == 0):
        return False

    msg = str(result.get("message") or result.get("error") or "")
    if msg and any(hint in msg for hint in RATE_LIMIT_MESSAGE_HINTS):
        return True
    return False


is_rate_limit_response = _is_rate_limit_response


def reset_rate_limit_cooldown() -> None:
    """重置全局 770004/429 熔断冷却窗口（供单测或人工恢复使用）。"""
    global _rate_limited_until, _rate_limit_last_code, _rate_limit_last_message
    with _rate_limit_cooldown_lock:
        _rate_limited_until = 0.0
        _rate_limit_last_code = RateLimitAPIError.DEFAULT_CODE
        _rate_limit_last_message = ""


def _trigger_rate_limit_cooldown(
    code: int,
    api_message: str = "",
    cooldown_seconds: float = RATE_LIMIT_COOLDOWN_SECONDS,
) -> None:
    global _rate_limited_until, _rate_limit_last_code, _rate_limit_last_message
    until = time.monotonic() + max(0.0, float(cooldown_seconds))
    with _rate_limit_cooldown_lock:
        if until > _rate_limited_until:
            _rate_limited_until = until
        _rate_limit_last_code = int(code) if code is not None else RateLimitAPIError.DEFAULT_CODE
        _rate_limit_last_message = str(api_message or "")


def _check_rate_limit_cooldown() -> None:
    with _rate_limit_cooldown_lock:
        remaining = _rate_limited_until - time.monotonic()
        if remaining > 0:
            code = _rate_limit_last_code
            api_msg = _rate_limit_last_message
        else:
            return
    if getattr(init, "logger", None):
        init.logger.warn(
            f"[API] 处于 115 访问上限冷却窗口（剩余 {remaining:.1f}s），跳过外部请求直接熔断 (code={code})"
        )
    raise RateLimitAPIError(code=code, api_message=api_msg)


def _raise_if_rate_limited(result, status_code=None) -> None:
    """若命中 115 开放平台访问上限，触发进程级冷却窗口并立即抛出不可重试的 RateLimitAPIError。"""
    if not _is_rate_limit_response(result, status_code=status_code):
        return

    code = None
    api_message = ""
    if isinstance(result, dict):
        code = _parse_api_code(result.get("code"))
        if code is None:
            code = _parse_api_code(result.get("errno"))
        api_message = str(result.get("message") or result.get("error") or "")
    elif result is not None:
        api_message = str(result)

    if code is None or code == 0:
        code = 429 if status_code == 429 else RateLimitAPIError.DEFAULT_CODE

    _trigger_rate_limit_cooldown(code=code, api_message=api_message)
    if getattr(init, "logger", None):
        init.logger.warn(
            f"[API] 115 开放平台触发访问上限 (code={code}, http_status={status_code}): {api_message}"
        )
    raise RateLimitAPIError(code=code, api_message=api_message, response=result)


def _no_duplicate_keys_hook(pairs):
    """严格 JSON 对象解析钩子：拒绝同一对象内出现重复键（防止 {"access_token": true, "access_token": "real"} 绕过）。"""
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _json_loads_no_duplicate_keys(raw_text: str):
    return json.loads(raw_text, object_pairs_hook=_no_duplicate_keys_hook)


def _json_load_no_duplicate_keys(fp):
    return _json_loads_no_duplicate_keys(fp.read())


def handle_token_expiry(func):
    """装饰器：统一处理API调用中的token过期情况（带快照防并发重复刷新与线程局部跨重试账号锁死隔离）"""

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        max_retries = 2  # 最大重试次数
        response = None
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)
        lineage_fn = getattr(self, "_is_same_account_refresh_descendant", None)
        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)

        def _capture_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        if callable(eff_scope_fn):
            outer_ver, outer_fp = eff_scope_fn()
        else:
            outer_ver, outer_fp = _capture_scope()
        func_name = getattr(func, "__name__", "")

        def _scope_ok(cur_ver: int, cur_fp: str) -> bool:
            if cur_ver == outer_ver and cur_fp == outer_fp:
                return True
            if callable(lineage_fn) and lineage_fn(outer_ver, outer_fp, cur_ver, cur_fp):
                return True
            return False

        def _is_already_switched_response(resp: Any) -> bool:
            if hasattr(resp, "get") and resp.get("account_switched") is True:
                return True
            if (
                isinstance(resp, tuple)
                and len(resp) == 2
                and hasattr(resp[1], "get")
                and resp[1].get("account_switched") is True
            ):
                return True
            return False

        def _account_switched_abort():
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号重试护栏触发：{func_name} 重试窗口期间检测到账号切换 "
                    f"(start_ver={outer_ver}, start_fp={outer_fp!r})，立即中止重试"
                )
            if func_name == "get_offline_tasks_by_page":
                return {
                    "ok": False,
                    "count": 0,
                    "page_count": 0,
                    "tasks": [],
                    "account_switched": True,
                    "error": "account_switched",
                }
            if func_name in ("_offline_download_specify_path_raw", "_offline_download_specify_path_batch_raw"):
                return {
                    "account_switched": True,
                    "error": "account_switched",
                    "account_token_version": outer_ver,
                    "account_fingerprint": outer_fp,
                }
            if func_name == "_get_file_info_strict_raw":
                return {
                    "code": -1,
                    "account_switched": True,
                    "message": "account_switched",
                }
            if func_name in ("_rename_file_by_id_raw", "_delete_files_by_ids_raw", "_move_files_by_ids_raw"):
                return False, "账号已切换，中止重试 (account_switched)"
            if func_name == "_upload_file_to_cid_raw":
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "account_switched": True,
                    "error": "账号已切换，中止重试 (account_switched)",
                }
            if func_name in ("rename", "rename_by_id", "delet_file", "_create_directory_raw"):
                if func_name == "_create_directory_raw":
                    return False, False, ""
                return False
            return None

        def _run_attempts(scope_frame: Optional[Dict[str, Any]]):
            nonlocal outer_ver, outer_fp, response
            for attempt in range(max_retries):
                try:
                    cur_ver, cur_fp = _capture_scope()
                    if not _scope_ok(cur_ver, cur_fp):
                        return _account_switched_abort()

                    raw_used = getattr(self, "access_token", "")
                    used_token = raw_used if type(raw_used) is str else ""
                    response = func(self, *args, **kwargs)

                    if isinstance(response, dict):
                        _raise_if_rate_limited(response)
                    if isinstance(response, dict) and "code" in response:
                        if response["code"] == 40140125:
                            if attempt < max_retries - 1:
                                init.logger.info("Token需要刷新，正在重试...")
                                # 仅允许同一账号的 refreshToken 旋转（若已被 OAuth/切号切到新账号，必须拦截！）
                                pre_ver, pre_fp = _capture_scope()
                                if not _scope_ok(pre_ver, pre_fp):
                                    return _account_switched_abort()
                                if self.refresh_access_token(failed_access_token=used_token):
                                    # 再次核验：若是因 OAuth/显式切号导致的凭据变化，严禁跨账号重试！
                                    new_ver, new_fp = _capture_scope()
                                    if (new_ver != outer_ver or new_fp != outer_fp) and not (
                                        getattr(self, "_last_token_change_source", "") == "refresh"
                                        and _scope_ok(new_ver, new_fp)
                                    ):
                                        return _account_switched_abort()
                                    outer_ver, outer_fp = new_ver, new_fp
                                    if scope_frame is not None:
                                        scope_frame["ver"] = new_ver
                                        scope_frame["fp"] = new_fp
                                    continue
                                init.logger.warn("Token刷新失败，请发送 /auth 重新扫码授权！")
                                return None
                            else:
                                init.logger.warn("Token刷新后仍然失败")
                                return None
                        elif response["code"] in [40140116, 40140119]:
                            init.logger.warn("Access token 已过期，请重新授权！")
                            return None
                        elif response["code"] == 40140118:
                            init.logger.warn("开发者认证已过期，请到115开放平台重新授权！")
                            return None
                        elif response["code"] == 40140110:
                            init.logger.warn("应用已过期，请到115开放平台重新授权！")
                            return None
                        elif response["code"] == 40140109:
                            init.logger.warn("应用被停用，请到115开放平台查询详细信息！")
                            return None
                        elif response["code"] == 40140108:
                            init.logger.warn("应用审核未通过，请稍后再试！")
                            return None

                    # 对于单次已发出并落地的写操作（如 del_faild_offline_task / clear_cloud_task / 单次删移改），
                    # 若本次 attempt 已凭旧账号锁内构建的 Bearer A 发出并成功执行，不得把真实执行结果抹成 None；
                    # 后续重试或下一批条目仍会被 TLS 绑定范围在发包前硬拦截！
                    # 对于只读查询或多步复合操作，响应返回后若检测到账号切换，必须丢弃旧账号数据。
                    _committed_single_mutations = {
                        "del_faild_offline_task",
                        "clear_cloud_task",
                        "_delete_files_by_ids_raw",
                        "delet_file",
                        "delete_single_file",
                        "_move_files_by_ids_raw",
                        "move_file",
                        "_rename_file_by_id_raw",
                        "rename",
                        "rename_by_id",
                    }
                    if func_name not in _committed_single_mutations:
                        post_ver, post_fp = _capture_scope()
                        if not _scope_ok(post_ver, post_fp):
                            if _is_already_switched_response(response):
                                return response
                            return _account_switched_abort()

                    return response

                except AccountSwitchedError:
                    return _account_switched_abort()
                except (NonRetryableAPIError, ValueError):
                    raise
                except Exception as e:
                    cur_ver, cur_fp = _capture_scope()
                    if not _scope_ok(cur_ver, cur_fp):
                        return _account_switched_abort()
                    # R14 P0-09: Respect single-attempt no-retry context (e.g., Step 4 rollback rename)
                    # so a timed-out mutating call NEVER retries blindly without re-scanning state!
                    no_retry_tls = getattr(self, "_single_attempt_no_retry_tls", None)
                    if getattr(no_retry_tls, "active", False):
                        init.logger.warn(f"单次不可重试操作发生异常，禁止自动重试: {e}")
                        raise
                    if attempt < max_retries - 1:
                        init.logger.warn(f"API调用失败，正在重试: {e}")
                        continue
                    else:
                        init.logger.warn(f"API调用最终失败: {e}")
                        raise
            return response

        if callable(scope_ctx_fn):
            try:
                with scope_ctx_fn(
                    outer_fp,
                    outer_ver,
                    enforce_zero_version=True,
                    allow_refresh_lineage=True,
                ) as scope_frame:
                    return _run_attempts(scope_frame)
            except AccountSwitchedError:
                return _account_switched_abort()
        return _run_attempts(None)

    return wrapper


class OpenAPI115AuthMixin:
    """115 OpenAPI 认证、会话连接池、限速与账号信息 Mixin。"""

    @contextmanager
    def _single_attempt_no_retry_ctx(self):
        """R14 P0-09: Thread-local context disabling network-exception retries inside `@handle_token_expiry`."""
        tls = getattr(self, "_single_attempt_no_retry_tls", None)
        if tls is None:
            tls = threading.local()
            self._single_attempt_no_retry_tls = tls
        prev = getattr(tls, "active", False)
        tls.active = True
        try:
            yield
        finally:
            tls.active = prev

    @staticmethod
    def _build_http_session() -> requests.Session:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _init_runtime_state(self) -> None:
        self.access_token = ""
        self.refresh_token = ""
        self.token_version = 0
        self._disk_token_version = 0
        self._disk_token_mtime_ns = None
        self._disk_refresh_token = ""
        self._had_verified_meta = False
        self._retired_refresh_hashes = set()
        self._persist_pending = False
        self.last_persist_error = ""
        self._last_token_change_source = ""
        self._refresh_lineage: Dict[Tuple[int, str], Tuple[int, str]] = {}
        self._bound_account_scope_tls = threading.local()
        self._oauth_session_version = 0
        self._oauth_cancel_events: Dict[int, threading.Event] = {}
        self.base_url = "https://proapi.115.com"
        self._token_lock = threading.RLock()
        self._rate_limit_lock = threading.Lock()
        self._last_request_time = 0.0
        self._rate_limit_interval = 1.0  # 秒
        self._offline_page1_cache_lock = threading.Lock()
        self._offline_page1_cache_ts = 0.0
        self._offline_page1_cache_data = None
        self._offline_page1_cache_token_version = -1
        self._offline_page1_cache_account_fp = ""
        self._offline_page1_cache_ttl = 3.0  # 秒
        self._session = self._build_http_session()

    @staticmethod
    def _strict_cred_str(val: Any) -> str:
        """严格凭据字符串抽取：仅接受精确 str 类型（拒绝 bool/int/list/dict 隐式 str() 强转）。"""
        return val.strip() if type(val) is str else ""

    def _get_bound_scope_tls(self) -> threading.local:
        tls = getattr(self, "_bound_account_scope_tls", None)
        if tls is None:
            tls = threading.local()
            self._bound_account_scope_tls = tls
        return tls

    def _get_bound_scope_stack(self) -> List[Dict[str, Any]]:
        tls = self._get_bound_scope_tls()
        stack = getattr(tls, "stack", None)
        if stack is None:
            stack = []
            tls.stack = stack
        return stack

    def _active_bound_scope(self) -> Optional[Dict[str, Any]]:
        stack = self._get_bound_scope_stack()
        return stack[-1] if stack else None

    def _get_refresh_lineage(self) -> Dict[Tuple[int, str], Tuple[int, str]]:
        lineage = getattr(self, "_refresh_lineage", None)
        if lineage is None:
            lineage = {}
            self._refresh_lineage = lineage
        return lineage

    def _is_same_account_refresh_descendant_locked(
        self,
        start_ver: int,
        start_fp: str,
        cur_ver: int,
        cur_fp: str,
    ) -> bool:
        """在持 _token_lock 时校验 (cur_ver, cur_fp) 是否为 (start_ver, start_fp) 经同账号 refresh 演进的后代。"""
        if cur_ver == start_ver and cur_fp == start_fp:
            return True
        lineage = self._get_refresh_lineage()
        if not lineage:
            return False
        node = (start_ver, start_fp)
        visited = {node}
        while node in lineage:
            nxt = lineage[node]
            if nxt == (cur_ver, cur_fp):
                return True
            if nxt in visited:
                break
            visited.add(nxt)
            node = nxt
        return False

    def _is_same_account_refresh_descendant(
        self,
        start_ver: int,
        start_fp: str,
        cur_ver: int,
        cur_fp: str,
    ) -> bool:
        with self._get_token_lock():
            return self._is_same_account_refresh_descendant_locked(start_ver, start_fp, cur_ver, cur_fp)

    def _get_effective_bound_scope(self) -> Tuple[int, str]:
        """若当前线程已有激活的账号绑定作用域，沿用其锁定快照；否则捕获当前账号快照。"""
        active = self._active_bound_scope()
        if active is not None:
            return int(active["ver"]), str(active["fp"])
        return self._current_account_cache_scope()

    def _assert_active_bound_scope_locked(self) -> Tuple[bool, str]:
        """在持 _token_lock 时核验当前账号与线程局部作用域栈中全部帧一致，杜绝重试/嵌套窗口切号泄漏。"""
        stack = self._get_bound_scope_stack()
        if not stack:
            return True, "ok"
        cur_ver = int(getattr(self, "token_version", 0))
        ref_str = self._strict_cred_str(getattr(self, "refresh_token", None))
        acc_str = self._strict_cred_str(getattr(self, "access_token", None))
        cur_fp = self._token_fingerprint(ref_str or acc_str)
        for frame in stack:
            exp_fp = str(frame.get("fp") or "")
            exp_ver = int(frame.get("ver", 0))
            enforce_zero = bool(frame.get("enforce_zero", True))
            allow_lineage = bool(frame.get("allow_refresh_lineage", False))
            if cur_fp == exp_fp and (cur_ver == exp_ver or (not enforce_zero and exp_ver <= 0)):
                continue
            if allow_lineage and self._is_same_account_refresh_descendant_locked(exp_ver, exp_fp, cur_ver, cur_fp):
                continue
            return False, "account_switched"
        return True, "ok"

    def _check_active_bound_scope_or_raise(self) -> None:
        with self._get_token_lock():
            ok_tls, reason = self._assert_active_bound_scope_locked()
        if not ok_tls:
            raise AccountSwitchedError(f"账号已切换，中止请求 ({reason})", reason=reason)

    @contextmanager
    def _bound_account_scope_ctx(
        self,
        expected_fp: str,
        expected_ver: int,
        *,
        enforce_zero_version: bool = True,
        allow_refresh_lineage: bool = False,
    ):
        """线程局部账号绑定上下文管理器：将初始不可变 (ver, fp) 贯通至底层持锁构建 Authorization 头全链路。"""
        stack = self._get_bound_scope_stack()
        frame = {
            "fp": str(expected_fp or "").strip(),
            "ver": int(expected_ver),
            "enforce_zero": bool(enforce_zero_version),
            "allow_refresh_lineage": bool(allow_refresh_lineage),
        }
        stack.append(frame)
        try:
            self._check_active_bound_scope_or_raise()
            yield frame
        finally:
            if stack and stack[-1] is frame:
                stack.pop()
            elif frame in stack:
                stack.remove(frame)

    @property
    def _token_version(self) -> int:
        return int(getattr(self, "token_version", 0))

    @_token_version.setter
    def _token_version(self, value: int) -> None:
        self.token_version = int(value)

    def _current_account_cache_scope(self) -> Tuple[int, str]:
        """返回当前凭据版本号与账号指纹，供客户端首页离线缓存、清理及删除操作跨账号隔离校验。"""
        with self._get_token_lock():
            ver = int(getattr(self, "token_version", 0))
            ref_str = self._strict_cred_str(getattr(self, "refresh_token", None))
            acc_str = self._strict_cred_str(getattr(self, "access_token", None))
            fp = self._token_fingerprint(ref_str or acc_str)
            return ver, fp

    def _assert_account_scope_unchanged(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        *,
        enforce_zero_version: bool = False,
    ) -> Tuple[bool, str]:
        """在 _token_lock 内原子核验当前账号指纹与凭据版本是否与期望快照一致。"""
        exp_fp = str(expected_account_fp or "").strip()
        if isinstance(expected_token_version, bool):
            return False, "invalid_token_version"
        has_exp_ver = isinstance(expected_token_version, int) and (
            expected_token_version > 0 or (enforce_zero_version and expected_token_version >= 0)
        )
        with self._get_token_lock():
            ok_tls, tls_reason = self._assert_active_bound_scope_locked()
            if not ok_tls:
                return False, tls_reason
            if not exp_fp and not has_exp_ver:
                return True, "ok"
            cur_ver = int(getattr(self, "token_version", 0))
            ref_str = self._strict_cred_str(getattr(self, "refresh_token", None))
            acc_str = self._strict_cred_str(getattr(self, "access_token", None))
            cur_fp = self._token_fingerprint(ref_str or acc_str)
            if exp_fp and cur_fp != exp_fp:
                return False, "account_switched"
            if has_exp_ver and cur_ver != expected_token_version:
                return False, "token_version_changed"
            return True, "ok"

    def _resolve_bound_headers(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        *,
        enforce_zero_version: bool = False,
    ) -> Tuple[Optional[Dict[str, str]], str]:
        """
        在持有 _token_lock 期间原子核验当前账号指纹、token_version 与线程局部绑定作用域，并绑定生成对应 Authorization 头：
        - 一旦账号切换或版本变更，立即返回 (None, reason)，绝不读取新账号 B 的令牌发包！
        """
        exp_fp = str(expected_account_fp or "").strip()
        if isinstance(expected_token_version, bool):
            return None, "invalid_token_version"
        has_exp_ver = isinstance(expected_token_version, int) and (
            expected_token_version > 0 or (enforce_zero_version and expected_token_version >= 0)
        )
        with self._get_token_lock():
            ok_tls, tls_reason = self._assert_active_bound_scope_locked()
            if not ok_tls:
                return None, tls_reason
            cur_ver = int(getattr(self, "token_version", 0))
            raw_ref = getattr(self, "refresh_token", "")
            raw_acc = getattr(self, "access_token", "")
            if (raw_ref is not None and type(raw_ref) is not str) or (raw_acc is not None and type(raw_acc) is not str):
                return None, "invalid_credential_type"
            ref_str = self._strict_cred_str(raw_ref)
            acc_str = self._strict_cred_str(raw_acc)
            cur_fp = self._token_fingerprint(ref_str or acc_str)
            if exp_fp and cur_fp != exp_fp:
                return None, "account_switched"
            if has_exp_ver and cur_ver != expected_token_version:
                return None, "token_version_changed"
            if getattr(self, "_persist_pending", False):
                self._persist_tokens_locked()
            token = acc_str
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": init.USER_AGENT,
        }, "ok"

    def _clear_offline_page1_cache_locked(self) -> None:
        """清空客户端首页离线任务缓存（令牌切换或凭据版本变更时立即调用）。"""
        lock = getattr(self, "_offline_page1_cache_lock", None)
        if lock is not None:
            with lock:
                self._offline_page1_cache_ts = 0.0
                self._offline_page1_cache_data = None
                self._offline_page1_cache_token_version = -1
                self._offline_page1_cache_account_fp = ""
        else:
            self._offline_page1_cache_ts = 0.0
            self._offline_page1_cache_data = None
            self._offline_page1_cache_token_version = -1
            self._offline_page1_cache_account_fp = ""

    def _get_oauth_cancel_events(self) -> Dict[int, threading.Event]:
        evts = getattr(self, "_oauth_cancel_events", None)
        if evts is None:
            evts = {}
            self._oauth_cancel_events = evts
        return evts

    def begin_oauth_session(self) -> Tuple[int, threading.Event]:
        """
        跨 TG/Web 统一开启一个新的 OAuth 授权会话：
        - 递增全局单调 _oauth_session_version；
        - 取消所有先前在途的 OAuth 会话（置位其 cancel_event），阻断旧扫码覆盖新凭据。
        """
        with self._get_token_lock():
            evts = self._get_oauth_cancel_events()
            for old_evt in evts.values():
                old_evt.set()
            evts.clear()
            new_ver = int(getattr(self, "_oauth_session_version", 0)) + 1
            self._oauth_session_version = new_ver
            cancel_evt = threading.Event()
            evts[new_ver] = cancel_evt
            return new_ver, cancel_evt

    def cancel_oauth_session(self, version: Optional[int] = None) -> bool:
        """取消指定（或当前）OAuth 授权会话，令对应在途轮询线程立即感知并拒绝提交。"""
        with self._get_token_lock():
            cur_ver = int(getattr(self, "_oauth_session_version", 0))
            evts = self._get_oauth_cancel_events()
            if version is None:
                if cur_ver <= 0:
                    return False
                for old_evt in evts.values():
                    old_evt.set()
                evts.clear()
                self._oauth_session_version = cur_ver + 1
                return True

            target_ver = int(version)
            cancelled = False
            evt = evts.pop(target_ver, None)
            if evt is not None:
                evt.set()
                cancelled = True
            if target_ver == cur_ver:
                self._oauth_session_version = cur_ver + 1
                cancelled = True
            return cancelled

    def commit_oauth_tokens(
        self,
        version: int,
        access_token: str,
        refresh_token: str,
        *,
        expires_at: Optional[float] = None,
        deadline: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
        persist: bool = True,
    ) -> Tuple[bool, str]:
        """
        在 _token_lock 内原子核验 OAuth 会话版本、取消事件与截止时间后，才提交新令牌并落盘：
        - 任一条件不满足（被新会话替代 / 已取消 / 超过截止时间 / 写盘失败）均拒绝写入并返回 (False, reason)。
        """
        with self._get_token_lock():
            target_ver = int(version)
            cur_ver = int(getattr(self, "_oauth_session_version", 0))
            if target_ver <= 0 or target_ver != cur_ver:
                return False, "session_superseded"

            reg_evt = self._get_oauth_cancel_events().get(target_ver)
            if (cancel_event is not None and cancel_event.is_set()) or (reg_evt is not None and reg_evt.is_set()):
                return False, "session_cancelled"

            now_ts = time.time()
            if deadline is not None and now_ts > float(deadline):
                return False, "session_expired"
            if expires_at is not None and now_ts > float(expires_at):
                return False, "session_expired"

            if type(access_token) is not str or type(refresh_token) is not str:
                return False, "invalid_token_type"
            clean_acc = access_token.strip()
            clean_ref = refresh_token.strip()
            if not clean_acc or not clean_ref:
                return False, "empty_tokens"

            persisted = self.set_tokens(clean_acc, clean_ref, persist=persist, _change_source="oauth")
            if persist and not persisted:
                return False, f"persist_failed:{getattr(self, 'last_persist_error', '')}"

            # 提交成功后递增会话版本并清理已消费会话事件，阻断同会话重放提交
            self._get_oauth_cancel_events().pop(target_ver, None)
            self._oauth_session_version = cur_ver + 1
            return True, "ok"

    @staticmethod
    def _interruptible_sleep(cancel_event: threading.Event, seconds: float) -> bool:
        """可中断等待：取消时立即唤醒；单测 patch time.sleep 时保持瞬时返回。"""
        if cancel_event.is_set():
            return True
        if time.sleep is not _ORIG_TIME_SLEEP:
            time.sleep(seconds)
            return cancel_event.is_set()
        return cancel_event.wait(timeout=max(0.0, float(seconds)))

    @classmethod
    def create_empty(cls):
        """创建已完成全部锁与连接池初始化、空 Token 且零磁盘/网络/扫码副作用的实例。"""
        instance = cls.__new__(cls)
        instance._init_runtime_state()
        return instance

    def _get_token_lock(self) -> threading.RLock:
        lock = getattr(self, "_token_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._token_lock = lock
        return lock

    def _get_session(self) -> requests.Session:
        session = getattr(self, "_session", None)
        if session is None:
            session = self._build_http_session()
            self._session = session
        return session

    def _http_get(self, url: str, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_HTTP_TIMEOUT)
        if requests.get is not _ORIG_REQUESTS_GET:
            return requests.get(url, **kwargs)
        return self._get_session().get(url, **kwargs)

    def _http_post(self, url: str, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_HTTP_TIMEOUT)
        if requests.post is not _ORIG_REQUESTS_POST:
            return requests.post(url, **kwargs)
        return self._get_session().post(url, **kwargs)

    @staticmethod
    def _token_meta_path(file_path: str) -> str:
        abs_path = os.path.abspath(str(file_path))
        return os.path.join(os.path.dirname(abs_path), f".{os.path.basename(abs_path)}.meta.json")

    @staticmethod
    def _token_fingerprint(token: str) -> str:
        raw = str(token or "").strip()
        if not raw:
            return ""
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _parse_strict_positive_int_version(raw_ver: Any) -> Optional[int]:
        """严格解析正整数版本号（拒绝 bool、float 如 2.9、小数串 '2.9'、下划线、前导零、<=0 或非纯十进制数字）。"""
        if raw_ver is None or isinstance(raw_ver, (bool, float, dict, list, tuple, set)):
            return None
        if type(raw_ver) is int:
            return raw_ver if raw_ver > 0 else None
        if isinstance(raw_ver, str):
            s = raw_ver.strip()
            if re.fullmatch(r"[1-9][0-9]*", s):
                return int(s)
        return None

    @staticmethod
    def _read_verified_token_meta_status(file_path: str, access_token: str, refresh_token: str) -> Tuple[int, str]:
        """
        读取与主令牌文件内容哈希绑定的版本元数据，明确区分四态：
        - (ver, 'verified')：元数据有效（正整数版本，绝不截断 float 如 2.9）且与主文件双 SHA-256 指纹完全匹配；
        - (0, 'missing')：伴随元数据文件不存在；
        - (0, 'corrupt')：元数据文件不可读、JSON 损坏、版本号非法（如 float 2.9 / bool / <=0）或缺少双指纹；
        - (0, 'fingerprint_mismatch')：元数据指纹与当前主文件令牌不一致。
        """
        meta_path = OpenAPI115AuthMixin._token_meta_path(file_path)
        if not os.path.exists(meta_path):
            return 0, "missing"
        try:
            with open(meta_path, "r", encoding="utf-8") as mf:
                meta = _json_load_no_duplicate_keys(mf)
        except Exception:
            return 0, "corrupt"
        if not isinstance(meta, dict):
            return 0, "corrupt"
        ver = OpenAPI115AuthMixin._parse_strict_positive_int_version(meta.get("token_version"))
        if ver is None:
            return 0, "corrupt"
        # 强制双指纹校验：access_sha256_prefix 与 refresh_sha256_prefix 必须同时存在、精确 str 且全部精确匹配！
        raw_ref_fp = meta.get("refresh_sha256_prefix")
        raw_acc_fp = meta.get("access_sha256_prefix")
        if type(raw_ref_fp) is not str or type(raw_acc_fp) is not str:
            return 0, "corrupt"
        ref_fp = raw_ref_fp.strip()
        acc_fp = raw_acc_fp.strip()
        if not ref_fp or not acc_fp:
            return 0, "corrupt"
        expected_ref_fp = OpenAPI115AuthMixin._token_fingerprint(refresh_token)
        expected_acc_fp = OpenAPI115AuthMixin._token_fingerprint(access_token)
        if not expected_ref_fp or not expected_acc_fp:
            return 0, "corrupt"
        if ref_fp != expected_ref_fp or acc_fp != expected_acc_fp:
            return 0, "fingerprint_mismatch"
        return ver, "verified"

    @staticmethod
    def _read_verified_token_meta_version(file_path: str, access_token: str, refresh_token: str) -> int:
        """读取与主令牌文件内容哈希绑定的版本元数据（向后兼容返回整数版本，未通过校验返回 0）。"""
        ver, _ = OpenAPI115AuthMixin._read_verified_token_meta_status(file_path, access_token, refresh_token)
        return ver

    def _get_retired_refresh_hashes(self) -> set:
        retired = getattr(self, "_retired_refresh_hashes", None)
        if retired is None:
            retired = set()
            self._retired_refresh_hashes = retired
        return retired

    @staticmethod
    def _get_token_file_mtime_ns(file_path: str) -> Optional[int]:
        try:
            return os.stat(file_path).st_mtime_ns
        except OSError:
            return None

    def _persist_tokens_locked(self) -> bool:
        """在持有 _token_lock 时尝试将当前内存 Token 原子落盘；失败时保留内存态并标记 _persist_pending=True。"""
        acc_str = self._strict_cred_str(getattr(self, "access_token", None))
        ref_str = self._strict_cred_str(getattr(self, "refresh_token", None))
        if not (acc_str or ref_str):
            self._persist_pending = False
            self.last_persist_error = ""
            return True
        if type(getattr(self, "access_token", None)) is not str or type(getattr(self, "refresh_token", None)) is not str:
            self._persist_pending = False
            self.last_persist_error = "invalid_credential_type"
            return False
        cur_ver = int(getattr(self, "token_version", 0))
        try:
            save_fn = getattr(self, "save_token_to_file")
            is_default_saver = (
                "save_token_to_file" not in getattr(self, "__dict__", {})
                and getattr(type(self), "save_token_to_file", None) is OpenAPI115AuthMixin.save_token_to_file
            )
            if is_default_saver:
                res = save_fn(acc_str, ref_str, init.TOKEN_FILE, token_version=cur_ver)
            else:
                res = save_fn(acc_str, ref_str, init.TOKEN_FILE)
            if res is False:
                raise RuntimeError("save_token_to_file returned False")
            self._persist_pending = False
            self.last_persist_error = ""
            self._disk_token_version = cur_ver
            self._disk_refresh_token = ref_str
            self._disk_token_mtime_ns = self._get_token_file_mtime_ns(init.TOKEN_FILE)
            self._had_verified_meta = True
            return True
        except Exception as e:
            self._persist_pending = True
            self.last_persist_error = redact_secret_text(str(e))
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"保存 115 Token 到磁盘失败，保留内存最新凭据并等待后续补写: {self.last_persist_error}"
                )
            return False

    def set_tokens(
        self,
        access_token: str,
        refresh_token: str,
        persist: bool = True,
        *,
        _change_source: str = "switch",
    ) -> bool:
        """
        持 _token_lock 原子更新内存 Token 并递增单调版本，立即清空首页离线任务缓存以防跨账号复用；
        落盘失败绝不丢失内存新令牌。返回 bool 表示持久化是否成功（persist=False 时直接返回 True）。
        """
        if type(access_token) is not str or type(refresh_token) is not str:
            raise ValueError("access_token 与 refresh_token 必须为非空字符串")
        new_access = access_token.strip()
        new_refresh = refresh_token.strip()
        if not new_access or not new_refresh:
            raise ValueError("access_token 与 refresh_token 不能为空")

        with self._get_token_lock():
            old_ver = int(getattr(self, "token_version", 0))
            old_ref = self._strict_cred_str(getattr(self, "refresh_token", None))
            old_acc = self._strict_cred_str(getattr(self, "access_token", None))
            old_scope_fp = self._token_fingerprint(old_ref or old_acc)
            if old_ref and old_ref != new_refresh:
                old_fp = self._token_fingerprint(old_ref)
                if old_fp:
                    self._get_retired_refresh_hashes().add(old_fp)
            if new_refresh:
                new_fp = self._token_fingerprint(new_refresh)
                if new_fp:
                    self._get_retired_refresh_hashes().discard(new_fp)

            change_src = str(_change_source or "switch")
            self.access_token = new_access
            self.refresh_token = new_refresh
            self._last_token_change_source = change_src
            new_ver = max(
                int(getattr(self, "token_version", 0)),
                int(getattr(self, "_disk_token_version", 0)),
            ) + 1
            self.token_version = new_ver
            new_scope_fp = self._token_fingerprint(new_refresh or new_access)
            lineage = self._get_refresh_lineage()
            if change_src == "refresh" and old_scope_fp:
                if len(lineage) >= 32:
                    lineage.clear()
                lineage[(old_ver, old_scope_fp)] = (new_ver, new_scope_fp)
            else:
                lineage.clear()
            self._clear_offline_page1_cache_locked()
            if persist:
                return self._persist_tokens_locked()
            self._persist_pending = False
            self.last_persist_error = ""
            return True

    def set_tokens_checked(self, access_token: str, refresh_token: str, persist: bool = True) -> bool:
        """显式返回持久化结果的 set_tokens 别名（向后兼容）。"""
        return self.set_tokens(access_token, refresh_token, persist=persist)

    def _validate_disk_tokens_locked(
        self,
        *,
        allow_cold_legacy_migration: bool,
    ) -> Tuple[bool, str, str, int, Optional[int], str]:
        """
        统一磁盘凭据加载与热重载核验函数（供 get_token 与 refresh_access_token 共用）：
        - 彻底禁止内嵌 token_version 旁路，强制以独立伴随元数据 .meta.json 为准；
        - 仅当内存无版本历史且磁盘不存在独立元数据文件时，才允许首次无版本旧格式迁移；
        - 一旦存在版本历史（token_version > 0、_disk_token_version > 0、曾存在已校验元数据、或磁盘存在元数据文件），
          必须同时满足：① 元数据完整存在且状态为 'verified'（access & refresh 双指纹均存在并匹配）、
          ② refresh_token 未在已退役列表中、③ 元数据版本严格大于当前内存与已落盘版本。
        """
        file_access, file_refresh, file_ver, file_mtime_ns, meta_status = self._load_token_from_file_meta()
        if not (file_access and file_refresh):
            return False, file_access, file_refresh, file_ver, file_mtime_ns, meta_status

        cur_ver = int(getattr(self, "token_version", 0))
        disk_ver = int(getattr(self, "_disk_token_version", 0))
        had_verified_meta = bool(getattr(self, "_had_verified_meta", False))
        meta_exists = os.path.exists(self._token_meta_path(init.TOKEN_FILE))
        has_version_history = (cur_ver > 0) or (disk_ver > 0) or had_verified_meta or meta_exists

        file_ref_fp = self._token_fingerprint(file_refresh)
        retired_hashes = self._get_retired_refresh_hashes()

        if meta_status in ("corrupt", "fingerprint_mismatch", "unverified", "unverified_versioned"):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"拒绝加载未通过独立元数据双指纹校验的磁盘 Token "
                    f"(mem_ver={cur_ver}, disk_ver={file_ver}, meta_status={meta_status})"
                )
            return False, file_access, file_refresh, file_ver, file_mtime_ns, meta_status

        if allow_cold_legacy_migration and not has_version_history and not self.refresh_token and meta_status == "missing":
            return True, file_access, file_refresh, 0, file_mtime_ns, "legacy_migrated"

        if file_ref_fp and file_ref_fp in retired_hashes:
            return False, file_access, file_refresh, file_ver, file_mtime_ns, "retired"

        if meta_status == "verified" and file_ver > 0 and file_ver > max(cur_ver, disk_ver):
            return True, file_access, file_refresh, file_ver, file_mtime_ns, "verified"

        if getattr(init, "logger", None):
            init.logger.warn(
                f"拒绝未通过版本校验的磁盘 Token 覆盖内存凭据 "
                f"(mem_ver={cur_ver}, disk_ver={file_ver}, meta_status={meta_status})"
            )
        return False, file_access, file_refresh, file_ver, file_mtime_ns, meta_status

    def get_token(self):
        """
        从本地 TOKEN_FILE 或 config.yaml 加载已有 Token（统一经严格元数据校验，绝不阻塞触发 auth_pkce）：
        - 若磁盘已存在 TOKEN_FILE 或伴随 .meta.json 但校验未通过（损坏、双指纹不匹配、版本号非法或内嵌版本无元数据），
          立即 fail-closed 返回并严禁回退读取 config.yaml 旧令牌或覆写磁盘！
        """
        with self._get_token_lock():
            if self._strict_cred_str(getattr(self, "refresh_token", None)) and self._strict_cred_str(getattr(self, "access_token", None)):
                return
            token_file_exists = os.path.exists(init.TOKEN_FILE)
            meta_file_exists = os.path.exists(self._token_meta_path(init.TOKEN_FILE))
            if token_file_exists or meta_file_exists:
                accepted, file_access, file_refresh, file_ver, file_mtime_ns, meta_status = (
                    self._validate_disk_tokens_locked(allow_cold_legacy_migration=True)
                )
                if accepted:
                    self.access_token = file_access
                    self.refresh_token = file_refresh
                    eff_ver = max(int(getattr(self, "token_version", 0)) + 1, int(file_ver or 0))
                    self.token_version = eff_ver
                    self._disk_token_version = eff_ver
                    self._disk_refresh_token = file_refresh
                    self._disk_token_mtime_ns = file_mtime_ns
                    if meta_status == "verified":
                        self._had_verified_meta = True
                    self._persist_pending = False
                    self._clear_offline_page1_cache_locked()
                    return
                if getattr(init, "logger", None):
                    init.logger.error(
                        f"本地 115 令牌文件或版本元数据校验失败 (meta_status={meta_status})，"
                        f"已 fail-closed 阻断加载并禁止回退到 config.yaml 旧令牌，请重新扫码授权"
                    )
                return

            cfg = init.bot_config if isinstance(getattr(init, "bot_config", None), dict) else {}
            raw_acc = cfg.get("access_token")
            raw_ref = cfg.get("refresh_token")
            if raw_acc is None and raw_ref is None:
                return
            if type(raw_acc) is not str or type(raw_ref) is not str:
                if getattr(init, "logger", None):
                    init.logger.error(
                        "config.yaml 中的 access_token / refresh_token 类型非法（必须为非空字符串），"
                        "已 fail-closed 拒绝回退迁移，请修正配置或重新扫码授权"
                    )
                return
            _access_token = raw_acc.strip()
            _refresh_token = raw_ref.strip()
            if (
                _access_token
                and _refresh_token
                and _access_token.lower() != "your_access_token"
                and _refresh_token.lower() != "your_refresh_token"
            ):
                if getattr(init, "logger", None):
                    init.logger.info("使用配置文件中的access_token和refresh_token")
                self.set_tokens(_access_token, _refresh_token, persist=True)

    @staticmethod
    def _prune_stale_oauth_qr_files(image_dir: str, max_age_seconds: float = 600.0) -> None:
        """清理过期的一次性 OAuth 二维码图片，避免长期积压同时不误删仍在发送中的会话二维码。"""
        try:
            if not image_dir or not os.path.isdir(image_dir):
                return
            now_ts = time.time()
            for name in os.listdir(image_dir):
                if not (name.startswith("qrcode_oauth_") and name.endswith(".png")):
                    continue
                full = os.path.join(image_dir, name)
                try:
                    if os.path.isfile(full) and (now_ts - os.path.getmtime(full)) > max_age_seconds:
                        os.remove(full)
                except OSError:
                    pass
        except OSError:
            pass

    def _is_oauth_session_invalid(
        self,
        oauth_ver: int,
        cancel_evt: Optional[threading.Event],
        wall_deadline: float,
    ) -> bool:
        """在锁内统一核验指定 OAuth 授权会话是否已被替代、取消或超过截止时间。"""
        if time.time() > float(wall_deadline):
            return True
        if cancel_evt is not None and cancel_evt.is_set():
            return True
        with self._get_token_lock():
            cur_ver = int(getattr(self, "_oauth_session_version", 0))
            if int(oauth_ver) <= 0 or int(oauth_ver) != cur_ver:
                return True
            reg_evt = self._get_oauth_cancel_events().get(int(oauth_ver))
            if reg_evt is not None and reg_evt.is_set():
                return True
        return False

    def auth_pkce(
        self,
        sub_user,
        app_id,
        *,
        oauth_session_version: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        """
        执行 115 PKCE 二维码授权：
        - 若调用方在启动工作线程前已通过 begin_oauth_session() 预留并传入
          (oauth_session_version, cancel_event, deadline)，则直接复用（绝不在线程内迟到覆盖版本）；
        - 轮询前、每次轮询前后及 commit_oauth_tokens() 锁内均严格检查 cancel_event、version 与 deadline；
        - 每次授权生成会话独立二维码文件（不再共用写死路径）。
        """
        if oauth_session_version is not None:
            oauth_ver = int(oauth_session_version)
            with self._get_token_lock():
                reg_evt = self._get_oauth_cancel_events().get(oauth_ver)
                cur_ver = int(getattr(self, "_oauth_session_version", 0))
            if cancel_event is not None:
                cancel_evt = cancel_event
            elif reg_evt is not None:
                cancel_evt = reg_evt
            else:
                cancel_evt = threading.Event()
                if oauth_ver != cur_ver:
                    cancel_evt.set()
            wall_deadline = float(deadline) if deadline is not None else (time.time() + 180.0)
        else:
            oauth_ver, cancel_evt = self.begin_oauth_session()
            wall_deadline = float(deadline) if deadline is not None else (time.time() + 180.0)

        if self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
            if getattr(init, "logger", None):
                init.logger.info(f"OAuth 授权会话 (v={oauth_ver}) 启动前已取消、替代或过期，立即中止")
            return False

        header = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": init.USER_AGENT,
        }
        verifier, challenge = self.get_challenge()
        data = {
            "client_id": app_id,
            "code_challenge": challenge,
            "code_challenge_method": "sha256",
        }
        try:
            response = self._http_post(
                "https://passportapi.115.com/open/authDeviceCode",
                headers=header,
                data=data,
                timeout=DEFAULT_HTTP_TIMEOUT,
            )
            try:
                res = response.json()
            except Exception:
                res = {"code": response.status_code, "message": getattr(response, "text", "")}
        except RateLimitAPIError:
            raise
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"获取二维码请求异常: {e}")
            return False

        _raise_if_rate_limited(res, status_code=response.status_code)
        if self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
            if getattr(init, "logger", None):
                init.logger.info(f"OAuth 授权会话 (v={oauth_ver}) 在拉取二维码后已取消或过期，中止发送")
            return False

        if response.status_code == 200 and isinstance(res, dict) and isinstance(res.get("data"), dict):
            uid = res["data"].get("uid")
            check_time = res["data"].get("time")
            qr_data = res["data"].get("qrcode")
            sign = res["data"].get("sign")
            if not (uid and qr_data):
                if getattr(init, "logger", None):
                    init.logger.warn(f"获取二维码数据不完整: {res}")
                return False
        else:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"获取二维码失败: {response.status_code} - {redact_secret_text(getattr(response, 'text', ''))}"
                )
            return False

        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(qr_data)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")
        img_dir = os.path.abspath(str(init.IMAGE_PATH))
        os.makedirs(img_dir, exist_ok=True)
        self._prune_stale_oauth_qr_files(img_dir)
        save_path = os.path.join(img_dir, f"qrcode_oauth_{oauth_ver}_{uuid.uuid4().hex[:8]}.png")
        img.save(save_path)
        try:
            os.chmod(save_path, 0o600)
        except OSError:
            pass

        enqueue_fn = _get_facade_attr("add_task_to_queue", add_task_to_queue)
        enqueue_fn(sub_user, save_path, "请用115APP扫码授权！")

        if self._interruptible_sleep(cancel_evt, 5) or self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
            return False
        params = {
            "uid": uid,
            "time": check_time,
            "sign": sign,
        }
        while not self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
            try:
                response = self._http_get(
                    "https://qrcodeapi.115.com/get/status/",
                    params=params,
                    timeout=DEFAULT_HTTP_TIMEOUT,
                )
                try:
                    res = response.json()
                except Exception:
                    res = {"code": response.status_code, "message": getattr(response, "text", "")}
            except RateLimitAPIError:
                raise
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"查询二维码扫码状态异常: {e}")
                if self._interruptible_sleep(cancel_evt, 2):
                    return False
                continue

            _raise_if_rate_limited(res, status_code=response.status_code)
            if self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
                return False
            if response.status_code == 200:
                if isinstance(res, dict) and res.get("state") == 0:
                    if getattr(init, "logger", None):
                        init.logger.info("二维码已失效...")
                    return False
                status_data = res.get("data") if isinstance(res, dict) else None
                if not isinstance(status_data, dict) or status_data.get("status") is None:
                    if getattr(init, "logger", None):
                        init.logger.info("等待扫码...")
                    if self._interruptible_sleep(cancel_evt, 2):
                        return False
                    continue
                if status_data["status"] == 1:
                    if self._interruptible_sleep(cancel_evt, 1):
                        return False
                    continue
                elif status_data["status"] == 2:
                    if getattr(init, "logger", None):
                        init.logger.info("二维码扫码成功，正在获取access_token...")
                    if self._interruptible_sleep(cancel_evt, 1) or self._is_oauth_session_invalid(oauth_ver, cancel_evt, wall_deadline):
                        return False
                    try:
                        token_resp = self._http_post(
                            "https://passportapi.115.com/open/deviceCodeToToken",
                            headers=header,
                            data={
                                "uid": uid,
                                "code_verifier": verifier,
                            },
                            timeout=DEFAULT_HTTP_TIMEOUT,
                        )
                        try:
                            token_res = token_resp.json()
                        except Exception:
                            token_res = {"code": token_resp.status_code, "message": getattr(token_resp, "text", "")}
                    except RateLimitAPIError:
                        raise
                    except Exception as e:
                        if getattr(init, "logger", None):
                            init.logger.warn(f"换取 access_token 请求异常: {e}")
                        break

                    _raise_if_rate_limited(token_res, status_code=token_resp.status_code)
                    token_data = token_res.get("data") if isinstance(token_res, dict) else None
                    if (
                        token_resp.status_code == 200
                        and isinstance(token_data, dict)
                        and type(token_data.get("access_token")) is str
                        and type(token_data.get("refresh_token")) is str
                        and token_data["access_token"].strip()
                        and token_data["refresh_token"].strip()
                    ):
                        committed, reason = self.commit_oauth_tokens(
                            oauth_ver,
                            token_data["access_token"],
                            token_data["refresh_token"],
                            deadline=wall_deadline,
                            cancel_event=cancel_evt,
                            persist=True,
                        )
                        if not committed:
                            if getattr(init, "logger", None):
                                init.logger.warn(
                                    f"丢弃/拒绝 OAuth 授权令牌提交 (v={oauth_ver}, reason={reason})"
                                )
                            return False
                        self.expires_in = token_data.get("expires_in")
                        if getattr(init, "logger", None):
                            init.logger.info("access_token获取成功！")
                        return True
                    else:
                        if getattr(init, "logger", None):
                            init.logger.warn(f"换取 access_token 失败，退出扫码轮询: {redact_secret_text(str(token_res))}")
                        break
                else:
                    if self._interruptible_sleep(cancel_evt, 2):
                        return False
            else:
                if self._interruptible_sleep(cancel_evt, 2):
                    return False

        if getattr(init, "logger", None):
            init.logger.warn("二维码扫码授权未完成或已超时")
        return False

    def _load_token_from_file_meta(self):
        """
        读取本地 Token 文件及其独立伴随元数据校验状态（彻底移除内嵌 token_version 旁路）。
        返回: (access_token, refresh_token, file_ver, mtime_ns, meta_status)
        """
        is_default_loader = (
            "_load_token_from_file" not in getattr(self, "__dict__", {})
            and getattr(type(self), "_load_token_from_file", None) is OpenAPI115AuthMixin._load_token_from_file
        )
        if not is_default_loader:
            acc, ref = self._load_token_from_file()
            if type(acc) is not str or type(ref) is not str:
                return "", "", 0, None, "corrupt"
            return acc.strip(), ref.strip(), 0, None, "unverified"

        if os.path.exists(init.TOKEN_FILE):
            try:
                mtime_ns = self._get_token_file_mtime_ns(init.TOKEN_FILE)
                with open(init.TOKEN_FILE, "r", encoding="utf-8") as f:
                    tokens = _json_load_no_duplicate_keys(f)
                    if not isinstance(tokens, dict):
                        return "", "", 0, mtime_ns, "corrupt"
                    raw_access = tokens.get("access_token")
                    raw_refresh = tokens.get("refresh_token")
                    # 严格类型校验：仅接受真实非空 str（彻底拒绝数字、列表、布尔、字典等类型！）
                    if type(raw_access) is not str or type(raw_refresh) is not str:
                        return "", "", 0, mtime_ns, "corrupt"
                    file_access = raw_access.strip()
                    file_refresh = raw_refresh.strip()
                    if not file_access or not file_refresh:
                        return "", "", 0, mtime_ns, "corrupt"
                    meta_ver, meta_status = self._read_verified_token_meta_status(
                        init.TOKEN_FILE, file_access, file_refresh
                    )
                    # 冷启动旧格式迁移严格限定：无 .meta.json、键集合精确等于 {"access_token", "refresh_token"}
                    # （零额外字段）、且双值均为非空 str；任何额外字段（含 token_version/version 等）一律硬拒绝！
                    if meta_status == "missing" and set(tokens.keys()) != {"access_token", "refresh_token"}:
                        return file_access, file_refresh, 0, mtime_ns, "unverified_versioned"
                    return (
                        file_access,
                        file_refresh,
                        meta_ver,
                        mtime_ns,
                        meta_status,
                    )
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"读取Token文件失败: {redact_secret_text(str(e))}")
                return "", "", 0, None, "corrupt"
        if os.path.exists(self._token_meta_path(init.TOKEN_FILE)):
            return "", "", 0, None, "corrupt"
        return "", "", 0, None, "missing"

    def _load_token_from_file(self):
        if os.path.exists(init.TOKEN_FILE):
            try:
                with open(init.TOKEN_FILE, "r", encoding="utf-8") as f:
                    tokens = _json_load_no_duplicate_keys(f)
                    if isinstance(tokens, dict):
                        raw_acc = tokens.get("access_token")
                        raw_ref = tokens.get("refresh_token")
                        if type(raw_acc) is str and type(raw_ref) is str:
                            return raw_acc.strip(), raw_ref.strip()
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"读取Token文件失败: {redact_secret_text(str(e))}")
        return "", ""

    def refresh_access_token(self, failed_access_token: Optional[str] = None) -> bool:
        """
        持 _token_lock 串行刷新 Access Token：
        - 防并发重刷、防落盘失败覆写内存新令牌；
        - 严格区分首次兼容迁移 (token_version == 0 且从未有过已校验元数据) 与元数据缺失/损坏/指纹不匹配：
          一旦 token_version > 0，刷新时遇到任何未校验凭据 (version == 0 / missing / corrupt / fingerprint_mismatch)
          或 disk_version <= token_version，一律拒绝从磁盘覆盖内存令牌！
        """
        with self._get_token_lock():
            # 若存在尚未落盘的内存新令牌，优先补写磁盘，绝不让旧磁盘文件反向覆盖
            if getattr(self, "_persist_pending", False):
                self._persist_tokens_locked()

            cur_acc = self._strict_cred_str(getattr(self, "access_token", None))
            cur_ref = self._strict_cred_str(getattr(self, "refresh_token", None))
            if (
                failed_access_token is not None
                and cur_acc
                and cur_acc != failed_access_token
            ):
                if getattr(init, "logger", None):
                    init.logger.info("检测到内存中 Access token 已更新，跳过重复刷新")
                return True

            if not getattr(self, "_persist_pending", False) and os.path.exists(init.TOKEN_FILE):
                cur_ver = int(getattr(self, "token_version", 0))
                had_verified_meta = bool(getattr(self, "_had_verified_meta", False))
                allow_cold = (cur_ver <= 0) and (not cur_ref) and (not had_verified_meta)
                accepted, file_access_token, file_refresh_token, file_ver, file_mtime_ns, meta_status = (
                    self._validate_disk_tokens_locked(allow_cold_legacy_migration=allow_cold)
                )
                if accepted and file_refresh_token != cur_ref:
                    if getattr(init, "logger", None):
                        init.logger.info("发现本地Token文件版本已更新，加载新Token...")
                    old_fp = self._token_fingerprint(cur_ref)
                    if old_fp:
                        self._get_retired_refresh_hashes().add(old_fp)
                    self.access_token = file_access_token
                    self.refresh_token = file_refresh_token
                    new_ver = max(cur_ver + 1, file_ver)
                    self.token_version = new_ver
                    self._disk_token_version = new_ver
                    self._disk_refresh_token = file_refresh_token
                    self._disk_token_mtime_ns = file_mtime_ns
                    if meta_status == "verified":
                        self._had_verified_meta = True
                    self._clear_offline_page1_cache_locked()
                    cur_acc = file_access_token
                    cur_ref = file_refresh_token
                    if cur_acc and cur_acc != failed_access_token:
                        return True

            if not cur_ref:
                if getattr(init, "logger", None):
                    init.logger.warn("请先进行授权，获取refresh_token！")
                enqueue_fn = _get_facade_attr("add_task_to_queue", add_task_to_queue)
                enqueue_fn(
                    init.get_primary_user(),
                    f"{init.IMAGE_PATH}/male023.png",
                    "请先进行授权，获取refresh_token！",
                )
                return False

            header = {
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": init.USER_AGENT,
            }
            url = "https://passportapi.115.com/open/refreshToken"
            data = {"refresh_token": cur_ref}
            try:
                response = self._http_post(url, headers=header, data=data, timeout=DEFAULT_HTTP_TIMEOUT)
                try:
                    res = response.json()
                except Exception:
                    res = {"code": response.status_code, "message": getattr(response, "text", "")}
            except RateLimitAPIError:
                raise
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"Access token 刷新请求失败: {redact_secret_text(str(e))}")
                return False
            _raise_if_rate_limited(res, status_code=response.status_code)
            token_data = res.get("data") if isinstance(res, dict) else None
            if (
                response.status_code == 200
                and isinstance(token_data, dict)
                and type(token_data.get("access_token")) is str
                and type(token_data.get("refresh_token")) is str
                and token_data["access_token"].strip()
                and token_data["refresh_token"].strip()
            ):
                self.set_tokens(token_data["access_token"], token_data["refresh_token"], persist=True, _change_source="refresh")
                if getattr(init, "logger", None):
                    init.logger.info("Access token 更新成功.")
                return True
            else:
                if getattr(init, "logger", None):
                    init.logger.warn(f"Access token 更新失败: {redact_secret_text(str(res))}")
                return False

    def _get_headers(self):
        with self._get_token_lock():
            ok_tls, tls_reason = self._assert_active_bound_scope_locked()
            if not ok_tls:
                raise AccountSwitchedError(
                    f"防跨账号发包护栏触发：读取请求头时检测到账号切换 ({tls_reason})",
                    reason=tls_reason,
                )
            if getattr(self, "_persist_pending", False):
                self._persist_tokens_locked()
            raw_tok = getattr(self, "access_token", "")
            if raw_tok is not None and type(raw_tok) is not str:
                raise ValueError("access_token 必须为字符串")
            token = raw_tok.strip() if type(raw_tok) is str else ""
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": init.USER_AGENT,
        }

    def _make_api_request(self, method: str, url: str, params=None, data=None, headers=None):
        """统一的API请求方法（含获取限速锁与等待后二次冷却复查、线程局部账号锁死核验、monotonic 限速、脱敏日志、连接池与超时保护）"""
        _check_rate_limit_cooldown()

        if headers is None:
            headers = self._get_headers()
        else:
            self._check_active_bound_scope_or_raise()

        with self._rate_limit_lock:
            _check_rate_limit_cooldown()
            current_time = time.monotonic()
            if self._last_request_time > 0:
                time_since_last_request = current_time - self._last_request_time
                if time_since_last_request < self._rate_limit_interval:
                    sleep_time = self._rate_limit_interval - time_since_last_request
                    init.logger.debug(f"[Rate Limit] Waiting {sleep_time:.2f}s to respect 1 req/s limit")
                    time.sleep(sleep_time)
            # 关键：在等待间隔结束后、实际发起 HTTP 请求前再次核查最新全局冷却窗口，拦截已排队请求冲撞 770004
            _check_rate_limit_cooldown()
            self._last_request_time = time.monotonic()

        _check_rate_limit_cooldown()
        # 最终发包前在 _token_lock 内核验线程局部账号绑定作用域，杜绝限速等待或重试间隙切号发出新账号令牌！
        self._check_active_bound_scope_or_raise()

        url_path = url.replace(self.base_url, "")
        if params:
            param_str = redact_secret_text("&".join([f"{k}={v}" for k, v in params.items()]))
            init.logger.info(f"[API] {method} {url_path}?{param_str}")
        else:
            init.logger.info(f"[API] {method} {url_path}")

        is_debug = getattr(getattr(init.logger, "logger", None), "level", 20) <= 10
        is_sensitive_endpoint = "/open/upload/get_token" in url_path

        if is_debug:
            init.logger.debug("═" * 50)
            init.logger.debug(f"➤ {method.upper()} {url}")
            if params:
                param_lines = [f"{k}={v}" for k, v in params.items()]
                init.logger.debug(f"  Query: {redact_secret_text(', '.join(param_lines))}")
            if data:
                init.logger.debug(f"  Data: {redact_secret_text(str(data))}")

        if method.upper() == "GET":
            response = self._http_get(url, headers=headers, params=params, timeout=DEFAULT_HTTP_TIMEOUT)
        elif method.upper() == "POST":
            response = self._http_post(url, headers=headers, data=data, timeout=DEFAULT_HTTP_TIMEOUT)
        else:
            raise ValueError(f"不支持的HTTP方法: {method}")

        elapsed_obj = getattr(response, "elapsed", None)
        elapsed_ms = int(elapsed_obj.total_seconds() * 1000) if elapsed_obj is not None else 0

        status_icon = "✓" if response.status_code == 200 else "✗"
        init.logger.info(f"[API] {status_icon} {response.status_code} ({elapsed_ms}ms)")

        if is_debug:
            init.logger.debug(f"✓ Status: {response.status_code} {getattr(response, 'reason', '')} ({elapsed_ms}ms)")

        if response.status_code == 200:
            result = response.json()

            if is_debug:
                if is_sensitive_endpoint:
                    init.logger.debug("  Response: <redacted upload credentials>")
                else:
                    try:
                        formatted_json = json.dumps(result, indent=2, ensure_ascii=False)
                        if len(formatted_json) > 2000:
                            formatted_json = formatted_json[:2000] + "\n  ... (truncated)"
                        init.logger.debug(f"  Response:\n{redact_secret_text(formatted_json)}")
                    except Exception:
                        init.logger.debug(f"  Response: {redact_secret_text(str(result))}")
                init.logger.debug("═" * 50)

            _raise_if_rate_limited(result, status_code=response.status_code)
            return result
        else:
            resp_text = getattr(response, "text", "")
            safe_resp_text = redact_secret_text(resp_text)
            init.logger.warn(f"API请求失败: {response.status_code} - {safe_resp_text}")
            if is_debug:
                init.logger.debug("═" * 50)
            err_payload = {"code": response.status_code, "message": resp_text}
            try:
                parsed_err = response.json()
                if isinstance(parsed_err, dict):
                    err_payload = parsed_err
            except Exception:
                pass
            _raise_if_rate_limited(err_payload, status_code=response.status_code)
            return {"code": response.status_code, "message": resp_text}

    @handle_token_expiry
    def get_user_info(self):
        """获取用户信息"""
        url = f"{self.base_url}/open/user/info"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info(f"获取用户信息成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取用户信息失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    def welcome_message(self):
        """欢迎消息"""
        try:
            user_info = self.get_user_info()
            if not isinstance(user_info, dict) or "rt_space_info" not in user_info:
                return "", "", "", ""
            quota_info = self.get_quota_info()
        except RateLimitAPIError as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"生成欢迎消息时触发 115 访问上限，跳过推送: {e}")
            return "", "", "", ""
        user_name = user_info.get("user_name", "")
        rt_space = user_info.get("rt_space_info", {})
        total_space = rt_space.get("all_total", {}).get("size_format", "未知")
        used_space = rt_space.get("all_use", {}).get("size_format", "未知")
        remaining_space = rt_space.get("all_remain", {}).get("size_format", "未知")
        vip_info = user_info.get("vip_info", {})
        expire_date = datetime.fromtimestamp(
            vip_info.get("expire", 0),
            tz=timezone(timedelta(hours=8)),
        ).strftime("%Y-%m-%d %H:%M:%S")
        line1 = escape_markdown(f"👋 [{user_name}]您好， 欢迎使用Telegram-115Bot！", version=2)
        line2 = escape_markdown(f"会员等级：{vip_info.get('level_name', '')}；到期时间：{expire_date}", version=2)
        line3 = escape_markdown(f"总空间：{total_space} 已用：{used_space} 剩余：{remaining_space}", version=2)
        if isinstance(quota_info, dict) and "used" in quota_info and "count" in quota_info:
            quota_text = f"{quota_info['used']}/{quota_info['count']}"
        else:
            quota_text = "未知"
        line4 = escape_markdown(f"离线配额：{quota_text}", version=2)
        return line1, line2, line3, line4

    @staticmethod
    def save_token_to_file(access_token: str, refresh_token: str, file_path: str, token_version: Optional[int] = None) -> bool:
        """
        将版本元数据与主令牌原子落盘（0o600 权限，主文件保持纯两键 JSON 兼容）：
        - 严格遵循「先原子写 .meta.json，确认成功后再原子写 115_tokens.json」顺序！
        - 若 .meta.json 写盘失败，115_tokens.json 完全不被写入，彻底杜绝半写态两键文件在冷启动时
          被误判为旧格式而接收未验证凭据；
        - 若 .meta.json 成功而 115_tokens.json 写入失败，冷启动因 .meta.json 存在而 fail-closed 拦截！
        """
        from app.core.config_store import atomic_write_text

        if type(access_token) is not str or type(refresh_token) is not str:
            raise ValueError("access_token 与 refresh_token 必须为非空字符串")
        clean_acc = access_token.strip()
        clean_ref = refresh_token.strip()
        if not clean_acc or not clean_ref:
            raise ValueError("access_token 与 refresh_token 不能为空")

        meta_path = OpenAPI115AuthMixin._token_meta_path(file_path)
        parsed_ver = OpenAPI115AuthMixin._parse_strict_positive_int_version(token_version)
        if parsed_ver is not None:
            eff_ver = parsed_ver
        else:
            prev_ver = 0
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as mf:
                        prev_meta = _json_load_no_duplicate_keys(mf)
                    if isinstance(prev_meta, dict):
                        pv = OpenAPI115AuthMixin._parse_strict_positive_int_version(prev_meta.get("token_version"))
                        if pv is not None:
                            prev_ver = pv
                except Exception:
                    prev_ver = 0
            eff_ver = prev_ver + 1

        meta_payload = json.dumps(
            {
                "token_version": eff_ver,
                "refresh_sha256_prefix": OpenAPI115AuthMixin._token_fingerprint(clean_ref),
                "access_sha256_prefix": OpenAPI115AuthMixin._token_fingerprint(clean_acc),
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
        )
        # 第一步：先原子落盘伴随版本元数据 .meta.json（失败时主令牌文件完全不落盘）
        atomic_write_text(meta_path, meta_payload)
        try:
            os.chmod(meta_path, 0o600)
        except OSError:
            pass

        # 第二步：.meta.json 落盘成功后再原子写主令牌文件 115_tokens.json
        payload = json.dumps({"access_token": clean_acc, "refresh_token": clean_ref}, ensure_ascii=False)
        atomic_write_text(file_path, payload)
        try:
            os.chmod(file_path, 0o600)
        except OSError:
            pass

        if init.logger:
            init.logger.info(f"Tokens saved atomically to {file_path} (version={eff_ver})")
        return True

    @staticmethod
    def get_challenge():
        random_bytes = os.urandom(64)
        verifier = base64.urlsafe_b64encode(random_bytes).rstrip(b"=").decode("utf-8")
        verifier = re.sub(r"[^A-Za-z0-9\-._~]", "", verifier)[:64]
        sha256_hash = hashlib.sha256(verifier.encode("utf-8")).digest()
        challenge = base64.urlsafe_b64encode(sha256_hash).rstrip(b"=").decode("utf-8")
        return verifier, challenge
