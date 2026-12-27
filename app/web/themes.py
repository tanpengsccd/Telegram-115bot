# -*- coding: utf-8 -*-
"""
CFSM-Style Theme Plugin Engine v1 for Telegram-115Bot.

Provides:
- Two-tier theme discovery: official bundled themes (`app/web/themes/<id>`: `obsidian-prism`,
  `emerald-command`) and external installed plugins (`<CONFIG_DIR>/themes/<id>`).
- Safe effective-theme resolution with automatic fallback to `obsidian-prism` (or any available
  official theme, never white-screens).
- Isolated static asset resolution & `index.html` path rewriting (`/__themes/{theme_id}/...`)
  plus `<meta name="tg115-active-theme" content="{theme_id}">` injection.
- Hardened ZIP & GitHub theme installation (anti Zip-Slip, Zip Bomb, symlink rejection,
  single top-level folder stripping, reserved ID protection, anti-SSRF whitelist, atomic swap).
- Remote HTTPS theme store proxy with SSRF protection and 5-minute in-memory cache.

NOTE: Never place an `__init__.py` file inside the `app/web/themes/` static directory so
Python's PEP 420 resolution always resolves `app.web.themes` to this module file.
"""

import copy
import html
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import stat
import threading
import time
import urllib.parse
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
import urllib3

import init
from app.core.config_store import update_config_fields
from app.web.config import (
    DEFAULT_THEME_MODE,
    VALID_THEME_MODES,
    get_web_config,
)

THEME_API_VERSION = "1"
DEFAULT_THEME_ID = "obsidian-prism"
FALLBACK_THEME_ID = "obsidian-prism"
OFFICIAL_THEME_IDS = ("obsidian-prism", "emerald-command")
OFFICIAL_RESERVED_THEME_IDS = frozenset({
    "builtin",
    "default",
    "obsidian-prism",
    "emerald-command",
})
BYPASS_QUERY_ALIASES = frozenset({
    "obsidian-prism",
    "default",
    "builtin",
})
BYPASS_URL = "/?theme=obsidian-prism"
THEME_OVERRIDE_COOKIE_NAME = "tg115_theme_override"

THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GITHUB_REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
HASHED_ASSET_RE = re.compile(r"(?:[-.][A-Za-z0-9_-]{6,})\.[A-Za-z0-9]+$")

MAX_THEME_OPTIONS_BYTES = 64 * 1024
MAX_THEME_MANIFEST_BYTES = 256 * 1024
MAX_ZIP_UPLOAD_BYTES = 30 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 60 * 1024 * 1024
MAX_ZIP_FILE_COUNT = 2000
MAX_ZIP_ENTRY_COUNT = 5000
MAX_STORE_JSON_BYTES = 2 * 1024 * 1024
STORE_CACHE_TTL_SECONDS = 300

OFFICIAL_THEMES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "themes")

SOURCE_SORT_ORDER = {
    "official": 0,
    "installed": 1,
}

PREVIEW_EXTENSIONS = (".svg", ".png", ".webp", ".jpg", ".jpeg")
PREVIEW_MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
EXPLICIT_MEDIA_TYPES = {
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json",
    ".json": "application/json",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".html": "text/html; charset=utf-8",
}

NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}
IMMUTABLE_CACHE_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
}

ALLOWED_GITHUB_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "codeload.github.com",
    "api.github.com",
    "objects.githubusercontent.com",
})

_theme_lock = threading.RLock()
_store_cache_lock = threading.RLock()
_store_cache: Dict[str, Tuple[float, Dict]] = {}


class ThemeNotFoundError(LookupError):
    """Raised when a requested theme does not exist."""


class ThemeProtectionError(PermissionError):
    """Raised when attempting to modify or remove a protected official or reserved theme."""


def reset_theme_store_cache() -> None:
    """Clear remote theme store in-memory cache."""
    with _store_cache_lock:
        _store_cache.clear()


def get_config_dir() -> str:
    """Resolve persistent config directory from `init.CONFIG_FILE`."""
    cfg_file = getattr(init, "CONFIG_FILE", None)
    if not cfg_file:
        cfg_file = os.path.join(getattr(init, "CONFIG", "config"), "config.yaml")
    return os.path.dirname(os.path.abspath(cfg_file))


def get_installed_themes_dir() -> str:
    """Return `<CONFIG_DIR>/themes` path for user-installed external theme plugins."""
    return os.path.join(get_config_dir(), "themes")


def validate_theme_id(theme_id: Any, *, allow_normalize: bool = False) -> str:
    """Validate theme_id against `^[a-z0-9][a-z0-9_-]{0,63}$` and forbid traversal characters."""
    if not isinstance(theme_id, str):
        raise ValueError("皮肤 ID 必须为字符串")
    raw = theme_id.strip() if allow_normalize else theme_id
    if not raw or ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
        raise ValueError(f"无效的皮肤 ID: {theme_id!r}")
    candidate = raw.lower() if allow_normalize else raw
    if not THEME_ID_RE.fullmatch(candidate):
        raise ValueError(
            "皮肤 ID 格式无效（仅允许小写字母、数字、连字符和下划线，长度 1-64 且不能以符号开头）"
        )
    return candidate


