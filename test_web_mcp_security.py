# -*- coding: utf-8 -*-
"""Security & robustness regression suite for Web & MCP fixes (P0-09, P0-10, P1-01..P1-06, P1-13 Web)."""

import concurrent.futures
import io
import ipaddress
import json
import os
import socket
import sys
import threading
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


def _make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            payload = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(arcname, payload)
    return buf.getvalue()


def _seed_theme(parent_dir: str, theme_id: str, *, manifest=None, index_html=None, files=None):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    if index_html is not None:
        with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
            f.write(index_html)
    if manifest is not None:
        with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    for rel, content in (files or {}).items():
        full = os.path.join(tdir, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        mode = "wb" if isinstance(content, (bytes, bytearray)) else "w"
        with open(full, mode, encoding=None if mode == "wb" else "utf-8") as f:
            f.write(content)
    return tdir


@pytest.fixture
def sec_env(tmp_path, monkeypatch):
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
        init.openapi_115,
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
    init.openapi_115 = None

    _seed_theme(
        str(official_dir),
        "obsidian-prism",
        manifest={"id": "obsidian-prism", "name": "Obsidian Prism", "title": "黑曜棱镜"},
        index_html='<!doctype html><html><head><script src="/assets/app-11223344.js"></script></head><body>OFFICIAL_PRISM</body></html>',
        files={
            "assets/app-11223344.js": "console.log('prism');",
            "icon.svg": '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            "manifest.webmanifest": '{"name":"115Bot"}',
        },
    )
    _seed_theme(
        str(official_dir),
        "emerald-command",
        manifest={"id": "emerald-command", "name": "Emerald Command", "title": "翡翠指挥台"},
        index_html='<!doctype html><html><head><script src="/assets/em-55667788.js"></script></head><body>OFFICIAL_EMERALD</body></html>',
        files={
            "assets/em-55667788.js": "console.log('emerald');",
            "icon.svg": '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        },
    )

    from app.core.config_store import build_default_config, save_config_atomic
    from app.web import themes as themes_mod
    from app.web.auth import hash_password, reset_auth_rate_limiter
    from app.web.services import reset_web_caches
    from app.web.app import create_web_app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(themes_mod, "OFFICIAL_THEMES_DIR", str(official_dir))

    api_key = "t115_sec_suite_key_0123456789abcdef"
    mcp_token = "t115_mcp_sec_suite_token_0123456789ab"
    cfg = build_default_config()
    cfg["web"].update({
        "enabled": True,
        "username": "admin",
        "password": "",
        "password_hash": hash_password("SecPass_2026!"),
        "session_secret": "c" * 64,
        "api_key": api_key,
        "initialized": True,
        "active_theme": "obsidian-prism",
    })
    cfg["mcp"].update({
        "enabled": True,
        "mode": "full",
        "allow_destructive": False,
        "mask_sensitive": False,
        "token": mcp_token,
    })
    save_config_atomic(cfg, config_file=init.CONFIG_FILE)
    init.init_db()
    reset_web_caches()
    reset_auth_rate_limiter()

    client = TestClient(create_web_app())
    headers = {"X-API-Key": api_key}

    try:
        yield {
            "client": client,
            "api_key": api_key,
            "mcp_token": mcp_token,
            "headers": headers,
            "cfg_dir": str(cfg_dir),
            "tmp_dir": str(tmp_dir),
            "official_dir": str(official_dir),
            "installed_dir": str(cfg_dir / "themes"),
            "logger": logger,
        }
    finally:
        reset_web_caches()
        reset_auth_rate_limiter()
        (
            init.CONFIG,
            init.TEMP,
            init.CONFIG_FILE,
            init.DB_FILE,
            init.TOKEN_FILE,
            init.LOG_FILE,
            init.bot_config,
            init.openapi_115,
            init.logger,
        ) = old


# ── [P0-09] Third-party theme isolation, inactive blocking, sw.js & CSP ──────

def test_p0_09_theme_isolation_inactive_block_sw_hijack_and_csp(sec_env):
    client = sec_env["client"]
    hdr = sec_env["headers"]

    # Install an external third-party theme containing sw.js, evil.js, mod.mjs, evil.html, svg, manifest
    ext_zip = _make_zip([
        ("index.html", '<html><head><script src="/assets/ext-12345678.js"></script></head><body>EXT_SKIN</body></html>'),
        ("theme.json", json.dumps({"id": "third-party", "name": "Third Party", "title": "第三方皮肤", "repo_url": "https://github.com/example/ext"})),
        ("assets/ext-12345678.js", "console.log('ext');"),
        ("assets/xss.html", "<script>alert(1)</script>"),
        ("assets/badge.svg", '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("sw.js", "self.addEventListener('fetch', () => {});"),
        ("evil.js", "alert('root-js');"),
        ("mod.mjs", "export const x = 1;"),
        ("icon.svg", '<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
        ("manifest.webmanifest", '{"name":"ThirdParty"}'),
    ])
    r_inst = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("third-party.zip", ext_zip, "application/zip")},
        headers=hdr,
    )
    assert r_inst.status_code == 200

    # 1. Before activation/preview: direct access to /__themes/third-party/* MUST be blocked (403)
    assert client.get("/__themes/third-party/assets/ext-12345678.js").status_code == 403
    assert client.get("/__themes/third-party/index.html").status_code == 403
    assert client.get("/__themes/third-party/_meta.json").status_code == 403
    assert client.get("/__themes/third-party/theme.json").status_code == 403

    # 2. Active official theme: forbidden extensions (.html / .htm / theme.json / _meta.json) blocked, allowed assets have nosniff + SVG CSP
    assert client.get("/__themes/obsidian-prism/index.html").status_code == 403
    assert client.get("/__themes/obsidian-prism/theme.json").status_code == 403
    r_off_svg = client.get("/__themes/obsidian-prism/icon.svg")
    assert r_off_svg.status_code == 200
    assert r_off_svg.headers.get("x-content-type-options") == "nosniff"
    assert r_off_svg.headers.get("content-security-policy") == "default-src 'none'; style-src 'unsafe-inline'"

    # 3. Activate external theme
    assert client.post("/api/v1/themes/activate", json={"theme_id": "third-party"}, headers=hdr).status_code == 200

    # Active external theme: scoped JS/SVG allowed with strict headers; HTML & metadata still blocked
    r_ext_js = client.get("/__themes/third-party/assets/ext-12345678.js")
    assert r_ext_js.status_code == 200
    assert r_ext_js.headers.get("x-content-type-options") == "nosniff"

    r_ext_svg = client.get("/__themes/third-party/assets/badge.svg")
    assert r_ext_svg.status_code == 200
    assert r_ext_svg.headers.get("x-content-type-options") == "nosniff"
    assert r_ext_svg.headers.get("content-security-policy") == "default-src 'none'; style-src 'unsafe-inline'"

    assert client.get("/__themes/third-party/assets/xss.html").status_code == 403
    assert client.get("/__themes/third-party/index.html").status_code == 403
    assert client.get("/__themes/third-party/theme.json").status_code == 403
    assert client.get("/__themes/third-party/_meta.json").status_code == 403

    # 4. External theme MUST NEVER serve sw.js / .js / .mjs / theme.json / _meta.json on root `/`
    assert client.get("/sw.js").status_code == 403
    assert client.get("/evil.js").status_code == 403
    assert client.get("/mod.mjs").status_code == 403
    assert client.get("/theme.json").status_code == 403
    assert client.get("/_meta.json").status_code == 403

    # Non-script PWA root files still work with nosniff + SVG CSP
    r_root_icon = client.get("/icon.svg")
    assert r_root_icon.status_code == 200
    assert r_root_icon.headers.get("x-content-type-options") == "nosniff"
    assert r_root_icon.headers.get("content-security-policy") == "default-src 'none'; style-src 'unsafe-inline'"
    r_root_man = client.get("/manifest.webmanifest")
    assert r_root_man.status_code == 200
    assert r_root_man.headers.get("x-content-type-options") == "nosniff"

    # 5. External theme index.html MUST include strict CSP header
    r_ext_html = client.get("/")
    assert r_ext_html.status_code == 200
    assert "EXT_SKIN" in r_ext_html.text
    csp = r_ext_html.headers.get("content-security-policy") or ""
    for directive in (
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "frame-ancestors 'none'",
    ):
        assert directive in csp, f"Missing CSP directive {directive!r} in {csp!r}"

    # 6. Official emergency bypass `/?theme=obsidian-prism` and `/?theme=builtin` remain intact
    for alias in ("obsidian-prism", "builtin"):
        r_bypass = client.get(f"/?theme={alias}")
        assert r_bypass.status_code == 200
        assert "OFFICIAL_PRISM" in r_bypass.text
        assert "EXT_SKIN" not in r_bypass.text
        assert client.get("/__themes/obsidian-prism/assets/app-11223344.js").status_code == 200


# ── [P0-10] Theme Store SSRF Hardening & DNS Rebinding Pinning ───────────────

def test_p0_10_ssrf_ip_rules_dns_fail_closed_url_validation_and_ip_pinning():
    from app.web import themes as tmod

    # 1. _is_forbidden_ip blocks CGNAT, Alibaba metadata, Surge Fake-IP, 6to4, Teredo, IPv4-mapped, multicast
    forbidden_ips = [
        "100.64.0.1",
        "100.100.100.200",
        "198.18.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "224.0.0.1",
        "2002:7f00:1::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.0.1",
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    ]
    for s in forbidden_ips:
        assert tmod._is_forbidden_ip(ipaddress.ip_address(s)) is True, f"Should forbid {s}"

    for s in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
        assert tmod._is_forbidden_ip(ipaddress.ip_address(s)) is False, f"Should allow {s}"

    # 2. _check_host_dns_safe fails CLOSED on OSError and returns validated public IPs
    with patch("app.web.themes.socket.getaddrinfo", side_effect=socket.gaierror("DNS failure")):
        with pytest.raises(ValueError):
            tmod._check_host_dns_safe("unresolvable.example.com")

    with patch(
        "app.web.themes.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    ):
        assert tmod._check_host_dns_safe("themes.example.com") == ["93.184.216.34"]

    with patch(
        "app.web.themes.socket.getaddrinfo",
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.100.100.200", 443)),
        ],
    ):
        with pytest.raises(ValueError):
            tmod._check_host_dns_safe("mixed.example.com")

    # 3. validate_store_url restricts port (only default/443) and rejects shorthand/octal/hex IPv4
    bad_urls = [
        "https://themes.example.com:8443/index.json",
        "https://themes.example.com:80/index.json",
        "https://127.1/index.json",
        "https://127.0.1/index.json",
        "https://0177.0.0.1/index.json",
        "https://0x7f.0.0.1/index.json",
        "https://0x7f000001/index.json",
        "https://2130706433/index.json",
        "https://100.64.0.1/index.json",
        "https://100.100.100.200/index.json",
        "https://[2002:7f00:1::1]/index.json",
    ]
    for bad in bad_urls:
        with pytest.raises(ValueError, match="."):
            tmod.validate_store_url(bad, check_dns=False)

    assert tmod.validate_store_url("https://themes.example.com/index.json") == "https://themes.example.com/index.json"
    assert tmod.validate_store_url("https://themes.example.com:443/index.json") == "https://themes.example.com:443/index.json"

    # 4. _PinnedIPHTTPAdapter dials ONLY the pre-validated public IP (anti DNS-Rebinding TOCTOU)
    adapter = tmod._PinnedIPHTTPAdapter("themes.example.com", ["93.184.216.34"])
    assert adapter.poolmanager.connection_pool_kw["assert_hostname"] == "themes.example.com"
    assert adapter.poolmanager.connection_pool_kw["server_hostname"] == "themes.example.com"
    pool = adapter.poolmanager.connection_from_host("themes.example.com", port=443, scheme="https")
    conn = pool._new_conn()
    dialed = []

    def _fake_create_conn(addr, *a, **kw):
        dialed.append(addr)
        return MagicMock()

    with patch("app.web.themes.urllib3.util.connection.create_connection", side_effect=_fake_create_conn), \
         patch("app.web.themes.socket.getaddrinfo", side_effect=AssertionError("Must not re-resolve DNS on connect")):
        conn._new_conn()
    assert dialed == [("93.184.216.34", 443)]

    # Verify full requests.Session.get path pins TCP to 93.184.216.34 AND preserves TLS SNI/assert_hostname
    ssl_captured = {}

    def _fake_ssl_wrap(**kw):
        ssl_captured.update(kw)
        raise OSError("stop-after-tls-check")

    sess = tmod.requests.Session()
    sess.trust_env = False
    sess.mount("https://", tmod._PinnedIPHTTPAdapter("themes.example.com", ["93.184.216.34"]))
    with patch("app.web.themes.urllib3.util.connection.create_connection", return_value=MagicMock()) as mock_cc, \
         patch("urllib3.connection._ssl_wrap_socket_and_match_hostname", side_effect=_fake_ssl_wrap), \
         patch("app.web.themes.socket.getaddrinfo", side_effect=AssertionError("Must not re-resolve DNS")):
        with pytest.raises(tmod.requests.exceptions.ConnectionError):
            sess.get("https://themes.example.com/index.json", headers={"Host": "themes.example.com"}, timeout=(5, 10))
    assert mock_cc.call_args.args[0] == ("93.184.216.34", 443)
    assert ssl_captured.get("server_hostname") == "themes.example.com"
    assert ssl_captured.get("assert_hostname") == "themes.example.com"

    # 5. _safe_http_get resolves DNS once per hop and re-validates + pins on every redirect hop
    dns_calls = []

    def _mock_dns_redirect(host, port, *a, **kw):
        dns_calls.append(host)
        if host == "themes.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        if host == "rebind.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.100.100.200", 443))]
        raise socket.gaierror("unknown")

    redir_resp = MagicMock(status_code=302, headers={"Location": "https://rebind.example.com/evil.json"})
    with patch("app.web.themes.socket.getaddrinfo", side_effect=_mock_dns_redirect), \
         patch("app.web.themes.requests.Session.get", return_value=redir_resp) as mock_sget:
        with pytest.raises(ValueError):
            tmod._safe_http_get(
                "https://themes.example.com/index.json",
                headers={"Accept": "application/json"},
                timeout=(5, 10),
                validate_url_fn=lambda u: tmod.validate_store_url(u, check_dns=False),
            )
        # Only hop 1 sent HTTP; hop 2 was blocked by DNS validation before sending!
        assert mock_sget.call_count == 1
        assert mock_sget.call_args.kwargs["headers"]["Host"] == "themes.example.com"
        assert dns_calls == ["themes.example.com", "rebind.example.com"]


# ── [P1-01] Uninitialized Lockout Prevention & Setup TOCTOU Race ─────────────

def test_p1_01_uninitialized_no_auto_credentials_and_setup_race(tmp_path):
    from fastapi.testclient import TestClient
    from app.core.config_store import build_default_config, is_system_initialized
    from app.web import app as web_app_mod
    from app.web.auth import authenticate_user, reset_auth_rate_limiter
    from app.web.services import complete_initial_setup_payload, reset_web_caches

    cfg_dir = tmp_path / "fresh_cfg"
    tmp_dir = tmp_path / "fresh_tmp"
    cfg_dir.mkdir()
    tmp_dir.mkdir()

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
    try:
        init.CONFIG = str(cfg_dir)
        init.TEMP = str(tmp_dir)
        init.CONFIG_FILE = str(cfg_dir / "config.yaml")
        init.DB_FILE = str(cfg_dir / "db.db")
        init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
        init.LOG_FILE = str(tmp_dir / "115bot.log")
        init.logger = _CaptureLogger()
        init.bot_config = build_default_config()
        init.init_db()
        reset_web_caches()
        reset_auth_rate_limiter()

        assert is_system_initialized() is False
        assert not os.path.exists(init.CONFIG_FILE)

        client = TestClient(web_app_mod.create_web_app())

        # 1. Anonymous login, protected API, MCP RPC, and startup thread MUST NOT auto-generate credentials
        assert authenticate_user("admin", "anything") is False
        assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "anything"}).status_code == 401
        assert client.get("/api/v1/status").status_code == 401
        assert client.get("/api/v1/status", headers={"X-API-Key": "t115_fake"}).status_code == 401
        assert client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer t115_fake"},
        ).status_code == 503

        # start_web_server_in_thread must NOT call ensure_web_credentials when uninitialized
        with patch("app.web.app.ensure_web_credentials") as mock_ensure, \
             patch("uvicorn.Server") as mock_uv_server, \
             patch("app.web.app.threading.Thread") as mock_thread:
            web_app_mod._web_thread = None
            web_app_mod.start_web_server_in_thread()
            mock_ensure.assert_not_called()
            mock_uv_server.assert_called_once()
            mock_thread.return_value.start.assert_called_once()
            web_app_mod._web_thread = None

        assert is_system_initialized() is False
        assert not os.path.exists(init.CONFIG_FILE)

        # 2. Concurrent setup race: ONLY ONE thread succeeds, all others raise PermissionError
        barrier = threading.Barrier(4)
        results = []
        errors = []

        def _worker(idx: int):
            barrier.wait()
            try:
                with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
                    res = complete_initial_setup_payload(
                        username=f"admin_{idx}",
                        password=f"StrongPass_{idx}!",
                    )
                    results.append((idx, res))
            except PermissionError as e:
                errors.append((idx, str(e)))

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_worker, i) for i in range(4)]
            for f in futs:
                f.result()

        assert len(results) == 1
        assert len(errors) == 3
        winner_idx, _ = results[0]
        assert is_system_initialized() is True
        assert authenticate_user(f"admin_{winner_idx}", f"StrongPass_{winner_idx}!") is True
        for i in range(4):
            if i != winner_idx:
                assert authenticate_user(f"admin_{i}", f"StrongPass_{i}!") is False
    finally:
        reset_web_caches()
        reset_auth_rate_limiter()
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


