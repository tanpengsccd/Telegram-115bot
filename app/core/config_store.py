# -*- coding: utf-8 -*-
"""
Versioned, atomic single-file configuration carrier (`config/config.yaml`).

Design goals:
- Zero-config first boot: app starts cleanly even when `config.yaml` does not exist yet.
- Hot-backup safe: every write uses temp-file + fsync + os.replace() in the same directory.
- Single portable user-data carrier: carries `config_version` and `db_schema_version` so
  exporting/importing `config.yaml` or backing up `config/` externally always restores cleanly.
"""

import copy
import os
import secrets
import shutil
import threading
from typing import Dict, Optional, Tuple

import yaml

import init

CONFIG_VERSION = 2
DB_SCHEMA_VERSION = 2

_config_lock = threading.RLock()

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
    "your_aria2_rpc_secret",
    "http://your_aria2_host",
    "your_web_password",
    "change_me_password",
    "changeme",
    "your_web_api_key",
    "change_me_api_key",
}


def build_default_config() -> Dict:
    """Return a clean v2 default configuration dictionary."""
    return {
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
            "less_than": "400M",
        },
        "msgs_merge_interval": 3000,
        "default_save_path": "",
        "category_folder": [],
        "create_strm": False,
        "mount_root": "/CloudNAS/115",
        "strm_root": "/media/115",
        "emby_server": "",
        "api_key": "",
        "aria2": {
            "enable": False,
            "device_name": "",
            "host": "",
            "port": 6800,
            "rpc_secret": "",
            "dowload_path": "/Downloads",
        },
        "retry_max_wait_hours": 24,
        "auto_retry_enabled": False,
        "panel_refresh_debounce_sec": 3,
        "file_confirm_auto_timeout_sec": 30,
        "web": {
            "enabled": True,
            "host": "0.0.0.0",
            "port": 8115,
            "username": "admin",
            "password": "",
            "password_hash": "",
            "session_secret": "",
            "api_key": "",
            "notify_tg_on_web_download": True,
            "initialized": False,
        },
    }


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
    """Atomically write UTF-8 text via same-directory temp file + fsync + os.replace()."""
    abs_path = os.path.abspath(file_path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    tmp_name = f".{os.path.basename(abs_path)}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    tmp_path = os.path.join(parent, tmp_name)
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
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

    # Ensure web dict structure
    web = merged.setdefault("web", {})
    if not isinstance(web, dict):
        web = copy.deepcopy(build_default_config()["web"])
        merged["web"] = web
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


def sync_legacy_db_settings_into_config(cfg: Dict) -> bool:
    """
    One-time non-destructive migration of settings previously stored only in SQLite `bot_setting`
    into `config.yaml` so `config.yaml` becomes the single complete portable carrier.
    """
    if not isinstance(cfg, dict):
        return False
    try:
        from app.utils.bot_settings import get_setting, _parse_bool_flag, normalize_retry_cap_hours
    except Exception:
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

    return changed


def load_config_from_disk(config_file: Optional[str] = None) -> Dict:
    """
    Load `config.yaml` if present and migrate to v2; if absent, return zero-config defaults
    without raising or creating a placeholder config file.
    """
    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with _config_lock:
        if not os.path.exists(path):
            cfg = build_default_config()
            init.bot_config = cfg
            return cfg

        with open(path, "r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"配置文件格式无效（根节点必须为 YAML 映射）: {path}")

        migrated, _ = migrate_config_dict(loaded)
        init.bot_config = migrated
        return migrated


def save_config_atomic(cfg: Optional[Dict] = None, config_file: Optional[str] = None) -> Dict:
    """Atomically save configuration dict to `config.yaml` and update `init.bot_config`."""
    path = config_file or getattr(init, "CONFIG_FILE", "config/config.yaml")
    with _config_lock:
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
        init.bot_config = migrated
        return copy.deepcopy(migrated)


def update_config_fields(mutator_fn, config_file: Optional[str] = None) -> Dict:
    """Thread-safe read-modify-atomic-write helper for updating `init.bot_config`."""
    with _config_lock:
        current = copy.deepcopy(getattr(init, "bot_config", None) or build_default_config())
        mutator_fn(current)
        if is_config_in_active_data_dir(config_file):
            return save_config_atomic(current, config_file=config_file)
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
    back up previous `config.yaml` to `tmp/config.yaml.bak`, and atomically persist.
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
    if os.path.exists(path):
        temp_dir = getattr(init, "TEMP", None) or "tmp"
        os.makedirs(temp_dir, exist_ok=True)
        try:
            shutil.copy2(path, os.path.join(temp_dir, "config.yaml.bak"))
        except Exception:
            pass

    return save_config_atomic(migrated, config_file=path)