def slugify_theme_id(raw: str) -> str:
    """Normalize a filename stem or repository name into a safe lowercase `theme_id`."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", str(raw or "").strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")
    cleaned = cleaned[:64].rstrip("-_")
    if not cleaned or not THEME_ID_RE.fullmatch(cleaned):
        raise ValueError(f"无法从名称生成合法的皮肤 ID: {raw!r}")
    return cleaned


def safe_join_under(base_dir: str, rel_path: str) -> Optional[str]:
    """
    Safely resolve `rel_path` strictly under `base_dir`.
    Rejects path traversal (`..`), absolute paths, backslashes, null bytes, and escaping symlinks.
    """
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        return None
    if rel_path.startswith("/"):
        return None
    parts = [p for p in rel_path.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None

    real_base = os.path.realpath(base_dir)
    candidate = os.path.join(real_base, *parts)
    real_target = os.path.realpath(candidate)
    try:
        if os.path.commonpath([real_base, real_target]) != real_base:
            return None
    except ValueError:
        return None
    if real_target == real_base:
        return None
    return real_target


def get_media_type_for_path(file_path: str) -> Optional[str]:
    """Return explicit media type for sensitive web assets (e.g. `.woff2` -> `font/woff2`)."""
    ext = os.path.splitext(file_path)[1].lower()
    return EXPLICIT_MEDIA_TYPES.get(ext)


def is_hashed_asset_filename(file_path: str) -> bool:
    """Detect Vite/Rollup/Webpack content-hashed asset filenames."""
    return bool(HASHED_ASSET_RE.search(os.path.basename(file_path)))


def _is_valid_theme_dir(parent_dir: str, entry_name: str) -> Optional[str]:
    if not THEME_ID_RE.fullmatch(entry_name):
        return None
    full_path = os.path.join(parent_dir, entry_name)
    if not os.path.isdir(full_path):
        return None
    real_parent = os.path.realpath(parent_dir)
    real_dir = os.path.realpath(full_path)
    try:
        if os.path.commonpath([real_parent, real_dir]) != real_parent or real_dir == real_parent:
            return None
    except ValueError:
        return None
    index_path = safe_join_under(real_dir, "index.html")
    if not index_path or not os.path.isfile(index_path):
        return None
    return real_dir


def _scan_official_theme_dirs() -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not os.path.isdir(OFFICIAL_THEMES_DIR):
        return result
    try:
        entries = sorted(os.listdir(OFFICIAL_THEMES_DIR))
    except OSError:
        return result
    for name in entries:
        if name.startswith(".") or name in ("builtin", "default"):
            continue
        valid_dir = _is_valid_theme_dir(OFFICIAL_THEMES_DIR, name)
        if valid_dir:
            result[name] = valid_dir
    return result


def get_protected_theme_ids() -> set:
    """Return theme IDs that external installed plugins are strictly forbidden to claim or delete."""
    return set(OFFICIAL_RESERVED_THEME_IDS) | set(_scan_official_theme_dirs().keys())


def _scan_installed_theme_dirs(protected_ids: Optional[set] = None) -> Dict[str, str]:
    result: Dict[str, str] = {}
    installed_root = get_installed_themes_dir()
    if not os.path.isdir(installed_root):
        return result
    blocked = protected_ids if protected_ids is not None else get_protected_theme_ids()
    try:
        entries = sorted(os.listdir(installed_root))
    except OSError:
        return result
    for name in entries:
        if name.startswith(".") or name in blocked:
            continue
        valid_dir = _is_valid_theme_dir(installed_root, name)
        if valid_dir:
            result[name] = valid_dir
    return result


def _read_json_file_safe(path: str) -> Dict:
    if not os.path.isfile(path):
        return {}
    try:
        if os.path.getsize(path) > MAX_THEME_MANIFEST_BYTES:
            if init.logger:
                init.logger.warn(f"皮肤元数据 JSON 体积超过上限 ({MAX_THEME_MANIFEST_BYTES} 字节)，已忽略: {path}")
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        if init.logger:
            init.logger.warn(f"读取皮肤元数据 JSON 失败 ({path}): {e}")
        return {}


def _find_preview_file(theme_dir: str, manifest: Dict) -> Optional[Tuple[str, str]]:
    """Locate a safe preview image inside `theme_dir` and return `(abs_path, media_type)`."""
    if not os.path.isdir(theme_dir):
        return None
    declared = manifest.get("preview")
    if isinstance(declared, str) and declared.strip():
        rel = declared.strip().lstrip("/")
        ext = os.path.splitext(rel)[1].lower()
        if ext in PREVIEW_MEDIA_TYPES:
            resolved = safe_join_under(theme_dir, rel)
            if resolved and os.path.isfile(resolved):
                return resolved, PREVIEW_MEDIA_TYPES[ext]

    for ext in PREVIEW_EXTENSIONS:
        candidate = safe_join_under(theme_dir, f"preview{ext}")
        if candidate and os.path.isfile(candidate):
            return candidate, PREVIEW_MEDIA_TYPES[ext]
    return None


def _normalize_tags(raw: Any, default: List[str]) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return list(default)


def _normalize_modes(raw: Any, default: List[str]) -> List[str]:
    if isinstance(raw, list):
        cleaned: List[str] = []
        for item in raw:
            m = str(item or "").strip().lower()
            if m in VALID_THEME_MODES and m not in cleaned:
                cleaned.append(m)
        if cleaned:
            return cleaned
    return list(default)


def _build_theme_meta(
    theme_id: str,
    theme_dir: str,
    source: str,
    *,
    effective_theme_id: str,
    saved_options_map: Dict[str, Dict],
) -> Dict:
    manifest = _read_json_file_safe(os.path.join(theme_dir, "theme.json"))
    meta_file = _read_json_file_safe(os.path.join(theme_dir, "_meta.json"))

    default_author = "Telegram-115Bot" if source == "official" else ""
    default_modes = ["system", "dark", "light"] if source == "official" else ["light", "dark"]

    name = str(manifest.get("name") or "").strip() or theme_id
    title = str(manifest.get("title") or "").strip() or name
    version = str(manifest.get("version") or "").strip() or "1.0.0"
    author = str(manifest.get("author") or "").strip() or default_author
    description = str(manifest.get("description") or "").strip()
    tags = _normalize_tags(manifest.get("tags"), [])
    api_version = str(manifest.get("api_version") or "").strip() or THEME_API_VERSION
    modes = _normalize_modes(manifest.get("modes"), default_modes)
    raw_def_mode = str(manifest.get("default_mode") or "").strip().lower()
    default_mode = raw_def_mode if raw_def_mode in VALID_THEME_MODES else "system"

    raw_default_opts = manifest.get("default_options")
    default_options = copy.deepcopy(raw_default_opts) if isinstance(raw_default_opts, dict) else {}
    saved_opts = saved_options_map.get(theme_id)
    merged_options = copy.deepcopy(default_options)
    if isinstance(saved_opts, dict):
        merged_options.update(copy.deepcopy(saved_opts))

    preview = _find_preview_file(theme_dir, manifest)
    has_preview = preview is not None
    preview_url = f"/api/v1/themes/{theme_id}/preview" if has_preview else None

    repo_url = (
        str(meta_file.get("repo_url") or "").strip()
        or str(manifest.get("repo_url") or manifest.get("repository") or manifest.get("homepage") or "").strip()
    )
    installed_at = str(meta_file.get("installed_at") or "").strip() or None

    return {
        "id": theme_id,
        "name": name,
        "title": title,
        "version": version,
        "author": author,
        "description": description,
        "tags": tags,
        "api_version": api_version,
        "modes": modes,
        "default_mode": default_mode,
        "source": source,
        "removable": source == "installed",
        "active": theme_id == effective_theme_id,
        "has_preview": has_preview,
        "preview_url": preview_url,
        "repo_url": repo_url,
        "installed_at": installed_at,
        "default_options": default_options,
        "options": merged_options,
    }


def _discover_theme_registry() -> Dict[str, Tuple[str, str]]:
    """
    Return `{theme_id: (source, abs_dir)}` across official and installed tiers.
    Protected IDs (`builtin`, `default`, `obsidian-prism`, `emerald-command`, and any official theme)
    can never be shadowed by `installed`.
    """
    registry: Dict[str, Tuple[str, str]] = {}
    official_dirs = _scan_official_theme_dirs()
    for tid, path in official_dirs.items():
        registry[tid] = ("official", path)

    protected = set(OFFICIAL_RESERVED_THEME_IDS) | set(official_dirs.keys())
    installed_dirs = _scan_installed_theme_dirs(protected_ids=protected)
    for tid, path in installed_dirs.items():
        if tid not in registry:
            registry[tid] = ("installed", path)
    return registry


def resolve_fallback_theme(
    registry: Optional[Dict[str, Tuple[str, str]]] = None,
) -> Optional[Tuple[str, str]]:
    """
    Resolve the primary safe fallback theme:
    1. `FALLBACK_THEME_ID` (`obsidian-prism`) if available with `index.html`;
    2. Next available theme in `OFFICIAL_THEME_IDS` (`emerald-command`);
    3. Any remaining valid `official` theme sorted by ID.
    Returns `(theme_id, abs_dir)` or `None` if no official themes are built yet.
    """
    reg = registry if registry is not None else _discover_theme_registry()

    def _check(tid: str) -> Optional[Tuple[str, str]]:
        entry = reg.get(tid)
        if not entry:
            return None
        _, tdir = entry
        idx = safe_join_under(tdir, "index.html")
        if idx and os.path.isfile(idx):
            return tid, tdir
        return None

    for preferred in (FALLBACK_THEME_ID, *OFFICIAL_THEME_IDS):
        hit = _check(preferred)
        if hit:
            return hit

    for tid in sorted(reg.keys()):
        source, _ = reg[tid]
        if source == "official":
            hit = _check(tid)
            if hit:
                return hit

    return None


def resolve_theme_dir(theme_id: str) -> Optional[Tuple[str, str]]:
    """Resolve `(source, abs_dir)` for a specific validated `theme_id` if present."""
    try:
        tid = validate_theme_id(theme_id, allow_normalize=False)
    except ValueError:
        return None
    return _discover_theme_registry().get(tid)


def resolve_effective_theme_info() -> Tuple[str, str, str, bool]:
    """
    Resolve currently effective theme without ever failing.
    Returns `(configured_active_theme, effective_theme_id, effective_theme_dir, fell_back)`.
    """
    web_cfg = get_web_config()
    configured = str(web_cfg.get("active_theme") or DEFAULT_THEME_ID).strip() or DEFAULT_THEME_ID
    registry = _discover_theme_registry()

    if THEME_ID_RE.fullmatch(configured) and configured in registry:
        _, theme_dir = registry[configured]
        index_path = safe_join_under(theme_dir, "index.html")
        if index_path and os.path.isfile(index_path):
            return configured, configured, theme_dir, False

    fallback = resolve_fallback_theme(registry)
    if fallback:
        fb_id, fb_dir = fallback
        return configured, fb_id, fb_dir, True

    return configured, FALLBACK_THEME_ID, os.path.join(OFFICIAL_THEMES_DIR, FALLBACK_THEME_ID), True


def get_theme_preview_file(theme_id: str) -> Optional[Tuple[str, str]]:
    """Return `(file_path, media_type)` for a theme's preview image, or None."""
    entry = resolve_theme_dir(theme_id)
    if not entry:
        return None
    _, theme_dir = entry
    manifest = _read_json_file_safe(os.path.join(theme_dir, "theme.json"))
    return _find_preview_file(theme_dir, manifest)