# ── [P1-02] CSRF Middleware, CORS Wildcard Fix & POST Theme Preview ──────────

def test_p1_02_csrf_middleware_cors_wildcard_and_post_preview(sec_env):
    from fastapi.testclient import TestClient
    from app.web.app import create_web_app

    client = sec_env["client"]
    hdr = sec_env["headers"]

    # Login via cookie
    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"}).status_code == 200
    assert "tg115_session" in client.cookies

    # 1. Cross-origin Origin rejected (403)
    r_bad_origin = client.post(
        "/api/v1/themes/activate",
        json={"theme_id": "emerald-command"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert r_bad_origin.status_code == 403

    # 2. Origin: null rejected (403)
    assert client.post(
        "/api/v1/themes/activate",
        json={"theme_id": "emerald-command"},
        headers={"Origin": "null"},
    ).status_code == 403

    # 3. Cross-origin Referer (no Origin) rejected (403)
    assert client.post(
        "/api/v1/themes/activate",
        json={"theme_id": "emerald-command"},
        headers={"Referer": "https://evil.example.com/attack.html"},
    ).status_code == 403

    # 4. Simple content types (empty, form-urlencoded, multipart, text/plain) without Origin/X-Requested-With rejected (403)
    assert client.post("/api/v1/settings/api-key/rotate").status_code == 403
    assert client.post(
        "/api/v1/settings/api-key/rotate",
        content=b"a=1",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    ).status_code == 403
    assert client.post(
        "/api/v1/settings/api-key/rotate",
        content=b"plain",
        headers={"Content-Type": "text/plain"},
    ).status_code == 403
    assert client.post(
        "/api/v1/config/import",
        files={"file": ("config.yaml", b"log_level: info\n", "application/x-yaml")},
    ).status_code == 403

    # 5. Same-origin Origin OR X-Requested-With passes CSRF
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={"Origin": "http://testserver"},
    ).status_code == 200
    assert client.post(
        "/api/v1/settings/api-key/rotate",
        headers={"X-Requested-With": "XMLHttpRequest"},
    ).status_code == 200

    # Reverse-proxy X-Forwarded-Proto + X-Forwarded-Host same-origin check
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "panel.example.com",
            "Origin": "https://panel.example.com",
        },
    ).status_code == 200
    # Scheme mismatch rejected
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "panel.example.com",
            "Origin": "http://panel.example.com",
        },
    ).status_code == 403

    # 6. Explicit X-API-Key bypasses cookie CSRF even without X-Requested-With
    cur_key = init.bot_config["web"]["api_key"]
    assert client.post(
        "/api/v1/themes/activate",
        json={"theme_id": "obsidian-prism"},
        headers={"X-API-Key": cur_key, "Origin": "https://external-automation.example.com"},
    ).status_code == 200

    # 7. GET /?theme_preview= MUST NOT set preview Cookie
    r_get_prev = client.get("/?theme_preview=emerald-command")
    assert r_get_prev.status_code == 200
    assert "tg115_theme_override" not in (r_get_prev.headers.get("set-cookie") or "")

    # 8. CORSMiddleware with "*" MUST NOT emit Access-Control-Allow-Credentials: true
    init.bot_config["web"]["cors_origins"] = ["*"]
    cors_client = TestClient(create_web_app())
    r_cors = cors_client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://attacker.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r_cors.headers.get("access-control-allow-credentials", "").lower() != "true"
    assert any("allow_credentials" in w for w in sec_env["logger"].warnings)


