# -*- coding: utf-8 -*-
"""Web UI & REST API configuration helpers."""

import copy
import os
from typing import Dict

import init
from app.utils.bot_settings import get_setting, set_setting, _parse_bool_flag

DEFAULT_WEB_ENABLED = True
DEFAULT_WEB_HOST = "0.0.0.0"
DEFAULT_WEB_PORT = 8115
DEFAULT_WEB_USERNAME = "admin"
DEFAULT_WEB_DOCS_ENABLED = False
DEFAULT_NOTIFY_TG_ON_WEB_DOWNLOAD = True
DEFAULT_ACTIVE_THEME = "obsidian-prism"
DEFAULT_THEME_MODE = "system"
DEFAULT_THEME_STORE_URL = ""
VALID_THEME_MODES = ("system", "dark", "light")

DEFAULT_MCP_ENABLED = True
DEFAULT_MCP_MODE = "read_only"
DEFAULT_MCP_ALLOW_DESTRUCTIVE = False
DEFAULT_MCP_MASK_SENSITIVE = False
VALID_MCP_MODES = ("read_only", "full")

DEFAULT_CLOUD_EXTRACT_ENABLED = False
DEFAULT_CLOUD_EXTRACT_QR_APP = "alipaymini"
DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL = 3
VALID_CLOUD_EXTRACT_QR_APPS = ("alipaymini", "wechatmini", "tv", "qandroid", "web")

NOTIFY_TG_SETTING_KEY = "web_notify_tg_on_download"


def get_web_config() -> Dict:
    """Return merged web config from config.yaml `web:` section with optional environment overrides."""
    cfg = getattr(init, "bot_config", None) or {}
    raw = cfg.get("web") if isinstance(cfg, dict) else {}
    if not isinstance(raw, dict):
        raw = {}

    enabled = _parse_bool_flag(
        os.getenv("WEB_ENABLED", raw.get("enabled", DEFAULT_WEB_ENABLED)),
        DEFAULT_WEB_ENABLED,
    )
    docs_enabled = _parse_bool_flag(
        os.getenv("WEB_DOCS_ENABLED", raw.get("docs_enabled", DEFAULT_WEB_DOCS_ENABLED)),
        DEFAULT_WEB_DOCS_ENABLED,
    )
    host = str(os.getenv("WEB_HOST", raw.get("host", DEFAULT_WEB_HOST)) or DEFAULT_WEB_HOST).strip()
    try:
        port = int(os.getenv("WEB_PORT", raw.get("port", DEFAULT_WEB_PORT)))
    except (TypeError, ValueError):
        port = DEFAULT_WEB_PORT

    def _strict_str_cfg(env_key: str, raw_val, default: str = "") -> str:
        env_v = os.getenv(env_key)
        if env_v is not None:
            return env_v.strip() or default
        if type(raw_val) is str:
            return raw_val.strip() or default
        return default

    username = _strict_str_cfg("WEB_USERNAME", raw.get("username"), DEFAULT_WEB_USERNAME)
    password = _strict_str_cfg("WEB_PASSWORD", raw.get("password"), "")
    api_key = _strict_str_cfg("WEB_API_KEY", raw.get("api_key"), "")
    notify_tg_default = _parse_bool_flag(
        raw.get("notify_tg_on_web_download", DEFAULT_NOTIFY_TG_ON_WEB_DOWNLOAD),
        DEFAULT_NOTIFY_TG_ON_WEB_DOWNLOAD,
    )
    cors_origins = raw.get("cors_origins") or []
    if isinstance(cors_origins, str):
        cors_origins = [x.strip() for x in cors_origins.split(",") if x.strip()]

    active_theme = str(
        os.getenv("WEB_ACTIVE_THEME", raw.get("active_theme", DEFAULT_ACTIVE_THEME)) or DEFAULT_ACTIVE_THEME
    ).strip()
    raw_mode = str(
        os.getenv("WEB_THEME_MODE", raw.get("theme_mode", DEFAULT_THEME_MODE)) or DEFAULT_THEME_MODE
    ).strip().lower()
    theme_mode = raw_mode if raw_mode in VALID_THEME_MODES else DEFAULT_THEME_MODE

    theme_store_url = str(
        os.getenv("WEB_THEME_STORE_URL", raw.get("theme_store_url", DEFAULT_THEME_STORE_URL)) or ""
    ).strip()
    raw_opts = raw.get("theme_options")
    theme_options = (
        {
            str(k).strip(): copy.deepcopy(v)
            for k, v in raw_opts.items()
            if isinstance(k, str) and k.strip() and isinstance(v, dict)
        }
        if isinstance(raw_opts, dict)
        else {}
    )

    return {
        "enabled": enabled,
        "docs_enabled": docs_enabled,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "api_key": api_key,
        "notify_tg_on_web_download": notify_tg_default,
        "cors_origins": cors_origins,
        "active_theme": active_theme,
        "theme_mode": theme_mode,
        "theme_store_url": theme_store_url,
        "theme_options": theme_options,
    }