# ── HTML Rewriting & Static Isolation ────────────────────────────────────────

_ASSET_ATTR_RE = re.compile(
    r"""(?P<attr>\b(?:src|href)\s*=\s*)(?P<quote>["'])(?:\.?/)assets/""",
    re.IGNORECASE,
)
_ROOT_PWA_ATTR_RE = re.compile(
    r"""(?P<attr>\b(?:src|href)\s*=\s*)(?P<quote>["'])(?:\.?/)(?P<target>manifest\.webmanifest|icon\.svg|sw\.js)(?P=quote)""",
    re.IGNORECASE,
)
_EXISTING_THEME_META_RE = re.compile(
    r"""<meta\b[^>]*\bname\s*=\s*["']tg115-active-theme["'][^>]*>\s*""",
    re.IGNORECASE,
)
_EXISTING_DARKREADER_LOCK_RE = re.compile(
    r"""<meta\b[^>]*\bname\s*=\s*["']darkreader-lock["'][^>]*>\s*""",
    re.IGNORECASE,
)
_HEAD_OPEN_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_REL_MANIFEST_ATTR_RE = re.compile(
    r"""\brel\s*=\s*(?:"manifest"|'manifest'|manifest(?:\s|/>|>|$))""",
    re.IGNORECASE,
)
_CROSSORIGIN_ATTR_RE = re.compile(r"\bcrossorigin(?:\s*=|\s|/>|>|$)", re.IGNORECASE)


def _ensure_manifest_link_credentials(match: re.Match) -> str:
    """Ensure `<link rel="manifest" ...>` carries `crossorigin="use-credentials"` for WebKit/Safari."""
    tag = match.group(0)
    if not _REL_MANIFEST_ATTR_RE.search(tag):
        return tag
    if _CROSSORIGIN_ATTR_RE.search(tag):
        return tag
    if tag.endswith("/>"):
        return f'{tag[:-2].rstrip()} crossorigin="use-credentials" />'
    return f'{tag[:-1].rstrip()} crossorigin="use-credentials">'


def rewrite_theme_index_html(html_text: str, resolved_theme_id: str) -> str:
    """
    Rewrite theme `index.html` asset URLs to `/__themes/{resolved_theme_id}/...`,
    ensure `<link rel="manifest">` includes `crossorigin="use-credentials"`,
    and inject `<meta name="tg115-active-theme" content="{resolved_theme_id}">` inside `<head>`.
    Preserves original DOM structure and script loading order.
    """
    prefix = f"/__themes/{resolved_theme_id}"
    rewritten = _ASSET_ATTR_RE.sub(
        lambda m: f"{m.group('attr')}{m.group('quote')}{prefix}/assets/",
        html_text,
    )
    rewritten = _ROOT_PWA_ATTR_RE.sub(
        lambda m: f"{m.group('attr')}{m.group('quote')}{prefix}/{m.group('target')}{m.group('quote')}",
        rewritten,
    )
    rewritten = _LINK_TAG_RE.sub(_ensure_manifest_link_credentials, rewritten)

    escaped_id = html.escape(resolved_theme_id, quote=True)
    meta_tag = f'<meta name="tg115-active-theme" content="{escaped_id}">'
    lock_tag = '<meta name="darkreader-lock">'
    rewritten = _EXISTING_THEME_META_RE.sub("", rewritten)
    rewritten = _EXISTING_DARKREADER_LOCK_RE.sub("", rewritten)

    head_match = _HEAD_OPEN_RE.search(rewritten)
    if head_match:
        insert_pos = head_match.end()
        rewritten = f"{rewritten[:insert_pos]}\n    {lock_tag}\n    {meta_tag}{rewritten[insert_pos:]}"
    else:
        rewritten = f"{lock_tag}\n{meta_tag}\n{rewritten}"
    return rewritten


# ── Runtime & Management Payloads ────────────────────────────────────────────

_PUBLIC_RUNTIME_STRIPPED_META_KEYS = frozenset({
    "repo_url",
    "installed_at",
    "author",
    "tags",
    "removable",
    "default_options",
})


def get_runtime_theme_payload(
    requested_theme_id: Optional[str] = None,
    *,
    authenticated: bool = False,
) -> Dict:
    """
    Public non-sensitive theme runtime payload (safe to expose before login).
    When `authenticated=False`, ignores arbitrary `?theme_id=` (only permitting the active effective
    theme or official emergency bypass aliases) and strips non-rendering metadata (`repo_url`,
    `installed_at`, etc.).
    """
    web_cfg = get_web_config()
    theme_mode = web_cfg.get("theme_mode") or DEFAULT_THEME_MODE
    saved_options_map = web_cfg.get("theme_options") or {}

    configured_active, effective_id, effective_dir, _ = resolve_effective_theme_info()
    registry = _discover_theme_registry()

    target_id = effective_id
    if requested_theme_id:
        raw_req = str(requested_theme_id).strip().lower()
        if raw_req in BYPASS_QUERY_ALIASES:
            fb = resolve_fallback_theme(registry)
            if fb:
                target_id = fb[0]
        elif authenticated:
            try:
                cand = validate_theme_id(requested_theme_id, allow_normalize=False)
                if cand in registry:
                    target_id = cand
            except ValueError:
                pass

    if target_id in registry:
        source, target_dir = registry[target_id]
        theme_meta = _build_theme_meta(
            target_id,
            target_dir,
            source,
            effective_theme_id=target_id,
            saved_options_map=saved_options_map,
        )
    else:
        theme_meta = _build_theme_meta(
            target_id,
            effective_dir,
            "official",
            effective_theme_id=target_id,
            saved_options_map=saved_options_map,
        )

    theme_options_out = copy.deepcopy(theme_meta["options"])
    if not authenticated:
        for k in _PUBLIC_RUNTIME_STRIPPED_META_KEYS:
            theme_meta.pop(k, None)

    return {
        "api_version": THEME_API_VERSION,
        "active_theme": configured_active,
        "effective_theme": target_id,
        "theme_mode": theme_mode,
        "theme_meta": theme_meta,
        "theme_options": theme_options_out,
        "bypass_url": BYPASS_URL,
        "docs_enabled": bool(web_cfg.get("docs_enabled", False)),
    }


