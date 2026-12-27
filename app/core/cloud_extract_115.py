# -*- coding: utf-8 -*-
"""
115 Cloud Online Extract Engine (Hybrid Architecture: OpenAPI browsing + p115client extract).

Security & Reliability Guarantees:
- Completely decoupled from official OpenAPI OAuth (`115_tokens.json`).
- Cookie credentials are stored ONLY in `config/115_cookie.json` with `0o600` atomic write
  and NEVER written into `config.yaml` or `/api/v1/config/export`.
- Plaintext `UID`, `CID`, `SEID`, `KID`, and archive `secret` are NEVER returned by APIs,
  NEVER logged, and NEVER stored in operation audit logs.
- Cloud directory browsing exclusively uses official OpenAPI (`open_115.get_file_list`) so
  browsing incurs zero Cookie risk.
- Enforces a global single-task concurrency lock + minimum cooldown interval because 115
  upstream cloud extraction does not allow concurrent extraction tasks.
"""

from __future__ import annotations

import base64
import copy
import io
import json
import math
import os
import re
import stat
import threading
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import qrcode

import init
from app.core.config_store import (
    VALID_CLOUD_EXTRACT_QR_APPS,
    atomic_write_text,
    update_config_fields,
)
from app.core.open_115 import RateLimitAPIError
from app.utils.operation_log import record_operation
from app.web.config import (
    DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL,
    DEFAULT_CLOUD_EXTRACT_QR_APP,
    get_cloud_extract_config,
)

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)
    from p115client import P115Client

TZ_CN = timezone(timedelta(hours=8))

# 115 cloud extract hard limits & supported formats
MAX_CLOUD_EXTRACT_SIZE_BYTES = 20 * 1024 * 1024 * 1024  # 20 GB
SUPPORTED_EXTRACT_EXTS = frozenset({".zip", ".rar", ".7z"})
UNSUPPORTED_ARCHIVE_EXTS = frozenset({
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".tbz2",
    ".xz",
    ".txz",
    ".zst",
    ".iso",
    ".cab",
    ".lzma",
    ".lzh",
})

_SPLIT_ARCHIVE_PATTERNS = (
    re.compile(r"\.part\d+\.rar$", re.IGNORECASE),
    re.compile(r"\.r\d{2,}$", re.IGNORECASE),
    re.compile(r"\.z\d{2,}$", re.IGNORECASE),
    re.compile(r"\.(?:7z|zip|rar)\.\d{3,}$", re.IGNORECASE),
    re.compile(r"\.vol\d+\+\d+\.par2$", re.IGNORECASE),
)
_SPLIT_COMPANION_Z_RE = re.compile(r"^(?P<stem>.+)\.z\d{2,}$", re.IGNORECASE)
_SPLIT_COMPANION_R_RE = re.compile(r"^(?P<stem>.+)\.r\d{2,}$", re.IGNORECASE)

CORE_COOKIE_KEYS = ("UID", "CID", "SEID", "KID")
REQUIRED_COOKIE_KEYS = ("UID", "CID", "SEID")

_COOKIE_KV_RE = re.compile(r"(?:^|[;\r\n&\s]+)(UID|CID|SEID|KID)\s*=\s*([^;\r\n\s\"']+)", re.IGNORECASE)
_UID_FORMAT_RE = re.compile(r"^(?P<num>\d+)_(?P<ssoent>[A-Za-z0-9]{1,4})_(?P<ts>\d+)$")

_SENSITIVE_COOKIE_REDACT_RE = re.compile(
    r"(\b(?:UID|CID|SEID|KID)\s*(?:=|:)\s*[\"']?)([^;,\s\"'&}\]]+)([\"']?)",
    re.IGNORECASE,
)

# 3A QR app slot definitions (single source of truth for backend & frontend)
QR_APP_METADATA: List[Dict[str, Any]] = [
    {
        "app": "alipaymini",
        "ssoent": "R2",
        "label": "支付宝小程序（推荐）",
        "recommended": True,
        "risk_level": "low",
        "risk_hint": "独立小程序槽位，不顶网页端与手机 App，最不易触发「IP登录异常」。",
    },
    {
        "app": "wechatmini",
        "ssoent": "R1",
        "label": "微信小程序",
        "recommended": False,
        "risk_level": "low",
        "risk_hint": "独立微信小程序槽位，不顶网页端与手机 App，风控风险低。",
    },
    {
        "app": "tv",
        "ssoent": "I1",
        "label": "115 安卓电视端 (TV)",
        "recommended": False,
        "risk_level": "low",
        "risk_hint": "独立电视端槽位，不与网页端互顶，适合长期后台挂载。",
    },
    {
        "app": "qandroid",
        "ssoent": "M1",
        "label": "115 管理安卓端",
        "recommended": False,
        "risk_level": "medium",
        "risk_hint": "独立管理端槽位；若正在使用 115 管理安卓版可能会互顶。",
    },
    {
        "app": "web",
        "ssoent": "A1",
        "label": "115 网页端（高风险）",
        "recommended": False,
        "risk_level": "high",
        "risk_hint": "⚠️ 会顶掉浏览器网页端登录，且服务器/代理 IP 极易触发「IP登录异常」（通常需次日零点解禁）。",
    },
]
_QR_APP_MAP: Dict[str, Dict[str, Any]] = {item["app"]: item for item in QR_APP_METADATA}
_SSOENT_TO_LABEL: Dict[str, str] = {item["ssoent"]: item["label"] for item in QR_APP_METADATA}

# Runtime state (locks, QR sessions, cooldown, single active extract task)
_DEFAULT_INIT_COOKIE_FILE = getattr(init, "COOKIE_FILE", os.path.join("config", "115_cookie.json"))
_DEFAULT_INIT_CONFIG_DIR = getattr(init, "CONFIG", "config")

_cookie_io_lock = threading.RLock()
_extract_lock = threading.RLock()
_cooldown_lock = threading.Lock()
_qr_lock = threading.Lock()

# 凭据与扫码会话单调版本号（统一锁顺序：若同时持锁一律 _qr_lock -> _cookie_io_lock）
_credential_version: int = 0
_qr_session_seq: int = 0

_last_extract_op_mono: float = 0.0
_active_extract: Optional[Dict[str, Any]] = None
_ACTIVE_EXTRACT_STALE_SECONDS = 7200  # 2h safety auto-release if upstream never reports done

_qr_sessions: Dict[str, Dict[str, Any]] = {}
_qr_ip_timestamps: Dict[str, List[float]] = {}
_qr_inflight_starts: int = 0
_QR_SESSION_TTL_SECONDS = 300
_QR_TERMINAL_TTL_SECONDS = 90
_QR_MAX_STORED_SESSIONS = 20
_QR_MAX_ACTIVE_SESSIONS = 2
_QR_IP_WINDOW_SECONDS = 300
_QR_IP_MAX_STARTS = 8
_QR_IP_MAX_BUCKETS = 1024
_QR_ACTIVE_STATUSES = frozenset({"waiting", "scanned"})
_QR_TERMINAL_STATUSES = frozenset({"authorized", "expired", "error", "cancelled"})


# ── Domain Exception Hierarchy ───────────────────────────────────────────────