# ── [P1-03 & P1-04] MCP Redaction, Error Sanitization, Origin & Strict Bool ──

def test_p1_03_and_p1_04_mcp_redaction_errors_origin_and_strict_bool(sec_env):
    from app.web.mcp import _resolve_request_origin, redact_log_privacy, redact_log_secrets

    # 1. Single-quoted keys + code_verifier + tg115_session + Authorization: Basic
    raw_secret_line = (
        "DEBUG {'access_token': 'acc_secret_999', 'code_verifier': 'pkce_ver_888', "
        "'tg115_session': 'sess_tok.sig123', 'Authorization': 'Basic dXNlcjpwYXNz'} "
        "Authorization: Basic YWRtaW46c2VjcmV0"
    )
    red_sec = redact_log_secrets(raw_secret_line)
    for leak in ("acc_secret_999", "pkce_ver_888", "sess_tok.sig123", "dXNlcjpwYXNz", "YWRtaW46c2VjcmV0"):
        assert leak not in red_sec, f"Leaked {leak} in {red_sec}"

    # 2. Privacy redaction: URL, IPv4, @handle, info_hash, Unix paths with spaces, single-quoted user_id/user_name
    raw_priv_line = (
        "INFO fetch https://private.home.example.com/store.json?k=1 from 203.0.113.42 "
        "@private_tg_bot info_hash=0123456789abcdef0123456789abcdef01234567 "
        "saved '/Users/alice/My Private Movies/2026 Trip/Secret Video.mkv' "
        "and /Private Cloud/My Folder/clip.mp4 "
        "payload={'user_id': 98765432, 'user_name': 'AlicePrivate'}"
    )
    red_priv = redact_log_privacy(raw_priv_line)
    for leak in (
        "private.home.example.com",
        "203.0.113.42",
        "private_tg_bot",
        "0123456789abcdef0123456789abcdef01234567",
        "My Private Movies",
        "Private Cloud",
        "Secret Video.mkv",
        "98765432",
        "AlicePrivate",
    ):
        assert leak not in red_priv, f"Privacy leak {leak!r} in {red_priv!r}"

    # 3. _mask_tool_payload covers tg115_list_themes, tg115_activate_theme, tg115_list_task_groups.stage, tg115_get_overview.error
    client = sec_env["client"]
    hdr = sec_env["headers"]
    tok = sec_env["mcp_token"]

    # Configure store_url, theme options, and enable mask_sensitive=True
    assert client.patch(
        "/api/v1/themes/store-url",
        json={"store_url": "https://my-private-store.example.com/index.json"},
        headers=hdr,
    ).status_code == 200
    assert client.patch(
        "/api/v1/themes/options",
        json={"theme_id": "obsidian-prism", "options": {"webhook": "https://secret-hook.example.com/cb"}},
        headers=hdr,
    ).status_code == 200
    assert client.patch("/api/v1/mcp/settings", json={"mask_sensitive": True}, headers=hdr).status_code == 200

    def _mcp_call(name, arguments=None, extra_headers=None):
        h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
        if extra_headers:
            h.update(extra_headers)
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},
            headers=h,
        )
        assert r.status_code == 200
        return r.json()["result"]

    r_th = _mcp_call("tg115_list_themes")
    assert r_th["isError"] is False
    th_dump = json.dumps(r_th, ensure_ascii=False)
    assert "my-private-store.example.com" not in th_dump
    assert "secret-hook.example.com" not in th_dump

    r_act = _mcp_call("tg115_activate_theme", {"theme_id": "obsidian-prism"})
    assert r_act["isError"] is False
    assert "secret-hook.example.com" not in json.dumps(r_act, ensure_ascii=False)

    # Overview error & task group stage sanitized
    with patch("app.web.mcp.get_status_payload", return_value={"error": "failed at https://internal.example.com/192.0.2.5 /Private/Dir", "authorized": False}):
        r_ov = _mcp_call("tg115_get_overview")
        ov_dump = json.dumps(r_ov, ensure_ascii=False)
        assert "internal.example.com" not in ov_dump
        assert "192.0.2.5" not in ov_dump
        assert "/Private/Dir" not in ov_dump

    with patch(
        "app.web.mcp.list_unified_tasks_payload",
        return_value={
            "counts": {"all": 1, "run": 1, "retry": 0, "done": 0, "fail": 0},
            "tasks": [{"id": "t1", "title": "MySecret", "save_path": "/Private/Dir", "stage": "downloading /Private/Dir from 203.0.113.8"}],
        },
    ):
        r_tg = _mcp_call("tg115_list_task_groups")
        tg_dump = json.dumps(r_tg, ensure_ascii=False)
        assert "203.0.113.8" not in tg_dump
        assert "/Private/Dir" not in tg_dump

    # 4. Unknown Exception generalized (never leaks raw str(e)), known errors sanitized
    with patch("app.web.mcp.list_themes_payload", side_effect=KeyError("secret_token=t115_should_not_leak /Private/Secret")):
        r_unk = _mcp_call("tg115_list_themes")
        assert r_unk["isError"] is True
        unk_dump = json.dumps(r_unk, ensure_ascii=False)
        assert "t115_should_not_leak" not in unk_dump
        assert "/Private/Secret" not in unk_dump
        assert r_unk["structuredContent"]["error"] == "execution_failed"

    with patch("app.web.mcp.list_themes_payload", side_effect=RuntimeError("boom https://secret.example.com/x token=t115_xyz999")):
        r_rt = _mcp_call("tg115_list_themes")
        assert r_rt["isError"] is True
        rt_dump = json.dumps(r_rt, ensure_ascii=False)
        assert "secret.example.com" not in rt_dump
        assert "t115_xyz999" not in rt_dump

    # 5. _resolve_request_origin validates forwarded headers & mask_sensitive=True uses relative icon path
    fake_req = MagicMock()
    fake_req.base_url = "http://testserver/"
    fake_req.headers = {"X-Forwarded-Proto": "javascript", "X-Forwarded-Host": "evil.example.com/path"}
    assert _resolve_request_origin(fake_req) == "http://testserver"

    fake_req.headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "mcp.example.com:8443"}
    assert _resolve_request_origin(fake_req) == "https://mcp.example.com:8443"

    r_init = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        headers={
            "Authorization": f"Bearer {tok}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "internal.example.com",
        },
    )
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["icons"][0]["src"] == "/mcp/icon.svg"

    # 6. [P1-04] Strict boolean check on tg115_delete_cloud_task
    fake_115 = MagicMock()
    init.openapi_115 = fake_115
    assert client.patch("/api/v1/mcp/settings", json={"allow_destructive": True}, headers=hdr).status_code == 200
    r_str_false = _mcp_call("tg115_delete_cloud_task", {"info_hash": "ih_abc", "delete_source": "false"})
    assert r_str_false["isError"] is True
    assert r_str_false["structuredContent"]["error"] == "invalid_params"
    fake_115.del_faild_offline_task.assert_not_called()