def _theme_catalog_sort_key(item: Dict) -> Tuple[int, int, str]:
    src_ord = SOURCE_SORT_ORDER.get(item["source"], 99)
    tid = item["id"]
    if item["source"] == "official":
        off_ord = OFFICIAL_THEME_IDS.index(tid) if tid in OFFICIAL_THEME_IDS else len(OFFICIAL_THEME_IDS)
        return (src_ord, off_ord, tid)
    return (src_ord, 0, tid)


def list_themes_payload() -> Dict:
    """Authenticated theme catalog listing across official and installed tiers."""
    web_cfg = get_web_config()
    theme_mode = web_cfg.get("theme_mode") or DEFAULT_THEME_MODE
    store_url = str(web_cfg.get("theme_store_url") or "").strip()
    saved_options_map = web_cfg.get("theme_options") or {}

    configured_active, effective_id, _, _ = resolve_effective_theme_info()
    registry = _discover_theme_registry()

    items: List[Dict] = []
    for tid, (source, theme_dir) in registry.items():
        items.append(
            _build_theme_meta(
                tid,
                theme_dir,
                source,
                effective_theme_id=effective_id,
                saved_options_map=saved_options_map,
            )
        )

    items.sort(key=_theme_catalog_sort_key)
    return {
        "active_theme": configured_active,
        "effective_theme": effective_id,
        "theme_mode": theme_mode,
        "store_url": store_url,
        "bypass_url": BYPASS_URL,
        "themes": items,
    }


def validate_theme_options_dict(options: Any) -> Dict:
    """Validate that `options` is a plain JSON-serializable dict within 64KB."""
    if not isinstance(options, dict):
        raise ValueError("皮肤选项 options 必须为 JSON 对象（键值对字典）")
    try:
        encoded = json.dumps(options, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise ValueError(f"皮肤选项 options 无法序列化为合法 JSON: {e}")
    if len(encoded) > MAX_THEME_OPTIONS_BYTES:
        raise ValueError(
            f"皮肤选项 options 体积超过上限（{len(encoded)} > {MAX_THEME_OPTIONS_BYTES} 字节，最大 64KB）"
        )
    return copy.deepcopy(options)


def activate_theme_payload(theme_id: str) -> Dict:
    """Activate a discovered theme atomically in `config.yaml`."""
    tid = validate_theme_id(theme_id, allow_normalize=False)
    with _theme_lock:
        registry = _discover_theme_registry()
        if tid not in registry:
            raise ThemeNotFoundError(f"皮肤不存在或尚未安装: {tid}")
        source, theme_dir = registry[tid]
        index_path = safe_join_under(theme_dir, "index.html")
        if not index_path or not os.path.isfile(index_path):
            raise ValueError(f"皮肤 '{tid}' 缺少入口文件 index.html，无法激活")

        update_config_fields(lambda cfg: cfg.setdefault("web", {}).__setitem__("active_theme", tid))
        saved_options_map = get_web_config().get("theme_options") or {}
        meta = _build_theme_meta(
            tid,
            theme_dir,
            source,
            effective_theme_id=tid,
            saved_options_map=saved_options_map,
        )
        return {
            "ok": True,
            "active_theme": tid,
            "effective_theme": tid,
            "theme_meta": meta,
        }


def update_theme_options_payload(
    *,
    theme_id: Optional[str] = None,
    options: Any = None,
    theme_mode: Optional[str] = None,
) -> Dict:
    """Atomically update `web.theme_mode` and/or per-theme `web.theme_options[theme_id]`."""
    validated_mode: Optional[str] = None
    if theme_mode is not None:
        if not isinstance(theme_mode, str) or theme_mode.strip().lower() not in VALID_THEME_MODES:
            raise ValueError("theme_mode 必须为 light、dark 或 system 之一")
        validated_mode = theme_mode.strip().lower()

    validated_opts: Optional[Dict] = None
    if options is not None:
        validated_opts = validate_theme_options_dict(options)

    with _theme_lock:
        _, effective_id, _, _ = resolve_effective_theme_info()
        target_id = validate_theme_id(theme_id, allow_normalize=False) if theme_id is not None else effective_id
        registry = _discover_theme_registry()
        if target_id not in registry:
            raise ThemeNotFoundError(f"皮肤不存在: {target_id}")

        def _mut(cfg: Dict) -> None:
            web = cfg.setdefault("web", {})
            if validated_mode is not None:
                web["theme_mode"] = validated_mode
            if validated_opts is not None:
                all_opts = web.get("theme_options")
                if not isinstance(all_opts, dict):
                    all_opts = {}
                else:
                    all_opts = copy.deepcopy(all_opts)
                all_opts[target_id] = copy.deepcopy(validated_opts)
                web["theme_options"] = all_opts

        if validated_mode is not None or validated_opts is not None:
            update_config_fields(_mut)

        web_cfg = get_web_config()
        source, target_dir = registry[target_id]
        meta = _build_theme_meta(
            target_id,
            target_dir,
            source,
            effective_theme_id=effective_id,
            saved_options_map=web_cfg.get("theme_options") or {},
        )
        return {
            "ok": True,
            "theme_id": target_id,
            "theme_mode": web_cfg.get("theme_mode") or DEFAULT_THEME_MODE,
            "options": copy.deepcopy(meta["options"]),
            "theme_options": copy.deepcopy(meta["options"]),
        }


def delete_theme_payload(theme_id: str) -> Dict:
    """
    Uninstall an external (`installed`) theme.
    Strictly forbids deleting `official` or reserved themes.
    If deleting the currently active theme, atomically falls back `active_theme` to `obsidian-prism`
    BEFORE deleting files.
    """
    tid = validate_theme_id(theme_id, allow_normalize=False)
    with _theme_lock:
        protected = get_protected_theme_ids()
        registry = _discover_theme_registry()

        if tid in protected or (tid in registry and registry[tid][0] == "official"):
            raise ThemeProtectionError(f"官方预置皮肤或保留皮肤 ID 禁止卸载: {tid}")

        installed_root = get_installed_themes_dir()
        target_dir = safe_join_under(installed_root, tid)
        if not target_dir or not os.path.isdir(target_dir):
            raise ThemeNotFoundError(f"未找到可卸载的外部皮肤: {tid}")

        configured_active = str(get_web_config().get("active_theme") or "").strip()
        was_active = configured_active == tid
        fallback = resolve_fallback_theme(registry)
        fallback_target_id = fallback[0] if fallback else FALLBACK_THEME_ID

        # Anti-self-lockout: always switch config back to official default BEFORE removing files
        def _mut(cfg: Dict) -> None:
            web = cfg.setdefault("web", {})
            if was_active:
                web["active_theme"] = fallback_target_id
            all_opts = web.get("theme_options")
            if isinstance(all_opts, dict) and tid in all_opts:
                all_opts.pop(tid, None)

        update_config_fields(_mut)
        shutil.rmtree(target_dir)

        new_configured, new_effective, _, _ = resolve_effective_theme_info()
        return {
            "ok": True,
            "deleted": tid,
            "fallback_to_default": was_active,
            "fallback_theme": fallback_target_id if was_active else None,
            "active_theme": new_configured,
            "effective_theme": new_effective,
        }


# ── Anti-SSRF & URL Validation ───────────────────────────────────────────────

def _is_forbidden_ip(ip_obj) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_forbidden_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_forbidden_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            for teredo_ip in ip_obj.teredo:
                if _is_forbidden_ip(teredo_ip):
                    return True
    if not ip_obj.is_global:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_nonstandard_ip_host(host: str) -> bool:
    """Reject shorthand (127.1, 127.0.1), octal (0177.0.0.1), hex (0x7f000001 / 0x7f.1), or integer IPv4 hosts."""
    if not host or ":" in host:
        return False
    labels = host.split(".")
    if not labels:
        return False
    all_numeric_like = True
    has_leading_zero = False
    has_hex_prefix = False
    for lbl in labels:
        if not lbl:
            return True
        low = lbl.lower()
        if low.startswith("0x"):
            if len(low) > 2 and all(c in "0123456789abcdef" for c in low[2:]):
                has_hex_prefix = True
                continue
            all_numeric_like = False
            break
        if lbl.isdigit():
            if len(lbl) > 1 and lbl.startswith("0"):
                has_leading_zero = True
            continue
        all_numeric_like = False
        break
    if all_numeric_like and (len(labels) != 4 or has_leading_zero or has_hex_prefix):
        return True
    return False


def _check_host_dns_safe(hostname: str, port: int = 443) -> List[str]:
    """
    Resolve DNS for `hostname` and verify ALL returned IPs are public global addresses.
    Fails closed on DNS resolution failure (never Fail-Open on OSError) and returns
    the validated public IP list for connection pinning.
    """
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"无法解析目标主机 DNS（SSRF 防护已阻断）: {hostname} ({e})") from e

    validated_ips: List[str] = []
    seen = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if "%" in ip_str:
            raise ValueError(f"禁止访问带作用域的链路本地地址: {hostname}")
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"禁止访问指向内网、保留或非公网地址的目标主机: {hostname}")
        norm_ip = str(ip_obj)
        if norm_ip not in seen:
            seen.add(norm_ip)
            validated_ips.append(norm_ip)

    if not validated_ips:
        raise ValueError(f"目标主机 DNS 未返回任何可用的公网 IP 地址: {hostname}")
    return validated_ips


