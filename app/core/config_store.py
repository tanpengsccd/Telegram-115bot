# -*- coding: utf-8 -*-
"""
Versioned, atomic single-file configuration carrier (`config/config.yaml`).

Design goals:
- Zero-config first boot: app starts cleanly even when `config.yaml` does not exist yet.
- Hot-backup safe: every write uses temp-file + fsync + os.replace() in the same directory.
- Single portable user-data carrier: carries `config_version` and `db_schema_version` so
  exporting/importing `config.yaml` or backing up `config/` externally always restores cleanly.
"""

import base64
from collections import Counter
from contextlib import contextmanager
import copy
import hmac
import os
import re
import secrets
import shutil
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

import yaml

import init

CONFIG_VERSION = 2
DB_SCHEMA_VERSION = 2
LEGACY_DB_SYNC_DONE_KEY = "legacy_db_settings_migrated_v2"

_config_lock = threading.RLock()
_thread_flock_state = threading.local()
_last_loaded_config_version: int = 0


@contextmanager
def config_file_lock(config_file: Optional[str] = None):
    """
    进程内可重入 RLock + 跨进程 fcntl.flock 文件锁（<config_file>.lock，权限 0600）。
    同线程嵌套重入时不重复打开 fd / flock，避免 POSIX 跨 fd 自死锁。
    """
    path = os.path.abspath(config_file or getattr(init, "CONFIG_FILE", "config/config.yaml"))
    lock_path = f"{path}.lock"
    with _config_lock:
        depths = getattr(_thread_flock_state, "depths", None)
        if depths is None:
            depths = {}
            _thread_flock_state.depths = depths

        cur_depth = depths.get(lock_path, 0)
        if cur_depth > 0:
            depths[lock_path] = cur_depth + 1
            try:
                yield lock_path
            finally:
                depths[lock_path] -= 1
                if depths[lock_path] <= 0:
                    depths.pop(lock_path, None)
            return

        parent = os.path.dirname(lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if hasattr(os, "fchmod"):
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            depths[lock_path] = 1
            try:
                yield lock_path
            finally:
                depths[lock_path] -= 1
                if depths[lock_path] <= 0:
                    depths.pop(lock_path, None)
                if fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def get_last_loaded_config_version() -> int:
    """Return the pre-migration `config_version` observed on the last disk load/save."""
    with _config_lock:
        return int(_last_loaded_config_version)


def mark_legacy_db_settings_migrated() -> None:
    """Stamp one-time migration marker in SQLite so legacy db.db never overwrites v2 config.yaml."""
    try:
        from app.utils.bot_settings import set_setting
        set_setting(LEGACY_DB_SYNC_DONE_KEY, "1")
    except Exception:
        pass

_PLACEHOLDER_VALUES = {
    "",
    "your_bot_token",
    "your_user_id",
    "your_bot_name",
    "@your_bot_name",
    "your_tg_api_id",
    "your_tg_api_hash",
    "your_115_app_id",
    "your_access_token",
    "your_refresh_token",
    "your_emby_server",
    "http://your_emby_server:8096",
    "your_api_key",
    "your_web_password",
    "change_me_password",
    "changeme",
    "your_web_api_key",
    "change_me_api_key",
}


DEFAULT_CONFIG: Dict = {
    "config_version": CONFIG_VERSION,
    "db_schema_version": DB_SCHEMA_VERSION,
    "log_level": "info",
    "tg_enabled": True,
    "bot_token": "",
    "allowed_user": [],
    "bot_name": "",
    "tg_api_id": "",
    "tg_api_hash": "",
    "115_app_id": "",
    "access_token": "",
    "refresh_token": "",
    "clean_policy": {
        "switch": "on",
        "less_than": "100M",
    },
    "msgs_merge_interval": 3000,
    "default_save_path": "",
    "category_folder": [],
    "create_strm": False,
    "mount_root": "/CloudNAS/115",
    "strm_root": "/media/115",
    "emby_server": "",
    "api_key": "",
    "retry_max_wait_hours": 24,
    "auto_retry_enabled": False,
    "retry_budget_per_round": 20,
    "retry_budget_daily": 100,
    "retry_quota_reserve": 50,
    "retry_backlog_strategy": "newest_first",
    "panel_refresh_debounce_sec": 3,
    "file_confirm_auto_timeout_sec": 30,
    "web": {
        "enabled": True,
        "host": "0.0.0.0",
        "port": 8115,
        "docs_enabled": False,
        "username": "admin",
        "password": "",
        "password_hash": "",
        "session_secret": "",
        "api_key": "",
        "notify_tg_on_web_download": True,
        "initialized": False,
        "active_theme": "obsidian-prism",
        "theme_mode": "system",
        "theme_store_url": "",
        "theme_options": {},
    },
    "mcp": {
        "enabled": True,
        "mode": "read_only",
        "allow_destructive": False,
        "mask_sensitive": False,
        "token": "",
    },
    "cloud_extract": {
        "enabled": False,
        "qr_app": "alipaymini",
        "min_interval_seconds": 3,
    },
}

VALID_LOG_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "critical"})
VALID_MCP_MODES = ("read_only", "full")
VALID_THEME_MODES = ("system", "dark", "light")
VALID_CLOUD_EXTRACT_QR_APPS = ("alipaymini", "wechatmini", "tv", "qandroid", "web")
VALID_RETRY_BACKLOG_STRATEGIES = ("newest_first", "oldest_first", "recent_only_7d")
_FORBIDDEN_CLOUD_EXTRACT_KEYS = frozenset({
    "cookie",
    "cookies",
    "raw_cookie",
    "cookie_str",
    "uid",
    "cid",
    "seid",
    "kid",
    "secret",
})
_EXPORT_TOP_WHITELIST = frozenset({
    "config_version",
    "db_schema_version",
    "log_level",
    "tg_enabled",
    "allowed_user",
    "bot_name",
    "tg_api_id",
    "115_app_id",
    "clean_policy",
    "msgs_merge_interval",
    "default_save_path",
    "category_folder",
    "create_strm",
    "mount_root",
    "strm_root",
    "emby_server",
    "retry_max_wait_hours",
    "auto_retry_enabled",
    "retry_budget_per_round",
    "retry_budget_daily",
    "retry_quota_reserve",
    "retry_backlog_strategy",
    "panel_refresh_debounce_sec",
    "file_confirm_auto_timeout_sec",
    "web",
    "mcp",
    "cloud_extract",
})
_EXPORT_WEB_WHITELIST = frozenset({
    "enabled",
    "host",
    "port",
    "docs_enabled",
    "username",
    "notify_tg_on_web_download",
    "initialized",
    "active_theme",
    "theme_mode",
    "theme_store_url",
    "cors_origins",
})
_EXPORT_MCP_WHITELIST = frozenset({
    "enabled",
    "mode",
    "allow_destructive",
    "mask_sensitive",
})
_EXPORT_CLOUD_EXTRACT_WHITELIST = frozenset({
    "enabled",
    "qr_app",
    "min_interval_seconds",
})
# Safe non-sensitive URL query parameter whitelist preserved on default export; all other query params are stripped!
_SAFE_EXPORT_URL_QUERY_KEYS = frozenset({
    "v",
    "version",
    "lang",
    "locale",
    "format",
    "branch",
    "ref",
    "channel",
})
_SENSITIVE_QUERY_KEYS_NORM = frozenset({
    "token",
    "apikey",
    "key",
    "secret",
    "passkey",
    "auth",
    "authorization",
    "sig",
    "signature",
    "password",
    "passwd",
    "pwd",
    "cookie",
    "session",
    "accesstoken",
    "refreshtoken",
    "xembytoken",
    "xapikey",
})
_SENSITIVE_NESTED_KEY_TOKENS_NORM = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "cookie",
    "authorization",
    "privatekey",
    "accesskey",
    "passkey",
    "credential",
    "bearer",
    "session",
    "signature",
    "xapikey",
    "xembytoken",
)
_SENSITIVE_EXACT_KEYS_NORM = frozenset({
    "key",
    "pass",
    "pwd",
    "sig",
    "auth",
    "seid",
    "kid",
    "uid",
    "cid",
})
# Strict allowlist of non-sensitive fields exported for dict-typed `proxy` configs (R5 P0-03)
_EXPORT_PROXY_DICT_WHITELIST = frozenset({
    "enabled",
    "type",
    "scheme",
    "protocol",
    "host",
    "hostname",
    "port",
    "rdns",
    "http",
    "https",
    "all",
    "socks",
    "socks5",
    "url",
    "urls",
    "server",
    "servers",
    "proxies",
    "no_proxy",
    "bypass",
})
_EXPORT_PROXY_URL_SUBKEYS = frozenset({
    "http",
    "https",
    "all",
    "socks",
    "socks5",
    "url",
    "urls",
    "server",
    "servers",
    "proxies",
})
_REDACTED_EXPORT_TOP_KEYS = frozenset({
    "bot_token",
    "tg_api_hash",
    "access_token",
    "refresh_token",
    "expires_at",
    "api_key",
    "p115",
    "proxy_username",
    "proxy_password",
    "proxy_auth",
})
_REDACTED_EXPORT_WEB_KEYS = frozenset({
    "password",
    "password_hash",
    "session_secret",
    "api_key",
})
_REDACTED_EXPORT_MCP_KEYS = frozenset({
    "token",
})
_PROXY_URL_KEYS = frozenset({
    "proxy",
    "tg_proxy",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "socks_proxy",
    "proxy_url",
})


def build_default_config() -> Dict:
    """Return a clean v2 default configuration dictionary."""
    return copy.deepcopy(DEFAULT_CONFIG)


def _coerce_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def is_placeholder_value(value) -> bool:
    if value is None:
        return True
    s = str(value).strip().lower()
    return s in _PLACEHOLDER_VALUES


def has_valid_tg_config(cfg: Optional[Dict] = None) -> bool:
    """Return True when TG Bot is enabled and has a non-placeholder bot_token."""
    data = cfg if isinstance(cfg, dict) else (getattr(init, "bot_config", None) or {})
    if not isinstance(data, dict):
        return False
    if data.get("tg_enabled") is False:
        return False
    token = str(data.get("bot_token") or "").strip()
    return bool(token) and not is_placeholder_value(token) and ":" in token


def has_valid_115_app_id(cfg: Optional[Dict] = None) -> bool:
    data = cfg if isinstance(cfg, dict) else (getattr(init, "bot_config", None) or {})
    if not isinstance(data, dict):
        return False
    app_id = str(data.get("115_app_id") or "").strip()
    return bool(app_id) and not is_placeholder_value(app_id)