# ── [P1-05] /api/v1/setup/status Public Disclosure Minimization ──────────────

def test_p1_05_setup_status_minimizes_public_disclosure(sec_env):
    from app.core.config_store import build_default_config
    from app.utils.bot_settings import set_setting
    from app.web.auth import WEB_PASSWORD_HASH_KEY

    client = sec_env["client"]

    # 1. When initialized -> ONLY {"initialized": True}
    r_init = client.get("/api/v1/setup/status")
    assert r_init.status_code == 200
    assert r_init.json() == {"initialized": True}

    # 2. When uninitialized -> NEVER leaks data_dir, log_file, last_error, or bot_username
    old_cfg = init.bot_config
    try:
        init.bot_config = build_default_config()
        set_setting(WEB_PASSWORD_HASH_KEY, "")
        r_uninit = client.get("/api/v1/setup/status")
        assert r_uninit.status_code == 200
        body = r_uninit.json()
        assert body["initialized"] is False
        assert "data_dir" not in body
        assert "log_file" not in body
        assert "tg_status" not in body
        assert "last_error" not in json.dumps(body)
        assert sec_env["cfg_dir"] not in json.dumps(body)
        assert sec_env["tmp_dir"] not in json.dumps(body)
    finally:
        init.bot_config = old_cfg


# ── [P1-06] Login/Password Rate Limiter, Async PBKDF2 & Constant-Time User ──

def test_p1_06_brute_force_rate_limit_and_constant_time_dummy_verify(sec_env):
    from app.web import auth as auth_mod

    client = sec_env["client"]
    hdr = sec_env["headers"]
    auth_mod.reset_auth_rate_limiter()

    # 1. Wrong username MUST still run verify_password with _DUMMY_PASSWORD_HASH
    with patch("app.web.auth.verify_password", wraps=auth_mod.verify_password) as spy_verify:
        assert auth_mod.authenticate_user("nonexistent_user", "some_guess") is False
        spy_verify.assert_called_once_with("some_guess", auth_mod._DUMMY_PASSWORD_HASH)

    # 2. 5 failed logins lock out 6th attempt (even with correct password!) -> HTTP 429 + Retry-After + audit log
    for _ in range(auth_mod.AUTH_RATE_LIMIT_MAX_FAILURES):
        r_fail = client.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong_password"})
        assert r_fail.status_code == 401

    r_locked = client.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"})
    assert r_locked.status_code == 429
    assert int(r_locked.headers.get("retry-after") or 0) >= 1

    ops = client.get("/api/v1/operations", headers=hdr).json()["items"]
    assert any("防爆破" in op["action"] or "限流" in op["action"] for op in ops)

    # 3. Reset helper restores clean login
    auth_mod.reset_auth_rate_limiter()
    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"}).status_code == 200