def validate_store_url(store_url: Any, *, check_dns: bool = False) -> str:
    """Validate optional remote theme store URL (`""` to clear, or public `https://` on default/443 port only)."""
    if store_url is None:
        return ""
    if not isinstance(store_url, str):
        raise ValueError("store_url 必须为字符串")
    cleaned = store_url.strip()
    if not cleaned:
        return ""

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("商店地址仅支持 https:// 协议")
    if parsed.username or parsed.password:
        raise ValueError("商店地址禁止携带认证凭据")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("商店地址端口号无效")
    if port not in (None, 443):
        raise ValueError("商店地址仅允许使用默认 HTTPS 端口（443）")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("商店地址缺少有效主机名")

    forbidden_hosts = {"localhost", "localhost.localdomain", "metadata.google.internal"}
    if host in forbidden_hosts or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("禁止配置本地或内网地址作为皮肤商店（SSRF 防护）")

    # Reject integer, hex, octal, or shorthand IPv4 encodings (e.g. 127.1, 0177.0.0.1, 0x7f000001, 2130706433)
    if _is_nonstandard_ip_host(host):
        raise ValueError("禁止使用简写、八进制、十六进制或整数 IP 编码作为商店地址")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and _is_forbidden_ip(ip_obj):
        raise ValueError("禁止配置私网、回环或保留 IP 作为皮肤商店（SSRF 防护）")

    if ip_obj is None and check_dns:
        _check_host_dns_safe(host, port=port or 443)

    return cleaned


def parse_github_theme_url(url: Any) -> Tuple[str, str, Optional[str], str]:
    """
    Strictly parse GitHub theme repository URL.
    Only accepts:
      - `https://github.com/<owner>/<repo>`
      - `https://github.com/<owner>/<repo>/tree/<ref>`
    Returns `(owner, repo, ref, canonical_repo_url)`.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("请提供有效的 GitHub 仓库地址")
    raw = url.strip()
    if ".." in raw or "\\" in raw or "\x00" in raw:
        raise ValueError("GitHub 地址包含非法字符或路径穿越序列")

    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise ValueError("仅允许 https://github.com/ 开头的 GitHub 仓库地址")
    try:
        explicit_port = parsed.port
    except ValueError:
        raise ValueError("GitHub 地址包含无效端口")
    host_port_part = parsed.netloc.split("@")[-1]
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or explicit_port is not None
        or ":" in host_port_part
    ):
        raise ValueError("GitHub 地址禁止包含自定义端口或认证信息")
    if (parsed.hostname or "").lower() != "github.com":
        raise ValueError("仅允许从 github.com 安装皮肤插件（SSRF 白名单拦截）")

    segments = [seg for seg in parsed.path.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("GitHub 地址路径包含非法片段")

    if len(segments) == 2:
        owner, repo = segments[0], segments[1]
        ref: Optional[str] = None
    elif len(segments) >= 4 and segments[2] == "tree":
        owner, repo = segments[0], segments[1]
        ref = "/".join(segments[3:])
    else:
        raise ValueError(
            "仅支持 https://github.com/<owner>/<repo> 或 https://github.com/<owner>/<repo>/tree/<ref> 格式"
        )

    if repo.endswith(".git") and len(repo) > 4:
        repo = repo[:-4]

    if not GITHUB_OWNER_RE.fullmatch(owner):
        raise ValueError(f"无效的 GitHub 用户名/组织名: {owner}")
    if not GITHUB_REPO_RE.fullmatch(repo) or repo in (".", ".."):
        raise ValueError(f"无效的 GitHub 仓库名: {repo}")
    if ref is not None:
        if not GITHUB_REF_RE.fullmatch(ref) or "//" in ref or ref.startswith("/") or ref.endswith("/"):
            raise ValueError(f"无效的 GitHub 分支/标签/提交引用: {ref}")

    canonical_repo_url = f"https://github.com/{owner}/{repo}"
    return owner, repo, ref, canonical_repo_url


# ── Hardened ZIP & GitHub Theme Installation ─────────────────────────────────

def _sanitize_zip_entry_parts(raw_name: str) -> Tuple[List[str], bool]:
    """Validate raw ZIP member path against Zip-Slip and return `(parts, is_dir)`."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError("皮肤包内包含非法文件名（空路径或空字节）")
    if "\\" in raw_name:
        # Reject backslashes which can be abused for Zip-Slip across platforms
        if ".." in raw_name or raw_name.startswith("\\"):
            raise ValueError(f"检测到非法路径穿越（Zip-Slip），已拦截: {raw_name}")
        normalized = raw_name.replace("\\", "/")
    else:
        normalized = raw_name

    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"检测到绝对路径条目（Zip-Slip），已拦截: {raw_name}")

    is_dir = normalized.endswith("/")
    raw_parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in raw_parts):
        raise ValueError(f"检测到路径穿越条目（Zip-Slip），已拦截: {raw_name}")
    return raw_parts, is_dir


def _is_ignored_zip_entry(parts: List[str]) -> bool:
    if not parts:
        return True
    if parts[0] == "__MACOSX":
        return True
    if parts[-1] == ".DS_Store" or parts[-1].startswith("._"):
        return True
    return False


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return bool(mode and stat.S_ISLNK(mode))