def is_config_in_active_data_dir(config_file: Optional[str] = None) -> bool:
    """
    Guard against unit tests that isolate `init.DB_FILE` into `tmp/` without overriding `init.CONFIG_FILE`.
    Returns True when CONFIG_FILE and DB_FILE belong to the same data directory (normal runtime & full tests).
    """
    cfg_path = os.path.abspath(config_file or getattr(init, "CONFIG_FILE", "config/config.yaml"))
    db_path = os.path.abspath(getattr(init, "DB_FILE", "config/db.db"))
    return os.path.dirname(cfg_path) == os.path.dirname(db_path)


def atomic_write_text(file_path: str, content: str) -> None:
    """Atomically write UTF-8 text via same-directory 0o600 temp file + fsync + os.replace()."""
    abs_path = os.path.abspath(file_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    tmp_name = f".{os.path.basename(abs_path)}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = os.path.join(parent, tmp_name)
    fd = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
        try:
            os.chmod(abs_path, 0o600)
        except Exception:
            pass
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def _deep_merge(base: Dict, override: Dict) -> Dict:
    result = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def normalize_allowed_users(raw) -> list:
    """Normalize allowed_user into a list of valid integer Telegram user IDs."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    result = []
    for item in items:
        if isinstance(item, str):
            for part in item.replace("，", ",").split(","):
                part = part.strip()
                if part and part.lstrip("-").isdigit():
                    uid = int(part)
                    if uid not in result:
                        result.append(uid)
        elif isinstance(item, int) and not isinstance(item, bool):
            if item not in result:
                result.append(item)
    return result


def migrate_config_dict(raw: Optional[Dict]) -> Tuple[Dict, bool]:
    """
    Upgrade any v1 (or partial) config dict to CONFIG_VERSION=2 without losing user fields.
    Returns (migrated_dict, changed_flag).
    """
    src = raw if isinstance(raw, dict) else {}
    old_ver = 0
    try:
        old_ver = int(src.get("config_version") or 1) if src else 0
    except (TypeError, ValueError):
        old_ver = 1

    merged = _deep_merge(build_default_config(), src)
    changed = old_ver < CONFIG_VERSION

    # Migrate legacy typo `bote_name` -> `bot_name`
    if not merged.get("bot_name") and merged.get("bote_name"):
        if not is_placeholder_value(merged.get("bote_name")):
            merged["bot_name"] = str(merged["bote_name"]).strip()
            changed = True
    merged.pop("bote_name", None)

    # Normalize allowed_user (legacy scalar int or comma string -> list[int])
    norm_users = normalize_allowed_users(merged.get("allowed_user"))
    if merged.get("allowed_user") != norm_users:
        merged["allowed_user"] = norm_users
        changed = True

    # P1-10: Never keep non-string corrupted credential fields (e.g. bool/list/dict) in migrated config
    for _str_cred_key in (
        "access_token",
        "refresh_token",
        "bot_token",
        "tg_api_hash",
        "115_app_id",
        "api_key",
        "bot_name",
        "default_save_path",
        "emby_server",
        "mount_root",
        "strm_root",
    ):
        _raw_cv = merged.get(_str_cred_key)
        if _raw_cv is not None and type(_raw_cv) is not str:
            merged[_str_cred_key] = ""
            changed = True
    _raw_tg_id = merged.get("tg_api_id")
    if _raw_tg_id is not None and (isinstance(_raw_tg_id, bool) or not isinstance(_raw_tg_id, (str, int))):
        merged["tg_api_id"] = ""
        changed = True

    # Normalize log_level safely (fallback to 'info' for legacy corrupted/empty values on disk)
    raw_log_level = merged.get("log_level")
    if not isinstance(raw_log_level, str) or raw_log_level.strip().lower() not in VALID_LOG_LEVELS:
        merged["log_level"] = "info"
        changed = True
    else:
        norm_ll = raw_log_level.strip().lower()
        if merged.get("log_level") != norm_ll:
            merged["log_level"] = norm_ll
            changed = True

    # Preserve explicit 0 for msgs_merge_interval; only default to 3000 when missing/None/invalid
    raw_merge_ms = merged.get("msgs_merge_interval")
    if raw_merge_ms is None or raw_merge_ms == "" or isinstance(raw_merge_ms, bool):
        if merged.get("msgs_merge_interval") != 3000:
            merged["msgs_merge_interval"] = 3000
            changed = True
    else:
        try:
            norm_merge_ms = max(0, int(raw_merge_ms))
            if merged.get("msgs_merge_interval") != norm_merge_ms:
                merged["msgs_merge_interval"] = norm_merge_ms
                changed = True
        except (TypeError, ValueError):
            merged["msgs_merge_interval"] = 3000
            changed = True

    # Normalize auto-retry budget & backlog policy fields safely
    for rkey, default_v, min_v, max_v in (
        ("retry_budget_per_round", 20, 1, 500),
        ("retry_budget_daily", 100, 0, 5000),
        ("retry_quota_reserve", 50, 0, 2000),
    ):
        raw_rv = merged.get(rkey)
        if raw_rv is None or isinstance(raw_rv, bool):
            if merged.get(rkey) != default_v or isinstance(raw_rv, bool):
                merged[rkey] = default_v
                changed = True
        else:
            try:
                norm_rv = max(min_v, min(max_v, int(raw_rv)))
                if merged.get(rkey) != norm_rv:
                    merged[rkey] = norm_rv
                    changed = True
            except (TypeError, ValueError):
                merged[rkey] = default_v
                changed = True

    raw_bs = merged.get("retry_backlog_strategy")
    if not isinstance(raw_bs, str) or raw_bs.strip().lower() not in VALID_RETRY_BACKLOG_STRATEGIES:
        merged["retry_backlog_strategy"] = "newest_first"
        changed = True
    else:
        norm_bs = raw_bs.strip().lower()
        if merged.get("retry_backlog_strategy") != norm_bs:
            merged["retry_backlog_strategy"] = norm_bs
            changed = True

    # Silently drop legacy Aria2 block (removed in P3-02) without raising errors
    if "aria2" in merged:
        merged.pop("aria2", None)
        changed = True

    # Ensure web dict structure
    web = merged.setdefault("web", {})
    if not isinstance(web, dict):
        web = copy.deepcopy(build_default_config()["web"])
        merged["web"] = web
        changed = True

    norm_docs_enabled = _coerce_bool(web.get("docs_enabled"), False)
    if web.get("docs_enabled") is not norm_docs_enabled:
        web["docs_enabled"] = norm_docs_enabled
        changed = True

    # Normalize theme plugin fields while preserving existing user values
    raw_active_theme = str(web.get("active_theme") or "").strip()
    if not raw_active_theme or raw_active_theme.lower() in ("builtin", "default"):
        web["active_theme"] = "obsidian-prism"
        changed = True
    elif web.get("active_theme") != raw_active_theme:
        web["active_theme"] = raw_active_theme
        changed = True

    raw_theme_mode = str(web.get("theme_mode") or "").strip().lower()
    if raw_theme_mode not in ("system", "dark", "light"):
        web["theme_mode"] = "system"
        changed = True
    elif web.get("theme_mode") != raw_theme_mode:
        web["theme_mode"] = raw_theme_mode
        changed = True

    raw_store_url = web.get("theme_store_url")
    if not isinstance(raw_store_url, str):
        web["theme_store_url"] = ""
        changed = True
    elif raw_store_url != raw_store_url.strip():
        web["theme_store_url"] = raw_store_url.strip()
        changed = True

    raw_theme_options = web.get("theme_options")
    if not isinstance(raw_theme_options, dict):
        web["theme_options"] = {}
        changed = True
    else:
        cleaned_opts = {}
        for tk, tv in raw_theme_options.items():
            if isinstance(tk, str) and tk.strip() and isinstance(tv, dict):
                cleaned_opts[tk.strip()] = copy.deepcopy(tv)
        if cleaned_opts != raw_theme_options:
            web["theme_options"] = cleaned_opts
            changed = True

    # Ensure & normalize MCP configuration block
    mcp = merged.setdefault("mcp", {})
    if not isinstance(mcp, dict):
        mcp = copy.deepcopy(build_default_config()["mcp"])
        merged["mcp"] = mcp
        changed = True

    norm_mcp_enabled = _coerce_bool(mcp.get("enabled"), True)
    if mcp.get("enabled") is not norm_mcp_enabled:
        mcp["enabled"] = norm_mcp_enabled
        changed = True

    raw_mcp_mode = str(mcp.get("mode") or "").strip().lower()
    if raw_mcp_mode not in VALID_MCP_MODES:
        mcp["mode"] = "read_only"
        changed = True
    elif mcp.get("mode") != raw_mcp_mode:
        mcp["mode"] = raw_mcp_mode
        changed = True

    norm_mcp_destructive = _coerce_bool(mcp.get("allow_destructive"), False)
    if mcp.get("allow_destructive") is not norm_mcp_destructive:
        mcp["allow_destructive"] = norm_mcp_destructive
        changed = True

    norm_mcp_mask = _coerce_bool(mcp.get("mask_sensitive"), False)
    if mcp.get("mask_sensitive") is not norm_mcp_mask:
        mcp["mask_sensitive"] = norm_mcp_mask
        changed = True

    raw_mcp_token = mcp.get("token")
    if not isinstance(raw_mcp_token, str):
        mcp["token"] = ""
        changed = True
    elif raw_mcp_token != raw_mcp_token.strip():
        mcp["token"] = raw_mcp_token.strip()
        changed = True

    # Ensure & normalize cloud_extract non-sensitive block (strictly strip any cookie/secret keys)
    ce = merged.setdefault("cloud_extract", {})
    if not isinstance(ce, dict):
        ce = copy.deepcopy(build_default_config()["cloud_extract"])
        merged["cloud_extract"] = ce
        changed = True

    for key in list(ce.keys()):
        if str(key).strip().lower() in _FORBIDDEN_CLOUD_EXTRACT_KEYS:
            ce.pop(key, None)
            changed = True

    norm_ce_enabled = _coerce_bool(ce.get("enabled"), False)
    if ce.get("enabled") is not norm_ce_enabled:
        ce["enabled"] = norm_ce_enabled
        changed = True

    raw_qr_app = str(ce.get("qr_app") or "").strip().lower()
    if raw_qr_app not in VALID_CLOUD_EXTRACT_QR_APPS:
        ce["qr_app"] = "alipaymini"
        changed = True
    elif ce.get("qr_app") != raw_qr_app:
        ce["qr_app"] = raw_qr_app
        changed = True

    try:
        raw_interval = int(ce.get("min_interval_seconds", 3))
    except (TypeError, ValueError):
        raw_interval = 3
    norm_interval = max(1, min(60, raw_interval))
    if ce.get("min_interval_seconds") != norm_interval or isinstance(ce.get("min_interval_seconds"), bool):
        ce["min_interval_seconds"] = norm_interval
        changed = True

    # Auto-detect initialized status for existing configs / restored backups
    if not web.get("initialized"):
        has_pwd_hash = bool(str(web.get("password_hash") or "").strip())
        has_plain_pwd = not is_placeholder_value(web.get("password"))
        has_tg = has_valid_tg_config(merged)
        has_115 = has_valid_115_app_id(merged) or (
            not is_placeholder_value(merged.get("access_token"))
            and not is_placeholder_value(merged.get("refresh_token"))
        )
        if has_pwd_hash or has_plain_pwd or has_tg or has_115:
            web["initialized"] = True
            changed = True

    merged["config_version"] = CONFIG_VERSION
    merged["db_schema_version"] = DB_SCHEMA_VERSION
    return merged, changed


def is_system_initialized(cfg: Optional[Dict] = None) -> bool:
    """Return True if initial setup wizard has been completed (or existing config/DB password exists)."""
    data = cfg if isinstance(cfg, dict) else (getattr(init, "bot_config", None) or {})
    if isinstance(data, dict):
        web = data.get("web") if isinstance(data.get("web"), dict) else {}
        if web.get("initialized"):
            return True
        if str(web.get("password_hash") or "").strip():
            return True
        if not is_placeholder_value(web.get("password")):
            return True
        if has_valid_tg_config(data) or has_valid_115_app_id(data):
            return True

    # Fallback: check legacy DB web_password_hash (pre-v2 upgrades)
    try:
        from app.utils.bot_settings import get_setting
        if get_setting("web_password_hash"):
            return True
    except Exception:
        pass
    return False


def sync_legacy_db_settings_into_config(
    cfg: Dict,
    *,
    old_ver: Optional[int] = None,
    force: bool = False,
) -> bool:
    """
    One-time non-destructive migration of settings previously stored only in SQLite `bot_setting`
    into `config.yaml` so `config.yaml` becomes the single source of truth.
    Only executes when upgrading from `old_ver < CONFIG_VERSION` and the one-time migration marker
    has not been recorded yet (unless `force=True`).
    """
    if not isinstance(cfg, dict):
        return False
    try:
        from app.utils.bot_settings import get_setting, set_setting, _parse_bool_flag, normalize_retry_cap_hours
    except Exception:
        return False

    if not force:
        if str(get_setting(LEGACY_DB_SYNC_DONE_KEY) or "").strip() == "1":
            return False
        effective_old_ver = old_ver
        if effective_old_ver is None:
            with _config_lock:
                if _last_loaded_config_version > 0:
                    effective_old_ver = _last_loaded_config_version
                else:
                    try:
                        effective_old_ver = int(cfg.get("config_version") or 1)
                    except (TypeError, ValueError):
                        effective_old_ver = 1
        if effective_old_ver >= CONFIG_VERSION:
            try:
                set_setting(LEGACY_DB_SYNC_DONE_KEY, "1")
            except Exception:
                pass
            return False

    changed = False
    web = cfg.setdefault("web", {})

    db_auto = get_setting("auto_retry_enabled")
    if db_auto is not None:
        flag = _parse_bool_flag(db_auto, False)
        if bool(cfg.get("auto_retry_enabled", False)) != flag:
            cfg["auto_retry_enabled"] = flag
            changed = True

    db_cap = get_setting("retry_max_wait_hours")
    if db_cap is not None:
        norm_cap = normalize_retry_cap_hours(db_cap)
        if cfg.get("retry_max_wait_hours") != norm_cap:
            cfg["retry_max_wait_hours"] = norm_cap
            changed = True

    db_notify = get_setting("web_notify_tg_on_download")
    if db_notify is not None:
        flag = _parse_bool_flag(db_notify, True)
        if bool(web.get("notify_tg_on_web_download", True)) != flag:
            web["notify_tg_on_web_download"] = flag
            changed = True

    for db_key, web_key in (
        ("web_username", "username"),
        ("web_password_hash", "password_hash"),
        ("web_session_secret", "session_secret"),
        ("web_api_key", "api_key"),
    ):
        val = get_setting(db_key)
        if val and not str(web.get(web_key) or "").strip():
            web[web_key] = str(val)
            changed = True

    if web.get("password_hash") and not web.get("initialized"):
        web["initialized"] = True
        changed = True

    # Migrate remembered default save path if not set in config
    if not str(cfg.get("default_save_path") or "").strip():
        try:
            from app.utils.sqlitelib import SqlLiteLib
            with SqlLiteLib() as sqlite:
                exists = sqlite.query_one(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'bot_setting'"
                )
                if exists:
                    rows = sqlite.query_all(
                        "SELECT value FROM bot_setting WHERE key LIKE 'default_save_path_%' ORDER BY updated_at DESC LIMIT 1"
                    )
                    if rows and rows[0].get("value"):
                        cfg["default_save_path"] = str(rows[0]["value"])
                        changed = True
        except Exception:
            pass

    try:
        set_setting(LEGACY_DB_SYNC_DONE_KEY, "1")
    except Exception:
        pass

    return changed


def load_config_from_disk(config_file: Optional[str] = None) -> Dict:
    """
    Load `config.yaml` if present and migrate to v2; if absent, return zero-config defaults
    without raising or creating a placeholder config file.
    """
    global _last_loaded_config_version
    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with _config_lock:
        if not os.path.exists(path):
            cfg = build_default_config()
            _last_loaded_config_version = 0
            init.bot_config = cfg
            return cfg

        with config_file_lock(path):
            if not os.path.exists(path):
                cfg = build_default_config()
                _last_loaded_config_version = 0
                init.bot_config = cfg
                return cfg
            with open(path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"配置文件格式无效（根节点必须为 YAML 映射）: {path}")

            try:
                raw_ver = int(loaded.get("config_version") or 1) if loaded else 1
            except (TypeError, ValueError):
                raw_ver = 1

            migrated, _ = migrate_config_dict(loaded)
            _last_loaded_config_version = raw_ver
            init.bot_config = migrated
            return migrated


def save_config_atomic(cfg: Optional[Dict] = None, config_file: Optional[str] = None) -> Dict:
    """Atomically save configuration dict to `config.yaml` under `config_file_lock` and update `init.bot_config`."""
    global _last_loaded_config_version
    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with config_file_lock(path):
        target = copy.deepcopy(cfg if isinstance(cfg, dict) else (getattr(init, "bot_config", None) or {}))
        migrated, _ = migrate_config_dict(target)
        header = (
            f"# Telegram-115Bot Configuration (config_version: {CONFIG_VERSION}, db_schema_version: {DB_SCHEMA_VERSION})\n"
            "# 由 Web 控制台自动原子维护，支持直接备份或通过 Web 端导入导出迁移。\n"
        )
        body = yaml.safe_dump(
            migrated,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        atomic_write_text(path, header + body)
        _last_loaded_config_version = CONFIG_VERSION
        init.bot_config = migrated
        return copy.deepcopy(migrated)


def update_config_fields(mutator_fn, config_file: Optional[str] = None) -> Dict:
    """Thread-safe and process-safe read-modify-atomic-write helper for updating `init.bot_config`."""
    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    if is_config_in_active_data_dir(config_file):
        with config_file_lock(path):
            current = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
            mutator_fn(current)
            return save_config_atomic(current, config_file=path)
    with _config_lock:
        current = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
        mutator_fn(current)
        migrated, _ = migrate_config_dict(current)
        init.bot_config = migrated
        return copy.deepcopy(migrated)


def _require_strict_bool(val, field_name: str) -> bool:
    if isinstance(val, bool):
        return val
    raise ValueError(f"配置校验失败：{field_name} 必须为布尔值（true/false），收到 {type(val).__name__}: {val!r}")


def _is_omitted_or_masked_secret(value) -> bool:
    """Return True if a secret field is absent, None, blank, placeholder, or redacted/masked marker."""
    if value is None:
        return True
    s = str(value).strip()
    if not s or is_placeholder_value(s):
        return True
    upper = s.upper()
    if "[REDACTED" in upper or "[MASKED" in upper or "****" in s:
        return True
    return False


def is_valid_password_hash(raw_hash: Any) -> bool:
    """Validate PBKDF2-SHA256 password hash format (`pbkdf2_sha256$<iters>$<salt_b64>$<hash_b64>`)."""
    if not isinstance(raw_hash, str):
        return False
    s = raw_hash.strip()
    if not s or s.count("$") != 3:
        return False
    try:
        scheme, iters_str, salt_b64, hash_b64 = s.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        if not (10_000 <= iters <= 10_000_000):
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        digest = base64.urlsafe_b64decode(hash_b64.encode("ascii"))
        return len(salt) >= 8 and len(digest) == 32
    except Exception:
        return False


def _normalize_key_name(key: Any) -> str:
    """Normalize config/query/header keys by removing hyphens, underscores, and whitespace."""
    return re.sub(r"[-_\s]+", "", str(key or "").strip().lower())


def _is_sensitive_nested_key(key: Any) -> bool:
    low = str(key or "").strip().lower()
    norm = _normalize_key_name(key)
    if not norm:
        return False
    if low in _FORBIDDEN_CLOUD_EXTRACT_KEYS or norm in _SENSITIVE_QUERY_KEYS_NORM or norm in _SENSITIVE_EXACT_KEYS_NORM:
        return True
    if norm.startswith("auth") or norm.endswith("auth"):
        return True
    return any(tok in norm for tok in _SENSITIVE_NESTED_KEY_TOKENS_NORM)


def _is_safe_export_query_param(param_key: str) -> bool:
    norm = _normalize_key_name(param_key)
    return bool(norm) and norm in _SAFE_EXPORT_URL_QUERY_KEYS


def _is_sensitive_query_param(param_key: str) -> bool:
    norm = _normalize_key_name(param_key)
    if not norm:
        return False
    if norm in _SENSITIVE_QUERY_KEYS_NORM or norm in _SENSITIVE_EXACT_KEYS_NORM:
        return True
    if norm.startswith("auth") or norm.endswith("auth"):
        return True
    return any(tok in norm for tok in _SENSITIVE_NESTED_KEY_TOKENS_NORM)


_RFC1123_LABEL_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
_IPV6_CHARS_RE = re.compile(r"^[0-9a-fA-F:.\[\]]+$")


def _is_valid_export_hostname(host: str) -> bool:
    """
    Validate hostname for export sanitization (R5 P0-03):
    - Supports RFC 1123 single-label Docker/LAN service names (`localhost`, `emby`, `redis`, etc.),
      multi-label domains/IPv4, and IPv6 literals;
    - Rejects whitespace, empty labels, `=`, `@`, `?`, or arbitrary non-host tokens.
    """
    h = str(host or "").strip()
    if not h or any(ch.isspace() for ch in h):
        return False
    if ":" in h:
        # IPv6 literal (must contain only hex/colon/dot/brackets)
        return bool(_IPV6_CHARS_RE.match(h)) and h.count(":") >= 2
    labels = h.rstrip(".").split(".")
    if not labels or any(not lbl for lbl in labels):
        return False
    return all(bool(_RFC1123_LABEL_RE.match(lbl)) for lbl in labels)


def _parse_url_for_sanitize(raw: Any):
    """
    Parse both standard (`scheme://...`), protocol-relative (`//host/...`), and schemeless
    (`host[:port][/path][?query]`) URL strings uniformly so schemeless URLs can NEVER bypass
    userinfo stripping or query-parameter whitelisting (R4 P0-03).
    Returns `(parsed, mode)` where `mode` ∈ {'full', 'proto_rel', 'schemeless'}, or `(None, '')` if unparseable.
    """
    if not isinstance(raw, str):
        return None, ""
    s = raw.strip()
    if not s or any(ch.isspace() for ch in s):
        return None, ""
    try:
        if "://" in s:
            parsed = urlsplit(s)
            if not parsed.scheme or not parsed.netloc or not _is_valid_export_hostname(parsed.hostname or ""):
                return None, ""
            _ = parsed.port  # validate numeric port
            return parsed, "full"
        if s.startswith("//"):
            parsed = urlsplit("http:" + s)
            if not parsed.netloc or not _is_valid_export_hostname(parsed.hostname or ""):
                return None, ""
            _ = parsed.port
            return parsed, "proto_rel"
        # Schemeless URL candidate (e.g. `example.com/path?token=1`, `user:pass@proxy.example.com:8080`)
        parsed = urlsplit("http://" + s)
        if not parsed.netloc or not _is_valid_export_hostname(parsed.hostname or ""):
            return None, ""
        _ = parsed.port
        return parsed, "schemeless"
    except Exception:
        return None, ""


_PERCENT_ENCODED_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_MAX_QUERY_VAL_DECODE_DEPTH = 10
_AUTH_URL_IN_TEXT_RE = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://|//)[^\s'\"<>]*@", re.IGNORECASE)
_USERPASS_HOST_RE = re.compile(r"(?:^|[\s,;/])[^\s/:@,'\"<>]+:[^\s/@,'\"<>]+@[A-Za-z0-9._\-\[\]:]+")
_SENSITIVE_KV_IN_TEXT_RE = re.compile(
    r"(?:^|[?&;,#/\s])(?:token|access_token|refresh_token|api[_-]?key|apikey|"
    r"pass(?:word|wd|key)?|pwd|secret|auth(?:orization)?|bearer|cookie|session|"
    r"sig(?:nature)?|x-emby-token|x-api-key)\s*=",
    re.IGNORECASE,
)
_SENSITIVE_QUERY_VAL_TOKENS = (
    "://",
    "//",
    "@",
    "?",
    "#",
    "=",
    "token",
    "pass",
    "password",
    "passwd",
    "secret",
    "key",
    "auth",
    "apikey",
    "bearer",
    "cookie",
    "session",
    "credential",
)


def _decode_percent_layers(raw: Any, max_depth: int = _MAX_QUERY_VAL_DECODE_DEPTH) -> Tuple[List[str], bool]:
    """
    Iteratively percent-decode `raw` up to `max_depth` (default 10) layers.
    Returns `(layers, still_encoded_after_limit)` where `layers[0]` is `raw.strip()`.
    """
    if not isinstance(raw, str):
        return [], False
    cur = raw.strip()
    if not cur:
        return [], False
    layers: List[str] = [cur]
    for _ in range(max_depth):
        decoded = unquote(cur)
        if decoded == cur:
            return layers, False
        cur = decoded.strip()
        layers.append(cur)
    return layers, bool(_PERCENT_ENCODED_RE.search(cur))


def _layer_has_auth_url_or_secret(layer: str) -> bool:
    """Detect embedded auth URLs (`scheme://user:pass@`, `user:pass@host`), sensitive `key=val` markers, or sensitive parsed URLs."""
    if not layer:
        return False
    if _AUTH_URL_IN_TEXT_RE.search(layer) or _USERPASS_HOST_RE.search(layer) or _SENSITIVE_KV_IN_TEXT_RE.search(layer):
        return True
    if "://" in layer or layer.startswith("//"):
        parsed, _ = _parse_url_for_sanitize(layer)
        if parsed is None:
            return ("@" in layer) or ("?" in layer) or ("#" in layer)
        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            return True
        if parsed.fragment:
            return True
        if parsed.query:
            for k, v in parse_qsl(parsed.query, keep_blank_values=True):
                if not _is_safe_export_query_param(k) and not _is_omitted_or_masked_secret(v):
                    return True
                if _query_val_contains_url_or_secret(v):
                    return True
    return False


def _string_has_encoded_auth_url_or_secret(raw: Any) -> bool:
    """
    R8 P0-03: Check ANY string up to 10 layers of percent-decoding for auth URLs, credential markers,
    percent-encoded URL delimiters (`://`, `@`, `?`, `#`), or >10-layer residual `%XX` obfuscation.
    """
    layers, still_encoded = _decode_percent_layers(raw, _MAX_QUERY_VAL_DECODE_DEPTH)
    if not layers:
        return False
    if still_encoded:
        return True
    if _layer_has_auth_url_or_secret(layers[0]):
        return True
    for layer in layers[1:]:
        if "://" in layer or "@" in layer or "?" in layer or "#" in layer or _layer_has_auth_url_or_secret(layer):
            return True
    return False


def _path_has_sensitive_or_encoded_url(path: str) -> bool:
    """
    R8 P0-03: Detect embedded/percent-encoded auth URLs, userinfo, sensitive key=val pairs, or
    >10-layer percent-encoding inside URL path segments (e.g. `/proxy/http%3A%2F%2Fu%3Ap%40h`).
    """
    if not path:
        return False
    candidates = [path] + [seg for seg in path.split("/") if seg]
    for cand in candidates:
        layers, still_encoded = _decode_percent_layers(cand, _MAX_QUERY_VAL_DECODE_DEPTH)
        if still_encoded:
            return True
        for layer in layers:
            if "://" in layer or "@" in layer or _layer_has_auth_url_or_secret(layer):
                return True
    return False


def _query_val_contains_url_or_secret(val: Any) -> bool:
    """
    Detect nested URLs, userinfo, query parameters, fragments, sensitive keywords, or deeply
    multi-layer encoded payloads inside whitelisted query-param values (e.g. 4-layer encoded
    `?ref=...` carrying credentials) (R7 P0-03).
    Decodes up to 10 layers; if ANY layer matches URL/auth/sensitive markers OR if `%XX`
    percent-encoding still remains after reaching the decode limit, returns True (fail-closed!).
    """
    if not isinstance(val, str):
        return False
    cur = val.strip()
    if not cur:
        return False
    for _ in range(_MAX_QUERY_VAL_DECODE_DEPTH):
        low = cur.lower()
        if any(tok in low for tok in _SENSITIVE_QUERY_VAL_TOKENS):
            return True
        decoded = unquote(cur)
        if decoded == cur:
            return False
        cur = decoded.strip()
    low = cur.lower()
    if any(tok in low for tok in _SENSITIVE_QUERY_VAL_TOKENS):
        return True
    if _PERCENT_ENCODED_RE.search(cur):
        return True
    return False


def _is_explicit_proxy_url_str(raw: Any) -> bool:
    """Return True ONLY for explicit URL strings (`scheme://...`, `//host...`, or `host:port`), rejecting bare words."""
    if not isinstance(raw, str):
        return False
    s = raw.strip()
    if not s or any(ch.isspace() for ch in s):
        return False
    parsed, mode = _parse_url_for_sanitize(s)
    if parsed is None:
        return False
    if mode in ("full", "proto_rel"):
        return True
    # For schemeless entries inside a proxy list, require an explicit numeric port (`host:port`)
    try:
        return parsed.port is not None
    except ValueError:
        return False


def _url_has_sensitive_parts(raw: Any) -> bool:
    """
    Return True if `raw` is a URL (with or without scheme, or percent-encoded) carrying embedded
    `user:pass@` credentials, sensitive/encoded URL path segments, ANY non-whitelisted query parameter,
    ANY nested URL/credential inside a whitelisted query value, ANY non-empty `#fragment`, or
    >10-layer percent-encoding (R8 P0-03).
    """
    if not isinstance(raw, str):
        return False
    s = raw.strip()
    if not s:
        return False
    layers, still_encoded = _decode_percent_layers(s, _MAX_QUERY_VAL_DECODE_DEPTH)
    if still_encoded:
        return True
    parsed, mode = _parse_url_for_sanitize(s)
    if parsed is None:
        if ("@" in s) or ("?" in s) or ("#" in s):
            return True
        return any(_layer_has_auth_url_or_secret(layer) for layer in layers)
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return True
    if _path_has_sensitive_or_encoded_url(parsed.path or ""):
        return True
    if parsed.query:
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if not _is_safe_export_query_param(k) and not _is_omitted_or_masked_secret(v):
                return True
            if _query_val_contains_url_or_secret(v):
                return True
    if parsed.fragment:
        return True
    return False


def _url_canonical_base(raw: Any) -> Optional[Tuple[str, str, Optional[int], str]]:
    """Return `(scheme, hostname, port, normalized_path)` for matching redacted vs authenticated URLs."""
    parsed, mode = _parse_url_for_sanitize(raw)
    if parsed is None:
        return None
    scheme = (parsed.scheme or "").lower() if mode == "full" else mode
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    path = (parsed.path or "").rstrip("/")
    return (scheme, host, port, path)


def _sanitize_export_url(raw: str) -> str:
    """
    Strip embedded `user:pass@` credentials, ALL non-whitelisted query params, ANY whitelisted
    query param whose value contains nested URLs/credentials (`?ref=http://u:p@h/?token=...`),
    ALL `#fragment` values, and reject ANY whole-encoded auth URL, sensitive/encoded URL path
    segment, or >10-layer percent-encoding fail-closed (`""`)! (R8 P0-03)
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    parsed, mode = _parse_url_for_sanitize(s)
    if parsed is None:
        return ""
    # R9 P0-03: Only reject percent-encoding in the host:port portion AFTER stripping `userinfo@`
    # so proxy passwords containing `%40` (e.g. `http://alice:p%40ss@proxy.example.com:8080`)
    # cleanly strip userinfo to `http://proxy.example.com:8080` instead of emptying the proxy list!
    raw_hostpart = (parsed.netloc or "").rsplit("@", 1)[-1]
    if "%" in raw_hostpart or _path_has_sensitive_or_encoded_url(parsed.path or ""):
        return ""
    host = parsed.hostname or ""
    if not host:
        return ""
    host_fmt = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    try:
        port = parsed.port
    except ValueError:
        return ""
    clean_netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    clean_query = ""
    if parsed.query:
        kept = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if _is_safe_export_query_param(k)
            and not _is_sensitive_query_param(k)
            and not _query_val_contains_url_or_secret(v)
        ]
        clean_query = urlencode(kept, doseq=True)
    # R6 P0-03: ALWAYS clear all URL fragments to prevent `#token=...` or `#secret` leakage
    clean_fragment = ""

    if mode == "full":
        return urlunsplit((parsed.scheme, clean_netloc, parsed.path, clean_query, clean_fragment))
    if mode == "proto_rel":
        base = f"//{clean_netloc}{parsed.path}"
    else:
        base = f"{clean_netloc}{parsed.path}"
    if clean_query:
        base += f"?{clean_query}"
    return base