def is_web_enabled() -> bool:
    return bool(get_web_config().get("enabled", DEFAULT_WEB_ENABLED))


def get_notify_tg_on_web_download() -> bool:
    """Return whether downloads submitted via Web/API also push a completion summary to Telegram."""
    persisted = get_setting(NOTIFY_TG_SETTING_KEY)
    if persisted is not None:
        return _parse_bool_flag(persisted, DEFAULT_NOTIFY_TG_ON_WEB_DOWNLOAD)
    return bool(get_web_config().get("notify_tg_on_web_download", DEFAULT_NOTIFY_TG_ON_WEB_DOWNLOAD))


def set_notify_tg_on_web_download(enabled: bool) -> bool:
    flag = bool(enabled)
    set_setting(NOTIFY_TG_SETTING_KEY, "1" if flag else "0")
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.setdefault("web", {}).__setitem__("notify_tg_on_web_download", flag))
    except Exception:
        pass
    return flag


def get_mcp_config() -> Dict:
    """Return merged MCP config from config.yaml `mcp:` section with optional environment overrides."""
    cfg = getattr(init, "bot_config", None) or {}
    raw = cfg.get("mcp") if isinstance(cfg, dict) else {}
    if not isinstance(raw, dict):
        raw = {}

    enabled = _parse_bool_flag(
        os.getenv("MCP_ENABLED", raw.get("enabled", DEFAULT_MCP_ENABLED)),
        DEFAULT_MCP_ENABLED,
    )
    raw_mode = str(
        os.getenv("MCP_MODE", raw.get("mode", DEFAULT_MCP_MODE)) or DEFAULT_MCP_MODE
    ).strip().lower()
    mode = raw_mode if raw_mode in VALID_MCP_MODES else DEFAULT_MCP_MODE

    allow_destructive = _parse_bool_flag(
        os.getenv("MCP_ALLOW_DESTRUCTIVE", raw.get("allow_destructive", DEFAULT_MCP_ALLOW_DESTRUCTIVE)),
        DEFAULT_MCP_ALLOW_DESTRUCTIVE,
    )
    mask_sensitive = _parse_bool_flag(
        os.getenv("MCP_MASK_SENSITIVE", raw.get("mask_sensitive", DEFAULT_MCP_MASK_SENSITIVE)),
        DEFAULT_MCP_MASK_SENSITIVE,
    )
    env_tok = os.getenv("MCP_TOKEN")
    if env_tok is not None:
        token = env_tok.strip()
    else:
        raw_tok = raw.get("token", "")
        token = raw_tok.strip() if type(raw_tok) is str else ""

    return {
        "enabled": enabled,
        "mode": mode,
        "allow_destructive": allow_destructive,
        "mask_sensitive": mask_sensitive,
        "token": token,
    }


def get_cloud_extract_config() -> Dict:
    """Return non-sensitive `cloud_extract:` configuration from config.yaml (never includes cookies)."""
    cfg = getattr(init, "bot_config", None) or {}
    raw = cfg.get("cloud_extract") if isinstance(cfg, dict) else {}
    if not isinstance(raw, dict):
        raw = {}

    enabled = _parse_bool_flag(raw.get("enabled", DEFAULT_CLOUD_EXTRACT_ENABLED), DEFAULT_CLOUD_EXTRACT_ENABLED)
    raw_app = str(raw.get("qr_app", DEFAULT_CLOUD_EXTRACT_QR_APP) or DEFAULT_CLOUD_EXTRACT_QR_APP).strip().lower()
    qr_app = raw_app if raw_app in VALID_CLOUD_EXTRACT_QR_APPS else DEFAULT_CLOUD_EXTRACT_QR_APP
    raw_interval = raw.get("min_interval_seconds", DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL)
    try:
        if isinstance(raw_interval, bool):
            interval = DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL
        else:
            interval = max(1, min(60, int(raw_interval)))
    except (TypeError, ValueError):
        interval = DEFAULT_CLOUD_EXTRACT_MIN_INTERVAL

    return {
        "enabled": enabled,
        "qr_app": qr_app,
        "min_interval_seconds": interval,
    }