def install_theme_from_zip_bytes(
    zip_bytes: bytes,
    *,
    filename: str = "theme.zip",
    explicit_theme_id: Optional[str] = None,
    fallback_theme_id: Optional[str] = None,
    meta_extra: Optional[Dict] = None,
) -> Dict:
    """
    Validate, safely extract, and atomically install a theme plugin from ZIP bytes into
    `<CONFIG_DIR>/themes/<theme_id>/`.
    """
    if not isinstance(zip_bytes, (bytes, bytearray)) or len(zip_bytes) == 0:
        raise ValueError("皮肤包内容为空")
    if len(zip_bytes) > MAX_ZIP_UPLOAD_BYTES:
        raise ValueError(f"皮肤包体积超过上限（最大 {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB）")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile:
        raise ValueError("上传的文件不是有效的 ZIP 压缩包")

    with zf:
        raw_infos = zf.infolist()
        if not raw_infos:
            raise ValueError("ZIP 皮肤包为空")
        if len(raw_infos) > MAX_ZIP_ENTRY_COUNT:
            raise ValueError(f"皮肤包条目总数超过上限（最多 {MAX_ZIP_ENTRY_COUNT} 个条目）")

        parsed_entries: List[Tuple[zipfile.ZipInfo, List[str], bool]] = []
        file_count = 0
        declared_uncompressed = 0

        for info in raw_infos:
            if _is_zip_symlink(info):
                raise ValueError(f"皮肤包禁止包含符号链接: {info.filename}")
            parts, is_dir = _sanitize_zip_entry_parts(info.filename)
            if _is_ignored_zip_entry(parts):
                continue
            if not is_dir:
                file_count += 1
                if file_count > MAX_ZIP_FILE_COUNT:
                    raise ValueError(f"皮肤包文件数量超过上限（最多 {MAX_ZIP_FILE_COUNT} 个文件）")
                declared_uncompressed += max(0, int(info.file_size or 0))
                if declared_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"皮肤包解压总大小超过上限（最大 {MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB）"
                    )
            parsed_entries.append((info, parts, is_dir))

        file_entries = [(info, parts) for info, parts, is_dir in parsed_entries if not is_dir]
        if not file_entries:
            raise ValueError("皮肤包内未包含有效文件")

        # Auto-strip a single top-level wrapper directory (e.g. `my-theme-main/index.html`)
        top_segments = {parts[0] for _, parts in file_entries}
        strip_wrapper = len(top_segments) == 1 and all(len(parts) >= 2 for _, parts in file_entries)

        final_files: List[Tuple[zipfile.ZipInfo, List[str]]] = []
        for info, parts in file_entries:
            rel_parts = parts[1:] if strip_wrapper else parts
            if not rel_parts or any(p in ("", ".", "..") for p in rel_parts):
                raise ValueError(f"检测到非法解压路径: {info.filename}")
            final_files.append((info, rel_parts))

        has_root_index = any(rel_parts == ["index.html"] for _, rel_parts in final_files)
        if not has_root_index:
            raise ValueError("皮肤包根目录缺少必需的入口文件 index.html")

        installed_root = get_installed_themes_dir()
        os.makedirs(installed_root, exist_ok=True)
        token = secrets.token_hex(6)
        staging_dir = os.path.join(installed_root, f".staging_{os.getpid()}_{token}")
        os.makedirs(staging_dir, exist_ok=True)

        try:
            real_staging = os.path.realpath(staging_dir)
            extracted_bytes = 0
            for info, rel_parts in final_files:
                rel_path = "/".join(rel_parts)
                dest_path = safe_join_under(real_staging, rel_path)
                if not dest_path:
                    raise ValueError(f"检测到越界解压路径（Zip-Slip），已拦截: {info.filename}")
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                with zf.open(info, "r") as src_f, open(dest_path, "wb") as dst_f:
                    while True:
                        chunk = src_f.read(65536)
                        if not chunk:
                            break
                        extracted_bytes += len(chunk)
                        if extracted_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"皮肤包实际解压体积超过上限（最大 {MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB，疑似 Zip Bomb）"
                            )
                        dst_f.write(chunk)

            # Parse or generate theme.json & resolve theme_id
            manifest_path = os.path.join(real_staging, "theme.json")
            manifest: Dict = {}
            manifest_existed = os.path.isfile(manifest_path)
            if manifest_existed:
                if os.path.getsize(manifest_path) > MAX_THEME_MANIFEST_BYTES:
                    raise ValueError(
                        f"theme.json 体积超过上限（最大 {MAX_THEME_MANIFEST_BYTES // 1024}KB）"
                    )
                try:
                    with open(manifest_path, "r", encoding="utf-8") as mf:
                        loaded = json.load(mf)
                    if not isinstance(loaded, dict):
                        raise ValueError("theme.json 根节点必须为 JSON 对象")
                    manifest = loaded
                except json.JSONDecodeError as e:
                    raise ValueError(f"theme.json JSON 语法无效: {e}")

            if explicit_theme_id is not None and str(explicit_theme_id).strip():
                resolved_id = validate_theme_id(str(explicit_theme_id), allow_normalize=True)
            elif str(manifest.get("id") or "").strip():
                resolved_id = validate_theme_id(str(manifest["id"]), allow_normalize=False)
            elif fallback_theme_id:
                resolved_id = slugify_theme_id(fallback_theme_id)
            else:
                stem = os.path.splitext(os.path.basename(filename or "custom-theme.zip"))[0]
                resolved_id = slugify_theme_id(stem)

            with _theme_lock:
                protected = get_protected_theme_ids()
                if resolved_id in protected:
                    raise ValueError(f"禁止覆盖官方或系统保留皮肤 ID: {resolved_id}")

                if not manifest_existed:
                    manifest = {
                        "id": resolved_id,
                        "name": resolved_id,
                        "title": resolved_id,
                        "version": "1.0.0",
                        "author": "Custom",
                        "description": "通过皮肤包安装的自定义皮肤",
                        "tags": ["custom"],
                        "api_version": THEME_API_VERSION,
                        "modes": ["light", "dark"],
                        "default_mode": "system",
                        "default_options": {},
                    }
                    with open(manifest_path, "w", encoding="utf-8") as mf:
                        json.dump(manifest, mf, ensure_ascii=False, indent=2)

                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                meta_payload = {
                    "source_type": "zip",
                    "filename": os.path.basename(filename or "theme.zip"),
                    "installed_at": now_iso,
                }
                if isinstance(meta_extra, dict):
                    meta_payload.update({k: v for k, v in meta_extra.items() if v is not None})
                with open(os.path.join(real_staging, "_meta.json"), "w", encoding="utf-8") as meta_f:
                    json.dump(meta_payload, meta_f, ensure_ascii=False, indent=2)

                target_dir = os.path.join(installed_root, resolved_id)
                backup_dir = os.path.join(installed_root, f".backup_{resolved_id}_{token}")
                moved_backup = False
                swap_succeeded = False
                try:
                    if os.path.exists(target_dir):
                        os.rename(target_dir, backup_dir)
                        moved_backup = True
                    os.rename(real_staging, target_dir)
                    swap_succeeded = True
                except Exception:
                    if moved_backup and os.path.exists(backup_dir) and not os.path.exists(target_dir):
                        try:
                            os.rename(backup_dir, target_dir)
                        except Exception as rb_err:
                            if init.logger:
                                init.logger.error(
                                    f"皮肤 {resolved_id} 安装失败且回滚旧版本失败，已保留备份目录供手动恢复 ({backup_dir}): {rb_err}"
                                )
                    raise
                finally:
                    if swap_succeeded and moved_backup and os.path.exists(backup_dir):
                        shutil.rmtree(backup_dir, ignore_errors=True)

                _, effective_id, _, _ = resolve_effective_theme_info()
                saved_options_map = get_web_config().get("theme_options") or {}
                theme_meta = _build_theme_meta(
                    resolved_id,
                    os.path.realpath(target_dir),
                    "installed",
                    effective_theme_id=effective_id,
                    saved_options_map=saved_options_map,
                )
                return {
                    "ok": True,
                    "theme_id": resolved_id,
                    "theme": theme_meta,
                }
        finally:
            if os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)


