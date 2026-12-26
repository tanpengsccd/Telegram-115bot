# -*- coding: utf-8 -*-
"""
Versioned, atomic single-file configuration carrier (`config/config.yaml`).

Design goals:
- Zero-config first boot: app starts cleanly even when `config.yaml` does not exist yet.
- Hot-backup safe: every write uses temp-file + fsync + os.replace() in the same directory.
- Single portable user-data carrier: carries `config_version` and `db_schema_version` so
  exporting/importing `config.yaml` or backing up `config/` externally always restores cleanly.
"""

from contextlib import contextmanager
import copy
import os
import secrets
import shutil
import threading
from typing import Dict, Optional, Tuple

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
        "mode": "full",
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

VALID_CLOUD_EXTRACT_QR_APPS = ("alipaymini", "wechatmini", "tv", "qandroid", "web")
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
    if raw_mcp_mode not in ("read_only", "full"):
        mcp["mode"] = "full"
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


def export_config_yaml() -> str:
    """Serialize full current configuration (including config_version & db_schema_version) to YAML string."""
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
        header = (
            f"# Telegram-115Bot Exported Configuration\n"
            f"# config_version: {CONFIG_VERSION} | db_schema_version: {migrated.get('db_schema_version', DB_SCHEMA_VERSION)}\n"
        )
        return header + yaml.safe_dump(
            migrated,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )


def import_config_yaml(yaml_text: str, config_file: Optional[str] = None) -> Dict:
    """
    Validate uploaded `config.yaml`, migrate from older config versions if needed,
    back up previous `config.yaml` inside the CONFIG directory (`config.yaml.bak`, mode `0o600`),
    and atomically persist.
    """
    if not yaml_text or not yaml_text.strip():
        raise ValueError("导入的配置文件内容为空")
    try:
        parsed = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        raise ValueError(f"YAML 语法解析失败: {e}")
    if not isinstance(parsed, dict):
        raise ValueError("配置文件格式无效：顶层必须是键值对结构")

    raw_ver = parsed.get("config_version")
    if raw_ver is not None:
        try:
            ver_num = int(raw_ver)
        except (TypeError, ValueError):
            raise ValueError(f"无效的 config_version 值: {raw_ver}")
        if ver_num > CONFIG_VERSION:
            raise ValueError(
                f"配置文件版本 (v{ver_num}) 高于当前程序支持的版本 (v{CONFIG_VERSION})，请先升级程序后再导入"
            )

    migrated, _ = migrate_config_dict(parsed)
    migrated.setdefault("web", {})["initialized"] = True

    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with config_file_lock(path):
        if os.path.exists(path):
            backup_dir = os.path.dirname(os.path.abspath(path)) or getattr(init, "CONFIG", "config")
            os.makedirs(backup_dir, exist_ok=True)
            backup_path = os.path.join(backup_dir, "config.yaml.bak")
            try:
                with open(path, "r", encoding="utf-8") as src_f:
                    old_content = src_f.read()
                atomic_write_text(backup_path, old_content)
            except Exception:
                pass

        return save_config_atomic(migrated, config_file=path)