# ── [P1-13 Web] Strict Reload, 115 Token Hot Sync & qr_auth Without __new__ ──

def test_p1_13_strict_reload_live_115_tokens_and_qr_auth_no_dunder_new(sec_env):
    from app.web import qr_auth

    client = sec_env["client"]
    hdr = sec_env["headers"]

    # 1. Corrupt YAML on disk -> POST /api/v1/settings/reload returns 400 and preserves original bot_config
    original_key = init.bot_config["web"]["api_key"]
    with open(init.CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write("web:\n  enabled: [unclosed\n")

    r_bad_reload = client.post("/api/v1/settings/reload", headers=hdr)
    assert r_bad_reload.status_code == 400
    assert init.bot_config["web"]["api_key"] == original_key

    # Restore valid config.yaml on disk
    from app.core.config_store import save_config_atomic
    save_config_atomic(init.bot_config, config_file=init.CONFIG_FILE)
    assert client.post("/api/v1/settings/reload", headers=hdr).status_code == 200

    # 2. Updating 115 tokens via PUT /api/v1/config hot-updates existing init.openapi_115 & TOKEN_FILE
    fake_client = MagicMock()
    fake_client.access_token = "old_acc"
    fake_client.refresh_token = "old_ref"
    init.openapi_115 = fake_client

    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_put = client.put(
            "/api/v1/config",
            json={"access_token": "new_acc_115", "refresh_token": "new_ref_115"},
            headers=hdr,
        )
        assert r_put.status_code == 200

    fake_client.set_tokens.assert_called_once_with("new_acc_115", "new_ref_115", persist=True)

    # 3. qr_auth.py must NOT contain __new__ bypass and _apply_qr_tokens uses create_empty + set_tokens
    qr_src_path = os.path.join(ROOT_DIR, "app", "web", "qr_auth.py")
    with open(qr_src_path, "r", encoding="utf-8") as f:
        qr_source = f.read()
    assert "__new__" not in qr_source

    init.openapi_115 = None
    dummy_created = MagicMock()
    with patch("app.core.open_115.OpenAPI_115.create_empty", return_value=dummy_created, create=True) as mock_ce:
        qr_auth._apply_qr_tokens("qr_acc_1", "qr_ref_1")
        mock_ce.assert_called_once()
        dummy_created.set_tokens.assert_called_once_with("qr_acc_1", "qr_ref_1", persist=True)
        assert init.openapi_115 is dummy_created


# ── [P2-01] Dynamic Secure Cookie, Logout Secret Rotation & Hardened SSE ─────

def test_p2_01_secure_cookie_logout_rotation_and_sse_hardening(sec_env, monkeypatch):
    from fastapi.testclient import TestClient
    from app.web import routes as routes_mod
    from app.web.app import create_web_app

    app = create_web_app()
    client_a = TestClient(app)
    client_b = TestClient(app, base_url="https://testserver")
    api_key = sec_env["api_key"]

    # 1. Dynamic Secure cookie flag: plain HTTP has no Secure; HTTPS sets Secure
    r_http_login = client_a.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"})
    assert r_http_login.status_code == 200
    http_set_cookie = r_http_login.headers.get("set-cookie") or ""
    assert "tg115_session=" in http_set_cookie
    assert "; secure" not in http_set_cookie.lower()

    # Also verify X-Forwarded-Proto: https on an HTTP client sets Secure
    xfp_client = TestClient(app)
    r_xfp_login = xfp_client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "SecPass_2026!"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert r_xfp_login.status_code == 200
    assert "; secure" in (r_xfp_login.headers.get("set-cookie") or "").lower()

    r_https_login = client_b.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "SecPass_2026!"},
    )
    assert r_https_login.status_code == 200
    https_set_cookie = r_https_login.headers.get("set-cookie") or ""
    assert "; secure" in https_set_cookie.lower()

    # Theme preview cookie also gets Secure under HTTPS
    r_prev_https = client_b.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert r_prev_https.status_code == 200
    assert "; secure" in (r_prev_https.headers.get("set-cookie") or "").lower()

    # 2. Anonymous logout MUST NOT rotate web.session_secret
    old_secret = init.bot_config["web"]["session_secret"]
    anon_client = TestClient(app)
    assert anon_client.post("/api/v1/auth/logout").status_code == 200
    assert init.bot_config["web"]["session_secret"] == old_secret
    assert client_a.get("/api/v1/auth/me").status_code == 200
    assert client_b.get("/api/v1/auth/me").status_code == 200

    # 3. Authenticated logout rotates web.session_secret atomically on disk & revokes ALL devices
    r_logout = client_a.post("/api/v1/auth/logout", headers={"X-Requested-With": "XMLHttpRequest"})
    assert r_logout.status_code == 200
    new_secret = init.bot_config["web"]["session_secret"]
    assert new_secret != old_secret
    disk_cfg = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
    assert disk_cfg["web"]["session_secret"] == new_secret
    # Both client A and client B are revoked immediately!
    assert client_a.get("/api/v1/auth/me").status_code == 401
    assert client_b.get("/api/v1/auth/me").status_code == 401

    # 4. SSE ?api_key= query auth is REMOVED (401), while X-API-Key header works (200)
    assert client_a.get(f"/api/v1/events/stream?once=true&api_key={api_key}").status_code == 401
    assert client_a.get(f"/api/v1/logs/stream?once=true&api_key={api_key}").status_code == 401
    assert client_a.get("/api/v1/events/stream?once=true", headers={"X-API-Key": api_key}).status_code == 200
    assert routes_mod.get_active_sse_count() == 0

    # 5. SSE global concurrency limit (10) -> 11th rejected with 429, slots cleanly released
    monkeypatch.setattr(routes_mod, "_sse_active_count", routes_mod.SSE_MAX_CONCURRENT_CONNECTIONS)
    r_429_ev = client_a.get("/api/v1/events/stream?once=true", headers={"X-API-Key": api_key})
    assert r_429_ev.status_code == 429
    r_429_lg = client_a.get("/api/v1/logs/stream?once=true", headers={"X-API-Key": api_key})
    assert r_429_lg.status_code == 429
    monkeypatch.setattr(routes_mod, "_sse_active_count", 0)

    # 6. SSE periodic re-auth disconnects live stream when session becomes invalid
    assert client_a.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"}).status_code == 200
    monkeypatch.setattr(routes_mod, "SSE_REAUTH_INTERVAL_SECONDS", 0.01)

    orig_is_authed = routes_mod._is_request_authenticated
    call_counter = {"n": 0}

    def _revoke_after_first(req):
        call_counter["n"] += 1
        return False

    with patch.object(routes_mod, "_is_request_authenticated", side_effect=_revoke_after_first):
        with client_a.stream("GET", "/api/v1/events/stream") as resp:
            assert resp.status_code == 200
            body_text = "".join(resp.iter_text())
            assert "event: auth_expired" in body_text
    assert routes_mod.get_active_sse_count() == 0


# ── [P2-02] Upload Size Caps, Import Hash Persist, Redacted Logs, Token & Export ──

