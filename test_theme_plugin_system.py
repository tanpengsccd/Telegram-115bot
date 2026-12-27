# -*- coding: utf-8 -*-
"""Comprehensive tests for CFSM-Style Theme Plugin Engine v1 (discovery, runtime, isolation, preview, fallback, ZIP/GitHub install, deletion, store & SSRF guards)."""

import io
import json
import os
import shutil
import stat
import sys
import zipfile
from unittest.mock import MagicMock, patch

import pytest
import yaml

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init


class _CaptureLogger:
    def __init__(self):
        self.warnings = []
        self.infos = []
        self.errors = []

    def debug(self, msg, *a, **kw): pass
    def info(self, msg, *a, **kw): self.infos.append(str(msg))
    def warn(self, msg, *a, **kw): self.warnings.append(str(msg))
    def warning(self, msg, *a, **kw): self.warnings.append(str(msg))
    def error(self, msg, *a, **kw): self.errors.append(str(msg))


def _make_zip_bytes(entries):
    """Create an in-memory ZIP from list of `(arcname, content_bytes_or_str[, external_attr])`."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in entries:
            if len(item) == 2:
                arcname, data = item
                ext_attr = None
            else:
                arcname, data, ext_attr = item
            payload = data.encode("utf-8") if isinstance(data, str) else data
            zi = zipfile.ZipInfo(arcname)
            zi.compress_type = zipfile.ZIP_DEFLATED
            if ext_attr is not None:
                zi.external_attr = ext_attr
            zf.writestr(zi, payload)
    return buf.getvalue()


def _create_theme_dir(parent_dir: str, theme_id: str, *, manifest=None, index_html=None, assets=None, preview=None):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    if index_html is not None:
        with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
            f.write(index_html)
    if manifest is not None:
        with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    if assets:
        assets_dir = os.path.join(tdir, "assets")
        os.makedirs(assets_dir, exist_ok=True)
        for fname, content in assets.items():
            full = os.path.join(assets_dir, fname)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            mode = "wb" if isinstance(content, (bytes, bytearray)) else "w"
            with open(full, mode, encoding=None if mode == "wb" else "utf-8") as f:
                f.write(content)
    if preview:
        p_name, p_bytes = preview
        with open(os.path.join(tdir, p_name), "wb") as f:
            f.write(p_bytes)
    return tdir


@pytest.fixture
def theme_env(tmp_path, monkeypatch):
    """Fully isolated config/db/official-themes/installed-themes test harness."""
    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    official_dir = tmp_path / "official_themes"
    cfg_dir.mkdir()
    tmp_dir.mkdir()
    official_dir.mkdir()

    old = (
        init.CONFIG,
        init.TEMP,
        init.CONFIG_FILE,
        init.DB_FILE,
        init.TOKEN_FILE,
        init.LOG_FILE,
        init.bot_config,
        init.logger,
    )

    logger = _CaptureLogger()
    init.CONFIG = str(cfg_dir)
    init.TEMP = str(tmp_dir)
    init.CONFIG_FILE = str(cfg_dir / "config.yaml")
    init.DB_FILE = str(cfg_dir / "db.db")
    init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
    init.LOG_FILE = str(tmp_dir / "115bot.log")
    init.logger = logger

    # Seed two official bundled themes inside isolated official_dir
    _create_theme_dir(
        str(official_dir),
        "obsidian-prism",
        manifest={
            "id": "obsidian-prism",
            "name": "Obsidian Prism",
            "title": "黑曜棱镜",
            "version": "1.0.0",
            "author": "Telegram-115Bot",
            "description": "官方深邃棱镜皮肤",
            "tags": ["official", "dark", "light"],
            "api_version": "1",
            "modes": ["system", "dark", "light"],
            "default_mode": "system",
            "default_options": {"accent": "violet", "density": "comfortable"},
        },
        index_html=(
            '<!doctype html><html><head><title>Obsidian Prism</title>'
            '<link rel="icon" href="/icon.svg">'
            '<link rel="manifest" href="/manifest.webmanifest">'
            '<script type="module" src="./assets/prism-A1b2C3d4.js"></script>'
            '<link rel="stylesheet" href="/assets/prism-E5f6G7h8.css">'
            '<script src="/sw.js"></script>'
            '</head><body><div id="app">OBSIDIAN_BODY</div></body></html>'
        ),
        assets={
            "prism-A1b2C3d4.js": "console.log('obsidian-prism');",
            "prism-E5f6G7h8.css": "body{color:#fff;}",
            "inter.woff2": b"wOF2FAKEFONTBYTES",
        },
        preview=("preview.svg", b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>'),
    )
    _create_theme_dir(
        str(official_dir),
        "emerald-command",
        manifest={
            "id": "emerald-command",
            "name": "Emerald Command",
            "title": "翡翠指挥台",
            "version": "1.1.0",
            "author": "Telegram-115Bot",
            "description": "官方翡翠高密控制台皮肤",
            "tags": ["official", "emerald"],
            "api_version": "1",
            "modes": ["system", "dark", "light"],
            "default_mode": "dark",
            "default_options": {"accent": "emerald", "compact": True},
        },
        index_html=(
            '<!doctype html><html><head><title>Emerald Command</title>'
            '<script type="module" src="/assets/emerald-99887766.js"></script>'
            '</head><body><div id="app">EMERALD_BODY</div></body></html>'
        ),
        assets={
            "emerald-99887766.js": "console.log('emerald-command');",
        },
    )

    from app.core.config_store import build_default_config, save_config_atomic
    from app.web import themes as themes_mod
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches
    from app.web.app import create_web_app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(themes_mod, "OFFICIAL_THEMES_DIR", str(official_dir))

    cfg = build_default_config()
    cfg["web"].update({
        "enabled": True,
        "username": "admin",
        "password": "",
        "password_hash": hash_password("theme_test_pass_123"),
        "session_secret": "a" * 64,
        "api_key": "t115_theme_engine_test_key_0001",
        "initialized": True,
        "active_theme": "obsidian-prism",
        "theme_mode": "system",
        "theme_store_url": "",
        "theme_options": {},
    })
    save_config_atomic(cfg, config_file=init.CONFIG_FILE)
    init.init_db()
    reset_web_caches()

    client = TestClient(create_web_app())
    headers = {"X-API-Key": "t115_theme_engine_test_key_0001"}

    try:
        yield {
            "client": client,
            "headers": headers,
            "cfg_dir": str(cfg_dir),
            "official_dir": str(official_dir),
            "installed_dir": str(cfg_dir / "themes"),
            "logger": logger,
            "themes_mod": themes_mod,
        }
    finally:
        reset_web_caches()
        (
            init.CONFIG,
            init.TEMP,
            init.CONFIG_FILE,
            init.DB_FILE,
            init.TOKEN_FILE,
            init.LOG_FILE,
            init.bot_config,
            init.logger,
        ) = old


def test_01_discovery_ordering_preview_and_reserved_shadow_protection(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]
    installed_dir = theme_env["installed_dir"]

    # Create two valid installed themes + illicit installed dirs trying to shadow reserved/official IDs
    _create_theme_dir(
        installed_dir,
        "zeta-theme",
        manifest={"id": "zeta-theme", "name": "Zeta", "title": "泽塔皮肤"},
        index_html="<html><head></head><body>ZETA</body></html>",
    )
    _create_theme_dir(
        installed_dir,
        "alpha-theme",
        manifest={"id": "alpha-theme", "name": "Alpha", "title": "阿尔法皮肤"},
        index_html="<html><head></head><body>ALPHA</body></html>",
    )
    for illicit in ("obsidian-prism", "builtin", "default"):
        _create_theme_dir(
            installed_dir,
            illicit,
            manifest={"id": illicit, "name": "Evil Shadow", "title": "恶意覆盖"},
            index_html="<html><head></head><body>EVIL</body></html>",
        )

    # Catalog requires authentication
    assert client.get("/api/v1/themes").status_code == 401

    resp = client.get("/api/v1/themes", headers=hdr)
    assert resp.status_code == 200
    data = resp.json()
    assert data["active_theme"] == "obsidian-prism"
    assert data["effective_theme"] == "obsidian-prism"
    assert data["theme_mode"] == "system"
    assert data["bypass_url"] == "/?theme=obsidian-prism"

    ids = [t["id"] for t in data["themes"]]
    # Ordering: official (obsidian-prism -> emerald-command) -> installed (alphabetical); NO builtin!
    assert ids == ["obsidian-prism", "emerald-command", "alpha-theme", "zeta-theme"]

    by_id = {t["id"]: t for t in data["themes"]}
    assert "builtin" not in by_id
    assert "default" not in by_id
    required_keys = {
        "id", "name", "title", "version", "author", "description", "tags",
        "api_version", "modes", "default_mode", "source", "removable", "active",
        "has_preview", "preview_url", "repo_url", "installed_at", "default_options", "options",
    }
    for item in data["themes"]:
        assert required_keys.issubset(item.keys())

    # Official themes are not removable and NOT shadowed by installed directories
    assert by_id["obsidian-prism"]["source"] == "official"
    assert by_id["obsidian-prism"]["title"] == "黑曜棱镜"
    assert by_id["obsidian-prism"]["removable"] is False
    assert by_id["obsidian-prism"]["active"] is True
    assert by_id["obsidian-prism"]["has_preview"] is True
    assert by_id["obsidian-prism"]["preview_url"] == "/api/v1/themes/obsidian-prism/preview"
    assert by_id["emerald-command"]["source"] == "official"
    assert by_id["emerald-command"]["removable"] is False
    assert by_id["emerald-command"]["active"] is False

    # Installed themes are removable
    assert by_id["alpha-theme"]["source"] == "installed"
    assert by_id["alpha-theme"]["removable"] is True

    # Preview endpoint is public (no auth) and returns SVG or 404 when missing
    r_prev = client.get("/api/v1/themes/obsidian-prism/preview")
    assert r_prev.status_code == 200
    assert "image/svg+xml" in (r_prev.headers.get("content-type") or "")
    assert client.get("/api/v1/themes/emerald-command/preview").status_code == 404
    assert client.get("/api/v1/themes/does-not-exist/preview").status_code == 404


def test_02_runtime_endpoint_is_public_and_nonsensitive(theme_env):
    client = theme_env["client"]

    # Accessible WITHOUT auth cookie or API key
    resp = client.get("/api/v1/themes/runtime")
    assert resp.status_code == 200
    body = resp.json()
    assert body["api_version"] == "1"
    assert body["active_theme"] == "obsidian-prism"
    assert body["effective_theme"] == "obsidian-prism"
    assert body["theme_mode"] == "system"
    assert body["bypass_url"] == "/?theme=obsidian-prism"
    assert body["theme_meta"]["id"] == "obsidian-prism"
    assert body["theme_options"] == {"accent": "violet", "density": "comfortable"}

    # Ensure zero credential leakage and stripped non-rendering metadata on public runtime
    assert "repo_url" not in body["theme_meta"]
    assert "installed_at" not in body["theme_meta"]
    dumped = json.dumps(body)
    assert "t115_theme_engine_test_key_0001" not in dumped
    assert "pbkdf2_sha256" not in dumped


def test_03_activate_and_isolated_theme_options_validation(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]

    # Activate emerald-command
    r_act = client.post("/api/v1/themes/activate", json={"theme_id": "emerald-command"}, headers=hdr)
    assert r_act.status_code == 200
    assert r_act.json()["active_theme"] == "emerald-command"
    assert r_act.json()["effective_theme"] == "emerald-command"

    # Verify persisted to config.yaml + operation audit logged
    disk_cfg = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
    assert disk_cfg["web"]["active_theme"] == "emerald-command"
    ops = client.get("/api/v1/operations", headers=hdr).json()["items"]
    assert any(op["action"] == "切换Web皮肤" for op in ops)

    # Non-existent theme activation rejected with 404; invalid id rejected with 400
    assert client.post("/api/v1/themes/activate", json={"theme_id": "unknown-skin"}, headers=hdr).status_code == 404
    assert client.post("/api/v1/themes/activate", json={"theme_id": "../evil"}, headers=hdr).status_code == 400

    # Per-theme isolated options + theme_mode update
    r_opt1 = client.patch(
        "/api/v1/themes/options",
        json={"theme_id": "emerald-command", "options": {"accent": "teal", "sidebar": "slim"}, "theme_mode": "dark"},
        headers=hdr,
    )
    assert r_opt1.status_code == 200
    assert r_opt1.json()["theme_mode"] == "dark"
    assert r_opt1.json()["options"] == {"accent": "teal", "compact": True, "sidebar": "slim"}

    r_opt2 = client.patch(
        "/api/v1/themes/options",
        json={"theme_id": "obsidian-prism", "options": {"accent": "amber"}},
        headers=hdr,
    )
    assert r_opt2.status_code == 200
    assert r_opt2.json()["options"] == {"accent": "amber", "density": "comfortable"}

    # Verify isolation on runtime & catalog
    rt = client.get("/api/v1/themes/runtime").json()
    assert rt["effective_theme"] == "emerald-command"
    assert rt["theme_mode"] == "dark"
    assert rt["theme_options"] == {"accent": "teal", "compact": True, "sidebar": "slim"}
    assert "density" not in rt["theme_options"]

    # Reject invalid theme_mode, non-dict options, and >64KB options
    assert client.patch("/api/v1/themes/options", json={"theme_mode": "neon"}, headers=hdr).status_code == 400
    assert client.patch("/api/v1/themes/options", json={"options": ["not", "an", "object"]}, headers=hdr).status_code == 400
    assert client.patch("/api/v1/themes/options", json={"options": "plain-string"}, headers=hdr).status_code == 400
    huge_opts = {"blob": "x" * 70000}
    r_huge = client.patch("/api/v1/themes/options", json={"options": huge_opts}, headers=hdr)
    assert r_huge.status_code == 400
    assert "64KB" in r_huge.json()["detail"]

    # Verify PUT /api/v1/config preserves theme fields & clean_policy.less_than
    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_put = client.put("/api/v1/config", json={"log_level": "debug"}, headers=hdr)
        assert r_put.status_code == 200
    disk_after = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
    assert disk_after["clean_policy"]["less_than"] == "100M"
    assert disk_after["web"]["active_theme"] == "emerald-command"
    assert disk_after["web"]["theme_mode"] == "dark"
    assert disk_after["web"]["theme_options"]["emerald-command"]["accent"] == "teal"
    assert disk_after["web"]["theme_options"]["obsidian-prism"]["accent"] == "amber"


def test_04_official_bypass_html_rewrite_and_asset_isolation(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]

    # Active theme is obsidian-prism -> root HTML rewrites all asset/PWA URLs to /__themes/obsidian-prism/...
    r_active = client.get("/")
    assert r_active.status_code == 200
    assert "OBSIDIAN_BODY" in r_active.text
    assert '<meta name="tg115-active-theme" content="obsidian-prism">' in r_active.text
    assert 'src="/__themes/obsidian-prism/assets/prism-A1b2C3d4.js"' in r_active.text
    assert 'href="/__themes/obsidian-prism/assets/prism-E5f6G7h8.css"' in r_active.text
    assert 'href="/__themes/obsidian-prism/icon.svg"' in r_active.text
    assert 'href="/__themes/obsidian-prism/manifest.webmanifest"' in r_active.text
    assert 'src="/__themes/obsidian-prism/sw.js"' in r_active.text
    assert "no-cache" in (r_active.headers.get("cache-control") or "")
    assert "x-theme-fallback" not in {k.lower() for k in r_active.headers.keys()}

    # Scoped theme assets: immutable cache on hashed assets, font/woff2 media type, traversal blocked
    r_js = client.get("/__themes/obsidian-prism/assets/prism-A1b2C3d4.js")
    assert r_js.status_code == 200
    assert "obsidian-prism" in r_js.text
    assert "immutable" in (r_js.headers.get("cache-control") or "")
    assert "max-age=31536000" in (r_js.headers.get("cache-control") or "")
    assert r_js.headers.get("x-content-type-options") == "nosniff"

    r_woff2 = client.get("/__themes/obsidian-prism/assets/inter.woff2")
    assert r_woff2.status_code == 200
    assert r_woff2.headers.get("content-type") == "font/woff2"
    assert r_woff2.headers.get("x-content-type-options") == "nosniff"

    # P0-09: SVG assets carry strict CSP & nosniff; .html / theme.json / _meta.json are blocked on /__themes/
    r_svg = client.get("/__themes/obsidian-prism/preview.svg")
    assert r_svg.status_code == 200
    assert r_svg.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'none'" in (r_svg.headers.get("content-security-policy") or "")

    assert client.get("/__themes/obsidian-prism/index.html").status_code == 403
    assert client.get("/__themes/obsidian-prism/theme.json").status_code == 403
    assert client.get("/__themes/emerald-command/assets/emerald-99887766.js").status_code == 403

    # URL-encoded path traversal reaches FastAPI directly and MUST return 404
    assert client.get("/__themes/obsidian-prism/%2e%2e/%2e%2e/etc/passwd").status_code == 404
    assert client.get("/__themes/%2e%2e/themes/obsidian-prism/index.html").status_code == 404
    assert theme_env["themes_mod"].safe_join_under(
        os.path.join(theme_env["official_dir"], "obsidian-prism"),
        "../../etc/passwd",
    ) is None

    # Switch active theme to emerald-command so emergency bypass clearly differs from active theme
    assert client.post("/api/v1/themes/activate", json={"theme_id": "emerald-command"}, headers=hdr).status_code == 200
    assert "EMERALD_BODY" in client.get("/").text

    # Emergency bypass `/?theme=obsidian-prism`, `/?theme=default`, and legacy bookmark `/?theme=builtin`
    # all work WITHOUT login and force-route to obsidian-prism
    for alias in ("obsidian-prism", "default", "builtin"):
        r_bypass = client.get(f"/?theme={alias}")
        assert r_bypass.status_code == 200
        assert '<meta name="tg115-active-theme" content="obsidian-prism">' in r_bypass.text
        assert "/__themes/obsidian-prism/assets/" in r_bypass.text
        assert "OBSIDIAN_BODY" in r_bypass.text
        assert "EMERALD_BODY" not in r_bypass.text

    # Dynamic `/assets/*` honors the bypass cookie set by `/?theme=...`
    # Requesting emerald-command's asset under bypass returns 404 (isolated!), obsidian-prism's returns 200
    assert client.get("/assets/emerald-99887766.js").status_code == 404
    assert client.get("/assets/prism-A1b2C3d4.js").status_code == 200

    # Returning to normal `/` clears the bypass cookie and restores active emerald-command + `/assets/*`
    r_back = client.get("/")
    assert r_back.status_code == 200
    assert "EMERALD_BODY" in r_back.text
    r_dyn_asset = client.get("/assets/emerald-99887766.js")
    assert r_dyn_asset.status_code == 200
    assert "emerald-command" in r_dyn_asset.text


def test_05_theme_preview_requires_auth_and_renders_isolated(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]

    # Unauthenticated preview MUST return HTTP 401 (both legacy GET and new POST)
    assert client.get("/?theme_preview=emerald-command").status_code == 401
    assert client.post("/api/v1/themes/preview", json={"theme_id": "emerald-command"}).status_code == 401

    # Authenticated GET `/?theme_preview=` renders one-off HTML but MUST NOT write a cookie (P1-02 CSRF fix)
    r_key = client.get("/?theme_preview=emerald-command", headers=hdr)
    assert r_key.status_code == 200
    assert "EMERALD_BODY" in r_key.text
    assert '<meta name="tg115-active-theme" content="emerald-command">' in r_key.text
    assert 'src="/__themes/emerald-command/assets/emerald-99887766.js"' in r_key.text
    assert "tg115_theme_override" not in (r_key.headers.get("set-cookie") or "")

    # Active theme did NOT change
    assert client.get("/api/v1/themes/runtime").json()["effective_theme"] == "obsidian-prism"

    # Authenticated preview via Web login session cookie + POST /api/v1/themes/preview sets cookie cleanly
    r_login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "theme_test_pass_123"})
    assert r_login.status_code == 200

    r_post_prev = client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert r_post_prev.status_code == 200
    assert r_post_prev.json() == {"ok": True, "theme_id": "emerald-command", "preview_url": "/"}

    # Opening `/` now honors authenticated preview cookie + scoped/dynamic assets work
    r_sess_prev = client.get("/")
    assert r_sess_prev.status_code == 200
    assert "EMERALD_BODY" in r_sess_prev.text
    assert client.get("/assets/emerald-99887766.js").status_code == 200
    assert client.get("/__themes/emerald-command/assets/emerald-99887766.js").status_code == 200

    # Missing preview target -> 404; invalid id -> 400
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "missing-skin"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ).status_code == 404
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "../evil"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ).status_code == 400
    assert client.get("/?theme_preview=missing-skin").status_code == 404
    assert client.get("/?theme_preview=../evil").status_code == 400


def test_06_broken_or_missing_active_theme_falls_back_to_official_with_header(theme_env):
    client = theme_env["client"]
    logger = theme_env["logger"]

    # Point active_theme to a nonexistent / broken theme
    from app.core.config_store import update_config_fields
    update_config_fields(lambda cfg: cfg.setdefault("web", {}).__setitem__("active_theme", "corrupted-ghost"))

    rt = client.get("/api/v1/themes/runtime").json()
    assert rt["active_theme"] == "corrupted-ghost"
    assert rt["effective_theme"] == "obsidian-prism"

    r_root = client.get("/")
    assert r_root.status_code == 200
    assert r_root.headers.get("x-theme-fallback") == "obsidian-prism"
    assert '<meta name="tg115-active-theme" content="obsidian-prism">' in r_root.text
    assert "/__themes/obsidian-prism/assets/" in r_root.text
    assert "OBSIDIAN_BODY" in r_root.text
    assert any("corrupted-ghost" in w for w in logger.warnings)

    # Secondary fallback: if obsidian-prism itself is missing, falls back cleanly to emerald-command
    os.remove(os.path.join(theme_env["official_dir"], "obsidian-prism", "index.html"))
    r_secondary = client.get("/")
    assert r_secondary.status_code == 200
    assert r_secondary.headers.get("x-theme-fallback") == "emerald-command"
    assert '<meta name="tg115-active-theme" content="emerald-command">' in r_secondary.text
    assert "EMERALD_BODY" in r_secondary.text


def test_07_zip_install_security_and_wrapper_stripping(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]
    installed_dir = theme_env["installed_dir"]

    # 1. Valid flat ZIP with theme.json & preview.png
    flat_zip = _make_zip_bytes([
        ("index.html", '<html><head><script src="/assets/app-12345678.js"></script></head><body>FLAT_ZIP</body></html>'),
        ("theme.json", json.dumps({"id": "flat-neon", "name": "Flat Neon", "title": "扁平霓虹", "version": "2.0.0"})),
        ("assets/app-12345678.js", "console.log('flat');"),
        ("preview.png", b"\x89PNG\r\n\x1a\nFAKEPNG"),
    ])
    r_flat = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("flat-neon.zip", flat_zip, "application/zip")},
        headers=hdr,
    )
    assert r_flat.status_code == 200
    assert r_flat.json()["theme_id"] == "flat-neon"
    assert r_flat.json()["theme"]["title"] == "扁平霓虹"
    assert r_flat.json()["theme"]["has_preview"] is True
    assert os.path.isfile(os.path.join(installed_dir, "flat-neon", "_meta.json"))
    # P0-09: Unactivated & non-previewed installed theme assets are blocked (403) until previewed or activated
    assert client.get("/__themes/flat-neon/assets/app-12345678.js").status_code == 403
    assert client.get("/api/v1/themes/flat-neon/preview").headers.get("content-type") == "image/png"

    # 2. Single top-level wrapper directory auto-stripped + __MACOSX ignored + fallback theme.json generated
    wrapped_zip = _make_zip_bytes([
        ("cool-theme-v1/", b""),
        ("cool-theme-v1/index.html", "<html><head></head><body>WRAPPED_OK</body></html>"),
        ("cool-theme-v1/assets/main-aabbccdd.js", "console.log('wrapped');"),
        ("__MACOSX/._index.html", b"junk"),
    ])
    r_wrap = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("My_Cool_Skin.zip", wrapped_zip, "application/zip")},
        headers=hdr,
    )
    assert r_wrap.status_code == 200
    assert r_wrap.json()["theme_id"] == "my_cool_skin"
    assert os.path.isfile(os.path.join(installed_dir, "my_cool_skin", "index.html"))
    assert os.path.isfile(os.path.join(installed_dir, "my_cool_skin", "theme.json"))
    assert not os.path.exists(os.path.join(installed_dir, "my_cool_skin", "cool-theme-v1"))

    # 3. Overwrite/update existing custom theme atomically leaves no staging/backup leftovers
    flat_zip_v2 = _make_zip_bytes([
        ("index.html", "<html><head></head><body>FLAT_V2</body></html>"),
        ("theme.json", json.dumps({"id": "flat-neon", "name": "Flat Neon", "title": "扁平霓虹 v2", "version": "2.1.0"})),
    ])
    r_upd = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("flat-neon.zip", flat_zip_v2, "application/zip")},
        headers=hdr,
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["theme"]["version"] == "2.1.0"
    assert not any(name.startswith((".staging_", ".backup_")) for name in os.listdir(installed_dir))

    # 4. Zip-Slip (`../evil`) MUST be rejected
    slip_zip = _make_zip_bytes([
        ("index.html", "<html></html>"),
        ("../evil.txt", "pwned"),
    ])
    r_slip = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("slip.zip", slip_zip, "application/zip")},
        headers=hdr,
    )
    assert r_slip.status_code == 400
    assert "Zip-Slip" in r_slip.json()["detail"] or "穿越" in r_slip.json()["detail"]
    assert not os.path.exists(os.path.join(theme_env["cfg_dir"], "evil.txt"))

    # 5. Symlink entry MUST be rejected
    symlink_zip = _make_zip_bytes([
        ("index.html", "<html></html>"),
        ("link_to_etc", "/etc/passwd", (stat.S_IFLNK | 0o777) << 16),
    ])
    r_sym = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("sym.zip", symlink_zip, "application/zip")},
        headers=hdr,
    )
    assert r_sym.status_code == 400
    assert "符号链接" in r_sym.json()["detail"]

    # 6. Missing index.html MUST be rejected
    no_idx_zip = _make_zip_bytes([
        ("theme.json", json.dumps({"id": "no-idx"})),
        ("assets/only.js", "1"),
    ])
    r_noidx = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("no-idx.zip", no_idx_zip, "application/zip")},
        headers=hdr,
    )
    assert r_noidx.status_code == 400
    assert "index.html" in r_noidx.json()["detail"]

    # 7. Reserved IDs (`builtin`, `default`, `obsidian-prism`, `emerald-command`) MUST be rejected
    for reserved in ("builtin", "default", "obsidian-prism", "emerald-command"):
        res_zip = _make_zip_bytes([
            ("index.html", "<html></html>"),
            ("theme.json", json.dumps({"id": reserved})),
        ])
        r_res = client.post(
            "/api/v1/themes/install/zip",
            files={"file": (f"{reserved}.zip", res_zip, "application/zip")},
            headers=hdr,
        )
        assert r_res.status_code == 400
        assert "禁止覆盖" in r_res.json()["detail"]

    # 8. Non-.zip extension rejected
    r_ext = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("not-a-zip.tar.gz", b"hello", "application/gzip")},
        headers=hdr,
    )
    assert r_ext.status_code == 400

    # 9. Zip Bomb (> 2000 files) rejected
    many_entries = [("index.html", "<html></html>")] + [(f"f/file_{i}.txt", "a") for i in range(2005)]
    bomb_zip = _make_zip_bytes(many_entries)
    r_bomb = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("many.zip", bomb_zip, "application/zip")},
        headers=hdr,
    )
    assert r_bomb.status_code == 400
    assert "2000" in r_bomb.json()["detail"]


def test_08_github_install_ssrf_whitelist_and_mock_zipball(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]
    installed_dir = theme_env["installed_dir"]

    # SSRF / non-GitHub URL rejections
    bad_urls = [
        "http://github.com/octocat/skin",
        "https://evil.example.com/octocat/skin",
        "https://github.com.evil.example.com/octocat/skin",
        "https://127.0.0.1/octocat/skin",
        "https://169.254.169.254/latest/meta-data",
        "https://github.com/octocat/skin/../../etc/passwd",
        "https://user:pass@github.com/octocat/skin",
        "https://github.com:8443/octocat/skin",
        "https://github.com/only-owner",
    ]
    for bad in bad_urls:
        r = client.post("/api/v1/themes/install/github", json={"url": bad}, headers=hdr)
        assert r.status_code == 400, f"Expected 400 for {bad}, got {r.status_code}"

    # Mocked redirect to non-whitelisted host MUST be blocked (mock DNS to public IP for offline/Fake-IP determinism)
    fake_public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
    bad_redir = MagicMock(status_code=302, headers={"Location": "http://127.0.0.1/internal.zip"})
    with patch("app.web.themes.socket.getaddrinfo", return_value=fake_public_dns), \
         patch("app.web.themes.requests.Session.get", return_value=bad_redir):
        r_redir = client.post(
            "/api/v1/themes/install/github",
            json={"url": "https://github.com/octocat/redir-test"},
            headers=hdr,
        )
        assert r_redir.status_code == 400

    # Mocked valid GitHub zipball succeeds & persists _meta.json
    gh_zip = _make_zip_bytes([
        ("tg115-cyber-theme-v1.0/index.html", "<html><head></head><body>CYBER_GH</body></html>"),
        (
            "tg115-cyber-theme-v1.0/theme.json",
            json.dumps({
                "id": "cyber-gh",
                "name": "Cyber GH",
                "title": "赛博主题",
                "version": "1.2.3",
                "author": "Octocat",
            }),
        ),
        ("tg115-cyber-theme-v1.0/preview.svg", '<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
    ])
    mock_resp = MagicMock(status_code=200, url="https://codeload.github.com/octocat/tg115-cyber-theme/zip/v1.0")
    mock_resp.headers = {"Content-Length": str(len(gh_zip))}
    mock_resp.iter_content.return_value = [gh_zip]

    with patch("app.web.themes.socket.getaddrinfo", return_value=fake_public_dns), \
         patch("app.web.themes.requests.Session.get", return_value=mock_resp) as mock_get:
        r_ok = client.post(
            "/api/v1/themes/install/github",
            json={"url": "https://github.com/octocat/tg115-cyber-theme/tree/v1.0"},
            headers=hdr,
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["theme_id"] == "cyber-gh"
        assert body["theme"]["repo_url"] == "https://github.com/octocat/tg115-cyber-theme"
        assert body["theme"]["installed_at"]
        mock_get.assert_called_once()
        called_url = mock_get.call_args.args[0]
        assert called_url == "https://codeload.github.com/octocat/tg115-cyber-theme/zip/v1.0"

    meta_disk = json.load(open(os.path.join(installed_dir, "cyber-gh", "_meta.json"), "r", encoding="utf-8"))
    assert meta_disk["source_type"] == "github"
    assert meta_disk["repo_url"] == "https://github.com/octocat/tg115-cyber-theme"
    assert meta_disk["ref"] == "v1.0"
    assert meta_disk["installed_at"]


def test_09_delete_active_installed_theme_falls_back_and_protects_official(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]
    installed_dir = theme_env["installed_dir"]

    # Install and activate custom theme
    custom_zip = _make_zip_bytes([
        ("index.html", "<html><head></head><body>TEMP_ACTIVE</body></html>"),
        ("theme.json", json.dumps({"id": "temp-active", "name": "Temp Active", "title": "临时皮肤"})),
    ])
    assert client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("temp-active.zip", custom_zip, "application/zip")},
        headers=hdr,
    ).status_code == 200
    assert client.post("/api/v1/themes/activate", json={"theme_id": "temp-active"}, headers=hdr).status_code == 200
    assert client.get("/").text.find("TEMP_ACTIVE") >= 0

    # Deleting reserved or official themes MUST return HTTP 400
    assert client.delete("/api/v1/themes/builtin", headers=hdr).status_code == 400
    assert client.delete("/api/v1/themes/default", headers=hdr).status_code == 400
    assert client.delete("/api/v1/themes/obsidian-prism", headers=hdr).status_code == 400
    assert client.delete("/api/v1/themes/emerald-command", headers=hdr).status_code == 400

    # Deleting non-existent theme returns HTTP 404
    assert client.delete("/api/v1/themes/no-such-theme", headers=hdr).status_code == 404

    # Deleting currently active external theme automatically resets active_theme -> obsidian-prism BEFORE deleting dir
    r_del = client.delete("/api/v1/themes/temp-active", headers=hdr)
    assert r_del.status_code == 200
    dbody = r_del.json()
    assert dbody["ok"] is True
    assert dbody["deleted"] == "temp-active"
    assert dbody["fallback_to_default"] is True
    assert dbody["fallback_theme"] == "obsidian-prism"
    assert dbody["active_theme"] == "obsidian-prism"
    assert dbody["effective_theme"] == "obsidian-prism"
    assert not os.path.exists(os.path.join(installed_dir, "temp-active"))

    # Disk config updated and `/` renders obsidian-prism cleanly without fallback warning
    disk_cfg = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
    assert disk_cfg["web"]["active_theme"] == "obsidian-prism"
    r_root = client.get("/")
    assert r_root.status_code == 200
    assert '<meta name="tg115-active-theme" content="obsidian-prism">' in r_root.text
    assert "OBSIDIAN_BODY" in r_root.text
    assert "x-theme-fallback" not in {k.lower() for k in r_root.headers.keys()}


def test_10_store_url_validation_and_remote_store_fetch_cache(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]

    # Default empty store_url -> returns empty cleanly without network call
    r_empty = client.get("/api/v1/themes/store", headers=hdr)
    assert r_empty.status_code == 200
    assert r_empty.json() == {
        "ok": True,
        "store_url": "",
        "themes": [],
        "cached": False,
        "error": None,
    }

    # Reject non-HTTPS & SSRF URLs
    bad_store_urls = [
        "http://themes.example.com/index.json",
        "https://localhost/index.json",
        "https://127.0.0.1/index.json",
        "https://10.0.0.5/index.json",
        "https://192.168.1.2/index.json",
        "https://172.16.0.1/index.json",
        "https://[::1]/index.json",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://user:pass@themes.example.com/index.json",
        "file:///etc/passwd",
    ]
    for bad_u in bad_store_urls:
        r = client.patch("/api/v1/themes/store-url", json={"store_url": bad_u}, headers=hdr)
        assert r.status_code == 400, f"Expected 400 for {bad_u}, got {r.status_code}"

    # Set valid HTTPS store URL
    store_url = "https://themes.example.com/index.json"
    r_set = client.patch("/api/v1/themes/store-url", json={"store_url": store_url}, headers=hdr)
    assert r_set.status_code == 200
    assert r_set.json()["store_url"] == store_url

    # Mock remote JSON fetch -> normalized + 5-min cache + force refresh
    store_json = json.dumps({
        "schema": "tg115-theme-store/v1",
        "themes": [
            {
                "id": "obsidian-prism",
                "name": "Obsidian Prism",
                "title": "黑曜棱镜",
                "version": "1.0.0",
                "repo_url": "https://github.com/example-org/obsidian-prism",
                "preview_url": "https://themes.example.com/obsidian.svg",
            },
            {
                "id": "aurora-glass",
                "name": "Aurora Glass",
                "title": "极光玻璃",
                "version": "0.9.0",
                "author": "Community",
                "tags": ["glass", "dark"],
                "repo_url": "https://github.com/example-org/aurora-glass",
                "preview_url": "javascript:alert(1)",  # must be stripped to ""
            },
        ],
    }).encode("utf-8")

    mock_ok = MagicMock(status_code=200, url=store_url)
    mock_ok.iter_content.return_value = [store_json]
    fake_public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]

    with patch("app.web.themes.socket.getaddrinfo", return_value=fake_public_dns), \
         patch("app.web.themes.requests.Session.get", return_value=mock_ok) as mock_get:
        r1 = client.get("/api/v1/themes/store", headers=hdr)
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["cached"] is False
        assert b1["schema"] == "tg115-theme-store/v1"
        assert len(b1["themes"]) == 2
        by_id = {t["id"]: t for t in b1["themes"]}
        assert by_id["obsidian-prism"]["installed"] is True
        assert by_id["aurora-glass"]["installed"] is False
        assert by_id["aurora-glass"]["preview_url"] == ""  # javascript: stripped
        assert mock_get.call_count == 1

        # Second call hits cache (0 extra requests)
        r2 = client.get("/api/v1/themes/store", headers=hdr)
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert mock_get.call_count == 1

        # force=true bypasses cache
        mock_ok.iter_content.return_value = [store_json]
        r3 = client.get("/api/v1/themes/store?force=true", headers=hdr)
        assert r3.status_code == 200
        assert r3.json()["cached"] is False
        assert mock_get.call_count == 2

    # Graceful error handling on network failure (NEVER 500!)
    import requests as req_lib
    with patch("app.web.themes.socket.getaddrinfo", return_value=fake_public_dns), \
         patch("app.web.themes.requests.Session.get", side_effect=req_lib.Timeout("connect timeout")):
        r_err = client.get("/api/v1/themes/store?force=true", headers=hdr)
        assert r_err.status_code == 200
        eb = r_err.json()
        assert eb["ok"] is False
        assert eb["themes"] == []
        assert "拉取皮肤商店失败" in (eb["error"] or "")

    # Clear store_url back to empty
    r_clr = client.patch("/api/v1/themes/store-url", json={"store_url": ""}, headers=hdr)
    assert r_clr.status_code == 200
    assert r_clr.json()["store_url"] == ""
    assert client.get("/api/v1/themes/store", headers=hdr).json()["themes"] == []


def test_11_forged_preview_cookie_uninitialized_preview_and_zip_bomb_size(theme_env):
    client = theme_env["client"]
    hdr = theme_env["headers"]

    # 1. Forged preview cookie without auth MUST NOT expose another theme's `/assets/*`
    client.cookies.clear()
    client.cookies.set("tg115_theme_override", "preview:emerald-command")
    assert client.get("/assets/emerald-99887766.js").status_code == 404
    # Active theme's asset still serves cleanly
    assert client.get("/assets/prism-A1b2C3d4.js").status_code == 200
    client.cookies.clear()

    # 2. Zip Bomb by uncompressed byte size (> 60MB actual bytes compressed into tiny zip) MUST be rejected
    big_chunk = b"\x00" * (61 * 1024 * 1024)
    bomb_bytes = _make_zip_bytes([
        ("index.html", "<html></html>"),
        ("assets/bomb.bin", big_chunk),
    ])
    assert len(bomb_bytes) < 512 * 1024  # tiny compressed archive
    r_bomb = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("bomb.zip", bomb_bytes, "application/zip")},
        headers=hdr,
    )
    assert r_bomb.status_code == 400
    assert "60MB" in r_bomb.json()["detail"] or "超过上限" in r_bomb.json()["detail"]

    # 3. Uninitialized system rejects `/?theme_preview=...` with 401 and does NOT mutate initialized flag
    from app.core.config_store import build_default_config, is_system_initialized, migrate_config_dict
    from app.utils.bot_settings import set_setting
    from app.web.auth import WEB_PASSWORD_HASH_KEY
    old_cfg = init.bot_config
    try:
        init.bot_config = build_default_config()
        set_setting(WEB_PASSWORD_HASH_KEY, "")
        assert is_system_initialized() is False
        assert client.get("/?theme_preview=obsidian-prism").status_code == 401
        assert is_system_initialized() is False
    finally:
        init.bot_config = old_cfg

    # 4. Legacy `active_theme: "builtin"` or `"default"` auto-migrates to `obsidian-prism`
    for legacy_tid in ("builtin", "default", ""):
        migrated, changed = migrate_config_dict({"web": {"active_theme": legacy_tid}})
        assert changed is True
        assert migrated["web"]["active_theme"] == "obsidian-prism"
        assert migrated["mcp"] == {
            "enabled": True,
            "mode": "read_only",
            "allow_destructive": False,
            "mask_sensitive": False,
            "token": "",
        }