def _has_url_sanitize_trigger(s: str) -> bool:
    st = s.strip()
    if not st:
        return False
    if ("://" in st) or st.startswith("//") or ("?" in st) or ("@" in st) or ("#" in st):
        return True
    if "%" in st and _PERCENT_ENCODED_RE.search(st):
        if _string_has_encoded_auth_url_or_secret(st):
            return True
    return _layer_has_auth_url_or_secret(st)


def _sanitize_no_proxy_entry(raw_tok: str) -> str:
    """Sanitize a single `no_proxy`/`bypass` host token; completely drop encoded auth URLs/secrets."""
    tok = str(raw_tok or "").strip()
    if not tok:
        return ""
    if _has_url_sanitize_trigger(tok):
        return _sanitize_export_url(tok)
    return tok


def _sanitize_export_nested(obj: Any) -> Any:
    """Recursively strip sensitive keys and sanitize URL credentials/query/fragment/encoded auth URLs inside nested dicts/lists."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if _is_sensitive_nested_key(k):
                continue
            sv = _sanitize_export_nested(v)
            if isinstance(v, str) and _has_url_sanitize_trigger(v) and not sv:
                continue
            cleaned[k] = sv
        return cleaned
    if isinstance(obj, list):
        out = []
        for item in obj:
            sv = _sanitize_export_nested(item)
            if isinstance(item, str) and _has_url_sanitize_trigger(item) and not sv:
                continue
            out.append(sv)
        return out
    if isinstance(obj, str):
        if _has_url_sanitize_trigger(obj):
            return _sanitize_export_url(obj)
        return obj
    return copy.deepcopy(obj)


def _strip_proxy_credentials(val):
    """
    Strictly sanitize proxy config for safe export (R8 P0-03):
    - Dict-typed proxy configs use strict allowlist `_EXPORT_PROXY_DICT_WHITELIST` (blocking `pass`,
      `pwd`, `password`, `user`, `username`, `auth`, `token`, `secret`, `X-API-Key`, etc., while
      preserving safe non-secret options like `rdns`, `port`, `enabled`);
    - `no_proxy` / `bypass` (string or list) strip whole percent-encoded auth URLs, secrets, and
      >10-layer encoded tokens;
    - List-typed proxy configs are ONLY exported when EVERY element is either:
      (a) an explicit URL string (`scheme://...`, `//host...`, or `host:port`), OR
      (b) a proxy configuration `dict` (sanitized via strict allowlist, failing closed if any dict empties), OR
      (c) a nested proxy list (sanitized recursively, failing closed if any sub-list returns None).
      Positional PySocks lists (e.g. `["socks5", "localhost", 1080, True, "user", "pass"]`) or ANY
      unrecognized/mixed list structures are OMITTED (`None`) fail-closed!
    - Preserves valid `int` (e.g. `port: 7890`) and `bool` (e.g. `enabled: True`, `rdns: True`) scalars intact!
    """
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, list):
        if not val:
            return []
        if all(isinstance(it, str) and _is_explicit_proxy_url_str(it) for it in val):
            cleaned_urls = []
            for it in val:
                san = _sanitize_export_url(it)
                if not san:
                    return None
                cleaned_urls.append(san)
            return cleaned_urls
        if all(isinstance(it, dict) for it in val):
            cleaned_dicts = []
            for it in val:
                sd = _strip_proxy_credentials(it)
                if not isinstance(sd, dict) or not sd:
                    return None
                cleaned_dicts.append(sd)
            return cleaned_dicts if cleaned_dicts else None
        if all(isinstance(it, list) for it in val):
            cleaned_lists = []
            for it in val:
                sl = _strip_proxy_credentials(it)
                if not isinstance(sl, list) or not sl:
                    return None
                cleaned_lists.append(sl)
            return cleaned_lists if cleaned_lists else None
        # Positional proxy list or unrecognized structure -> OMIT completely fail-closed!
        return None
    if isinstance(val, dict):
        cleaned = {}
        for pk, pv in val.items():
            low = str(pk).strip().lower()
            norm = _normalize_key_name(pk)
            if low not in _EXPORT_PROXY_DICT_WHITELIST:
                continue
            if _is_sensitive_nested_key(pk) or "user" in norm:
                continue
            if isinstance(pv, bool):
                cleaned[pk] = pv
            elif isinstance(pv, int):
                cleaned[pk] = pv
            elif isinstance(pv, list):
                if low in _EXPORT_PROXY_URL_SUBKEYS:
                    sv_list = _strip_proxy_credentials(pv)
                    if isinstance(sv_list, list) and sv_list:
                        cleaned[pk] = sv_list
                elif all(isinstance(it, str) for it in pv):
                    sv_list = []
                    for it in pv:
                        san_tok = _sanitize_no_proxy_entry(it)
                        if san_tok:
                            sv_list.append(san_tok)
                    if sv_list:
                        cleaned[pk] = sv_list
            elif isinstance(pv, dict):
                sv_dict = _strip_proxy_credentials(pv)
                if isinstance(sv_dict, dict) and sv_dict:
                    cleaned[pk] = sv_dict
            elif isinstance(pv, str):
                raw_s = pv.strip()
                if not raw_s:
                    continue
                if low in ("no_proxy", "bypass"):
                    kept_tokens = [
                        san_t
                        for seg in raw_s.split(",")
                        for san_t in (_sanitize_no_proxy_entry(seg),)
                        if san_t
                    ]
                    if kept_tokens:
                        cleaned[pk] = ",".join(kept_tokens)
                elif low in _EXPORT_PROXY_URL_SUBKEYS or _has_url_sanitize_trigger(raw_s) or "/" in raw_s:
                    san = _sanitize_export_url(raw_s)
                    if san:
                        cleaned[pk] = san
                else:
                    cleaned[pk] = raw_s
        return cleaned
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return ""
        return _sanitize_export_url(raw)
    return ""


def _strip_export_secrets(cfg: Dict) -> Dict:
    """
    Build a strictly whitelisted, recursively sanitized export dict.
    - Only explicitly whitelisted non-sensitive top-level/web/mcp/cloud_extract keys are exported.
    - Unstructured theme extensions (`web.theme_options`) are OMITTED by default on safe export
      (and preserved automatically on import).
    - All URL fields (`emby_server`, proxy keys, `web.theme_store_url`, nested URLs) strip `user:pass@`
      and all non-whitelisted query parameters.
    """
    src = cfg if isinstance(cfg, dict) else {}
    safe: Dict[str, Any] = {}

    for k, v in src.items():
        low = str(k).strip().lower()
        if low in _PROXY_URL_KEYS:
            stripped = _strip_proxy_credentials(v)
            if stripped not in ("", {}, [], None):
                safe[k] = stripped
            continue
        if k not in _EXPORT_TOP_WHITELIST:
            continue
        if k == "emby_server":
            safe[k] = _sanitize_export_url(str(v or "")) if isinstance(v, str) else ""
        elif k == "web":
            if isinstance(v, dict):
                safe_web: Dict[str, Any] = {}
                for wk, wv in v.items():
                    if wk not in _EXPORT_WEB_WHITELIST:
                        continue
                    if wk == "theme_store_url":
                        safe_web[wk] = _sanitize_export_url(str(wv or "")) if isinstance(wv, str) else ""
                    else:
                        safe_web[wk] = _sanitize_export_nested(wv)
                safe["web"] = safe_web
        elif k == "mcp":
            if isinstance(v, dict):
                safe["mcp"] = {
                    mk: copy.deepcopy(mv)
                    for mk, mv in v.items()
                    if mk in _EXPORT_MCP_WHITELIST
                }
        elif k == "cloud_extract":
            if isinstance(v, dict):
                safe["cloud_extract"] = {
                    ck: copy.deepcopy(cv)
                    for ck, cv in v.items()
                    if ck in _EXPORT_CLOUD_EXTRACT_WHITELIST
                }
        else:
            safe[k] = _sanitize_export_nested(v)

    return safe


def validate_config_dry_run(parsed: Dict) -> Dict:
    """
    Strict pre-save dry-run validation matching startup & runtime schema expectations.
    Rejects empty/non-string `log_level`, invalid `web.port`, malformed `web.password_hash`,
    invalid `mcp.mode`, non-bool boolean flags (e.g. `"false"`), and corrupted structural blocks
    before touching disk.
    """
    if not isinstance(parsed, dict):
        raise ValueError("配置文件格式无效：顶层必须是键值对结构")

    raw_ver = parsed.get("config_version")
    if raw_ver is not None:
        if isinstance(raw_ver, bool):
            raise ValueError(f"无效的 config_version 值: {raw_ver!r}")
        try:
            ver_num = int(raw_ver)
        except (TypeError, ValueError):
            raise ValueError(f"无效的 config_version 值: {raw_ver}")
        if ver_num < 1 or ver_num > CONFIG_VERSION:
            raise ValueError(
                f"配置文件版本 (v{ver_num}) 高于当前程序支持的版本 (v{CONFIG_VERSION})，请先升级程序后再导入"
            )

    # 1. Strict log_level validation (prevents cold-start crash on None/empty/unknown level)
    if "log_level" in parsed:
        ll = parsed.get("log_level")
        if not isinstance(ll, str) or not ll.strip():
            raise ValueError("配置校验失败：log_level 必须为非空字符串（debug/info/warning/error/critical）")
        if ll.strip().lower() not in VALID_LOG_LEVELS:
            raise ValueError(
                f"配置校验失败：无效的 log_level={ll!r}，仅允许 debug/info/warning/error/critical"
            )

    # 2. Strict top-level booleans & string credential fields (P1-10)
    for bkey in ("tg_enabled", "create_strm", "auto_retry_enabled"):
        if bkey in parsed and parsed[bkey] is not None:
            _require_strict_bool(parsed[bkey], bkey)

    for skey in (
        "access_token",
        "refresh_token",
        "bot_token",
        "tg_api_hash",
        "api_hash",
        "115_app_id",
        "app_id_115",
        "app_id",
        "api_key",
        "emby_api_key",
        "p115_cookie",
        "cookie",
        "emby_server",
        "default_save_path",
        "mount_root",
        "strm_root",
        "bot_name",
        "proxy_username",
        "proxy_password",
        "proxy_auth",
    ):
        if skey in parsed and parsed[skey] is not None:
            if type(parsed[skey]) is not str:
                raise ValueError(
                    f"配置校验失败：{skey} 必须为字符串，收到 {type(parsed[skey]).__name__}: {parsed[skey]!r}"
                )
    if "tg_api_id" in parsed and parsed["tg_api_id"] is not None:
        tid_val = parsed["tg_api_id"]
        if isinstance(tid_val, bool) or not isinstance(tid_val, (str, int)):
            raise ValueError(
                f"配置校验失败：tg_api_id 必须为字符串或整数，收到 {type(tid_val).__name__}: {tid_val!r}"
            )

    # 3. Numeric intervals & timeouts
    if "msgs_merge_interval" in parsed and parsed["msgs_merge_interval"] is not None:
        mv = parsed["msgs_merge_interval"]
        if isinstance(mv, bool) or not isinstance(mv, int) or mv < 0:
            raise ValueError(f"配置校验失败：msgs_merge_interval 必须为 >= 0 的整数，收到 {mv!r}")

    if "retry_max_wait_hours" in parsed and parsed["retry_max_wait_hours"] is not None:
        rv = parsed["retry_max_wait_hours"]
        if isinstance(rv, bool) or not isinstance(rv, int) or rv < 0:
            raise ValueError(f"配置校验失败：retry_max_wait_hours 必须为 >= 0 的整数，收到 {rv!r}")

    for bkey, min_v, max_v in (
        ("retry_budget_per_round", 1, 500),
        ("retry_budget_daily", 0, 5000),
        ("retry_quota_reserve", 0, 2000),
    ):
        if bkey in parsed and parsed[bkey] is not None:
            bv = parsed[bkey]
            if isinstance(bv, bool) or not isinstance(bv, int) or not (min_v <= bv <= max_v):
                raise ValueError(f"配置校验失败：{bkey} 必须为 {min_v}-{max_v} 的整数，收到 {bv!r}")

    if "retry_backlog_strategy" in parsed and parsed["retry_backlog_strategy"] is not None:
        bs = parsed["retry_backlog_strategy"]
        if not isinstance(bs, str) or bs.strip().lower() not in VALID_RETRY_BACKLOG_STRATEGIES:
            raise ValueError(
                f"配置校验失败：retry_backlog_strategy 必须为 {', '.join(VALID_RETRY_BACKLOG_STRATEGIES)} 之一，收到 {bs!r}"
            )

    for fkey in ("panel_refresh_debounce_sec", "file_confirm_auto_timeout_sec"):
        if fkey in parsed and parsed[fkey] is not None:
            fv = parsed[fkey]
            if isinstance(fv, bool) or not isinstance(fv, (int, float)) or fv < 0:
                raise ValueError(f"配置校验失败：{fkey} 必须为非负数字，收到 {fv!r}")

    if "clean_policy" in parsed and parsed["clean_policy"] is not None:
        cp = parsed["clean_policy"]
        if not isinstance(cp, dict):
            raise ValueError("配置校验失败：clean_policy 必须为对象结构")
        if "switch" in cp:
            sw = cp["switch"]
            if isinstance(sw, bool):
                pass
            elif isinstance(sw, str) and sw.strip().lower() in ("on", "off", "true", "false"):
                pass
            else:
                raise ValueError(
                    f"配置校验失败：clean_policy.switch 仅允许布尔值或 on/off/true/false，收到 {sw!r}"
                )

    if "category_folder" in parsed and parsed["category_folder"] is not None:
        if not isinstance(parsed["category_folder"], list):
            raise ValueError("配置校验失败：category_folder 必须为列表结构")

    # 4. Strict `web` block validation
    if "web" in parsed and parsed["web"] is not None:
        web = parsed["web"]
        if not isinstance(web, dict):
            raise ValueError("配置校验失败：web 配置块必须为对象结构")
        if "port" in web and web["port"] is not None:
            wp = web["port"]
            if isinstance(wp, bool) or not isinstance(wp, int) or not (1 <= wp <= 65535):
                raise ValueError(f"配置校验失败：web.port 必须为 1-65535 的整数，收到 {wp!r}")
        for wbk in ("enabled", "docs_enabled", "notify_tg_on_web_download", "initialized"):
            if wbk in web and web[wbk] is not None:
                _require_strict_bool(web[wbk], f"web.{wbk}")
        for wsk in ("host", "username", "api_key", "session_secret", "active_theme", "theme_store_url", "password", "password_hash"):
            if wsk in web and web[wsk] is not None and type(web[wsk]) is not str:
                raise ValueError(
                    f"配置校验失败：web.{wsk} 必须为字符串，收到 {type(web[wsk]).__name__}: {web[wsk]!r}"
                )
        if "theme_mode" in web and web["theme_mode"] is not None:
            tm = web["theme_mode"]
            if not isinstance(tm, str) or tm.strip().lower() not in VALID_THEME_MODES:
                raise ValueError(f"配置校验失败：web.theme_mode 必须为 system/dark/light，收到 {tm!r}")
        if "theme_options" in web and web["theme_options"] is not None:
            if not isinstance(web["theme_options"], dict):
                raise ValueError("配置校验失败：web.theme_options 必须为对象结构")
        if "password_hash" in web and not _is_omitted_or_masked_secret(web.get("password_hash")):
            if not is_valid_password_hash(web.get("password_hash")):
                raise ValueError(
                    "配置校验失败：web.password_hash 格式非法，必须为有效的 pbkdf2_sha256$<iters>$<salt>$<hash>"
                )
        if "password" in web and not _is_omitted_or_masked_secret(web.get("password")):
            raw_pwd = web.get("password")
            if not isinstance(raw_pwd, str) or len(raw_pwd.strip()) < 6:
                raise ValueError("配置校验失败：web.password 必须为至少 6 位的字符串")

    # 5. Strict `mcp` block validation: explicit null (`mcp: null` or `mcp.<flag>: null`) MUST be rejected!
    if "mcp" in parsed:
        mcp = parsed["mcp"]
        if not isinstance(mcp, dict):
            raise ValueError("配置校验失败：mcp 配置块必须为非空对象结构（不允许 null）")
        if "mode" in mcp:
            mm = mcp["mode"]
            if not isinstance(mm, str) or mm.strip().lower() not in VALID_MCP_MODES:
                raise ValueError(f"配置校验失败：mcp.mode 必须为 read_only 或 full（不允许 null），收到 {mm!r}")
        for mbk in ("enabled", "allow_destructive", "mask_sensitive"):
            if mbk in mcp:
                _require_strict_bool(mcp[mbk], f"mcp.{mbk}")
        if "token" in mcp and mcp["token"] is not None and type(mcp["token"]) is not str:
            raise ValueError("配置校验失败：mcp.token 必须为字符串")

    # 6. Strict `cloud_extract` block validation
    if "cloud_extract" in parsed and parsed["cloud_extract"] is not None:
        ce = parsed["cloud_extract"]
        if not isinstance(ce, dict):
            raise ValueError("配置校验失败：cloud_extract 配置块必须为对象结构")
        if "enabled" in ce and ce["enabled"] is not None:
            _require_strict_bool(ce["enabled"], "cloud_extract.enabled")
        if "qr_app" in ce and ce["qr_app"] is not None:
            qa = ce["qr_app"]
            if not isinstance(qa, str) or qa.strip().lower() not in VALID_CLOUD_EXTRACT_QR_APPS:
                raise ValueError(
                    f"配置校验失败：cloud_extract.qr_app 必须为 {', '.join(VALID_CLOUD_EXTRACT_QR_APPS)} 之一，收到 {qa!r}"
                )
        if "min_interval_seconds" in ce and ce["min_interval_seconds"] is not None:
            iv = ce["min_interval_seconds"]
            if isinstance(iv, bool) or not isinstance(iv, int) or not (1 <= iv <= 60):
                raise ValueError(f"配置校验失败：cloud_extract.min_interval_seconds 必须为 1-60 的整数，收到 {iv!r}")

    return parsed


def _should_preserve_authenticated_url(incoming: Any, existing: Any) -> bool:
    """
    Reverse protection for safe-exported configs:
    When `incoming` is a redacted/unauthenticated non-empty URL whose `(scheme, host, port, path)` matches
    the currently active `existing` URL carrying credentials or sensitive query params, preserve `existing`.
    """
    if not isinstance(existing, str) or not _url_has_sensitive_parts(existing):
        return False
    if _is_omitted_or_masked_secret(incoming):
        return True
    if not isinstance(incoming, str):
        return False
    if _url_has_sensitive_parts(incoming):
        return False
    inc_base = _url_canonical_base(incoming)
    cur_base = _url_canonical_base(existing)
    return inc_base is not None and inc_base == cur_base


def _contains_sensitive_value_recursive(val: Any) -> bool:
    if isinstance(val, str):
        return _url_has_sensitive_parts(val)
    if isinstance(val, dict):
        for k, v in val.items():
            if _is_sensitive_nested_key(k) or "user" in _normalize_key_name(k):
                if not _is_omitted_or_masked_secret(v):
                    return True
            if _contains_sensitive_value_recursive(v):
                return True
        return False
    if isinstance(val, list):
        return any(_contains_sensitive_value_recursive(it) for it in val)
    return False


def _endpoint_identity_key(item: Any) -> Optional[Tuple]:
    """
    Build a deterministic recursive canonical endpoint identity key for URL strings, proxy dicts
    (including container dicts holding nested proxy dicts/lists), and proxy lists so credential
    restoration preserves nested/duplicate endpoints accurately while NEVER swapping/transplanting
    credentials across different hosts or ambiguous rewrites (R8 P0-03).
    """
    if isinstance(item, str):
        base = _url_canonical_base(item)
        return ("url", base) if base is not None else None
    if isinstance(item, list):
        if not item:
            return None
        sub_keys = []
        for el in item:
            sk = _endpoint_identity_key(el)
            if sk is None:
                return None
            sub_keys.append(sk)
        return ("list", tuple(sub_keys))
    if isinstance(item, dict):
        raw_host = item.get("host") if item.get("host") is not None else item.get("hostname")
        host_val = str(raw_host or "").strip().lower() if isinstance(raw_host, str) else ""
        host_part = None
        if host_val:
            raw_scheme = item.get("type") or item.get("scheme") or item.get("protocol") or ""
            scheme_val = str(raw_scheme).strip().lower() if isinstance(raw_scheme, str) else ""
            raw_port = item.get("port")
            port_val: Optional[int] = None
            if isinstance(raw_port, int) and not isinstance(raw_port, bool):
                port_val = raw_port
            elif isinstance(raw_port, str) and raw_port.strip().isdigit():
                port_val = int(raw_port.strip())
            host_part = ("dict_host", scheme_val, host_val, port_val)

        nested_pairs = []
        for k in sorted(item.keys(), key=lambda x: str(x).lower()):
            low = str(k).strip().lower()
            norm_k = _normalize_key_name(k)
            if _is_sensitive_nested_key(k) or "user" in norm_k or low in ("no_proxy", "bypass"):
                continue
            v = item.get(k)
            if isinstance(v, str) and v.strip() and (low in _EXPORT_PROXY_URL_SUBKEYS or "://" in v or v.strip().startswith("//")):
                base = _url_canonical_base(v)
                if base is None:
                    return None
                nested_pairs.append((low, ("url", base)))
            elif isinstance(v, (dict, list)) and v:
                sub_key = _endpoint_identity_key(v)
                if sub_key is not None:
                    nested_pairs.append((low, sub_key))

        if host_part is not None and not nested_pairs:
            return host_part
        if host_part is not None and nested_pairs:
            return ("dict_full", host_part, tuple(nested_pairs))
        if nested_pairs:
            return ("dict_nested", tuple(nested_pairs))
    return None


def _merge_preserve_secrets_recursive(
    incoming: Any,
    existing: Any,
    *,
    preserve_omitted_dict_keys: bool = False,
    require_endpoint_identity: bool = False,
) -> Any:
    """
    Recursively merge imported dict/list/URL structures with active online structures so that
    safe-exported dicts and lists never wipe omitted sensitive keys or stripped URL credentials
    on re-import, while strictly enforcing endpoint identity on single proxy dicts, nested
    proxy containers, and duplicate-endpoint proxy lists (R8 P0-03):
    - Host-bearing proxy dict (`require_endpoint_identity=True`): ONLY inherit omitted credentials
      when `_endpoint_identity_key(incoming) == _endpoint_identity_key(existing)` (never
      transplant credentials from host A onto host B!).
    - Pure container proxy dicts (e.g. `{"enabled": True, "proxies": [...], "servers": [...]}`):
      recurse into every nested proxy list/dict with `require_endpoint_identity=True` so nested
      credentials are restored accurately without wiping!
    - Duplicate/ambiguous endpoint proxy lists (`require_endpoint_identity=True`): exact
      redacted safe-export roundtrip preserves the live list verbatim (preserving mixed
      anonymous + authenticated entries and nested proxy nodes without wiping auth or stealing
      credentials); ambiguous partial/reordered redacted overwrites are rejected via `ValueError`!
    """
    if isinstance(incoming, dict) and isinstance(existing, dict):
        same_dict_endpoint = True
        if require_endpoint_identity:
            inc_ekey = _endpoint_identity_key(incoming)
            ex_ekey = _endpoint_identity_key(existing)
            same_dict_endpoint = inc_ekey is not None and ex_ekey is not None and inc_ekey == ex_ekey
            inc_raw_host = incoming.get("host") if incoming.get("host") is not None else incoming.get("hostname")
            ex_raw_host = existing.get("host") if existing.get("host") is not None else existing.get("hostname")
            has_explicit_host = (
                (isinstance(inc_raw_host, str) and bool(inc_raw_host.strip()))
                or (isinstance(ex_raw_host, str) and bool(ex_raw_host.strip()))
            )
            if has_explicit_host and not same_dict_endpoint:
                return copy.deepcopy(incoming)
        out = copy.deepcopy(incoming)
        for k, ex_v in existing.items():
            norm_k = _normalize_key_name(k)
            key_sensitive = _is_sensitive_nested_key(k) or ("user" in norm_k)
            if k not in out:
                if require_endpoint_identity and not same_dict_endpoint:
                    continue
                if preserve_omitted_dict_keys and ex_v not in (None, ""):
                    out[k] = copy.deepcopy(ex_v)
                elif key_sensitive and not _is_omitted_or_masked_secret(ex_v):
                    out[k] = copy.deepcopy(ex_v)
                elif _contains_sensitive_value_recursive(ex_v):
                    out[k] = copy.deepcopy(ex_v)
                continue
            inc_v = out[k]
            if isinstance(inc_v, dict) and isinstance(ex_v, dict):
                out[k] = _merge_preserve_secrets_recursive(
                    inc_v,
                    ex_v,
                    preserve_omitted_dict_keys=preserve_omitted_dict_keys,
                    require_endpoint_identity=require_endpoint_identity,
                )
            elif isinstance(inc_v, list) and isinstance(ex_v, list):
                out[k] = _merge_preserve_secrets_recursive(
                    inc_v,
                    ex_v,
                    preserve_omitted_dict_keys=preserve_omitted_dict_keys,
                    require_endpoint_identity=require_endpoint_identity,
                )
            elif key_sensitive:
                if (not require_endpoint_identity or same_dict_endpoint) and _is_omitted_or_masked_secret(inc_v) and not _is_omitted_or_masked_secret(ex_v):
                    out[k] = copy.deepcopy(ex_v)
            elif isinstance(ex_v, str) and _should_preserve_authenticated_url(inc_v, ex_v):
                out[k] = copy.deepcopy(ex_v)
        return out
    if isinstance(incoming, list) and isinstance(existing, list):
        ex_by_key: Dict[Any, List[Any]] = {}
        for ex_it in existing:
            ekey = _endpoint_identity_key(ex_it)
            if ekey is not None:
                ex_by_key.setdefault(ekey, []).append(ex_it)
        inc_counts = Counter()
        inc_keys = []
        for inc_it in incoming:
            ekey = _endpoint_identity_key(inc_it)
            inc_keys.append(ekey)
            if ekey is not None:
                inc_counts[ekey] += 1

        if require_endpoint_identity:
            ambiguous_secret_keys = {
                ek
                for ek, items in ex_by_key.items()
                if len(items) > 1 and any(_contains_sensitive_value_recursive(it) for it in items)
            }
            if ambiguous_secret_keys:
                stripped_existing = _strip_proxy_credentials(existing)
                if isinstance(stripped_existing, list) and incoming == stripped_existing:
                    # Exact safe-export roundtrip of mixed/duplicate endpoint proxy list -> preserve live list verbatim!
                    return copy.deepcopy(existing)
                # Ambiguous modification to a credentialed duplicate endpoint without explicit credentials -> reject overwrite!
                for inc_it, ekey in zip(incoming, inc_keys):
                    if ekey in ambiguous_secret_keys and not _contains_sensitive_value_recursive(inc_it):
                        raise ValueError(
                            "配置导入拒绝：线上代理列表存在重复端点且包含认证凭据，导入列表形态存在恢复歧义，"
                            "为防静默清除认证或错配凭据，请保持原导出列表不变或显式填写完整代理凭据"
                        )

        merged_list = []
        for inc_it, ekey in zip(incoming, inc_keys):
            ex_candidates = ex_by_key.get(ekey, []) if ekey is not None else []
            # STRICT 1-to-1 unique endpoint identity match ONLY (rejects duplicates / ambiguity / order-swaps!)
            if ekey is not None and len(ex_candidates) == 1 and inc_counts[ekey] == 1:
                ex_match = ex_candidates[0]
                if isinstance(inc_it, str) and isinstance(ex_match, str):
                    if _should_preserve_authenticated_url(inc_it, ex_match):
                        merged_list.append(copy.deepcopy(ex_match))
                    else:
                        merged_list.append(copy.deepcopy(inc_it))
                    continue
                if isinstance(inc_it, dict) and isinstance(ex_match, dict):
                    merged_list.append(
                        _merge_preserve_secrets_recursive(
                            inc_it,
                            ex_match,
                            preserve_omitted_dict_keys=preserve_omitted_dict_keys,
                            require_endpoint_identity=require_endpoint_identity,
                        )
                    )
                    continue
                if isinstance(inc_it, list) and isinstance(ex_match, list):
                    merged_list.append(
                        _merge_preserve_secrets_recursive(
                            inc_it,
                            ex_match,
                            preserve_omitted_dict_keys=preserve_omitted_dict_keys,
                            require_endpoint_identity=require_endpoint_identity,
                        )
                    )
                    continue
            merged_list.append(copy.deepcopy(inc_it))
        return merged_list
    if isinstance(existing, str) and _should_preserve_authenticated_url(incoming, existing):
        return copy.deepcopy(existing)
    return copy.deepcopy(incoming)


def _preserve_existing_secrets_on_import(parsed: Dict, migrated: Dict, existing: Optional[Dict]) -> None:
    """
    Preserve currently active online secrets & omitted security settings whenever an imported YAML
    omits, empties, masks, or strips credentials from URLs/sections.
    - NEVER allow stale YAML 115 OAuth tokens (`access_token`/`refresh_token`/`expires_at`/`p115`)
      to overwrite active rotated runtime tokens or the standalone token file.
    - Recursively reverse-protect dict-typed `proxy*`, `emby_server`, `web.theme_store_url`, and
      `web.theme_options` when a safe-exported config is re-imported.
    - Preserve ALL omitted `mcp` subkeys (`enabled`, `mode`, `allow_destructive`, `mask_sensitive`, `token`)
      so importing a YAML without `mcp` never re-enables disabled MCP or disables privacy masking.
    """
    cur = existing if isinstance(existing, dict) else {}

    def _strict_existing_str(val: Any) -> str:
        """R10 P1-10: Only accept genuine `str` values from existing config; never stringify legacy YAML bool/list/dict."""
        return val.strip() if type(val) is str else ""

    # 1. Top-level non-115 secrets: preserve existing valid string value when omitted / empty / masked
    for key in ("bot_token", "tg_api_hash", "api_key", "proxy_username", "proxy_password", "proxy_auth"):
        incoming_val = parsed.get(key) if key in parsed else None
        if _is_omitted_or_masked_secret(incoming_val):
            old_val = _strict_existing_str(cur.get(key))
            if old_val:
                migrated[key] = old_val

    # Recursively reverse-protect proxy URLs / proxy dicts / proxy lists & emby_server
    for pkey in _PROXY_URL_KEYS:
        old_val = cur.get(pkey)
        if pkey not in parsed or _is_omitted_or_masked_secret(parsed.get(pkey)):
            if old_val not in (None, ""):
                migrated[pkey] = copy.deepcopy(old_val)
        elif isinstance(parsed.get(pkey), dict) and isinstance(old_val, dict):
            migrated[pkey] = _merge_preserve_secrets_recursive(
                migrated.get(pkey, parsed.get(pkey)),
                old_val,
                preserve_omitted_dict_keys=True,
                require_endpoint_identity=True,
            )
        elif isinstance(parsed.get(pkey), list) and isinstance(old_val, list):
            migrated[pkey] = _merge_preserve_secrets_recursive(
                migrated.get(pkey, parsed.get(pkey)),
                old_val,
                preserve_omitted_dict_keys=True,
                require_endpoint_identity=True,
            )
        elif _should_preserve_authenticated_url(parsed.get(pkey), old_val):
            migrated[pkey] = copy.deepcopy(old_val)

    if "emby_server" not in parsed or _should_preserve_authenticated_url(parsed.get("emby_server"), cur.get("emby_server")):
        if cur.get("emby_server") not in (None, ""):
            migrated["emby_server"] = copy.deepcopy(cur["emby_server"])

    # 2. 115 OAuth tokens: NEVER import stale YAML tokens over existing/rotated 115 credentials
    for tok_key in ("access_token", "refresh_token", "expires_at"):
        old_tok = cur.get(tok_key)
        if tok_key in ("access_token", "refresh_token"):
            old_tok_s = _strict_existing_str(old_tok)
            migrated[tok_key] = old_tok_s
        elif old_tok not in (None, "") and not isinstance(old_tok, bool):
            migrated[tok_key] = copy.deepcopy(old_tok)
        else:
            migrated.pop(tok_key, None)
    # Strip any legacy `p115` credential dict from imported config (preserve current if present)
    if "p115" in cur and isinstance(cur.get("p115"), dict):
        migrated["p115"] = copy.deepcopy(cur["p115"])
    else:
        migrated.pop("p115", None)

    # 3. `web` secrets, authenticated URLs, & omitted/nested `theme_options`
    parsed_web = parsed.get("web") if isinstance(parsed.get("web"), dict) else {}
    cur_web = cur.get("web") if isinstance(cur.get("web"), dict) else {}
    mig_web = migrated.setdefault("web", {})

    parsed_web_user = _strict_existing_str(parsed_web.get("username"))
    cur_web_user = _strict_existing_str(cur_web.get("username"))
    if not parsed_web_user and cur_web_user:
        mig_web["username"] = cur_web_user

    has_new_plain_pwd = not _is_omitted_or_masked_secret(parsed_web.get("password"))
    has_new_pwd_hash = not _is_omitted_or_masked_secret(parsed_web.get("password_hash"))
    if not has_new_plain_pwd and not has_new_pwd_hash:
        cur_pwd_hash = _strict_existing_str(cur_web.get("password_hash"))
        if cur_pwd_hash:
            mig_web["password_hash"] = cur_pwd_hash
        else:
            mig_web.pop("password_hash", None)
        mig_web["password"] = ""

    if _is_omitted_or_masked_secret(parsed_web.get("session_secret")):
        cur_sec = _strict_existing_str(cur_web.get("session_secret"))
        if cur_sec:
            mig_web["session_secret"] = cur_sec
        else:
            mig_web.pop("session_secret", None)

    if _is_omitted_or_masked_secret(parsed_web.get("api_key")):
        cur_api_key = _strict_existing_str(cur_web.get("api_key"))
        if cur_api_key:
            mig_web["api_key"] = cur_api_key
        else:
            mig_web.pop("api_key", None)

    if "theme_store_url" not in parsed_web or _should_preserve_authenticated_url(
        parsed_web.get("theme_store_url"), cur_web.get("theme_store_url")
    ):
        if cur_web.get("theme_store_url") not in (None, ""):
            mig_web["theme_store_url"] = copy.deepcopy(cur_web["theme_store_url"])

    if "theme_options" not in parsed_web:
        if isinstance(cur_web.get("theme_options"), dict) and cur_web.get("theme_options"):
            mig_web["theme_options"] = copy.deepcopy(cur_web["theme_options"])
    elif isinstance(parsed_web.get("theme_options"), dict) and isinstance(cur_web.get("theme_options"), dict):
        mig_web["theme_options"] = _merge_preserve_secrets_recursive(
            mig_web.get("theme_options", parsed_web["theme_options"]),
            cur_web["theme_options"],
            preserve_omitted_dict_keys=True,
        )

    if isinstance(parsed_web.get("cors_origins"), list) and isinstance(cur_web.get("cors_origins"), list):
        mig_web["cors_origins"] = _merge_preserve_secrets_recursive(
            mig_web.get("cors_origins", parsed_web["cors_origins"]),
            cur_web["cors_origins"],
        )

    # 4. `mcp`: preserve ALL omitted fields (`enabled`, `mode`, `allow_destructive`, `mask_sensitive`, `token`)
    parsed_mcp = parsed.get("mcp") if isinstance(parsed.get("mcp"), dict) else {}
    cur_mcp = cur.get("mcp") if isinstance(cur.get("mcp"), dict) else {}
    mig_mcp = migrated.setdefault("mcp", {})
    for mkey in ("enabled", "mode", "allow_destructive", "mask_sensitive"):
        if mkey not in parsed_mcp and mkey in cur_mcp:
            mig_mcp[mkey] = copy.deepcopy(cur_mcp[mkey])
    if _is_omitted_or_masked_secret(parsed_mcp.get("token")):
        cur_mcp_tok = _strict_existing_str(cur_mcp.get("token"))
        if cur_mcp_tok:
            mig_mcp["token"] = cur_mcp_tok
        else:
            mig_mcp.pop("token", None)


def export_config_yaml() -> str:
    """
    Serialize current configuration to YAML string using a strict non-sensitive field whitelist
    and recursive URL/nested credential scrubber.
    """
    with _config_lock:
        current = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
        migrated, _ = migrate_config_dict(current)
        # Ensure current DB schema version is stamped into export
        try:
            from app.utils.sqlitelib import get_db_user_version
            db_ver = get_db_user_version()
            if db_ver:
                migrated["db_schema_version"] = max(int(db_ver), DB_SCHEMA_VERSION)
        except Exception:
            pass
        sanitized = _strip_export_secrets(migrated)
        header = (
            f"# Telegram-115Bot Exported Configuration (Redacted Safe Export)\n"
            f"# config_version: {CONFIG_VERSION} | db_schema_version: {sanitized.get('db_schema_version', DB_SCHEMA_VERSION)}\n"
            f"# 安全提示：默认导出仅含非敏感白名单配置项，已自动省略 web.theme_options 扩展配置并剥离所有明文凭据、URL 认证及非白名单查询参数。\n"
            f"# 导入本文件时，被省略或脱敏的凭据与主题扩展字段将自动保留目标环境当前的线上值。\n"
        )
        return header + yaml.safe_dump(
            sanitized,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )


def import_config_yaml(yaml_text: str, config_file: Optional[str] = None) -> Dict:
    """
    Strictly dry-run validate uploaded `config.yaml`, migrate from older config versions if needed,
    preserve existing online secrets & omitted MCP settings, hash plaintext `web.password` BEFORE
    atomic persistence (never writing plaintext passwords to disk), force-rotate `web.session_secret`
    when Web credentials change without an explicit new secret, reject `mcp.token == web.api_key`,
    require atomic backup (`config.yaml.bak`, mode `0o600`) when an existing config file is present,
    and persist in ONE single atomic write.
    """
    if not yaml_text or not yaml_text.strip():
        raise ValueError("导入的配置文件内容为空")
    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        raise ValueError(f"YAML 语法解析失败: {e}")

    # Layer 1+2 dry-run validation BEFORE touching disk or backup
    validate_config_dry_run(parsed)

    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with config_file_lock(path):
        existing_cfg: Dict = {}
        old_content: Optional[str] = None
        if os.path.exists(path):
            backup_dir = os.path.dirname(os.path.abspath(path)) or getattr(init, "CONFIG", "config")
            backup_path = os.path.join(backup_dir, "config.yaml.bak")
            try:
                os.makedirs(backup_dir, exist_ok=True)
                with open(path, "r", encoding="utf-8") as src_f:
                    old_content = src_f.read()
                atomic_write_text(backup_path, old_content)
            except Exception as bak_err:
                raise RuntimeError(
                    f"写入旧配置备份失败（{backup_path}），已中止导入以保护当前配置: {bak_err}"
                ) from bak_err
            try:
                loaded_old = yaml.safe_load(old_content) or {}
                if isinstance(loaded_old, dict):
                    existing_cfg = loaded_old
            except Exception:
                existing_cfg = {}

        if not existing_cfg and isinstance(getattr(init, "bot_config", None), dict):
            existing_cfg = copy.deepcopy(init.bot_config)

        migrated, _ = migrate_config_dict(parsed)
        _preserve_existing_secrets_on_import(parsed, migrated, existing_cfg)

        # Hash plaintext `web.password` BEFORE atomic disk write (never write plaintext password to YAML!)
        parsed_web = parsed.get("web") if isinstance(parsed.get("web"), dict) else {}
        cur_web = existing_cfg.get("web") if isinstance(existing_cfg.get("web"), dict) else {}
        mig_web = migrated.setdefault("web", {})

        incoming_plain_pwd = parsed_web.get("password")
        incoming_pwd_hash = parsed_web.get("password_hash")
        has_incoming_plain_pwd = not _is_omitted_or_masked_secret(incoming_plain_pwd)
        has_incoming_pwd_hash = not _is_omitted_or_masked_secret(incoming_pwd_hash)

        if has_incoming_plain_pwd and not has_incoming_pwd_hash:
            from app.web.auth import hash_password
            mig_web["password_hash"] = hash_password(str(incoming_plain_pwd).strip())
        mig_web["password"] = ""

        # Force-rotate `web.session_secret` UNCONDITIONALLY whenever Web auth credentials change
        # (completely ignoring any old/static `session_secret` supplied inside the imported YAML)
        old_hash = str(cur_web.get("password_hash") or "").strip()
        new_hash = str(mig_web.get("password_hash") or "").strip()
        old_user = str(cur_web.get("username") or "").strip()
        new_user = str(mig_web.get("username") or "").strip()
        creds_changed = bool(
            has_incoming_plain_pwd
            or (has_incoming_pwd_hash and new_hash != old_hash)
            or (old_user and new_user and new_user != old_user)
        )
        if creds_changed:
            mig_web["session_secret"] = secrets.token_hex(32)

        # Reject `mcp.token == web.api_key` (strict credential isolation, R2 P1-14)
        final_web_api_key = str(mig_web.get("api_key") or "").strip()
        final_mcp_token = str((migrated.get("mcp") or {}).get("token") or "").strip()
        if (
            final_web_api_key
            and final_mcp_token
            and hmac.compare_digest(final_mcp_token.encode("utf-8"), final_web_api_key.encode("utf-8"))
        ):
            raise ValueError("配置校验失败：mcp.token 不得与 web.api_key 相同，请使用独立的 MCP Token")

        mig_web["initialized"] = True
        return save_config_atomic(migrated, config_file=path)