def test_p2_02_upload_413_import_hash_redacted_logs_mcp_token_and_export(sec_env, capsys):
    from app.web import auth as auth_mod

    client = sec_env["client"]
    hdr = sec_env["headers"]

    # 1. Streaming upload 413 limits: /files/parse (10MB), /files/submit (10MB), /config/import (1MB)
    over_10mb = b"a" * (10 * 1024 * 1024 + 128)
    over_1mb = b"a" * (1 * 1024 * 1024 + 128)
    assert client.post(
        "/api/v1/files/parse",
        files={"file": ("huge.txt", over_10mb, "text/plain")},
        headers=hdr,
    ).status_code == 413
    assert client.post(
        "/api/v1/files/submit",
        files={"file": ("huge.txt", over_10mb, "text/plain")},
        headers=hdr,
    ).status_code == 413
    assert client.post(
        "/api/v1/config/import",
        files={"file": ("huge.yaml", over_1mb, "application/x-yaml")},
        headers=hdr,
    ).status_code == 413

    # 2. apply_imported_web_credentials() hashes plaintext password & immediately persists to disk
    import_yaml = yaml.safe_dump(
        {
            "config_version": 2,
            "web": {
                "username": "imp_admin",
                "password": "PlainImportedPassword_99",
                "api_key": sec_env["api_key"],
            },
        }
    )
    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_imp = client.post(
            "/api/v1/config/import",
            files={"file": ("config.yaml", import_yaml.encode("utf-8"), "application/x-yaml")},
            headers=hdr,
        )
        assert r_imp.status_code == 200
    disk_after_imp = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
    assert disk_after_imp["web"]["password"] == ""
    assert disk_after_imp["web"]["password_hash"].startswith("pbkdf2_sha256$")

    # 3. ensure_web_credentials auto-generated password MUST be written to 0o600 file ONLY (never logger or stderr!)
    import stat
    from app.utils.bot_settings import set_setting
    sec_env["logger"].warnings.clear()
    init.bot_config["web"]["password"] = ""
    init.bot_config["web"]["password_hash"] = ""
    set_setting(auth_mod.WEB_PASSWORD_HASH_KEY, "")
    res_gen = auth_mod.ensure_web_credentials(allow_auto_generate_password=True)
    gen_pwd = res_gen["generated_password"]
    pwd_file = res_gen["bootstrap_password_file"]
    assert gen_pwd
    assert pwd_file and os.path.isfile(pwd_file)
    assert os.path.basename(pwd_file) == ".web_initial_password"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(pwd_file).st_mode) == 0o600
    with open(pwd_file, "r", encoding="utf-8") as pf:
        assert gen_pwd in pf.read()
    assert all(gen_pwd not in w for w in sec_env["logger"].warnings)
    captured = capsys.readouterr()
    assert gen_pwd not in captured.err
    assert gen_pwd not in captured.out
    assert ".web_initial_password" in captured.err

    # 4. Web /api/v1/logs, /logs/download, /logs/stream ALL redact secrets
    with open(init.LOG_FILE, "w", encoding="utf-8") as lf:
        lf.write(
            "2026-12-26 00:00:01 INFO bot_token=123456789:SECRET_TG_BOT_TOK_AAA999\n"
            "2026-12-26 00:00:02 INFO access_token=acc_leak_111 code_verifier=pkce_leak_222\n"
            "2026-12-26 00:00:03 INFO Authorization: Bearer secret_bearer_333 key=t115_secretkey4444\n"
        )
    secrets_to_hide = ("SECRET_TG_BOT_TOK_AAA999", "acc_leak_111", "pkce_leak_222", "secret_bearer_333", "t115_secretkey4444")

    r_logs = client.get("/api/v1/logs?lines=50", headers=hdr)
    assert r_logs.status_code == 200
    logs_joined = "\n".join(r_logs.json()["lines"])
    for sec in secrets_to_hide:
        assert sec not in logs_joined

    r_dl = client.get("/api/v1/logs/download", headers=hdr)
    assert r_dl.status_code == 200
    for sec in secrets_to_hide:
        assert sec not in r_dl.text

    r_sse = client.get("/api/v1/logs/stream?once=true", headers=hdr)
    assert r_sse.status_code == 200
    for sec in secrets_to_hide:
        assert sec not in r_sse.text

    # 5. Custom non-empty mcp.token must be >= 24 chars (strict validation returns 422)
    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_short = client.put("/api/v1/config", json={"mcp": {"token": "too_short_123"}}, headers=hdr)
        assert r_short.status_code == 422
        assert "24" in r_short.json()["detail"]

        valid_custom_tok = "t115_mcp_custom_token_length_ok_1234"
        r_ok_tok = client.put("/api/v1/config", json={"mcp": {"token": valid_custom_tok}}, headers=hdr)
        assert r_ok_tok.status_code == 200

        # Logged-in Web UI still retains convenience of viewing/copying mcp.token and api_key
        assert client.get("/api/v1/mcp/settings", headers=hdr).json()["effective_token"] == valid_custom_tok
        assert client.get("/api/v1/settings", headers=hdr).json()["api_key"] == sec_env["api_key"]

    # 6. /api/v1/config/export strips all plaintext credentials by default (session_secret, api_key, password_hash, mcp.token)
    r_exp = client.get("/api/v1/config/export", headers=hdr)
    assert r_exp.status_code == 200
    exported = yaml.safe_load(r_exp.text)
    assert "session_secret" not in (exported.get("web") or {})
    assert "api_key" not in (exported.get("web") or {})
    assert "password_hash" not in (exported.get("web") or {})
    assert "token" not in (exported.get("mcp") or {})
    assert sec_env["api_key"] not in r_exp.text
    assert valid_custom_tok not in r_exp.text


# ── [P2-03] MCP Batch Cap, Per-IP Auth Rate Limit & CORS Whitelist ───────────

def test_p2_03_mcp_batch_limit_auth_rate_limit_and_cors_whitelist(sec_env):
    from app.web import mcp as mcp_mod

    client = sec_env["client"]
    tok = sec_env["mcp_token"]
    mcp_mod.reset_mcp_auth_rate_limiter()

    # 1. Batch > MAX_MCP_BATCH_SIZE (20) rejected with 400 / -32600; 20 succeeds
    batch_21 = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(mcp_mod.MAX_MCP_BATCH_SIZE + 1)]
    r_b21 = client.post(
        "/mcp",
        json=batch_21,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    assert r_b21.status_code == 400
    assert r_b21.json()["error"]["code"] == -32600

    batch_20 = batch_21[: mcp_mod.MAX_MCP_BATCH_SIZE]
    r_b20 = client.post(
        "/mcp",
        json=batch_20,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    assert r_b20.status_code == 200
    assert len(r_b20.json()) == mcp_mod.MAX_MCP_BATCH_SIZE

    # 2. CORS whitelist: unconfigured -> NO Access-Control-Allow-Origin; whitelist echoes only allowed origin
    init.bot_config["web"]["cors_origins"] = []
    r_opt_none = client.options("/mcp", headers={"Origin": "https://evil.example.com"})
    assert r_opt_none.status_code == 204
    assert r_opt_none.headers.get("access-control-allow-origin") is None

    init.bot_config["web"]["cors_origins"] = ["https://trusted.example.com"]
    r_opt_ok = client.options("/mcp", headers={"Origin": "https://trusted.example.com"})
    assert r_opt_ok.headers.get("access-control-allow-origin") == "https://trusted.example.com"
    r_opt_bad = client.options("/mcp", headers={"Origin": "https://evil.example.com"})
    assert r_opt_bad.headers.get("access-control-allow-origin") is None

    # 3. Per-IP sliding-window auth failure rate limit -> 429 + Retry-After
    for _ in range(mcp_mod.MCP_AUTH_RL_MAX_FAILURES):
        r_401 = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer wrong_mcp_tok"},
        )
        assert r_401.status_code == 401

    r_429 = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_429.status_code == 429
    assert int(r_429.headers.get("retry-after") or 0) >= 1

    mcp_mod.reset_mcp_auth_rate_limiter()
    assert client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": f"Bearer {tok}"},
    ).status_code == 200