def _validate_github_download_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"检测到非法重定向端口，已拦截: {url}")
    host_port_part = parsed.netloc.split("@")[-1]
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or port is not None
        or ":" in host_port_part
        or (parsed.hostname or "").lower() not in ALLOWED_GITHUB_DOWNLOAD_HOSTS
    ):
        raise ValueError(f"检测到非白名单重定向目标或含显式端口/认证信息，已拦截: {url}")
    return url


def _resolve_pinned_ips_for_url(url: str) -> Tuple[str, List[str]]:
    """Resolve and validate the exact public IP list to pin for an HTTPS target URL (single lookup per hop)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("远程 URL 缺少有效主机名")
    try:
        port = parsed.port or 443
    except ValueError:
        raise ValueError("远程 URL 端口无效")
    if port != 443:
        raise ValueError("仅允许连接标准 HTTPS 443 端口")
    if _is_nonstandard_ip_host(host):
        raise ValueError(f"禁止使用非标准 IP 编码主机名: {host}")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"禁止连接非公网 IP 地址: {host}")
        return host, [str(ip_obj)]

    validated_ips = _check_host_dns_safe(host, port=port)
    return host, validated_ips


class _PinnedIPHTTPAdapter(HTTPAdapter):
    """
    HTTPAdapter that pins socket connections strictly to pre-validated public IP(s),
    eliminating DNS Rebinding TOCTOU while preserving the original Host header and TLS SNI.
    """

    def __init__(self, expected_host: str, pinned_ips: List[str], **kwargs):
        self._expected_host = expected_host.lower().rstrip(".")
        self._pinned_ips = list(pinned_ips)
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        expected_host = self._expected_host
        pinned_ips = list(self._pinned_ips)

        class _PinnedHTTPSConnection(urllib3.connection.HTTPSConnection):
            def _new_conn(self):
                conn_host = (self.host or "").lower().rstrip(".")
                if conn_host != expected_host:
                    raise ValueError(f"目标主机与已验证主机不一致，已拒绝连接: {self.host}")
                last_err: Optional[Exception] = None
                for target_ip in pinned_ips:
                    ip_obj = ipaddress.ip_address(target_ip)
                    if _is_forbidden_ip(ip_obj):
                        raise ValueError(f"禁止连接到非公网 IP: {target_ip}")
                    try:
                        return urllib3.util.connection.create_connection(
                            (target_ip, self.port),
                            self.timeout,
                            source_address=self.source_address,
                            socket_options=self.socket_options,
                        )
                    except OSError as e:
                        last_err = e
                if isinstance(last_err, socket.timeout):
                    raise urllib3.exceptions.ConnectTimeoutError(
                        self,
                        f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
                    ) from last_err
                raise urllib3.exceptions.NewConnectionError(
                    self, f"Failed to establish a new connection: {last_err}"
                ) from last_err

        class _PinnedHTTPSConnectionPool(urllib3.connectionpool.HTTPSConnectionPool):
            ConnectionCls = _PinnedHTTPSConnection

        self._pool_connections = connections
        self._pool_maxsize = maxsize
        self._pool_block = block
        pinned_pool_kwargs = dict(pool_kwargs)
        pinned_pool_kwargs.setdefault("assert_hostname", expected_host)
        pinned_pool_kwargs.setdefault("server_hostname", expected_host)
        self.poolmanager = urllib3.PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pinned_pool_kwargs,
        )
        self.poolmanager.pool_classes_by_scheme = {
            "https": _PinnedHTTPSConnectionPool,
        }


def _close_response_and_session(resp: Any, session: Any) -> None:
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass
    sess_close = getattr(session, "close", None)
    if callable(sess_close):
        try:
            sess_close()
        except Exception:
            pass


def _safe_http_get(url: str, *, headers: Dict, timeout: Tuple[int, int], validate_url_fn, max_redirects: int = 4):
    """
    Execute streaming HTTPS GET while validating EVERY hop BEFORE connecting and pinning the
    TCP socket to the validated public IP(s) via `_PinnedIPHTTPAdapter` (eliminates DNS Rebinding & 302 SSRF).
    """
    current_url = url
    for _ in range(max_redirects + 1):
        current_url = validate_url_fn(current_url)
        host, pinned_ips = _resolve_pinned_ips_for_url(current_url)

        session = requests.Session()
        session.trust_env = False
        adapter = _PinnedIPHTTPAdapter(host, pinned_ips)
        session.mount("https://", adapter)

        req_headers = dict(headers or {})
        if not any(k.lower() == "host" for k in req_headers):
            req_headers["Host"] = f"[{host}]" if ":" in host else host

        try:
            resp = session.get(
                current_url,
                headers=req_headers,
                stream=True,
                timeout=timeout,
                allow_redirects=False,
            )
        except Exception:
            _close_response_and_session(None, session)
            raise

        status_code = int(getattr(resp, "status_code", 0) or 0)
        if status_code in (301, 302, 303, 307, 308):
            resp_headers = getattr(resp, "headers", None) or {}
            loc = resp_headers.get("Location") or resp_headers.get("location")
            _close_response_and_session(resp, session)
            if not loc:
                raise RuntimeError(f"远程服务返回无效重定向（HTTP {status_code}）")
            current_url = urllib.parse.urljoin(current_url, str(loc).strip())
            continue

        final_url = getattr(resp, "url", None)
        if isinstance(final_url, str) and final_url.startswith(("http://", "https://")):
            try:
                validate_url_fn(final_url)
            except Exception:
                _close_response_and_session(resp, session)
                raise

        orig_close = getattr(resp, "close", None)

        def _wrapped_close(_orig=orig_close, _sess=session):
            if callable(_orig):
                try:
                    _orig()
                except Exception:
                    pass
            sess_close = getattr(_sess, "close", None)
            if callable(sess_close):
                try:
                    sess_close()
                except Exception:
                    pass

        try:
            resp.close = _wrapped_close
        except Exception:
            pass
        return resp
    raise RuntimeError("远程请求重定向次数过多")


def _download_github_zipball(owner: str, repo: str, ref: Optional[str]) -> bytes:
    if ref:
        candidate_urls = [
            f"https://codeload.github.com/{owner}/{repo}/zip/{ref}",
            f"https://api.github.com/repos/{owner}/{repo}/zipball/{ref}",
        ]
    else:
        candidate_urls = [
            f"https://codeload.github.com/{owner}/{repo}/zip/HEAD",
            f"https://api.github.com/repos/{owner}/{repo}/zipball",
        ]

    headers = {
        "User-Agent": "Telegram-115Bot-ThemeInstaller/1.0",
        "Accept": "application/zip, application/octet-stream, */*",
    }
    last_err: Optional[str] = None

    for idx, dl_url in enumerate(candidate_urls):
        try:
            resp = _safe_http_get(
                dl_url,
                headers=headers,
                timeout=(10, 30),
                validate_url_fn=_validate_github_download_url,
            )
        except ValueError:
            raise
        except requests.RequestException as e:
            last_err = f"下载 GitHub 皮肤包网络异常: {e}"
            continue

        try:
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code == 404 and idx + 1 < len(candidate_urls):
                last_err = f"GitHub 返回 404 ({dl_url})"
                continue
            if status_code != 200:
                raise RuntimeError(f"从 GitHub 下载皮肤包失败（HTTP {status_code}）")

            resp_headers = getattr(resp, "headers", None) or {}
            content_len_raw = resp_headers.get("Content-Length") or resp_headers.get("content-length")
            if content_len_raw is not None:
                try:
                    if int(content_len_raw) > MAX_ZIP_UPLOAD_BYTES:
                        raise ValueError(
                            f"GitHub 皮肤包体积超过上限（最大 {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB）"
                        )
                except (TypeError, ValueError) as exc:
                    if isinstance(exc, ValueError) and "超过上限" in str(exc):
                        raise

            buf = io.BytesIO()
            total = 0
            iter_fn = getattr(resp, "iter_content", None)
            got_chunks = False
            if callable(iter_fn):
                for chunk in iter_fn(chunk_size=65536):
                    if not chunk:
                        continue
                    got_chunks = True
                    total += len(chunk)
                    if total > MAX_ZIP_UPLOAD_BYTES:
                        raise ValueError(
                            f"GitHub 皮肤包下载体积超过上限（最大 {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB）"
                        )
                    buf.write(chunk)

            if not got_chunks:
                raw_content = getattr(resp, "content", b"")
                if isinstance(raw_content, (bytes, bytearray)) and raw_content:
                    if len(raw_content) > MAX_ZIP_UPLOAD_BYTES:
                        raise ValueError(
                            f"GitHub 皮肤包体积超过上限（最大 {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB）"
                        )
                    buf.write(raw_content)

            return buf.getvalue()
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    raise RuntimeError(last_err or "从 GitHub 下载皮肤包失败")


def install_theme_from_github_url(url: str, *, explicit_theme_id: Optional[str] = None) -> Dict:
    """Validate GitHub URL against SSRF whitelist, download zipball, and install atomically."""
    owner, repo, ref, canonical_repo_url = parse_github_theme_url(url)
    zip_bytes = _download_github_zipball(owner, repo, ref)
    return install_theme_from_zip_bytes(
        zip_bytes,
        filename=f"{repo}.zip",
        explicit_theme_id=explicit_theme_id,
        fallback_theme_id=repo,
        meta_extra={
            "source_type": "github",
            "repo_url": canonical_repo_url,
            "ref": ref or "HEAD",
        },
    )


# ── Remote Theme Store Proxy & Cache ─────────────────────────────────────────

def update_theme_store_url_payload(store_url: str) -> Dict:
    """Validate and atomically persist `web.theme_store_url`."""
    cleaned = validate_store_url(store_url, check_dns=False)
    update_config_fields(lambda cfg: cfg.setdefault("web", {}).__setitem__("theme_store_url", cleaned))
    reset_theme_store_cache()
    return {
        "ok": True,
        "store_url": cleaned,
    }


def _safe_https_or_empty(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme.lower() == "https" and parsed.hostname:
        return s
    return ""


def _normalize_store_themes(raw_payload: Any, installed_ids: set) -> Tuple[str, List[Dict]]:
    schema = "tg115-theme-store/v1"
    raw_items: List[Any] = []
    if isinstance(raw_payload, dict):
        schema = str(raw_payload.get("schema") or schema).strip() or schema
        themes_val = raw_payload.get("themes")
        if isinstance(themes_val, list):
            raw_items = themes_val
    elif isinstance(raw_payload, list):
        raw_items = raw_payload
    else:
        raise ValueError("商店索引 JSON 格式无效（需包含 themes 数组）")

    normalized: List[Dict] = []
    seen = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "").strip().lower()
        if not THEME_ID_RE.fullmatch(raw_id) or raw_id in seen:
            continue
        seen.add(raw_id)
        name = str(item.get("name") or raw_id).strip() or raw_id
        title = str(item.get("title") or name).strip() or name
        raw_def_mode = str(item.get("default_mode") or "system").strip().lower()
        normalized.append({
            "id": raw_id,
            "name": name,
            "title": title,
            "version": str(item.get("version") or "1.0.0").strip() or "1.0.0",
            "author": str(item.get("author") or "").strip(),
            "description": str(item.get("description") or "").strip(),
            "tags": _normalize_tags(item.get("tags"), []),
            "api_version": str(item.get("api_version") or THEME_API_VERSION).strip() or THEME_API_VERSION,
            "modes": _normalize_modes(item.get("modes"), ["light", "dark"]),
            "default_mode": raw_def_mode if raw_def_mode in VALID_THEME_MODES else "system",
            "preview_url": _safe_https_or_empty(item.get("preview_url") or item.get("preview")),
            "repo_url": _safe_https_or_empty(item.get("repo_url") or item.get("repository") or item.get("github")),
            "zip_url": _safe_https_or_empty(item.get("zip_url") or item.get("download_url")),
            "installed": raw_id in installed_ids,
        })
    return schema, normalized


def get_theme_store_payload(force: bool = False) -> Dict:
    """Fetch and normalize remote HTTPS theme store manifest with 5-minute in-memory cache."""
    store_url = str(get_web_config().get("theme_store_url") or "").strip()
    if not store_url:
        return {
            "ok": True,
            "store_url": "",
            "themes": [],
            "cached": False,
            "error": None,
        }

    installed_ids = set(_discover_theme_registry().keys())

    if not force:
        with _store_cache_lock:
            cached_entry = _store_cache.get(store_url)
            if cached_entry is not None:
                cached_at, cached_payload = cached_entry
                if (time.monotonic() - cached_at) < STORE_CACHE_TTL_SECONDS:
                    res = copy.deepcopy(cached_payload)
                    res["cached"] = True
                    for item in res.get("themes") or []:
                        item["installed"] = item.get("id") in installed_ids
                    return res

    try:
        safe_url = validate_store_url(store_url, check_dns=False)
        resp = _safe_http_get(
            safe_url,
            headers={
                "User-Agent": "Telegram-115Bot-ThemeStore/1.0",
                "Accept": "application/json",
            },
            timeout=(5, 10),
            validate_url_fn=lambda u: validate_store_url(u, check_dns=False),
        )
        try:
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code != 200:
                raise RuntimeError(f"远程商店返回 HTTP {status_code}")

            buf = io.BytesIO()
            total = 0
            iter_fn = getattr(resp, "iter_content", None)
            got_chunks = False
            if callable(iter_fn):
                for chunk in iter_fn(chunk_size=32768):
                    if not chunk:
                        continue
                    got_chunks = True
                    total += len(chunk)
                    if total > MAX_STORE_JSON_BYTES:
                        raise ValueError("远程商店 JSON 响应体积超过 2MB 上限")
                    buf.write(chunk)
            if not got_chunks:
                raw_content = getattr(resp, "content", None)
                if isinstance(raw_content, (bytes, bytearray)) and raw_content:
                    if len(raw_content) > MAX_STORE_JSON_BYTES:
                        raise ValueError("远程商店 JSON 响应体积超过 2MB 上限")
                    buf.write(raw_content)
                elif callable(getattr(resp, "json", None)):
                    parsed_json = resp.json()
                    buf = None
                else:
                    raise ValueError("远程商店响应内容为空")

            if buf is not None:
                parsed_json = json.loads(buf.getvalue().decode("utf-8"))
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        schema, themes = _normalize_store_themes(parsed_json, installed_ids)
        payload = {
            "ok": True,
            "store_url": safe_url,
            "schema": schema,
            "themes": themes,
            "cached": False,
            "error": None,
        }
        with _store_cache_lock:
            _store_cache[store_url] = (time.monotonic(), copy.deepcopy(payload))
        return payload
    except Exception as e:
        if init.logger:
            init.logger.warn(f"拉取远程皮肤商店失败 ({store_url}): {e}")
        return {
            "ok": False,
            "store_url": store_url,
            "schema": None,
            "themes": [],
            "cached": False,
            "error": f"拉取皮肤商店失败: {e}",
        }