class CloudExtractError(Exception):
    """Structured domain error for 115 cloud online extraction."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cloud_extract_error",
        status_code: int = 400,
        extra: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.extra = dict(extra or {})


class CloudExtractDisabledError(CloudExtractError):
    def __init__(self, message: str = "云端在线解压功能未启用，请先在设置中开启并配置 115 Cookie"):
        super().__init__(message, code="cloud_extract_disabled", status_code=403)


class CookieNotConfiguredError(CloudExtractError):
    def __init__(self, message: str = "尚未配置 115 Cookie，请先粘贴 Cookie 或通过扫码获取"):
        super().__init__(message, code="cookie_not_configured", status_code=400)


class CookieValidationError(CloudExtractError):
    def __init__(self, message: str, *, code: str = "cookie_invalid"):
        super().__init__(message, code=code, status_code=400)


class CookieExpiredError(CloudExtractError):
    def __init__(
        self,
        message: str = "115 Cookie 已过期或被其他设备顶号，请重新粘贴 Cookie 或切换小程序槽位扫码",
    ):
        # Use HTTP 422 (NOT 401) so upstream 115 Cookie expiration never collides with Web admin session 401
        super().__init__(message, code="cookie_expired", status_code=422)


class ExtractConflictError(CloudExtractError):
    def __init__(self, message: str, *, active_task: Optional[Dict[str, Any]] = None):
        super().__init__(
            message,
            code="extract_in_progress",
            status_code=409,
            extra={"active_task": active_task} if active_task else None,
        )


class ExtractStatusUnavailableError(CloudExtractError):
    def __init__(self, message: str, *, active_task: Optional[Dict[str, Any]] = None):
        super().__init__(
            message,
            code="extract_status_unavailable",
            status_code=503,
            extra={"active_task": active_task} if active_task else None,
        )


class ExtractUpstreamError(CloudExtractError):
    """上游 115 云解压响应失败（含 state='false'/'0'/False 或结构异常）时抛出。"""

    def __init__(self, message: str, *, code: str = "upstream_error", status_code: int = 502):
        super().__init__(message, code=code, status_code=status_code)


class ExtractCooldownError(CloudExtractError):
    def __init__(self, retry_after: float):
        secs = max(1, int(retry_after + 0.999))
        super().__init__(
            f"云端解压请求过于频繁，请 {secs} 秒后再试",
            code="extract_cooldown",
            status_code=429,
            extra={"retry_after": secs},
        )
        self.retry_after = secs


class ExtractPasswordError(CloudExtractError):
    def __init__(self, message: str, *, code: str = "wrong_password"):
        super().__init__(message, code=code, status_code=422)


class ExtractArchiveUnsupportedError(CloudExtractError):
    def __init__(self, message: str, *, code: str = "archive_unsupported"):
        super().__init__(message, code=code, status_code=422)


class CookieQrRateLimitError(CloudExtractError):
    def __init__(self, message: str, retry_after: int = 30):
        secs = max(1, int(retry_after))
        super().__init__(
            message,
            code="qr_rate_limited",
            status_code=429,
            extra={"retry_after": secs},
        )
        self.retry_after = secs


# ── Helpers & Redaction ──────────────────────────────────────────────────────

def reset_cloud_extract_runtime() -> None:
    """Reset in-memory locks, active task, cooldown, credential/QR versions, and QR sessions (for unit tests)."""
    global _last_extract_op_mono, _active_extract, _qr_inflight_starts
    global _credential_version, _qr_session_seq
    with _cooldown_lock:
        _last_extract_op_mono = 0.0
    with _extract_lock:
        _active_extract = None
    with _qr_lock:
        _qr_sessions.clear()
        _qr_ip_timestamps.clear()
        _qr_inflight_starts = 0
        _qr_session_seq = 0
        with _cookie_io_lock:
            _credential_version = 0


def _get_credential_version() -> int:
    with _cookie_io_lock:
        return _credential_version


def _enforce_cookie_file_mode_0600(path: str) -> bool:
    """设置并校验本地 Cookie 文件的 0o600 权限，权限设置或核验失败时明确记录告警日志。"""
    try:
        os.chmod(path, 0o600)
        if os.name == "posix":
            actual_mode = stat.S_IMODE(os.stat(path).st_mode)
            if actual_mode != 0o600:
                if init.logger:
                    init.logger.warn(
                        f"⚠️ 115 Cookie 文件权限核验异常 ({path}): 期望 0o600，实际 {oct(actual_mode)}，请检查文件系统权限"
                    )
                return False
        return True
    except OSError as e:
        if init.logger:
            init.logger.warn(f"⚠️ 设置 115 Cookie 文件 0o600 权限失败 ({path}): {redact_cookie_text(e)}")
        return False


def redact_cookie_text(text: Any) -> str:
    """Strip any UID/CID/SEID/KID credential values from error/log text."""
    s = str(text or "")
    s = _SENSITIVE_COOKIE_REDACT_RE.sub(r"\1[REDACTED]\3", s)
    try:
        from app.web.mcp import redact_log_secrets
        s = redact_log_secrets(s)
    except Exception:
        pass
    return s


def _fmt_ts(ts: Optional[int]) -> Optional[str]:
    if not ts or int(ts) <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def format_bytes(size: Any) -> str:
    try:
        val = float(size or 0)
    except (TypeError, ValueError):
        return "0 B"
    if val < 0:
        val = 0.0
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.2f} {units[idx]}"


def _resolve_cookie_file_path() -> str:
    """Resolve persistent `115_cookie.json` path while respecting test overrides of `init.COOKIE_FILE` / `init.CONFIG` / `init.CONFIG_FILE`."""
    cur_cookie_file = getattr(init, "COOKIE_FILE", None)
    if cur_cookie_file and cur_cookie_file != _DEFAULT_INIT_COOKIE_FILE:
        return os.path.abspath(cur_cookie_file)

    cur_config_dir = getattr(init, "CONFIG", _DEFAULT_INIT_CONFIG_DIR)
    if cur_config_dir and cur_config_dir != _DEFAULT_INIT_CONFIG_DIR:
        return os.path.abspath(os.path.join(cur_config_dir, "115_cookie.json"))

    cfg_file = getattr(init, "CONFIG_FILE", None)
    if cfg_file:
        return os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(cfg_file)), "115_cookie.json"))

    return os.path.abspath(cur_cookie_file or os.path.join("config", "115_cookie.json"))


def mask_cookie_uid(uid_raw: str) -> Tuple[str, str]:
    """
    Mask a 115 Cookie UID (`12345678_R2_1700000000`) into `(masked_uid, ssoent)`.
    Never exposes the full UID or login timestamp.
    """
    raw = str(uid_raw or "").strip()
    if not raw:
        return "", ""
    m = _UID_FORMAT_RE.match(raw)
    if m:
        num = m.group("num")
        ssoent = m.group("ssoent").upper()
        if len(num) <= 4:
            masked_num = f"{num[:1]}****"
        else:
            masked_num = f"{num[:2]}****{num[-2:]}"
        return f"{masked_num} ({ssoent})", ssoent
    if len(raw) <= 4:
        return "****", ""
    return f"{raw[:2]}****{raw[-2:]}", ""


def normalize_cookie_string(raw_cookie: Any) -> Tuple[str, Dict[str, str]]:
    """
    Normalize pasted Cookie text (header, semicolon/newline pairs, or JSON dict) into
    canonical `UID=...; CID=...; SEID=...[; KID=...]` plus extracted dict.
    Drops all unrelated cookie keys and validates required `UID`/`CID`/`SEID`.
    """
    extracted: Dict[str, str] = {}

    if isinstance(raw_cookie, dict):
        for k, v in raw_cookie.items():
            ku = str(k or "").strip().upper()
            if ku in CORE_COOKIE_KEYS and v is not None:
                val = str(v).strip()
                if val:
                    extracted[ku] = val
    elif isinstance(raw_cookie, str):
        text = raw_cookie.strip()
        if not text:
            raise CookieValidationError("Cookie 内容不能为空")
        # Try JSON object first
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return normalize_cookie_string(parsed)
            except json.JSONDecodeError:
                pass
        # Strip optional leading "Cookie:" header label
        text = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.IGNORECASE)
        for m in _COOKIE_KV_RE.finditer(text):
            ku = m.group(1).upper()
            val = m.group(2).strip().rstrip(";")
            if ku in CORE_COOKIE_KEYS and val:
                extracted[ku] = val
    else:
        raise CookieValidationError("Cookie 格式不受支持，请粘贴包含 UID / CID / SEID 的 Cookie 字符串")

    missing = [k for k in REQUIRED_COOKIE_KEYS if not extracted.get(k)]
    if missing:
        raise CookieValidationError(
            f"Cookie 缺少必要字段：{', '.join(missing)}（至少需要 UID、CID、SEID；可从浏览器或扫码获取）"
        )

    # Reject control chars / newlines in values
    for k, v in extracted.items():
        if any(ord(ch) < 32 or ch in ";\r\n" for ch in v):
            raise CookieValidationError(f"Cookie 字段 {k} 包含非法字符")

    ordered_parts = [f"{k}={extracted[k]}" for k in CORE_COOKIE_KEYS if extracted.get(k)]
    return "; ".join(ordered_parts), extracted


def _build_p115_client(cookie_str: str) -> P115Client:
    """Create a P115Client bound to an explicit normalized cookie string (never triggers interactive console QR)."""
    return P115Client(cookies=cookie_str, console_qrcode=False)


def _read_cookie_record() -> Optional[Dict[str, Any]]:
    path = _resolve_cookie_file_path()
    with _cookie_io_lock:
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            return data
        except Exception as e:
            if init.logger:
                init.logger.warn(f"读取 115 Cookie 文件失败: {redact_cookie_text(e)}")
            return None


def _save_cookie_record(
    cookie_dict: Dict[str, str],
    cookie_str: str,
    *,
    app_hint: str = "",
    user_name: str = "",
    vip_level: str = "",
    verified_ok: Optional[bool] = None,
) -> Dict[str, Any]:
    global _credential_version
    path = _resolve_cookie_file_path()
    masked_uid, ssoent = mask_cookie_uid(cookie_dict.get("UID", ""))
    now_ts = int(time.time())
    payload = {
        "version": 1,
        "cookies": {k: cookie_dict[k] for k in CORE_COOKIE_KEYS if cookie_dict.get(k)},
        "cookie_str": cookie_str,
        "masked_uid": masked_uid,
        "ssoent": ssoent,
        "app_hint": app_hint or _SSOENT_TO_LABEL.get(ssoent, ""),
        "has_kid": bool(cookie_dict.get("KID")),
        "user_name": str(user_name or "").strip(),
        "vip_level": str(vip_level or "").strip(),
        "updated_at": now_ts,
        "last_verified_at": now_ts if verified_ok is not None else None,
        "last_verified_ok": verified_ok,
    }
    with _cookie_io_lock:
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        _enforce_cookie_file_mode_0600(path)
        _credential_version += 1
    return get_cookie_summary()


def _update_cookie_verification_meta(
    *,
    verified_ok: bool,
    user_name: str = "",
    vip_level: str = "",
    expected_cred_version: Optional[int] = None,
) -> bool:
    path = _resolve_cookie_file_path()
    with _cookie_io_lock:
        if expected_cred_version is not None and _credential_version != expected_cred_version:
            if init.logger:
                init.logger.info("Cookie 验证期间凭据版本已变更，丢弃旧验证结果不写回")
            return False
        rec = _read_cookie_record()
        if not rec or not rec.get("cookie_str"):
            return False
        rec["last_verified_at"] = int(time.time())
        rec["last_verified_ok"] = bool(verified_ok)
        if user_name:
            rec["user_name"] = str(user_name).strip()
        if vip_level:
            rec["vip_level"] = str(vip_level).strip()
        atomic_write_text(path, json.dumps(rec, ensure_ascii=False, indent=2))
        _enforce_cookie_file_mode_0600(path)
        return True


def _load_active_cookie_str() -> str:
    rec = _read_cookie_record()
    if not rec:
        raise CookieNotConfiguredError()
    raw = rec.get("cookie_str") or rec.get("cookies")
    if not raw:
        raise CookieNotConfiguredError()
    cookie_str, _ = normalize_cookie_string(raw)
    return cookie_str


def get_cookie_summary() -> Dict[str, Any]:
    """Return strictly sanitized Cookie status metadata (NEVER exposes UID/CID/SEID/KID values)."""
    path = _resolve_cookie_file_path()
    rec = _read_cookie_record()
    if not rec or not (rec.get("cookie_str") or rec.get("cookies")):
        return {
            "configured": False,
            "masked_uid": "",
            "ssoent": "",
            "app_hint": "",
            "has_kid": False,
            "user_name": "",
            "vip_level": "",
            "updated_at": None,
            "updated_text": None,
            "last_verified_at": None,
            "last_verified_text": None,
            "last_verified_ok": None,
            "cookie_file_mode": None,
        }

    file_mode = None
    try:
        file_mode = oct(os.stat(path).st_mode & 0o777)
    except OSError:
        pass

    masked_uid = str(rec.get("masked_uid") or "")
    ssoent = str(rec.get("ssoent") or "")
    if not masked_uid:
        cookies_map = rec.get("cookies") if isinstance(rec.get("cookies"), dict) else {}
        masked_uid, ssoent = mask_cookie_uid(cookies_map.get("UID", ""))

    updated_at = rec.get("updated_at")
    last_verified_at = rec.get("last_verified_at")
    return {
        "configured": True,
        "masked_uid": masked_uid,
        "ssoent": ssoent,
        "app_hint": str(rec.get("app_hint") or _SSOENT_TO_LABEL.get(ssoent, "")),
        "has_kid": bool(rec.get("has_kid")),
        "user_name": str(rec.get("user_name") or ""),
        "vip_level": str(rec.get("vip_level") or ""),
        "updated_at": updated_at,
        "updated_text": _fmt_ts(updated_at),
        "last_verified_at": last_verified_at,
        "last_verified_text": _fmt_ts(last_verified_at),
        "last_verified_ok": rec.get("last_verified_ok"),
        "cookie_file_mode": file_mode,
    }


def _extract_user_profile_from_my_info(info: Any) -> Tuple[str, str]:
    """Extract `(user_name, vip_level)` defensively from `P115Client.user_my_info()` response."""
    if not isinstance(info, dict):
        return "", ""
    data = info.get("data") if isinstance(info.get("data"), dict) else info
    if not isinstance(data, dict):
        return "", ""
    user_name = str(data.get("uname") or data.get("user_name") or data.get("name") or "").strip()
    vip = data.get("vip")
    if isinstance(vip, dict):
        vip_level = str(vip.get("level_name") or vip.get("name") or "").strip()
    elif isinstance(vip, int):
        vip_level = "VIP 会员" if vip > 0 else "普通用户"
    else:
        is_vip = data.get("is_vip") or data.get("vip_flag")
        vip_level = "VIP 会员" if is_vip else ""
    if not vip_level and data.get("mark"):
        vip_level = str(data.get("mark"))
    return user_name, vip_level


def verify_cookie(
    raw_cookie: Optional[str] = None,
    *,
    save: bool = False,
    dry_run: bool = False,
    auto_enable: Optional[bool] = None,
    source: str = "Web",
) -> Dict[str, Any]:
    """
    Validate a pasted Cookie (or the stored Cookie when `raw_cookie` is None) via `p115client`.
    When `save=True` and `dry_run=False`, persists to `0o600` `115_cookie.json` ONLY if valid.
    Never returns plaintext Cookie fields.
    """
    if raw_cookie is not None:
        cookie_str, cookie_dict = normalize_cookie_string(raw_cookie)
        snapshot_cred_version = None
    else:
        with _cookie_io_lock:
            snapshot_cred_version = _credential_version
            cookie_str = _load_active_cookie_str()
        _, cookie_dict = normalize_cookie_string(cookie_str)

    masked_uid, ssoent = mask_cookie_uid(cookie_dict.get("UID", ""))
    t0 = time.monotonic()
    valid = False
    verification_unknown = False
    user_name = ""
    vip_level = ""
    message = ""

    try:
        client = _build_p115_client(cookie_str)
        status_res = client.login_status()
        valid = bool(status_res)
        if valid:
            try:
                my_info = client.user_my_info()
                user_name, vip_level = _extract_user_profile_from_my_info(my_info)
            except Exception:
                pass
            message = f"Cookie 有效（UID: {masked_uid}）"
        else:
            message = "Cookie 无效、已过期或已被其他设备顶号，请重新获取"
    except Exception as e:
        safe_err = redact_cookie_text(str(e))
        if init.logger:
            init.logger.warn(f"校验 115 Cookie 异常: {safe_err}")
        valid = False
        verification_unknown = True
        if "timeout" in safe_err.lower() or "timed out" in safe_err.lower():
            message = "连接 115 校验接口超时，当前无法判定有效性，请稍后重试"
        else:
            message = f"校验 115 Cookie 暂时失败（未判定凭据失效）：{safe_err[:160]}"

    latency_ms = int((time.monotonic() - t0) * 1000)
    saved = False

    if save and not dry_run:
        if not valid:
            record_operation(
                source,
                "115 Cookie 校验失败",
                f"UID {masked_uid} 校验未通过，未覆盖现有凭据",
                status="warn",
            )
            raise CookieValidationError(message, code="cookie_verification_failed")
        _save_cookie_record(
            cookie_dict,
            cookie_str,
            user_name=user_name,
            vip_level=vip_level,
            verified_ok=True,
        )
        saved = True
        if auto_enable is True:
            update_config_fields(lambda cfg: cfg.setdefault("cloud_extract", {}).__setitem__("enabled", True))
        record_operation(
            source,
            "保存 115 Cookie",
            f"已验证并以 0600 权限独立保存 Cookie（UID: {masked_uid}，耗时 {latency_ms}ms）",
            status="ok",
        )
    elif raw_cookie is None and not dry_run and not verification_unknown:
        _update_cookie_verification_meta(
            verified_ok=valid,
            user_name=user_name,
            vip_level=vip_level,
            expected_cred_version=snapshot_cred_version,
        )

    return {
        "ok": valid,
        "valid": None if verification_unknown else valid,
        "unknown": verification_unknown,
        "dry_run": bool(dry_run),
        "saved": saved,
        "latency_ms": latency_ms,
        "masked_uid": masked_uid,
        "ssoent": ssoent,
        "app_hint": _SSOENT_TO_LABEL.get(ssoent, ""),
        "user_name": user_name,
        "vip_level": vip_level,
        "message": message,
        "cookie": get_cookie_summary(),
    }


def save_cookie_without_verify(
    raw_cookie: str,
    *,
    auto_enable: Optional[bool] = None,
    source: str = "Web",
) -> Dict[str, Any]:
    """Normalize and atomically persist a pasted Cookie when caller explicitly skips online verify."""
    cookie_str, cookie_dict = normalize_cookie_string(raw_cookie)
    masked_uid, ssoent = mask_cookie_uid(cookie_dict.get("UID", ""))
    summary = _save_cookie_record(cookie_dict, cookie_str, verified_ok=None)
    if auto_enable is True:
        update_config_fields(lambda cfg: cfg.setdefault("cloud_extract", {}).__setitem__("enabled", True))
    record_operation(
        source,
        "保存 115 Cookie",
        f"已规范化并保存 Cookie（UID: {masked_uid}，未在线校验）",
        status="ok",
    )
    return {
        "ok": True,
        "valid": None,
        "dry_run": False,
        "saved": True,
        "latency_ms": 0,
        "masked_uid": masked_uid,
        "ssoent": ssoent,
        "app_hint": _SSOENT_TO_LABEL.get(ssoent, ""),
        "user_name": "",
        "vip_level": "",
        "message": f"已保存 Cookie（UID: {masked_uid}），建议点击测试有效性确认可用",
        "cookie": summary,
    }


def clear_cookie(*, source: str = "Web") -> Dict[str, Any]:
    """Securely remove `config/115_cookie.json` (idempotent) and bump credential version."""
    global _credential_version
    path = _resolve_cookie_file_path()
    removed = False
    with _cookie_io_lock:
        if os.path.exists(path):
            try:
                os.remove(path)
                removed = True
            except OSError as e:
                raise CloudExtractError(f"删除 Cookie 文件失败: {e}", status_code=500)
        _credential_version += 1
    record_operation(
        source,
        "清除 115 Cookie",
        "已清除本地 115 Cookie 凭据文件" if removed else "本地无已保存的 115 Cookie",
        status="ok",
    )
    return {
        "ok": True,
        "cleared": removed,
        "message": "已清除 115 Cookie 凭据" if removed else "当前未配置 Cookie",
        "cookie": get_cookie_summary(),
    }


# ── Configuration Helpers ────────────────────────────────────────────────────

def get_cloud_extract_settings_payload() -> Dict[str, Any]:
    cfg = get_cloud_extract_config()
    return {
        "enabled": bool(cfg["enabled"]),
        "qr_app": cfg["qr_app"],
        "min_interval_seconds": int(cfg["min_interval_seconds"]),
        "cookie": get_cookie_summary(),
        "qr_app_options": copy.deepcopy(QR_APP_METADATA),
        "active_extract": get_active_extract(refresh=False),
    }


def update_cloud_extract_settings_payload(
    *,
    enabled: Optional[bool] = None,
    qr_app: Optional[str] = None,
    min_interval_seconds: Optional[int] = None,
    source: str = "Web",
) -> Dict[str, Any]:
    validated_app: Optional[str] = None
    if qr_app is not None:
        raw_app = str(qr_app or "").strip().lower()
        if raw_app not in VALID_CLOUD_EXTRACT_QR_APPS:
            raise ValueError(
                f"qr_app 必须为以下槽位之一：{', '.join(VALID_CLOUD_EXTRACT_QR_APPS)}"
            )
        validated_app = raw_app

    validated_interval: Optional[int] = None
    if min_interval_seconds is not None:
        if isinstance(min_interval_seconds, bool) or not isinstance(min_interval_seconds, int):
            raise ValueError("min_interval_seconds 必须为 1-60 的整数")
        if not (1 <= min_interval_seconds <= 60):
            raise ValueError("min_interval_seconds 必须在 1 到 60 秒之间")
        validated_interval = min_interval_seconds

    def _mut(cfg: Dict[str, Any]) -> None:
        ce = cfg.setdefault("cloud_extract", {})
        if enabled is not None:
            ce["enabled"] = bool(enabled)
        if validated_app is not None:
            ce["qr_app"] = validated_app
        if validated_interval is not None:
            ce["min_interval_seconds"] = validated_interval

    if any(x is not None for x in (enabled, validated_app, validated_interval)):
        update_config_fields(_mut)
        parts = []
        if enabled is not None:
            parts.append(f"开关={'开启' if enabled else '关闭'}")
        if validated_app is not None:
            parts.append(f"默认扫码槽位={validated_app}")
        if validated_interval is not None:
            parts.append(f"冷却间隔={validated_interval}s")
        record_operation(source, "更新云端解压配置", "，".join(parts), status="ok")

    return get_cloud_extract_settings_payload()


# ── 3A QR Code Login Session Manager (p115client) ────────────────────────────

def _render_qr_data_url(qr_text: str) -> str:
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=8,
        border=2,
    )
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _prune_qr_sessions_locked(now: Optional[float] = None) -> None:
    cur = time.time() if now is None else now
    stale = []
    for sid, s in _qr_sessions.items():
        st = s.get("status")
        created_at = float(s.get("created_at") or 0.0)
        finished_at = float(s.get("finished_at") or created_at)
        if st in _QR_TERMINAL_STATUSES and (cur - finished_at) >= _QR_TERMINAL_TTL_SECONDS:
            stale.append(sid)
        elif (cur - created_at) >= _QR_SESSION_TTL_SECONDS:
            stale.append(sid)
    for sid in stale:
        _qr_sessions.pop(sid, None)

    while len(_qr_sessions) > _QR_MAX_STORED_SESSIONS:
        terminal = [
            (sid, float(s.get("finished_at") or s.get("created_at") or 0.0))
            for sid, s in _qr_sessions.items()
            if s.get("status") in _QR_TERMINAL_STATUSES
        ]
        victim = min(terminal, key=lambda x: x[1])[0] if terminal else min(
            _qr_sessions.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0)
        )[0]
        _qr_sessions.pop(victim, None)


def _prune_qr_ip_buckets_locked(now_mono: float) -> None:
    cutoff = now_mono - _QR_IP_WINDOW_SECONDS
    stale = []
    for ip, stamps in _qr_ip_timestamps.items():
        kept = [ts for ts in stamps if ts >= cutoff]
        if kept:
            _qr_ip_timestamps[ip] = kept
        else:
            stale.append(ip)
    for ip in stale:
        _qr_ip_timestamps.pop(ip, None)
    while len(_qr_ip_timestamps) > _QR_IP_MAX_BUCKETS:
        _qr_ip_timestamps.pop(next(iter(_qr_ip_timestamps)), None)


def _format_qr_login_error(resp: Any, app: str) -> str:
    raw_msg = ""
    raw_code = ""
    if isinstance(resp, dict):
        raw_msg = str(resp.get("error") or resp.get("message") or resp.get("msg") or "")
        raw_code = str(resp.get("errno") or resp.get("code") or "")
    else:
        raw_msg = str(resp or "")

    combined = f"{raw_code} {raw_msg}".lower()
    if "ip登录异常" in raw_msg or "ip登陆异常" in raw_msg or "40101017" in combined or "ip异常" in raw_msg:
        return (
            f"触发 115「IP登录异常」风控（当前槽位：{app}）。"
            "建议切换「支付宝小程序 (alipaymini)」或「微信小程序 (wechatmini)」槽位重新扫码，"
            "或改用手动粘贴本机浏览器 Cookie；网页端风控通常次日零点解禁。"
        )
    if "过期" in raw_msg or "expired" in combined:
        return "二维码已过期，请点击刷新重新生成"
    if "取消" in raw_msg or "cancel" in combined:
        return "您已在 115 App 取消本次扫码登录"
    safe = redact_cookie_text(raw_msg or raw_code or "未知错误")
    return f"115 扫码换取 Cookie 失败：{safe[:160]}"


def _serialize_qr_session_public(sess: Dict[str, Any]) -> Dict[str, Any]:
    """Return strictly sanitized QR session snapshot (NEVER exposes raw Cookie or internal token sign)."""
    return {
        "session_id": sess["session_id"],
        "app": sess["app"],
        "app_label": sess["app_label"],
        "risk_level": sess["risk_level"],
        "risk_hint": sess["risk_hint"],
        "status": sess["status"],
        "message": sess["message"],
        "qr_data_url": sess["qr_data_url"],
        "masked_uid": sess.get("masked_uid", ""),
        "user_name": sess.get("user_name", ""),
        "vip_level": sess.get("vip_level", ""),
        "created_at": int(sess.get("created_at") or 0),
    }


def _poll_cookie_qr_session(session_id: str) -> None:
    with _qr_lock:
        init_sess = _qr_sessions.get(session_id)
        if not init_sess:
            return
        created_base = float(init_sess.get("created_at") or time.time())
        deadline = float(init_sess.get("expires_at") or (created_base + 180.0))

    while time.time() <= deadline:
        with _qr_lock:
            sess = _qr_sessions.get(session_id)
            if not sess or sess["status"] in _QR_TERMINAL_STATUSES:
                return
            my_seq = sess.get("session_seq")
            if my_seq is not None and my_seq != _qr_session_seq:
                return
            cur_expires = float(sess.get("expires_at") or ((sess.get("created_at") or created_base) + 180.0))
            deadline = min(deadline, cur_expires)
            if time.time() > deadline:
                sess["status"] = "expired"
                sess["message"] = "二维码等待超时，请重新生成"
                sess["finished_at"] = time.time()
                return
            base_cred_version = sess.get("base_cred_version")
            payload = {"uid": sess["uid"], "time": sess["time"], "sign": sess["sign"]}
            app = sess["app"]
            source = sess.get("source", "Web")

        try:
            res = P115Client.login_qrcode_scan_status(payload)
            if not isinstance(res, dict):
                time.sleep(2)
                continue

            if res.get("state") in (0, False, "0", "false", "False"):
                err_text = _format_qr_login_error(res, app)
                with _qr_lock:
                    cur = _qr_sessions.get(session_id)
                    if cur and cur["status"] in _QR_ACTIVE_STATUSES:
                        cur["status"] = "expired"
                        cur["message"] = err_text
                        cur["finished_at"] = time.time()
                return

            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            st = data.get("status")
            if st == 0 or st is None:
                time.sleep(1.8)
                continue
            if st == 1:
                with _qr_lock:
                    cur = _qr_sessions.get(session_id)
                    if not cur or cur["status"] not in _QR_ACTIVE_STATUSES:
                        return
                    cur["status"] = "scanned"
                    cur["message"] = "已扫码，请在 115 App 内点击确认登录"
                time.sleep(1.5)
                continue
            if st == -1:
                with _qr_lock:
                    cur = _qr_sessions.get(session_id)
                    if cur and cur["status"] in _QR_ACTIVE_STATUSES:
                        cur["status"] = "expired"
                        cur["message"] = "二维码已过期，请重新生成"
                        cur["finished_at"] = time.time()
                return
            if st == -2:
                with _qr_lock:
                    cur = _qr_sessions.get(session_id)
                    if cur and cur["status"] in _QR_ACTIVE_STATUSES:
                        cur["status"] = "cancelled"
                        cur["message"] = "已在 115 App 内取消扫码登录"
                        cur["finished_at"] = time.time()
                return
            if st == 2:
                result_resp = P115Client.login_qrcode_scan_result(payload["uid"], app=app)
                result_data = result_resp.get("data") if isinstance(result_resp, dict) else None
                raw_cookie = result_data.get("cookie") if isinstance(result_data, dict) else None
                raw_res_state = result_resp.get("state") if isinstance(result_resp, dict) else None
                state_ok_qr = (
                    raw_res_state is True
                    or (type(raw_res_state) is int and raw_res_state == 1)
                    or ("state" not in result_resp and bool(raw_cookie))
                ) if isinstance(result_resp, dict) else False
                ok_state = bool(state_ok_qr and raw_cookie)
                if not ok_state:
                    err_msg = _format_qr_login_error(result_resp, app)
                    if init.logger:
                        init.logger.warn(f"115 Cookie 扫码换取失败 (app={app}): {redact_cookie_text(err_msg)}")
                    with _qr_lock:
                        cur = _qr_sessions.get(session_id)
                        if cur and cur["status"] in _QR_ACTIVE_STATUSES:
                            cur["status"] = "error"
                            cur["message"] = err_msg
                            cur["finished_at"] = time.time()
                    return

                cookie_str, cookie_dict = normalize_cookie_string(raw_cookie)
                masked_uid, _ = mask_cookie_uid(cookie_dict.get("UID", ""))
                user_name = str(result_data.get("user_name") or result_data.get("uname") or "").strip()
                vip_level = ""
                if not user_name:
                    try:
                        c = _build_p115_client(cookie_str)
                        user_name, vip_level = _extract_user_profile_from_my_info(c.user_my_info())
                    except Exception:
                        pass

                app_meta = _QR_APP_MAP.get(app, {})
                # 在同一临界区（固定锁顺序 _qr_lock -> _cookie_io_lock）核验：
                # 1) 会话仍活跃未取消；2) 会话版本 seq 匹配；3) 凭据版本未变；4) 当前时间未超过 expires_at（180s）！
                committed = False
                expired_on_commit = False
                with _qr_lock:
                    with _cookie_io_lock:
                        now_commit = time.time()
                        cur = _qr_sessions.get(session_id)
                        still_active = bool(cur and cur["status"] in _QR_ACTIVE_STATUSES)
                        seq_matches = (my_seq is None) or (my_seq == _qr_session_seq)
                        cred_matches = (base_cred_version is None) or (_credential_version == base_cred_version)
                        cur_exp = float(
                            cur.get("expires_at")
                            or ((cur.get("created_at") or created_base) + 180.0)
                        ) if cur else 0.0
                        not_expired = now_commit <= min(deadline, cur_exp)
                        if still_active and not not_expired:
                            cur["status"] = "expired"
                            cur["message"] = "二维码已超过 180 秒有效期，已丢弃迟到的授权结果，请重新生成"
                            cur["finished_at"] = now_commit
                            expired_on_commit = True
                        elif still_active and seq_matches and cred_matches and not_expired:
                            _save_cookie_record(
                                cookie_dict,
                                cookie_str,
                                app_hint=app_meta.get("label", app),
                                user_name=user_name,
                                vip_level=vip_level,
                                verified_ok=True,
                            )
                            cur["status"] = "authorized"
                            cur["masked_uid"] = masked_uid
                            cur["user_name"] = user_name
                            cur["vip_level"] = vip_level
                            cur["message"] = (
                                f"扫码成功！Cookie 已以 0600 权限保存至本机独立文件（UID: {masked_uid}）"
                            )
                            cur["finished_at"] = now_commit
                            committed = True

                if not committed:
                    if init.logger:
                        reason = "会话已超时(超过 180 秒)" if expired_on_commit else "会话已取消/被新会话替代或凭据版本已变更"
                        init.logger.info(f"丢弃迟到的 115 Cookie 扫码结果 (session={session_id})：{reason}")
                    return

                record_operation(
                    source,
                    "115 扫码获取 Cookie",
                    f"槽位 {app} 扫码成功并以 0600 权限保存本机独立凭据文件（UID: {masked_uid}）",
                    status="ok",
                )
                if init.logger:
                    init.logger.info(f"✅ 115 Cookie 扫码登录成功 (app={app}, UID={masked_uid})")
                return
        except Exception as e:
            safe_err = redact_cookie_text(str(e))
            if "ip登录异常" in safe_err or "ip登陆异常" in safe_err or "40101017" in safe_err:
                err_msg = _format_qr_login_error(safe_err, app)
                with _qr_lock:
                    cur = _qr_sessions.get(session_id)
                    if cur and cur["status"] in _QR_ACTIVE_STATUSES:
                        cur["status"] = "error"
                        cur["message"] = err_msg
                        cur["finished_at"] = time.time()
                return
            if init.logger:
                init.logger.warn(f"115 Cookie 扫码轮询异常: {safe_err}")
            time.sleep(2)

    with _qr_lock:
        if session_id in _qr_sessions and _qr_sessions[session_id]["status"] in _QR_ACTIVE_STATUSES:
            _qr_sessions[session_id]["status"] = "expired"
            _qr_sessions[session_id]["message"] = "二维码等待超时，请重新生成"
            _qr_sessions[session_id]["finished_at"] = time.time()


def start_cookie_qr_session(
    app: Optional[str] = None,
    *,
    client_ip: str = "unknown",
    source: str = "Web",
    start_poller: bool = True,
) -> Dict[str, Any]:
    """Start a 3A QR login session using `p115client` (`alipaymini` default)."""
    global _qr_inflight_starts, _qr_session_seq

    cfg = get_cloud_extract_config()
    chosen_app = str(app or cfg.get("qr_app") or DEFAULT_CLOUD_EXTRACT_QR_APP).strip().lower()
    if chosen_app not in VALID_CLOUD_EXTRACT_QR_APPS:
        raise ValueError(f"不支持的扫码客户端槽位 '{chosen_app}'，可选：{', '.join(VALID_CLOUD_EXTRACT_QR_APPS)}")
    app_meta = _QR_APP_MAP[chosen_app]

    ip_key = str(client_ip or "unknown").strip() or "unknown"
    now_wall = time.time()
    now_mono = time.monotonic()

    # 关键：在发起上游 HTTP 获取二维码之前，先在锁内预留递增版本号 _qr_session_seq 与凭据基线，
    # 防止并发发起的两个启动请求后发先至覆盖更新的会话版本！
    with _qr_lock:
        with _cookie_io_lock:
            base_cred_ver = _credential_version

        _prune_qr_sessions_locked(now_wall)
        _prune_qr_ip_buckets_locked(now_mono)

        stamps = _qr_ip_timestamps.get(ip_key, [])
        if len(stamps) >= _QR_IP_MAX_STARTS:
            retry_after = max(1, int(_QR_IP_WINDOW_SECONDS - (now_mono - stamps[0]) + 0.999))
            raise CookieQrRateLimitError("请求 Cookie 登录二维码过于频繁，请稍后再试", retry_after=retry_after)

        for old_sess in _qr_sessions.values():
            if old_sess.get("status") in _QR_ACTIVE_STATUSES:
                old_sess["status"] = "cancelled"
                old_sess["message"] = "已发起新的扫码会话，旧二维码已自动取消"
                old_sess["finished_at"] = now_wall

        active_cnt = sum(1 for s in _qr_sessions.values() if s.get("status") in _QR_ACTIVE_STATUSES)
        if (active_cnt + _qr_inflight_starts) >= _QR_MAX_ACTIVE_SESSIONS:
            raise CookieQrRateLimitError(
                f"当前活跃扫码会话已达上限（最多 {_QR_MAX_ACTIVE_SESSIONS} 个），请先完成或取消现有扫码",
                retry_after=30,
            )

        _qr_session_seq += 1
        my_seq = _qr_session_seq
        _qr_ip_timestamps.setdefault(ip_key, []).append(now_mono)
        _qr_inflight_starts += 1

    should_start_poller = False
    try:
        token_resp = P115Client.login_qrcode_token(app=chosen_app)
        data = token_resp.get("data") if isinstance(token_resp, dict) else None
        if not isinstance(data, dict) or not data.get("uid"):
            raise CloudExtractError(_format_qr_login_error(token_resp, chosen_app), status_code=502)

        login_uid = str(data["uid"])
        qr_content = str(data.get("qrcode") or f"https://115.com/scan/dg-{login_uid}")
        qr_data_url = _render_qr_data_url(qr_content)
        session_id = f"cqr_{uuid.uuid4().hex[:12]}"
        created_ts = time.time()
        with _qr_lock:
            is_superseded = my_seq != _qr_session_seq
            record = {
                "session_id": session_id,
                "session_seq": my_seq,
                "base_cred_version": base_cred_ver,
                "uid": login_uid,
                "time": data.get("time"),
                "sign": data.get("sign"),
                "app": chosen_app,
                "app_label": app_meta["label"],
                "risk_level": app_meta["risk_level"],
                "risk_hint": app_meta["risk_hint"],
                "qr_data_url": qr_data_url,
                "status": "cancelled" if is_superseded else "waiting",
                "message": (
                    "已被更新的扫码会话替代，本旧会话已自动取消"
                    if is_superseded
                    else f"请使用 115 App 扫描二维码（槽位：{app_meta['label']}）"
                ),
                "masked_uid": "",
                "user_name": "",
                "vip_level": "",
                "source": source,
                "created_at": created_ts,
                "expires_at": created_ts + 180.0,
                "finished_at": created_ts if is_superseded else None,
            }
            _qr_sessions[session_id] = record
            _prune_qr_sessions_locked(created_ts)
            should_start_poller = bool(start_poller and not is_superseded)
    finally:
        with _qr_lock:
            _qr_inflight_starts = max(0, _qr_inflight_starts - 1)

    if should_start_poller:
        t = threading.Thread(target=_poll_cookie_qr_session, args=(session_id,), daemon=True, name=f"cookie-qr-{session_id}")
        t.start()

    return _serialize_qr_session_public(record)


def get_cookie_qr_status(session_id: str) -> Optional[Dict[str, Any]]:
    with _qr_lock:
        _prune_qr_sessions_locked()
        sess = _qr_sessions.get(session_id)
        if not sess:
            return None
        return _serialize_qr_session_public(sess)


def cancel_cookie_qr_session(session_id: str) -> bool:
    with _qr_lock:
        sess = _qr_sessions.get(session_id)
        if not sess:
            return False
        if sess["status"] in _QR_ACTIVE_STATUSES:
            sess["status"] = "cancelled"
            sess["message"] = "已取消 Cookie 扫码，原有 Cookie 凭据保持不变"
            sess["finished_at"] = time.time()
            return True
        return False


# ── Hybrid Cloud File Browser (Official OpenAPI Only — Zero Cookie Risk) ─────

def classify_cloud_archive(
    name: str,
    *,
    is_dir: bool = False,
    size: int = 0,
    pick_code: str = "",
    sibling_names: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """
    Classify a 115 cloud entry for archive eligibility and split-volume blocking.
    Returns `{ext, is_archive, is_split_archive, extractable, extract_block_reason}`.
    """
    if is_dir:
        return {
            "ext": "",
            "is_archive": False,
            "is_split_archive": False,
            "extractable": False,
            "extract_block_reason": "",
        }

    fname = str(name or "").strip()
    lower_name = fname.lower()
    _, ext = os.path.splitext(lower_name)

    # 1. Explicit split-volume suffix checks (.part1.rar, .r00, .z01, .7z.001, .zip.001, .rar.001)
    for pat in _SPLIT_ARCHIVE_PATTERNS:
        if pat.search(lower_name):
            return {
                "ext": ext,
                "is_archive": True,
                "is_split_archive": True,
                "extractable": False,
                "extract_block_reason": "115 云端在线解压暂不支持分卷压缩包（.partN.rar / .r00 / .z01 / .7z.001 / .zip.001 等）",
            }

    # 2. Implicit split-volume master file detection (e.g. demo.zip alongside demo.z01, or demo.rar alongside demo.r00)
    if sibling_names and ext in (".zip", ".rar"):
        stem = lower_name[: -len(ext)]
        sib_lowers = {str(s or "").strip().lower() for s in sibling_names if s}
        has_companion = False
        if ext == ".zip":
            has_companion = any(
                (m := _SPLIT_COMPANION_Z_RE.match(s)) is not None and m.group("stem") == stem
                for s in sib_lowers
            )
        elif ext == ".rar":
            has_companion = any(
                (m := _SPLIT_COMPANION_R_RE.match(s)) is not None and m.group("stem") == stem
                for s in sib_lowers
            )
        if has_companion:
            return {
                "ext": ext,
                "is_archive": True,
                "is_split_archive": True,
                "extractable": False,
                "extract_block_reason": "检测到同目录存在分卷伴随文件（.z01/.r00），115 云端在线解压暂不支持分卷压缩包",
            }

    # 3. Supported single-volume cloud extract formats (.zip / .rar / .7z)
    if ext in SUPPORTED_EXTRACT_EXTS:
        if size and int(size) > MAX_CLOUD_EXTRACT_SIZE_BYTES:
            return {
                "ext": ext,
                "is_archive": True,
                "is_split_archive": False,
                "extractable": False,
                "extract_block_reason": f"文件大小 {format_bytes(size)} 超过 115 云端在线解压 20GB 单文件上限",
            }
        if not str(pick_code or "").strip():
            return {
                "ext": ext,
                "is_archive": True,
                "is_split_archive": False,
                "extractable": False,
                "extract_block_reason": "缺少文件 pick_code，无法发起云端在线解压",
            }
        return {
            "ext": ext,
            "is_archive": True,
            "is_split_archive": False,
            "extractable": True,
            "extract_block_reason": "",
        }

    # 4. Other archive formats not supported by 115 cloud extract
    if ext in UNSUPPORTED_ARCHIVE_EXTS:
        return {
            "ext": ext,
            "is_archive": True,
            "is_split_archive": False,
            "extractable": False,
            "extract_block_reason": f"115 云端在线解压仅支持 .zip / .rar / .7z，暂不支持 {ext} 格式",
        }

    return {
        "ext": ext,
        "is_archive": False,
        "is_split_archive": False,
        "extractable": False,
        "extract_block_reason": "",
    }


def _normalize_openapi_file_item(raw: Dict[str, Any], sibling_names: Sequence[str]) -> Dict[str, Any]:
    file_id = str(raw.get("fid") or raw.get("file_id") or raw.get("cid") or "").strip()
    parent_id = str(raw.get("pid") or raw.get("parent_id") or "0").strip()
    name = str(raw.get("fn") or raw.get("file_name") or raw.get("n") or "").strip()
    pick_code = str(raw.get("pc") or raw.get("pick_code") or "").strip()
    raw_fc = raw.get("fc")
    if raw_fc is None:
        raw_fc = raw.get("file_category")
    # 115 OpenAPI: fc == "0" (or 0) means directory; fc == "1" (or 1) means file
    if raw_fc is not None:
        is_dir = str(raw_fc) == "0"
    else:
        is_dir = bool(raw.get("is_dir")) or (not raw.get("sha1") and not raw.get("fs"))

    try:
        size = int(raw.get("fs") or raw.get("file_size") or raw.get("size") or 0)
    except (TypeError, ValueError):
        size = 0

    try:
        updated_at = int(raw.get("upt") or raw.get("te") or raw.get("updated_at") or 0) or None
    except (TypeError, ValueError):
        updated_at = None

    cls = classify_cloud_archive(
        name,
        is_dir=is_dir,
        size=size,
        pick_code=pick_code,
        sibling_names=sibling_names,
    )
    return {
        "file_id": file_id,
        "parent_id": parent_id,
        "name": name,
        "pick_code": pick_code,
        "size": 0 if is_dir else size,
        "size_text": "-" if is_dir else format_bytes(size),
        "is_dir": is_dir,
        "ext": cls["ext"],
        "is_archive": cls["is_archive"],
        "is_split_archive": cls["is_split_archive"],
        "extractable": cls["extractable"],
        "extract_block_reason": cls["extract_block_reason"],
        "updated_at": updated_at,
        "updated_text": _fmt_ts(updated_at),
    }


def list_cloud_files(
    *,
    cid: str = "0",
    path: str = "",
    only_archives: bool = False,
    keep_dirs: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    """
    Browse 115 cloud directories via official OpenAPI (`open_115.get_file_list`) — zero Cookie calls.
    """
    if init.openapi_115 is None:
        raise RuntimeError("115 官方开放平台客户端尚未初始化，请先在首页完成 115 扫码授权")

    clean_limit = max(1, min(500, int(limit or 100)))
    clean_offset = max(0, int(offset or 0))
    clean_path = str(path or "").strip()
    resolved_cid = str(cid or "0").strip() or "0"
    parent_id = "0"
    resolved_path = clean_path or ("/" if resolved_cid == "0" else "")

    if clean_path and clean_path != "/":
        norm_p = "/" + clean_path.strip("/")
        folder_info = init.openapi_115.get_file_info(norm_p)
        if not isinstance(folder_info, dict) or not folder_info.get("file_id"):
            raise CloudExtractError(f"网盘目录不存在或无法访问：{norm_p}", code="path_not_found", status_code=404)
        resolved_cid = str(folder_info["file_id"])
        parent_id = str(folder_info.get("parent_id") or folder_info.get("pid") or "0")
        resolved_path = norm_p
    elif clean_path == "/":
        resolved_cid = "0"
        resolved_path = "/"
    elif resolved_cid != "0":
        try:
            info = init.openapi_115.get_file_info_by_id(resolved_cid)
            if isinstance(info, dict):
                parent_id = str(info.get("parent_id") or info.get("pid") or "0")
                if not resolved_path and info.get("file_name"):
                    resolved_path = str(info.get("file_name"))
        except RateLimitAPIError:
            raise
        except Exception:
            pass

    params = {
        "cid": resolved_cid,
        "limit": clean_limit,
        "offset": clean_offset,
        "show_dir": 1,
    }
    raw_list = init.openapi_115.get_file_list(params)
    if raw_list is None:
        raise RuntimeError("无法获取 115 网盘文件列表，请检查 115 官方授权状态")

    if isinstance(raw_list, dict):
        entries_raw = raw_list.get("data") or raw_list.get("list") or []
    elif isinstance(raw_list, list):
        entries_raw = raw_list
    else:
        entries_raw = []

    raw_dicts = [x for x in entries_raw if isinstance(x, dict)]
    sibling_names = [str(x.get("fn") or x.get("file_name") or x.get("n") or "") for x in raw_dicts]
    normalized = [_normalize_openapi_file_item(x, sibling_names) for x in raw_dicts]

    # Sort directories first, then archives, then by name
    normalized.sort(key=lambda item: (0 if item["is_dir"] else (1 if item["is_archive"] else 2), item["name"].lower()))

    if only_archives:
        if keep_dirs:
            filtered = [item for item in normalized if item["is_dir"] or item["is_archive"]]
        else:
            filtered = [item for item in normalized if item["is_archive"]]
    else:
        filtered = normalized

    dir_count = sum(1 for item in filtered if item["is_dir"])
    archive_count = sum(1 for item in filtered if item["is_archive"])
    extractable_count = sum(1 for item in filtered if item["extractable"])

    return {
        "ok": True,
        "cid": resolved_cid,
        "parent_id": parent_id,
        "path": resolved_path,
        "only_archives": bool(only_archives),
        "limit": clean_limit,
        "offset": clean_offset,
        "total_returned": len(filtered),
        "dir_count": dir_count,
        "archive_count": archive_count,
        "extractable_count": extractable_count,
        "has_more": len(raw_dicts) >= clean_limit,
        "items": filtered,
    }


# ── p115client Cloud Online Extraction (Preview-First + Global Lock) ─────────

def _require_extract_client() -> P115Client:
    cfg = get_cloud_extract_config()
    if not cfg.get("enabled", False):
        raise CloudExtractDisabledError()
    cookie_str = _load_active_cookie_str()
    return _build_p115_client(cookie_str)


def _check_and_stamp_cooldown() -> None:
    global _last_extract_op_mono
    cfg = get_cloud_extract_config()
    min_interval = max(1, int(cfg.get("min_interval_seconds") or DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL))
    now = time.monotonic()
    with _cooldown_lock:
        if _last_extract_op_mono > 0:
            elapsed = now - _last_extract_op_mono
            if elapsed < min_interval:
                raise ExtractCooldownError(min_interval - elapsed)
        _last_extract_op_mono = now


def _translate_upstream_error(resp: Any, *, default_msg: str) -> CloudExtractError:
    """Translate 115 p115client extract response errors into actionable Chinese domain errors."""
    msg = ""
    code_str = ""
    if isinstance(resp, dict):
        msg = str(resp.get("error") or resp.get("message") or resp.get("msg") or "").strip()
        code_str = str(resp.get("errno") or resp.get("code") or "").strip()
    else:
        msg = str(resp or "").strip()

    low = f"{code_str} {msg}".lower()

    if code_str in ("99", "990001", "40101012") or any(k in low for k in ("重新登录", "未登录", "cookie", "auth", "login")):
        return CookieExpiredError()
    if any(k in low for k in ("密码错误", "wrong password", "secret error", "解压密码", "密码不正确")) or code_str in ("50003", "50004"):
        return ExtractPasswordError("解压密码错误或需要密码，请核对后重新输入", code="wrong_password")
    if any(k in low for k in ("需要密码", "encrypted", "加密")):
        return ExtractPasswordError("该压缩包已加密，请输入解压密码", code="password_required")
    if any(k in low for k in ("分卷", "volume", "multi-volume")):
        return ExtractArchiveUnsupportedError("115 云端在线解压暂不支持分卷压缩包", code="split_archive_unsupported")
    if any(k in low for k in ("损坏", "corrupt", "damaged", "不支持", "not support", "格式错误")):
        return ExtractArchiveUnsupportedError(
            f"压缩包损坏或格式不受 115 云端解压支持：{redact_cookie_text(msg) or '请检查压缩包完整性'}",
            code="corrupted_or_unsupported",
        )
    if any(k in low for k in ("正在解压", "任务进行中", "busy", "concurrent")):
        return ExtractConflictError("115 云端当前有其他解压任务正在执行，请稍后再试")

    safe = redact_cookie_text(msg)
    return ExtractUpstreamError(
        f"{default_msg}：{safe}" if safe else default_msg,
        code=f"upstream_{code_str}" if code_str else "upstream_error",
        status_code=502,
    )


def _require_strict_upstream_state(resp: Any, *, default_msg: str) -> None:
    """
    严格校验上游 115 响应的 state 字段：
    - 仅接受真实布尔 True 或整数 1（type(val) is int and val == 1）；
    - 字符串 "false"/"0"/""、False、0 均视为上游失败；
    - 缺失 state、None 或非法类型一律视为上游响应格式异常（ExtractUpstreamError, 502），
      彻底杜绝 bool("false") == True 等 Python 假阳性！
    """
    if not isinstance(resp, dict):
        raise _translate_upstream_error(resp, default_msg=default_msg)
    if "state" not in resp or resp.get("state") is None:
        raise ExtractUpstreamError(
            f"{default_msg}（上游响应缺少 state 字段）",
            code="upstream_malformed",
            status_code=502,
        )
    raw_state = resp.get("state")
    if raw_state is True or (type(raw_state) is int and raw_state == 1):
        return
    if raw_state is False or (type(raw_state) is int and raw_state == 0):
        raise _translate_upstream_error(resp, default_msg=default_msg)
    if isinstance(raw_state, str) and raw_state.strip().lower() in ("false", "0", ""):
        raise _translate_upstream_error(resp, default_msg=default_msg)
    raise ExtractUpstreamError(
        f"{default_msg}（上游 state 字段格式非法: {redact_cookie_text(raw_state)!r}）",
        code="upstream_malformed",
        status_code=502,
    )


_STRICT_INT_RE = re.compile(r"^-?\d+$")
_VALID_UNZIP_STATUSES = frozenset({-1, 0, 1, 2, 3, 4})


def _parse_strict_unzip_status(raw_unzip: Any) -> int:
    """
    严格校验 115 云端解析响应的 unzip_status 原始类型与合法枚举集合：
    - 仅接受非 bool 的 int 或纯整数串 (^-?\\d+$)，拒绝 float（如 4.5）、bool 及任意非整数格式；
    - 必须在合法枚举集合 {-1, 0, 1, 2, 3, 4} 内；非法或未知枚举一律抛出 ExtractStatusUnavailableError。
    """
    if isinstance(raw_unzip, bool) or isinstance(raw_unzip, float):
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应 unzip_status 类型非法 ({redact_cookie_text(raw_unzip)!r})，状态暂不可用"
        )
    if type(raw_unzip) is int:
        val = raw_unzip
    elif isinstance(raw_unzip, str) and _STRICT_INT_RE.match(raw_unzip.strip()):
        val = int(raw_unzip.strip())
    else:
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应 unzip_status 格式非法 ({redact_cookie_text(raw_unzip)!r})，状态暂不可用"
        )
    if val not in _VALID_UNZIP_STATUSES:
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应 unzip_status 枚举未知 ({val})，状态暂不可用"
        )
    return val


_STRICT_DECIMAL_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


def _parse_strict_percent_decimal(raw_percent: Any, *, field_name: str = "percent") -> Optional[Decimal]:
    """
    使用严格正则 + Decimal 精确校验解压进度数值：
    - None 或空串返回 None（由调用方结合状态字段判定）；
    - 字符串在进入 Decimal(...) 之前必须严格匹配 ^[+-]?(?:\\d+(?:\\.\\d+)?|\\.\\d+)$
      （彻底拒绝 "1__00"、"1_00"、科学计数法等异常格式！）；
    - 非空值必须为有限数值且严格位于 [Decimal("0"), Decimal("100")] 闭区间内：
      * 拒绝 bool、NaN、Inf、sNaN、负数如 -1、越界值如 101 及高精度越界串 "100.000000000000001"！
    - 严禁先转为 float 或截断越界值！
    """
    if raw_percent is None or raw_percent == "":
        return None
    if isinstance(raw_percent, bool):
        raise ExtractStatusUnavailableError(
            f"115 云端响应 {field_name} 类型非法 ({raw_percent!r})，状态暂不可用"
        )
    if type(raw_percent) is int:
        dec = Decimal(raw_percent)
    elif isinstance(raw_percent, float):
        if not math.isfinite(raw_percent):
            raise ExtractStatusUnavailableError(
                f"115 云端响应 {field_name} 非有限数值 ({raw_percent!r})，状态暂不可用"
            )
        dec = Decimal(str(raw_percent))
    elif isinstance(raw_percent, str):
        s = raw_percent.strip()
        if not s:
            return None
        if not _STRICT_DECIMAL_STR_RE.match(s):
            raise ExtractStatusUnavailableError(
                f"115 云端响应 {field_name} 格式非法 ({redact_cookie_text(raw_percent)!r})，状态暂不可用"
            )
        try:
            dec = Decimal(s)
        except InvalidOperation:
            raise ExtractStatusUnavailableError(
                f"115 云端响应 {field_name} 格式非法 ({redact_cookie_text(raw_percent)!r})，状态暂不可用"
            ) from None
    else:
        raise ExtractStatusUnavailableError(
            f"115 云端响应 {field_name} 类型非法 ({type(raw_percent).__name__})，状态暂不可用"
        )
    if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端响应 {field_name} 越界或非有限数值 ({redact_cookie_text(raw_percent)!r})，状态暂不可用"
        )
    return dec


def _parse_strict_percent(raw_percent: Any, *, field_name: str = "percent") -> Optional[int]:
    """向后兼容封装：返回经 Decimal 精确校验后的整数百分比（[0, 100]），非法/越界抛 ExtractStatusUnavailableError。"""
    dec = _parse_strict_percent_decimal(raw_percent, field_name=field_name)
    return int(dec) if dec is not None else None


def _validate_all_present_percents_decimal(candidates: Sequence[Tuple[str, Any]]) -> Optional[Decimal]:
    """
    严格校验响应中所有同时存在的进度别名字段（含嵌套与外层）并返回精确 Decimal：
    - 每一个非空字段都必须独立通过严格正则 + Decimal [0, 100] 校验；
    - 若多个字段同时存在且数值不一致，立即抛出 ExtractStatusUnavailableError (503) 保留运行态与并发锁！
    """
    seen_values: List[Tuple[str, Decimal]] = []
    for field_name, raw_val in candidates:
        dec = _parse_strict_percent_decimal(raw_val, field_name=field_name)
        if dec is not None:
            seen_values.append((field_name, dec))
    if not seen_values:
        return None
    first_name, first_dec = seen_values[0]
    for other_name, other_dec in seen_values[1:]:
        if other_dec != first_dec:
            raise ExtractStatusUnavailableError(
                f"115 云端响应进度字段互相冲突 ({first_name}={first_dec}, {other_name}={other_dec})，状态暂不可用"
            )
    return first_dec


def _validate_all_present_percents(candidates: Sequence[Tuple[str, Any]]) -> Optional[int]:
    dec = _validate_all_present_percents_decimal(candidates)
    return int(dec) if dec is not None else None


def _validate_all_present_unzip_statuses(candidates: Sequence[Tuple[str, Any]]) -> Optional[int]:
    """校验响应中所有同时存在的 unzip_status 别名（嵌套与外层）；任一非法或互相冲突立即抛 503。"""
    seen: List[Tuple[str, int]] = []
    for field_name, raw_val in candidates:
        if raw_val is None or raw_val == "":
            continue
        parsed = _parse_strict_unzip_status(raw_val)
        seen.append((field_name, parsed))
    if not seen:
        return None
    first_name, first_val = seen[0]
    for other_name, other_val in seen[1:]:
        if other_val != first_val:
            raise ExtractStatusUnavailableError(
                f"115 云端解析响应 unzip_status 互相冲突 ({first_name}={first_val}, {other_name}={other_val})，状态暂不可用"
            )
    return first_val


def _normalize_push_status(pick_code: str, resp: Any) -> Dict[str, Any]:
    _require_strict_upstream_state(resp, default_msg="云端解析压缩包失败")

    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    ext_st = data.get("extract_status") if isinstance(data.get("extract_status"), dict) else {}

    # 1. 校验所有同时存在的进度别名（嵌套与外层），保留精确 Decimal 以供状态交叉一致性校验！
    parsed_dec = _validate_all_present_percents_decimal([
        ("extract_status.progress", ext_st.get("progress")),
        ("extract_status.percent", ext_st.get("percent")),
        ("data.percent", data.get("percent")),
        ("data.progress", data.get("progress")),
    ])
    parsed_percent = int(parsed_dec) if parsed_dec is not None else None

    # 2. 严格校验所有同时存在的 unzip_status 别名（绝不回退读取通用 data.status）
    unzip_status = _validate_all_present_unzip_statuses([
        ("extract_status.unzip_status", ext_st.get("unzip_status")),
        ("data.unzip_status", data.get("unzip_status")),
    ])

    err_text = str(resp.get("error") or resp.get("message") or data.get("error") or "").strip()

    # 严禁将缺失的 unzip_status 默认为 4 (ready/100%)！
    if unzip_status is None:
        return {
            "ok": True,
            "pick_code": pick_code,
            "status": "running",
            "ready": False,
            "need_secret": False,
            "unzip_status": None,
            "percent": parsed_percent if parsed_percent is not None else 0,
            "message": "云端已受理，等待上游返回解析进度...",
        }

    # 3. 强制状态与进度交叉一致性校验：
    #    - unzip_status == 4 (ready) 却 percent != 100（如 6）-> 抛 503，严禁伪造 ready=True / 100%！
    #    - unzip_status in (0, 1) (解析中) 或 3/<0 (失败) 却 percent == 100 -> 冲突抛 503！
    if unzip_status == 4 and parsed_dec is not None and parsed_dec != Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应状态与进度冲突 (unzip_status=4, percent={parsed_dec})，状态暂不可用"
        )
    if unzip_status in (0, 1) and parsed_dec is not None and parsed_dec >= Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应状态与进度冲突 (unzip_status={unzip_status}, percent={parsed_dec})，状态暂不可用"
        )
    if (unzip_status == 3 or unzip_status < 0) and parsed_dec is not None and parsed_dec >= Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解析响应状态与进度冲突 (unzip_status={unzip_status}, percent={parsed_dec})，状态暂不可用"
        )

    percent = parsed_percent if parsed_percent is not None else (100 if unzip_status == 4 else 0)

    # 115 push_extract unzip_status conventions:
    # 0/1 = parsing in progress, 2 = need secret / wrong secret, 3 = failed/corrupted, 4 = ready for listing/extract
    if unzip_status == 4:
        return {
            "ok": True,
            "pick_code": pick_code,
            "status": "ready",
            "ready": True,
            "need_secret": False,
            "unzip_status": unzip_status,
            "percent": 100,
            "message": "云端解析完成，可预览包内文件目录",
        }
    if unzip_status == 2 or any(k in err_text for k in ("密码", "secret")):
        return {
            "ok": False,
            "pick_code": pick_code,
            "status": "need_password",
            "ready": False,
            "need_secret": True,
            "unzip_status": unzip_status,
            "percent": percent,
            "message": "压缩包已加密或密码错误，请提供正确的解压密码",
        }
    if unzip_status == 3 or unzip_status < 0:
        return {
            "ok": False,
            "pick_code": pick_code,
            "status": "failed",
            "ready": False,
            "need_secret": False,
            "unzip_status": unzip_status,
            "percent": percent,
            "message": redact_cookie_text(err_text) or "压缩包损坏或不受 115 云端解压支持",
        }
    return {
        "ok": True,
        "pick_code": pick_code,
        "status": "running",
        "ready": False,
        "need_secret": False,
        "unzip_status": unzip_status,
        "percent": percent,
        "message": f"正在云端解析压缩包目录结构（{percent}%）...",
    }


def push_extract(
    pick_code: str,
    *,
    secret: str = "",
    archive_name: str = "",
    size: int = 0,
) -> Dict[str, Any]:
    """Step 1: Push archive to 115 cloud server for index parsing (supports optional password `secret`)."""
    pc = str(pick_code or "").strip()
    if not pc:
        raise ValueError("pick_code 不能为空")

    # 独立校验单文件体积上限：即便调用方省略 archive_name 也必须拦截超过 20GB 的文件
    try:
        parsed_size = int(size or 0)
    except (TypeError, ValueError):
        parsed_size = 0
    if parsed_size > MAX_CLOUD_EXTRACT_SIZE_BYTES:
        raise ExtractArchiveUnsupportedError(
            f"文件大小 {format_bytes(parsed_size)} 超过 115 云端在线解压 20GB 单文件上限",
            code="archive_too_large",
        )

    if archive_name:
        cls = classify_cloud_archive(archive_name, is_dir=False, size=parsed_size, pick_code=pc)
        if not cls["extractable"]:
            raise ExtractArchiveUnsupportedError(
                cls["extract_block_reason"] or "该文件不支持 115 云端在线解压",
                code="split_archive_unsupported" if cls["is_split_archive"] else "archive_unsupported",
            )

    client = _require_extract_client()
    _check_and_stamp_cooldown()

    payload: Dict[str, Any] = {"pick_code": pc}
    if secret:
        payload["secret"] = str(secret)

    try:
        resp = client.extract_push(payload)
    except CloudExtractError:
        raise
    except Exception as e:
        raise _translate_upstream_error(str(e), default_msg="发起云端解析失败")

    return _normalize_push_status(pc, resp)


def get_push_progress(pick_code: str) -> Dict[str, Any]:
    """Poll Step 1 cloud parsing progress until `ready == True`."""
    pc = str(pick_code or "").strip()
    if not pc:
        raise ValueError("pick_code 不能为空")
    client = _require_extract_client()
    try:
        resp = client.extract_push_progress(pc)
    except CloudExtractError:
        raise
    except Exception as e:
        raise _translate_upstream_error(str(e), default_msg="查询云端解析进度失败")
    return _normalize_push_status(pc, resp)


def list_archive_entries(
    pick_code: str,
    *,
    path: str = "",
    next_marker: str = "",
    page_count: int = 200,
) -> Dict[str, Any]:
    """Step 2: Preview file/directory tree inside a pushed cloud archive."""
    pc = str(pick_code or "").strip()
    if not pc:
        raise ValueError("pick_code 不能为空")
    clean_path = str(path or "").strip().strip("/")
    clean_count = max(1, min(999, int(page_count or 200)))

    client = _require_extract_client()
    try:
        resp = client.extract_list(
            pc,
            path=clean_path,
            next_marker=str(next_marker or ""),
            page_count=clean_count,
        )
    except CloudExtractError:
        raise
    except Exception as e:
        raise _translate_upstream_error(str(e), default_msg="获取压缩包目录清单失败")

    _require_strict_upstream_state(
        resp,
        default_msg="获取压缩包目录清单失败（请先完成云端解析预检）",
    )

    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    raw_items = data.get("list") or []
    entries: List[Dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("file_name") or raw.get("name") or "").strip()
        if not name:
            continue
        # p115client: file_category == 0 means directory, non-zero (1) means file
        fc = raw.get("file_category")
        is_dir = (int(fc) == 0) if fc is not None else bool(raw.get("is_dir"))
        try:
            size = int(raw.get("size") or raw.get("file_size") or 0)
        except (TypeError, ValueError):
            size = 0
        rel_path = f"{clean_path}/{name}" if clean_path else name
        entries.append({
            "name": name,
            "path": rel_path,
            "is_dir": is_dir,
            "size": 0 if is_dir else size,
            "size_text": "-" if is_dir else format_bytes(size),
            "updated_at": raw.get("time") or raw.get("updated_at"),
        })

    entries.sort(key=lambda e: (0 if e["is_dir"] else 1, e["name"].lower()))
    out_marker = str(data.get("next_marker") or "")
    dir_count = sum(1 for e in entries if e["is_dir"])
    file_count = len(entries) - dir_count

    return {
        "ok": True,
        "pick_code": pc,
        "path": clean_path,
        "next_marker": out_marker,
        "has_more": bool(out_marker),
        "total_returned": len(entries),
        "dir_count": dir_count,
        "file_count": file_count,
        "entries": entries,
    }


def _resolve_target_pid_via_openapi(to_pid: str = "", to_path: str = "") -> Tuple[str, str]:
    """
    Resolve target directory `(to_pid, display_path)`.
    When `to_path` is provided and does not exist yet, auto-create it recursively via official OpenAPI.
    """
    pid_clean = str(to_pid or "").strip()
    path_clean = str(to_path or "").strip()

    if path_clean:
        if path_clean == "/":
            return "0", "/"
        norm_path = "/" + path_clean.strip("/")
        if init.openapi_115 is None:
            raise RuntimeError("115 官方开放平台客户端尚未初始化，无法解析或自动创建目标目录")
        info = init.openapi_115.get_file_info(norm_path)
        if not isinstance(info, dict) or not info.get("file_id"):
            # Auto-create missing destination folder recursively via official OpenAPI
            init.openapi_115.create_dir_recursive(norm_path)
            info = init.openapi_115.get_file_info(norm_path)
            if not isinstance(info, dict) or not info.get("file_id"):
                raise CloudExtractError(
                    f"自动创建目标目录失败：{norm_path}",
                    code="target_dir_create_failed",
                    status_code=502,
                )
        return str(info["file_id"]), norm_path

    if pid_clean:
        if pid_clean == "0":
            return "0", "/"
        return pid_clean, f"目录 ID: {pid_clean}"

    raise ValueError("请指定目标目录路径（to_path）或目标目录 ID（to_pid）")


_PROGRESS_FAILED_STATUSES = frozenset({"-1", "3", "failed", "error"})
_PROGRESS_DONE_STATUSES = frozenset({"2", "done", "completed", "success"})
_PROGRESS_RUNNING_STATUSES = frozenset({"0", "1", "pending", "running", "processing", "extracting", "in_progress"})


def _parse_single_progress_status_alias(raw_status: Any, *, field_name: str) -> str:
    if raw_status is None or raw_status == "":
        return ""
    if isinstance(raw_status, (bool, float)):
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应 {field_name} 类型非法 ({redact_cookie_text(raw_status)!r})，状态暂不可用"
        )
    if type(raw_status) is int:
        status_norm = str(raw_status)
    elif isinstance(raw_status, str):
        status_norm = raw_status.strip().lower()
    else:
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应 {field_name} 类型非法 ({type(raw_status).__name__})，状态暂不可用"
        )
    if status_norm not in (_PROGRESS_FAILED_STATUSES | _PROGRESS_DONE_STATUSES | _PROGRESS_RUNNING_STATUSES):
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应 {field_name} 包含未知状态枚举 ({redact_cookie_text(raw_status)!r})，状态暂不可用"
        )
    return status_norm


def _status_bucket(status_norm: str) -> str:
    if status_norm in _PROGRESS_FAILED_STATUSES:
        return "failed"
    if status_norm in _PROGRESS_DONE_STATUSES:
        return "completed"
    if status_norm in _PROGRESS_RUNNING_STATUSES:
        return "running"
    return ""


def _normalize_extract_progress(extract_id: str, resp: Any) -> Dict[str, Any]:
    _require_strict_upstream_state(resp, default_msg="查询解压进度失败")

    data = resp.get("data")
    if not isinstance(data, dict) or not data:
        raise ExtractStatusUnavailableError(
            "115 云端解压进度响应缺少可识别的数据字段（状态暂不可用），请稍后重试"
        )

    ext_st = data.get("extract_status") if isinstance(data.get("extract_status"), dict) else {}

    # 校验所有同时存在的进度别名（外层与嵌套），保留精确 Decimal 以供状态交叉一致性校验！
    parsed_dec = _validate_all_present_percents_decimal([
        ("data.percent", data.get("percent")),
        ("data.progress", data.get("progress")),
        ("extract_status.percent", ext_st.get("percent")),
        ("extract_status.progress", ext_st.get("progress")),
    ])
    has_valid_percent = parsed_dec is not None
    percent = int(parsed_dec) if parsed_dec is not None else 0

    # 校验所有同时存在的状态别名（外层与嵌套），任一非法或语义桶冲突一律抛 503！
    seen_statuses: List[Tuple[str, str]] = []
    for fname, raw_st in (
        ("data.status", data.get("status")),
        ("extract_status.status", ext_st.get("status")),
    ):
        st_norm = _parse_single_progress_status_alias(raw_st, field_name=fname)
        if st_norm:
            seen_statuses.append((fname, st_norm))
    status_norm = ""
    if seen_statuses:
        first_fname, first_st = seen_statuses[0]
        first_bucket = _status_bucket(first_st)
        for other_fname, other_st in seen_statuses[1:]:
            if _status_bucket(other_st) != first_bucket:
                raise ExtractStatusUnavailableError(
                    f"115 云端解压进度响应状态字段互相冲突 ({first_fname}={first_st}, {other_fname}={other_st})，状态暂不可用"
                )
        status_norm = first_st
    has_known_status = bool(status_norm)

    # 关键护栏：进度查询返回 state=True 但 data 中既无合法数字进度也无可识别状态（如 data={}）时，
    # 严禁伪造 running=0%（否则会导致 start_extract 误报 409 extract_in_progress）！必须抛出 503 状态不可用！
    if not has_valid_percent and not has_known_status:
        raise ExtractStatusUnavailableError(
            "115 云端解压进度响应不含可识别的状态或进度百分比（状态暂不可用），请稍后重试"
        )

    # 强制状态与进度交叉一致性校验：
    # - running (0/1/pending/running/...) 却 percent == 100 -> 冲突抛 503（严禁提前完成或解锁）；
    # - completed (2/done/completed/success) 却 percent != 100（如 14 或 99.9）-> 冲突抛 503（严禁伪造 100% 完成）；
    # - failed (-1/3/failed/error) 却 percent == 100 -> 冲突抛 503！
    if status_norm in _PROGRESS_RUNNING_STATUSES and parsed_dec is not None and parsed_dec >= Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应状态与进度冲突 (status={status_norm!r}, percent={parsed_dec})，状态暂不可用"
        )
    if status_norm in _PROGRESS_DONE_STATUSES and parsed_dec is not None and parsed_dec != Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应状态与进度冲突 (status={status_norm!r}, percent={parsed_dec})，状态暂不可用"
        )
    if status_norm in _PROGRESS_FAILED_STATUSES and parsed_dec is not None and parsed_dec >= Decimal("100"):
        raise ExtractStatusUnavailableError(
            f"115 云端解压进度响应状态与进度冲突 (status={status_norm!r}, percent={parsed_dec})，状态暂不可用"
        )

    err_msg = str(data.get("error") or data.get("msg") or "").strip()

    if status_norm in _PROGRESS_FAILED_STATUSES:
        status = "failed"
        message = redact_cookie_text(err_msg) or "云端解压执行失败"
    elif (has_valid_percent and parsed_dec == Decimal("100")) or (status_norm in _PROGRESS_DONE_STATUSES):
        status = "completed"
        percent = 100
        message = "云端解压已完成！"
    else:
        status = "running"
        message = f"正在云端解压（{percent}%）..."

    return {
        "ok": status != "failed",
        "extract_id": str(extract_id),
        "status": status,
        "percent": percent,
        "extracted_count": int(data.get("extracted_count") or data.get("complete_count") or 0),
        "total_count": int(data.get("total_count") or data.get("file_count") or 0),
        "message": message,
    }


def _refresh_active_task_unlocked(
    client: Optional[P115Client] = None,
    *,
    raise_on_error: bool = False,
) -> Optional[Dict[str, Any]]:
    global _active_extract
    with _extract_lock:
        current = copy.deepcopy(_active_extract)
    if not current:
        return None
    if current.get("status") not in ("pending", "running"):
        return current

    # Safety timeout auto-release if task has been running abnormally long
    now_ts = int(time.time())
    if (now_ts - int(current.get("started_at") or now_ts)) > _ACTIVE_EXTRACT_STALE_SECONDS:
        with _extract_lock:
            if _active_extract and _active_extract.get("extract_id") == current["extract_id"]:
                _active_extract["status"] = "failed"
                _active_extract["message"] = "解压任务跟踪超时，已自动释放并发锁"
                _active_extract["finished_at"] = now_ts
                _active_extract["updated_at"] = now_ts
                return copy.deepcopy(_active_extract)

    try:
        c = client or _require_extract_client()
        resp = c.extract_progress(current["extract_id"])
        prog = _normalize_extract_progress(current["extract_id"], resp)
        with _extract_lock:
            if _active_extract and _active_extract.get("extract_id") == current["extract_id"]:
                _active_extract["status"] = prog["status"]
                _active_extract["percent"] = prog["percent"]
                _active_extract["message"] = prog["message"]
                _active_extract["updated_at"] = now_ts
                _active_extract.pop("refresh_error", None)
                _active_extract.pop("refresh_error_code", None)
                if prog["status"] in ("completed", "failed"):
                    _active_extract["finished_at"] = now_ts
                return copy.deepcopy(_active_extract)
    except (CookieExpiredError, CloudExtractDisabledError, CookieNotConfiguredError, RateLimitAPIError) as auth_err:
        if raise_on_error:
            raise
        current["refresh_error"] = str(auth_err)
        current["refresh_error_code"] = getattr(auth_err, "code", "auth_error")
        return current
    except ExtractStatusUnavailableError as unavail_err:
        if raise_on_error:
            raise ExtractStatusUnavailableError(
                f"无法向 115 核实已有解压任务（{current.get('archive_name') or current.get('extract_id')}）的最新状态"
                f"（{redact_cookie_text(unavail_err.message)}），暂保留防并发保护，请稍后重试",
                active_task=current,
            ) from None
        current["refresh_error"] = redact_cookie_text(unavail_err.message)
        current["refresh_error_code"] = "extract_status_unavailable"
        return current
    except Exception as err:
        translated = err if isinstance(err, CloudExtractError) else _translate_upstream_error(
            str(err), default_msg="查询已有云端解压任务进度失败"
        )
        if isinstance(translated, CookieExpiredError):
            if raise_on_error:
                raise translated
            current["refresh_error"] = str(translated)
            current["refresh_error_code"] = translated.code
            return current
        if raise_on_error:
            raise ExtractStatusUnavailableError(
                f"无法向 115 核实已有解压任务（{current.get('archive_name') or current.get('extract_id')}）的最新状态"
                f"（上游暂时不可达：{redact_cookie_text(translated.message)}），暂保留防并发保护，请稍后重试",
                active_task=current,
            ) from None
        current["refresh_error"] = redact_cookie_text(translated.message)
        current["refresh_error_code"] = "extract_status_unavailable"
        return current
    return current


def start_extract(
    pick_code: str,
    *,
    to_pid: str = "",
    to_path: str = "",
    files: Optional[Sequence[str]] = None,
    dirs: Optional[Sequence[str]] = None,
    dirname: str = "",
    archive_name: str = "",
    source: str = "Web",
) -> Dict[str, Any]:
    """
    Step 3: Execute cloud extraction into destination folder (`to_pid` or `to_path`).
    Strictly enforces global single-task concurrency lock + minimum cooldown + audit log.
    """
    global _active_extract

    pc = str(pick_code or "").strip()
    if not pc:
        raise ValueError("pick_code 不能为空")

    client = _require_extract_client()

    # Check global single-task concurrency lock:
    # Refresh upstream with raise_on_error=True so CookieExpiredError / network errors are NEVER disguised as ExtractConflictError
    with _extract_lock:
        existing = copy.deepcopy(_active_extract)
    if existing and existing.get("status") in ("pending", "running"):
        refreshed = _refresh_active_task_unlocked(client=client, raise_on_error=True)
        if refreshed and refreshed.get("status") in ("pending", "running"):
            raise ExtractConflictError(
                f"已有云端解压任务正在执行（{refreshed.get('archive_name') or refreshed.get('extract_id')}，"
                f"进度 {refreshed.get('percent', 0)}%），115 云端不支持并发解压，请等待完成",
                active_task=refreshed,
            )

    _check_and_stamp_cooldown()

    # Resolve target PID (auto-creating missing folder via official OpenAPI)
    resolved_pid, target_display = _resolve_target_pid_via_openapi(to_pid=to_pid, to_path=to_path)

    # Atomically claim active slot before upstream call so simultaneous callers cannot race past lock
    now_ts = int(time.time())
    placeholder_id = f"pending_{uuid.uuid4().hex[:10]}"
    with _extract_lock:
        if _active_extract and _active_extract.get("status") in ("pending", "running"):
            raise ExtractConflictError(
                "已有云端解压任务正在执行，115 云端不支持并发解压，请稍后重试",
                active_task=copy.deepcopy(_active_extract),
            )
        _active_extract = {
            "extract_id": placeholder_id,
            "pick_code": pc,
            "archive_name": str(archive_name or pc),
            "to_pid": resolved_pid,
            "target_path": target_display,
            "status": "pending",
            "percent": 0,
            "message": "正在提交云端解压任务...",
            "source": source,
            "started_at": now_ts,
            "updated_at": now_ts,
            "finished_at": None,
        }

    try:
        clean_files = [str(f).strip() for f in (files or []) if str(f).strip()]
        clean_dirs = [str(d).strip() for d in (dirs or []) if str(d).strip()]
        resp = client.extract_file(
            pc,
            files=clean_files,
            dirs=clean_dirs,
            dirname=str(dirname or "").strip("/"),
            to_pid=resolved_pid,
        )
        _require_strict_upstream_state(resp, default_msg="提交云端解压任务失败")

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        extract_id = str(data.get("extract_id") or data.get("id") or "").strip()
        if not extract_id:
            raise CloudExtractError("115 云端未返回有效的 extract_id", code="missing_extract_id", status_code=502)

        done_ts = int(time.time())
        task_record = {
            "extract_id": extract_id,
            "pick_code": pc,
            "archive_name": str(archive_name or pc),
            "to_pid": resolved_pid,
            "target_path": target_display,
            "status": "running",
            "percent": 0,
            "message": "已提交云端解压任务，正在解压...",
            "source": source,
            "started_at": now_ts,
            "started_text": _fmt_ts(now_ts),
            "updated_at": done_ts,
            "updated_text": _fmt_ts(done_ts),
            "finished_at": None,
        }
        with _extract_lock:
            _active_extract = copy.deepcopy(task_record)

        scope_hint = (
            f"指定 {len(clean_files)} 个文件/{len(clean_dirs)} 个目录"
            if (clean_files or clean_dirs)
            else "全部文件"
        )
        record_operation(
            source,
            "发起 115 云端解压",
            f"{task_record['archive_name']}（{scope_hint}）→ {target_display}",
            detail=f"extract_id={extract_id}",
            status="ok",
        )
        return {
            "ok": True,
            **task_record,
        }
    except Exception as e:
        with _extract_lock:
            if _active_extract and _active_extract.get("extract_id") == placeholder_id:
                _active_extract = None
        if isinstance(e, CloudExtractError):
            raise
        raise _translate_upstream_error(str(e), default_msg="提交云端解压任务失败")


def get_extract_progress(extract_id: str) -> Dict[str, Any]:
    """Poll active extraction progress and automatically release concurrency lock on completion/failure."""
    eid = str(extract_id or "").strip()
    if not eid:
        raise ValueError("extract_id 不能为空")

    client = _require_extract_client()
    try:
        resp = client.extract_progress(eid)
    except CloudExtractError:
        raise
    except Exception as e:
        raise _translate_upstream_error(str(e), default_msg="查询解压进度失败")

    prog = _normalize_extract_progress(eid, resp)
    now_ts = int(time.time())

    prev_status = None
    active_snapshot = None
    with _extract_lock:
        if _active_extract and _active_extract.get("extract_id") == eid:
            prev_status = _active_extract.get("status")
            _active_extract["status"] = prog["status"]
            _active_extract["percent"] = prog["percent"]
            _active_extract["message"] = prog["message"]
            _active_extract["updated_at"] = now_ts
            _active_extract["updated_text"] = _fmt_ts(now_ts)
            if prog["status"] in ("completed", "failed"):
                _active_extract["finished_at"] = now_ts
            active_snapshot = copy.deepcopy(_active_extract)

    if active_snapshot and prev_status in ("pending", "running") and prog["status"] in ("completed", "failed"):
        record_operation(
            active_snapshot.get("source") or "System",
            "115 云端解压完成" if prog["status"] == "completed" else "115 云端解压失败",
            f"{active_snapshot.get('archive_name')} → {active_snapshot.get('target_path')}：{prog['message']}",
            detail=f"extract_id={eid}",
            status="ok" if prog["status"] == "completed" else "error",
        )

    return {
        **prog,
        "active": active_snapshot,
    }


def get_active_extract(*, refresh: bool = False) -> Dict[str, Any]:
    """Return current running or most recent extraction task state."""
    with _extract_lock:
        current = copy.deepcopy(_active_extract)

    if current and refresh and current.get("status") in ("pending", "running"):
        current = _refresh_active_task_unlocked()

    has_active = bool(current and current.get("status") in ("pending", "running"))
    return {
        "has_active": has_active,
        "task": current,
    }