# ── [P2-04] QR Auth Session Governance & Upstream Error Sanitization ─────────

def test_p2_04_qr_session_governance_cap_prune_and_error_sanitization(sec_env):
    import time as time_mod
    from app.web import qr_auth

    client = sec_env["client"]
    hdr = sec_env["headers"]
    qr_auth.reset_qr_sessions()
    init.bot_config["115_app_id"] = "100199999"

    fake_qr_resp = MagicMock(status_code=200)
    fake_qr_resp.json.return_value = {
        "data": {"uid": "u_qr", "time": 1700000000, "sign": "sig_qr", "qrcode": "https://115.com/scan/p2"}
    }

    # Stub background poll function (never patch global threading.Thread which breaks anyio to_thread!)
    with patch("app.web.qr_auth.requests.post", return_value=fake_qr_resp), \
         patch("app.web.qr_auth._poll_qr_session") as mock_poll:
        # 1. Starting a 2nd session auto-cancels the previous `waiting` session
        s1 = qr_auth.start_qr_session(client_ip="192.0.2.10")
        s2 = qr_auth.start_qr_session(client_ip="192.0.2.10")
        assert qr_auth.get_qr_session_status(s1["session_id"])["status"] == "cancelled"
        assert qr_auth.get_qr_session_status(s2["session_id"])["status"] == "waiting"

        # 2. Global active cap <= 2: if 2 sessions are `scanned`, starting a 3rd raises QrRateLimitError -> HTTP 429
        qr_auth.reset_qr_sessions()
        with qr_auth._lock:
            now = time_mod.time()
            for idx in (1, 2):
                qr_auth._sessions[f"scanned_{idx}"] = {
                    "session_id": f"scanned_{idx}",
                    "status": "scanned",
                    "message": "scanned",
                    "qr_data_url": "data:image/png;base64,AA==",
                    "created_at": now,
                    "finished_at": None,
                }
        r_cap = client.post("/api/v1/115/qr/start", headers=hdr)
        assert r_cap.status_code == 429

        # 3. Per-IP rate limit (6 starts -> 7th blocked with 429)
        qr_auth.reset_qr_sessions()
        for _ in range(qr_auth._QR_IP_MAX_STARTS):
            qr_auth.start_qr_session(client_ip="192.0.2.20")
        with pytest.raises(qr_auth.QrRateLimitError):
            qr_auth.start_qr_session(client_ip="192.0.2.20")

    # 4. Terminal sessions pruned after 60s & dict capped at 20
    qr_auth.reset_qr_sessions()
    now = time_mod.time()
    with qr_auth._lock:
        for i in range(25):
            qr_auth._sessions[f"old_{i}"] = {
                "session_id": f"old_{i}",
                "status": "cancelled",
                "message": "cancelled",
                "qr_data_url": "",
                "created_at": now - 10,
                "finished_at": now - (70 if i < 3 else 5),
            }
        qr_auth._prune_old_sessions(now)
        assert len(qr_auth._sessions) <= qr_auth._MAX_STORED_SESSIONS
        assert "old_0" not in qr_auth._sessions

    # 5. Upstream error dict is NEVER leaked externally; only concise Chinese error returned
    qr_auth.reset_qr_sessions()
    bad_upstream = MagicMock(status_code=200)
    bad_upstream.json.return_value = {"state": 0, "debug_secret": "internal_upstream_leak_777", "access_token": "tok_xyz"}
    with patch("app.web.qr_auth.requests.post", return_value=bad_upstream):
        r_err = client.post("/api/v1/115/qr/start", headers=hdr)
        assert r_err.status_code == 502
        detail = r_err.json()["detail"]
        assert "internal_upstream_leak_777" not in detail
        assert "tok_xyz" not in detail


# ── [P2-07 / P3-01 / P3-02] Single Atomic Write, Docs Gate, Runtime & No Aria2 ─

def test_p2_07_p3_01_p3_02_single_save_docs_runtime_zip_limits_and_no_aria2(sec_env):
    from fastapi.testclient import TestClient
    from app.core import config_store
    from app.web import themes as tmod
    from app.web.app import create_web_app

    client = sec_env["client"]
    hdr = sec_env["headers"]

    # 1. [P2-07 + P3-02] save_full_config_payload merges all updates into ONE single save_config_atomic()
    #    and silently ignores legacy `aria2` while omitting `aria2` from GET /api/v1/config
    with patch("app.core.config_store.save_config_atomic", wraps=config_store.save_config_atomic) as spy_save, \
         patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_put = client.put(
            "/api/v1/config",
            json={
                "log_level": "debug",
                "auto_retry_enabled": True,
                "retry_max_wait_hours": 48,
                "default_save_path": "/115/Unified",
                "web": {"notify_tg_on_web_download": False, "docs_enabled": False},
                "aria2": {"enable": True, "host": "http://192.0.2.5", "rpc_secret": "legacy"},
            },
            headers=hdr,
        )
        assert r_put.status_code == 200
        assert spy_save.call_count == 1
        put_body = r_put.json()
        assert "aria2" not in put_body
        assert put_body["auto_retry_enabled"] is True
        assert put_body["retry_max_wait_hours"] == 48

    r_cfg = client.get("/api/v1/config", headers=hdr)
    assert r_cfg.status_code == 200
    assert "aria2" not in r_cfg.json()

    # 2. [P3-01] /docs, /redoc, /openapi.json disabled by default (404), enabled only when web.docs_enabled=True
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    init.bot_config["web"]["docs_enabled"] = True
    docs_client = TestClient(create_web_app())
    assert docs_client.get("/docs").status_code == 200
    assert docs_client.get("/redoc").status_code == 200
    assert docs_client.get("/openapi.json").status_code == 200
    init.bot_config["web"]["docs_enabled"] = False

    # 3. [P3-01] Global security response headers on API, SPA & 404 responses
    for path in ("/api/v1/health", "/", "/docs"):
        r = client.get(path)
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"
        assert r.headers.get("referrer-policy") == "no-referrer"

    # 4. [P3-01] Unauthenticated /api/v1/themes/runtime ignores arbitrary ?theme_id= & strips metadata
    ext_zip = _make_zip([
        ("index.html", "<html><head></head><body>EXT_RT</body></html>"),
        ("theme.json", json.dumps({
            "id": "secret-ext",
            "name": "Secret Ext",
            "title": "私密皮肤",
            "repo_url": "https://github.com/example/secret-ext",
        })),
    ])
    assert client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("secret-ext.zip", ext_zip, "application/zip")},
        headers=hdr,
    ).status_code == 200

    r_rt_anon = client.get("/api/v1/themes/runtime?theme_id=secret-ext")
    assert r_rt_anon.status_code == 200
    rt_anon = r_rt_anon.json()
    assert rt_anon["effective_theme"] == "obsidian-prism"  # ignored arbitrary theme_id!
    assert "repo_url" not in rt_anon["theme_meta"]
    assert "installed_at" not in rt_anon["theme_meta"]

    # Official bypass alias still works unauthenticated
    r_rt_bypass = client.get("/api/v1/themes/runtime?theme_id=builtin")
    assert r_rt_bypass.status_code == 200
    assert r_rt_bypass.json()["effective_theme"] == "obsidian-prism"

    # Authenticated caller CAN query ?theme_id=secret-ext with full metadata
    r_rt_auth = client.get("/api/v1/themes/runtime?theme_id=secret-ext", headers=hdr)
    assert r_rt_auth.status_code == 200
    assert r_rt_auth.json()["effective_theme"] == "secret-ext"
    assert r_rt_auth.json()["theme_meta"]["repo_url"] == "https://github.com/example/secret-ext"

    # 5. [P3-01] ZIP entry count > 5000, theme.json > 256KB, and GitHub download URL explicit port/userinfo blocked
    dir_bomb_entries = [("index.html", "<html></html>")] + [(f"d_{i}/", b"") for i in range(5005)]
    r_dir_bomb = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("dirs.zip", _make_zip(dir_bomb_entries), "application/zip")},
        headers=hdr,
    )
    assert r_dir_bomb.status_code == 400
    assert "5000" in r_dir_bomb.json()["detail"]

    huge_manifest = json.dumps({"id": "huge-manifest", "pad": "x" * (260 * 1024)})
    r_huge_man = client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("huge-man.zip", _make_zip([("index.html", "<html></html>"), ("theme.json", huge_manifest)]), "application/zip")},
        headers=hdr,
    )
    assert r_huge_man.status_code == 400
    assert "256KB" in r_huge_man.json()["detail"]

    for bad_gh_dl in (
        "https://codeload.github.com:443/octocat/skin/zip/HEAD",
        "https://codeload.github.com:8443/octocat/skin/zip/HEAD",
        "https://user:pass@codeload.github.com/octocat/skin/zip/HEAD",
        "https://@codeload.github.com/octocat/skin/zip/HEAD",
    ):
        with pytest.raises(ValueError):
            tmod._validate_github_download_url(bad_gh_dl)


# ── [QA Polish] Manifest crossorigin="use-credentials" & docs_enabled Exposure ─

def test_qa_polish_manifest_crossorigin_and_docs_enabled_exposure(sec_env):
    from app.web import themes as tmod

    client = sec_env["client"]
    hdr = sec_env["headers"]

    # 1. rewrite_theme_index_html injects crossorigin="use-credentials" on manifest <link> (without duplicating)
    raw_plain = (
        '<html><head><link rel="icon" href="/icon.svg">'
        '<link rel="manifest" href="/manifest.webmanifest">'
        "</head><body>OK</body></html>"
    )
    rewritten_plain = tmod.rewrite_theme_index_html(raw_plain, "emerald-command")
    assert (
        '<link rel="manifest" href="/__themes/emerald-command/manifest.webmanifest" crossorigin="use-credentials">'
        in rewritten_plain
    )
    assert '<link rel="icon" href="/__themes/emerald-command/icon.svg">' in rewritten_plain
    assert rewritten_plain.count('<meta name="darkreader-lock">') == 1

    # Deduplicate darkreader-lock if theme HTML already includes one
    raw_with_lock = '<html><head><meta name="darkreader-lock" /><meta name="darkreader-lock"></head><body>OK</body></html>'
    rewritten_lock = tmod.rewrite_theme_index_html(raw_with_lock, "obsidian-prism")
    assert rewritten_lock.count('<meta name="darkreader-lock">') == 1

    raw_self_closing = '<head><link rel="manifest" href="./manifest.webmanifest" /></head>'
    rewritten_sc = tmod.rewrite_theme_index_html(raw_self_closing, "emerald-command")
    assert (
        '<link rel="manifest" href="/__themes/emerald-command/manifest.webmanifest" crossorigin="use-credentials" />'
        in rewritten_sc
    )

    raw_existing = '<head><link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials"></head>'
    rewritten_ex = tmod.rewrite_theme_index_html(raw_existing, "emerald-command")
    assert rewritten_ex.count("crossorigin") == 1

    # 2. Previewed theme index.html contains crossorigin="use-credentials" & manifest returns 200 with session + preview cookies
    # Add manifest.webmanifest to emerald-command for full end-to-end preview check
    with open(os.path.join(sec_env["official_dir"], "emerald-command", "manifest.webmanifest"), "w", encoding="utf-8") as mf:
        mf.write('{"name":"Emerald"}')

    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "SecPass_2026!"}).status_code == 200
    assert client.post(
        "/api/v1/themes/preview",
        json={"theme_id": "emerald-command"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ).status_code == 200

    # Seed manifest link into emerald-command index.html
    em_idx = os.path.join(sec_env["official_dir"], "emerald-command", "index.html")
    with open(em_idx, "w", encoding="utf-8") as f:
        f.write('<!doctype html><html><head><link rel="manifest" href="/manifest.webmanifest"></head><body>EMERALD</body></html>')

    r_prev_html = client.get("/")
    assert r_prev_html.status_code == 200
    assert (
        '<link rel="manifest" href="/__themes/emerald-command/manifest.webmanifest" crossorigin="use-credentials">'
        in r_prev_html.text
    )
    r_prev_manifest = client.get("/__themes/emerald-command/manifest.webmanifest")
    assert r_prev_manifest.status_code == 200

    # 2b. [P1-A WebKit cookie-less manifest loader]
    # Anonymous (zero cookie) fetch of inactive official built-in manifest/icon returns 200 with nosniff;
    # inactive official JS/CSS and ANY unactivated third-party theme manifest/icon STILL return 403!
    from fastapi.testclient import TestClient
    from app.web.app import create_web_app

    ext_pwa_zip = _make_zip([
        ("index.html", "<html><head></head><body>EXT_PWA</body></html>"),
        ("theme.json", json.dumps({"id": "ext-pwa-skin", "name": "Ext PWA"})),
        ("manifest.webmanifest", '{"name":"ExtPWA"}'),
        ("icon.svg", '<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
    ])
    assert client.post(
        "/api/v1/themes/install/zip",
        files={"file": ("ext-pwa-skin.zip", ext_pwa_zip, "application/zip")},
        headers=hdr,
    ).status_code == 200

    anon_client = TestClient(create_web_app())
    r_anon_em_man = anon_client.get("/__themes/emerald-command/manifest.webmanifest")
    assert r_anon_em_man.status_code == 200
    assert r_anon_em_man.headers.get("x-content-type-options") == "nosniff"
    r_anon_em_icon = anon_client.get("/__themes/emerald-command/icon.svg")
    assert r_anon_em_icon.status_code == 200
    assert r_anon_em_icon.headers.get("x-content-type-options") == "nosniff"
    assert "default-src 'none'" in (r_anon_em_icon.headers.get("content-security-policy") or "")

    # Non-PWA official assets (JS) & ALL unactivated third-party PWA/assets MUST remain strictly 403!
    assert anon_client.get("/__themes/emerald-command/assets/em-55667788.js").status_code == 403
    assert anon_client.get("/__themes/emerald-command/index.html").status_code == 403
    assert anon_client.get("/__themes/emerald-command/theme.json").status_code == 403
    assert anon_client.get("/__themes/ext-pwa-skin/manifest.webmanifest").status_code == 403
    assert anon_client.get("/__themes/ext-pwa-skin/icon.svg").status_code == 403

    # 3. docs_enabled exposed cleanly across /themes/runtime, /status, /settings, and /config
    assert client.get("/api/v1/themes/runtime").json()["docs_enabled"] is False
    assert client.get("/api/v1/status", headers=hdr).json()["docs_enabled"] is False
    assert client.get("/api/v1/settings", headers=hdr).json()["docs_enabled"] is False
    assert client.get("/api/v1/config", headers=hdr).json()["web"]["docs_enabled"] is False

    init.bot_config["web"]["docs_enabled"] = True
    try:
        assert client.get("/api/v1/themes/runtime").json()["docs_enabled"] is True
        assert client.get("/api/v1/status", headers=hdr).json()["docs_enabled"] is True
        assert client.get("/api/v1/settings", headers=hdr).json()["docs_enabled"] is True
        assert client.get("/api/v1/config", headers=hdr).json()["web"]["docs_enabled"] is True
    finally:
        init.bot_config["web"]["docs_enabled"] = False


