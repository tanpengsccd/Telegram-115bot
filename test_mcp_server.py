# -*- coding: utf-8 -*-
"""Comprehensive unit & integration tests for native stateless Streamable HTTP MCP Server,
Web Management API (`/api/v1/mcp/*`), safety boundaries, `mask_sensitive` privacy redaction,
and `scripts/mcp_stdio_bridge.py`."""

import importlib.util
import io
import json
import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
import yaml

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init


class _DummyLogger:
    def debug(self, msg, *a, **kw): pass
    def info(self, msg, *a, **kw): pass
    def warn(self, msg, *a, **kw): pass
    def warning(self, msg, *a, **kw): pass
    def error(self, msg, *a, **kw): pass


def _make_fake_115():
    fake = MagicMock()
    fake.access_token = "secret_access_token_value_999"
    fake.refresh_token = "secret_refresh_token_value_888"
    fake.get_user_info.return_value = {
        "user_id": 98765432,
        "user_name": "PrivateAliceUser",
        "vip_info": {"level_name": "超级VIP", "expire": 253402271999},
        "rt_space_info": {
            "all_total": {"size": 2000, "size_format": "2.00PB"},
            "all_use": {"size": 400, "size_format": "400TB"},
            "all_remain": {"size": 1600, "size_format": "1.60PB"},
        },
    }
    fake.get_quota_info.return_value = {
        "count": 5000,
        "used": 120,
        "surplus": 4880,
        "max_size": 500,
        "package": [
            {
                "name": "月度VIP配额",
                "surplus": 4880,
                "expire_info": [{"surplus": 4880, "expire_time": int(time.time()) + 10 * 86400}],
            }
        ],
    }
    fake.get_offline_tasks_by_page.return_value = {
        "count": 2,
        "page_count": 1,
        "tasks": [
            {
                "info_hash": "ih_cloud_001",
                "name": "SecretFamilyTrip2026.mkv",
                "status": 2,
                "percentDone": 100,
                "size": 1073741824,
                "url": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=SecretFamilyTrip2026",
                "add_time": int(time.time()) - 3600,
            },
            {
                "info_hash": "ih_cloud_002",
                "name": "FailedArchive.mp4",
                "status": -1,
                "percentDone": 0,
                "size": 524288000,
                "url": "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "add_time": int(time.time()) - 1800,
            },
        ],
    }
    fake.del_faild_offline_task.return_value = True
    fake.clear_cloud_task.return_value = True
    return fake


def _create_official_theme(parent_dir: str, theme_id: str, title: str):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(f"<!doctype html><html><head><title>{title}</title></head><body>{theme_id}</body></html>")
    with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
        json.dump({"id": theme_id, "name": title, "title": title, "version": "1.0.0"}, f, ensure_ascii=False)


@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    official_dir = tmp_path / "official_themes"
    cfg_dir.mkdir()
    tmp_dir.mkdir()
    official_dir.mkdir()

    _create_official_theme(str(official_dir), "obsidian-prism", "Obsidian Prism")
    _create_official_theme(str(official_dir), "emerald-command", "Emerald Command")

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

    init.CONFIG = str(cfg_dir)
    init.TEMP = str(tmp_dir)
    init.CONFIG_FILE = str(cfg_dir / "config.yaml")
    init.DB_FILE = str(cfg_dir / "db.db")
    init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
    init.LOG_FILE = str(tmp_dir / "115bot.log")
    init.logger = _DummyLogger()
    fake_115 = _make_fake_115()
    init.openapi_115 = fake_115

    from app.core.config_store import build_default_config, save_config_atomic
    from app.web import mcp as mcp_mod
    from app.web import themes as themes_mod
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches
    from app.utils import task_tracker
    from app.web.app import create_web_app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(themes_mod, "OFFICIAL_THEMES_DIR", str(official_dir))
    mcp_mod.reset_mcp_auth_rate_limiter()

    web_api_key = "t115_web_master_key_abcdef1234567890"
    mcp_token = "t115_mcp_server_test_token_abcdef123456"
    cfg = build_default_config()
    cfg.update({
        "allowed_user": [555666777],
        "bot_token": "123456789:SECRET_TG_BOT_TOKEN_XYZ123456",
        "115_app_id": "100199999",
        "access_token": "secret_access_token_value_999",
        "refresh_token": "secret_refresh_token_value_888",
        "tg_api_hash": "super_secret_tg_api_hash",
        "api_key": "super_secret_emby_key",
        "default_save_path": "/PrivateCloud/Movies/VIP",
        "clean_policy": {"switch": "on", "less_than": "150M"},
        "category_folder": [
            {
                "name": "movies",
                "display_name": "电影",
                "path_map": [
                    {"name": "私人电影", "path": "/PrivateCloud/Movies/VIP"},
                    {"name": "纪录片", "path": "/PrivateCloud/Docs/4K"},
                ],
            }
        ],
    })
    cfg["web"].update({
        "enabled": True,
        "username": "admin",
        "password": "",
        "password_hash": hash_password("admin_secret_pass_123"),
        "session_secret": "b" * 64,
        "api_key": web_api_key,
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
    task_tracker.clear_tasks()
    reset_web_caches()

    client = TestClient(create_web_app())
    web_headers = {"X-API-Key": web_api_key}

    try:
        yield {
            "client": client,
            "web_api_key": web_api_key,
            "mcp_token": mcp_token,
            "web_headers": web_headers,
            "fake_115": fake_115,
            "log_file": str(tmp_dir / "115bot.log"),
            "cfg_file": str(cfg_dir / "config.yaml"),
        }
    finally:
        mcp_mod.reset_mcp_auth_rate_limiter()
        reset_web_caches()
        task_tracker.clear_tasks()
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


def _rpc(client, method: str, params=None, *, token: str = "", msg_id=1, use_x_api_key: bool = False, extra_headers=None):
    headers = {"Content-Type": "application/json"}
    if token:
        if use_x_api_key:
            headers["X-API-Key"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    body = {"jsonrpc": "2.0", "method": method}
    if msg_id is not None:
        body["id"] = msg_id
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


def _call_tool(client, token: str, name: str, arguments=None):
    resp = _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, token=token)
    assert resp.status_code == 200
    data = resp.json()
    assert data["jsonrpc"] == "2.0"
    assert "result" in data, f"Expected result, got: {data}"
    return data["result"]


def test_01_protocol_lifecycle_http_methods_icon_and_limits(mcp_env):
    client = mcp_env["client"]
    tok = mcp_env["mcp_token"]

    # 1. Public icon SVG (GET & HEAD, no auth required)
    r_icon = client.get("/mcp/icon.svg")
    assert r_icon.status_code == 200
    assert "image/svg+xml" in (r_icon.headers.get("content-type") or "")
    assert "max-age=86400" in (r_icon.headers.get("cache-control") or "")
    assert r_icon.headers.get("cross-origin-resource-policy") == "cross-origin"
    assert "<svg" in r_icon.text and "</svg>" in r_icon.text

    r_icon_head = client.head("/mcp/icon.svg")
    assert r_icon_head.status_code == 200
    assert r_icon_head.text == ""
    assert "image/svg+xml" in (r_icon_head.headers.get("content-type") or "")

    # 2. HTTP method contract: GET -> 405, DELETE -> 204, OPTIONS -> 204
    r_get = client.get("/mcp")
    assert r_get.status_code == 405
    allow_hdr = r_get.headers.get("allow") or ""
    assert "POST" in allow_hdr and "OPTIONS" in allow_hdr and "DELETE" in allow_hdr

    r_del = client.delete("/mcp")
    assert r_del.status_code == 204

    r_opt = client.options("/mcp")
    assert r_opt.status_code == 204
    # P2-03: when web.cors_origins is unconfigured, /mcp MUST NOT emit wildcard Access-Control-Allow-Origin: *
    assert r_opt.headers.get("access-control-allow-origin") is None

    # 3. initialize handshake with supported version -> echoes version & serverInfo.icons
    r_init = _rpc(
        client,
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
        token=tok,
    )
    assert r_init.status_code == 200
    assert r_init.headers.get("mcp-protocol-version") == "2025-11-25"
    res = r_init.json()["result"]
    assert res["protocolVersion"] == "2025-11-25"
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    sinfo = res["serverInfo"]
    assert sinfo["name"] == "telegram-115bot-mcp"
    assert sinfo["title"] == "Telegram-115Bot MCP"
    assert sinfo["version"]
    assert isinstance(sinfo["icons"], list) and len(sinfo["icons"]) >= 1
    assert sinfo["icons"][0]["src"].endswith("/mcp/icon.svg")
    assert sinfo["icons"][0]["mimeType"] == "image/svg+xml"
    assert sinfo["icons"][0]["sizes"] == ["any"]
    assert res["instructions"]

    # Unsupported protocolVersion falls back to 2025-03-26
    r_init_fb = _rpc(client, "initialize", {"protocolVersion": "1999-01-01"}, token=tok)
    assert r_init_fb.status_code == 200
    assert r_init_fb.json()["result"]["protocolVersion"] == "2025-03-26"
    assert r_init_fb.headers.get("mcp-protocol-version") == "2025-03-26"

    # 4. notifications/initialized -> 202 Accepted with empty body
    r_notif = _rpc(client, "notifications/initialized", token=tok, msg_id=None)
    assert r_notif.status_code == 202
    assert r_notif.text == ""

    # 5. ping -> {}
    r_ping = _rpc(client, "ping", token=tok)
    assert r_ping.status_code == 200
    assert r_ping.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # Batch RPC with ping + notification returns 1-item array
    r_batch = client.post(
        "/mcp",
        json=[
            {"jsonrpc": "2.0", "id": "b1", "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ],
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    assert r_batch.status_code == 200
    assert r_batch.json() == [{"jsonrpc": "2.0", "id": "b1", "result": {}}]

    # Unknown method -> -32601; unknown tool -> -32602
    assert _rpc(client, "no/such/method", token=tok).json()["error"]["code"] == -32601
    assert _rpc(client, "tools/call", {"name": "no_such_tool", "arguments": {}}, token=tok).json()["error"]["code"] == -32602

    # 6. Malformed JSON -> 400; Oversized (>16MB) body -> 413
    r_bad_json = client.post(
        "/mcp",
        content=b"{not-valid-json",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    assert r_bad_json.status_code == 400
    assert r_bad_json.json()["error"]["code"] == -32700

    huge_payload = b" " * (16 * 1024 * 1024 + 64)
    r_huge = client.post(
        "/mcp",
        content=huge_payload,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    assert r_huge.status_code == 413


def test_02_authentication_and_independent_token_rotation(mcp_env):
    from app.core.config_store import update_config_fields
    from app.web import mcp as mcp_mod

    client = mcp_env["client"]
    web_key = mcp_env["web_api_key"]
    initial_mcp_token = mcp_env["mcp_token"]
    whdr = mcp_env["web_headers"]
    mcp_mod.reset_mcp_auth_rate_limiter()

    # 1. Missing credentials -> 401 with WWW-Authenticate
    r_no_auth = _rpc(client, "ping")
    assert r_no_auth.status_code == 401
    assert 'Bearer realm="Telegram-115Bot MCP"' in (r_no_auth.headers.get("www-authenticate") or "")

    # 2. Wrong token -> 401
    assert _rpc(client, "ping", token="t115_wrong_token_0000").status_code == 401
    assert _rpc(client, "ping", token="t115_wrong_token_0000", use_x_api_key=True).status_code == 401

    # 3. Web API Key MUST be rejected on /mcp (both Bearer and X-API-Key), while independent MCP token is accepted
    assert _rpc(client, "ping", token=web_key).status_code == 401
    assert _rpc(client, "ping", token=web_key, use_x_api_key=True).status_code == 401
    # 5 consecutive 401 failures above trigger per-IP brute-force lockout; reset limiter before valid token checks
    mcp_mod.reset_mcp_auth_rate_limiter()
    assert _rpc(client, "ping", token=initial_mcp_token).status_code == 200
    assert _rpc(client, "ping", token=initial_mcp_token, use_x_api_key=True).status_code == 200

    # 4. Rotate to a fresh independent MCP token -> old token & Web API Key REJECTED, new token ACCEPTED
    r_rot = client.post("/api/v1/mcp/token/rotate", json={"use_web_api_key": False}, headers=whdr)
    assert r_rot.status_code == 200
    rot_data = r_rot.json()
    custom_token = rot_data["effective_token"]
    assert custom_token.startswith("t115_mcp_") and len(custom_token) == len("t115_mcp_") + 40
    assert custom_token != initial_mcp_token
    assert rot_data["has_custom_token"] is True
    assert rot_data["using_web_api_key"] is False
    assert "****" in rot_data["token_masked"]

    # Persisted on disk
    disk_cfg = yaml.safe_load(open(mcp_env["cfg_file"], "r", encoding="utf-8"))
    assert disk_cfg["mcp"]["token"] == custom_token

    # Old MCP token and Web API key rejected on /mcp, new independent token succeeds
    assert _rpc(client, "ping", token=initial_mcp_token).status_code == 401
    assert _rpc(client, "ping", token=web_key).status_code == 401
    assert _rpc(client, "ping", token=custom_token).status_code == 200
    assert _rpc(client, "ping", token=custom_token, use_x_api_key=True).status_code == 200

    # 5. Attempting to fall back to Web API Key (use_web_api_key=True) MUST be rejected with HTTP 422
    r_back = client.post("/api/v1/mcp/token/rotate", json={"use_web_api_key": True}, headers=whdr)
    assert r_back.status_code == 422

    # 6. When mcp.token is empty, /mcp MUST NOT fall back to web.api_key (returns 401)
    update_config_fields(lambda cfg: cfg.setdefault("mcp", {}).__setitem__("token", ""))
    r_empty = _rpc(client, "ping", token=web_key)
    assert r_empty.status_code == 401
    assert "not configured" in r_empty.json()["error"]["message"]
    assert _rpc(client, "ping", token=custom_token).status_code == 401


def test_03_enabled_toggle_and_mode_scope_filtering(mcp_env):
    client = mcp_env["client"]
    tok = mcp_env["mcp_token"]
    whdr = mcp_env["web_headers"]

    # 1. Disable MCP -> HTTP 503 with exact disabled error
    r_off = client.patch("/api/v1/mcp/settings", json={"enabled": False}, headers=whdr)
    assert r_off.status_code == 200
    assert r_off.json()["enabled"] is False

    r_503 = _rpc(client, "ping", token=tok)
    assert r_503.status_code == 503
    assert r_503.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32000, "message": "MCP service is disabled"},
    }

    # Re-enable in read_only mode
    r_ro = client.patch("/api/v1/mcp/settings", json={"enabled": True, "mode": "read_only"}, headers=whdr)
    assert r_ro.status_code == 200
    ro_settings = r_ro.json()
    assert ro_settings["mode"] == "read_only"
    assert ro_settings["tool_counts"] == {"total": 25, "read_only": 14, "write": 11, "exposed": 14}

    # 2. tools/list in read_only returns ONLY 14 read-only tools
    r_list_ro = _rpc(client, "tools/list", token=tok)
    assert r_list_ro.status_code == 200
    ro_tools = r_list_ro.json()["result"]["tools"]
    assert len(ro_tools) == 14
    assert all(t["annotations"]["readOnlyHint"] is True for t in ro_tools)
    expected_ro_names = {
        "tg115_get_overview",
        "tg115_list_task_groups",
        "tg115_get_task_group",
        "tg115_list_cloud_tasks",
        "tg115_parse_links",
        "tg115_list_categories",
        "tg115_list_themes",
        "tg115_list_operation_logs",
        "tg115_get_recent_logs",
        "tg115_list_cloud_files",
        "tg115_preview_cloud_archive",
        "tg115_parse_file",
        "tg115_get_cloud_extract_progress",
        "tg115_get_live_task",
    }
    assert {t["name"] for t in ro_tools} == expected_ro_names

    # Calling a write tool in read_only mode MUST be rejected with isError=True
    res_blocked = _call_tool(client, tok, "tg115_activate_theme", {"theme_id": "emerald-command"})
    assert res_blocked["isError"] is True
    assert "只读模式" in res_blocked["content"][0]["text"]

    # 3. Switch back to full mode -> all 25 tools visible
    r_full = client.patch("/api/v1/mcp/settings", json={"mode": "full"}, headers=whdr)
    assert r_full.status_code == 200
    assert r_full.json()["tool_counts"] == {"total": 25, "read_only": 14, "write": 11, "exposed": 25}

    r_list_full = _rpc(client, "tools/list", token=tok)
    full_tools = r_list_full.json()["result"]["tools"]
    assert len(full_tools) == 25
    expected_write_names = {
        "tg115_submit_download",
        "tg115_retry_task_group",
        "tg115_delete_task_group",
        "tg115_clear_cloud_tasks",
        "tg115_delete_cloud_task",
        "tg115_activate_theme",
        "tg115_extract_cloud_archive",
        "tg115_submit_file_download",
        "tg115_mv_cloud_file",
        "tg115_delete_cloud_files",
        "tg115_upload_cloud_file",
    }
    assert {t["name"] for t in full_tools} == (expected_ro_names | expected_write_names)


def test_04_tools_execution_safety_boundaries_and_audit_logs(mcp_env):
    client = mcp_env["client"]
    tok = mcp_env["mcp_token"]
    whdr = mcp_env["web_headers"]
    fake_115 = mcp_env["fake_115"]

    from app.core import batch_task_manager as btm

    m1 = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=MovieA"
    m2 = "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98&dn=MovieB"
    gid = btm.create_batch_task_group("WeekendPack", "/PrivateCloud/Movies/VIP", 2, chat_id=555666777)
    btm.save_batch_task_items(gid, [{"link": m1}, {"link": m2}])
    btm.update_task_item_status(m1, gid, "success", "MovieA.mkv")
    btm.update_task_item_status(m2, gid, "failed", "MovieB.mkv")
    btm.update_task_group_counts(gid)

    # 1. tg115_get_overview: returns complete overview with ZERO credential leaks
    ov_res = _call_tool(client, tok, "tg115_get_overview", {"force_refresh": True})
    assert ov_res["isError"] is False
    ov = ov_res["structuredContent"]
    assert ov["authorized"] is True
    assert ov["account"]["user_name"] == "PrivateAliceUser"
    assert ov["quota"]["surplus"] == 4880
    assert ov["clean_policy"] == {"switch": "on", "less_than": "150M"}
    assert ov["active_theme"]["effective_theme"] == "obsidian-prism"
    assert ov["task_queue_summary"]["retry"] == 1
    ov_text = ov_res["content"][0]["text"]
    for secret in (
        "SECRET_TG_BOT_TOKEN",
        "secret_access_token_value_999",
        "secret_refresh_token_value_888",
        "super_secret_tg_api_hash",
        "super_secret_emby_key",
        mcp_env["web_api_key"],
        mcp_env["mcp_token"],
        "pbkdf2_sha256",
    ):
        assert secret not in ov_text, f"Secret leaked in tg115_get_overview: {secret}"

    # 2. tg115_list_task_groups & tg115_get_task_group
    lg_res = _call_tool(client, tok, "tg115_list_task_groups", {"status": "retry", "limit": 10})
    assert lg_res["isError"] is False
    assert len(lg_res["structuredContent"]["tasks"]) == 1
    assert lg_res["structuredContent"]["tasks"][0]["id"] == gid

    detail_res = _call_tool(client, tok, "tg115_get_task_group", {"group_id": gid})
    assert detail_res["isError"] is False
    assert detail_res["structuredContent"]["summary"]["success"] == 1
    assert detail_res["structuredContent"]["summary"]["failed"] == 1
    assert len(detail_res["structuredContent"]["items"]) == 2

    # 3. tg115_list_cloud_tasks, tg115_parse_links, tg115_list_categories, tg115_list_themes
    ct_res = _call_tool(client, tok, "tg115_list_cloud_tasks", {"page": 1})
    assert ct_res["isError"] is False
    assert len(ct_res["structuredContent"]["tasks"]) == 2

    pl_res = _call_tool(client, tok, "tg115_parse_links", {"raw_text": f"精选合集\n{m1}\n{m2}"})
    assert pl_res["isError"] is False
    assert pl_res["structuredContent"]["link_count"] == 2
    assert pl_res["structuredContent"]["suggested_folder_name"] == "精选合集"

    cat_res = _call_tool(client, tok, "tg115_list_categories")
    assert cat_res["isError"] is False
    assert cat_res["structuredContent"]["default_save_path"] == "/PrivateCloud/Movies/VIP"
    assert len(cat_res["structuredContent"]["categories"]) == 1

    th_res = _call_tool(client, tok, "tg115_list_themes")
    assert th_res["isError"] is False
    theme_ids = [t["id"] for t in th_res["structuredContent"]["themes"]]
    assert theme_ids == ["obsidian-prism", "emerald-command"]
    assert "builtin" not in theme_ids

    # 4. tg115_get_recent_logs: ALWAYS redacts tokens/passwords even when mask_sensitive=False
    with open(mcp_env["log_file"], "w", encoding="utf-8") as lf:
        lf.write(
            "2026-12-18 10:00:01 INFO bot_token=123456789:SECRET_TG_BOT_TOKEN_XYZ123456 started\n"
            "2026-12-18 10:00:02 INFO access_token=acc_secret_111 refresh_token=ref_secret_222\n"
            "2026-12-18 10:00:03 INFO api_key=emby_key_333 password=my_plain_pass\n"
            "2026-12-18 10:00:04 INFO Authorization: Bearer super_secret_bearer_token\n"
            "2026-12-18 10:00:05 INFO key t115_abcdef1234567890 and t115_mcp_9988776655443322\n"
            "2026-12-18 10:00:06 INFO 下载完成 /PrivateCloud/Movies/VIP/MovieA.mkv user_id=555666777\n"
        )
    logs_res = _call_tool(client, tok, "tg115_get_recent_logs", {"lines": 50})
    assert logs_res["isError"] is False
    joined_logs = "\n".join(logs_res["structuredContent"]["lines"])
    for leaked in (
        "SECRET_TG_BOT_TOKEN",
        "acc_secret_111",
        "ref_secret_222",
        "emby_key_333",
        "my_plain_pass",
        "super_secret_bearer_token",
        "t115_abcdef1234567890",
        "t115_mcp_9988776655443322",
    ):
        assert leaked not in joined_logs, f"Secret leaked in tg115_get_recent_logs: {leaked}"
    # When mask_sensitive=False, non-secret path/filename remains readable
    assert "/PrivateCloud/Movies/VIP/MovieA.mkv" in joined_logs

    # 5. tg115_clear_cloud_tasks: flag=0 succeeds, flag=4/5/invalid HARD REJECTED
    clr_ok = _call_tool(client, tok, "tg115_clear_cloud_tasks", {"flag": 0})
    assert clr_ok["isError"] is False
    fake_115.clear_cloud_task.assert_called_with(0)

    for bad_flag in (4, 5, 3, -1, True):
        fake_115.clear_cloud_task.reset_mock()
        clr_bad = _call_tool(client, tok, "tg115_clear_cloud_tasks", {"flag": bad_flag})
        assert clr_bad["isError"] is True, f"flag={bad_flag} MUST be rejected!"
        fake_115.clear_cloud_task.assert_not_called()

    # 6. tg115_delete_cloud_task: strict boolean validation (P1-04) + allow_destructive guard
    fake_115.del_faild_offline_task.reset_mock()
    for bad_bool in ("false", "true", 1, 0):
        del_bad_type = _call_tool(
            client, tok, "tg115_delete_cloud_task", {"info_hash": "ih_cloud_001", "delete_source": bad_bool}
        )
        assert del_bad_type["isError"] is True
        assert del_bad_type["structuredContent"]["error"] == "invalid_params"
        fake_115.del_faild_offline_task.assert_not_called()

    del_safe = _call_tool(client, tok, "tg115_delete_cloud_task", {"info_hash": "ih_cloud_001", "delete_source": False})
    assert del_safe["isError"] is False
    fake_115.del_faild_offline_task.assert_called_once_with("ih_cloud_001", False)

    fake_115.del_faild_offline_task.reset_mock()
    del_blocked = _call_tool(client, tok, "tg115_delete_cloud_task", {"info_hash": "ih_cloud_001", "delete_source": True})
    assert del_blocked["isError"] is True
    assert "allow_destructive" in del_blocked["content"][0]["text"]
    fake_115.del_faild_offline_task.assert_not_called()

    # Enable allow_destructive=True -> now succeeds
    assert client.patch("/api/v1/mcp/settings", json={"allow_destructive": True}, headers=whdr).status_code == 200
    del_allowed = _call_tool(client, tok, "tg115_delete_cloud_task", {"info_hash": "ih_cloud_001", "delete_source": True})
    assert del_allowed["isError"] is False
    fake_115.del_faild_offline_task.assert_called_once_with("ih_cloud_001", True)

    # 7. tg115_submit_download, tg115_retry_task_group, tg115_delete_task_group, tg115_activate_theme
    with patch("app.web.services.download_executor.submit") as mock_sub:
        sub_res = _call_tool(
            client,
            tok,
            "tg115_submit_download",
            {"links": [m1, m2], "custom_folder_name": "McpFolder", "notify_tg": False},
        )
        assert sub_res["isError"] is False
        assert sub_res["structuredContent"]["accepted_count"] == 2
        mock_sub.assert_called_once()

    with patch("app.web.services.retry_batch_group_now", return_value={"ok": True, "message": "已立即重试"}):
        ret_res = _call_tool(client, tok, "tg115_retry_task_group", {"group_id": gid})
        assert ret_res["isError"] is False
        assert ret_res["structuredContent"]["ok"] is True

    del_grp_res = _call_tool(client, tok, "tg115_delete_task_group", {"group_id": gid})
    assert del_grp_res["isError"] is False

    act_res = _call_tool(client, tok, "tg115_activate_theme", {"theme_id": "emerald-command"})
    assert act_res["isError"] is False
    assert act_res["structuredContent"]["active_theme"] == "emerald-command"

    # 8. Verify MCP audit operations recorded under source="MCP"
    ops_res = _call_tool(client, tok, "tg115_list_operation_logs", {"limit": 50})
    assert ops_res["isError"] is False
    mcp_ops = [op for op in ops_res["structuredContent"]["items"] if op["source"] == "MCP"]
    mcp_actions = {op["action"] for op in mcp_ops}
    assert {"提交离线下载", "手动重试任务组", "删除任务记录", "清空115云端任务", "删除115云端任务", "切换Web皮肤"}.issubset(mcp_actions)


def test_05_mask_sensitive_privacy_redaction_across_tools(mcp_env):
    client = mcp_env["client"]
    tok = mcp_env["mcp_token"]
    whdr = mcp_env["web_headers"]

    from app.core import batch_task_manager as btm
    from app.utils.operation_log import record_operation

    m1 = "magnet:?xt=urn:btih:1234567890abcdef1234567890abcdef12345678&dn=UltraPrivateVideo"
    ed2k1 = "ed2k://|file|UltraPrivateEpisode.mkv|102400|0123456789ABCDEF0123456789ABCDEF|/"
    gid = btm.create_batch_task_group("UltraPrivateFolder", "/PrivateCloud/Movies/VIP", 1, chat_id=555666777)
    btm.save_batch_task_items(gid, [{"link": m1}])
    btm.update_task_item_status(m1, gid, "failed", "UltraPrivateVideo.mkv")
    btm.update_task_group_counts(gid)
    record_operation("Web", "提交离线下载", "添加 UltraPrivateVideo.mkv → /PrivateCloud/Movies/VIP", detail="uid=555666777")

    with open(mcp_env["log_file"], "w", encoding="utf-8") as lf:
        lf.write(
            "2026-12-18 11:00:00 INFO user_id=555666777 下载 UltraPrivateVideo.mkv 到 /PrivateCloud/Movies/VIP\n"
            "2026-12-18 11:00:01 INFO link magnet:?xt=urn:btih:1234567890abcdef1234567890abcdef12345678 token=t115_secret9999\n"
        )

    # Default mask_sensitive is False
    st0 = client.get("/api/v1/mcp/settings", headers=whdr).json()
    assert st0["mask_sensitive"] is False

    # Enable mask_sensitive via PATCH /api/v1/mcp/settings -> persisted to config.yaml
    r_patch = client.patch("/api/v1/mcp/settings", json={"mask_sensitive": True}, headers=whdr)
    assert r_patch.status_code == 200
    assert r_patch.json()["mask_sensitive"] is True
    disk_cfg = yaml.safe_load(open(mcp_env["cfg_file"], "r", encoding="utf-8"))
    assert disk_cfg["mcp"]["mask_sensitive"] is True

    sensitive_needles = [
        "PrivateAliceUser",
        "98765432",
        "/PrivateCloud/Movies/VIP",
        "/PrivateCloud/Docs/4K",
        "UltraPrivateFolder",
        "UltraPrivateVideo",
        "UltraPrivateEpisode",
        "SecretFamilyTrip2026",
        "1234567890abcdef1234567890abcdef12345678",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "555666777",
        "t115_secret9999",
    ]

    def _assert_no_leaks(tool_name: str, result_obj: dict):
        dumped = json.dumps(result_obj, ensure_ascii=False)
        for needle in sensitive_needles:
            assert needle not in dumped, f"Privacy leak in {tool_name} when mask_sensitive=True: {needle!r} in {dumped}"

    # 1. Overview
    ov = _call_tool(client, tok, "tg115_get_overview")
    assert ov["isError"] is False
    assert ov["structuredContent"]["account"]["user_name"] == "[MASKED_USER]"
    assert ov["structuredContent"]["account"]["user_id"] == "[MASKED_UID]"
    assert ov["structuredContent"]["default_save_path"] == "/[MASKED_PATH]"
    _assert_no_leaks("tg115_get_overview", ov)

    # 2. Categories
    cats = _call_tool(client, tok, "tg115_list_categories")
    assert cats["isError"] is False
    assert cats["structuredContent"]["default_save_path"] == "/[MASKED_PATH]"
    assert cats["structuredContent"]["categories"][0]["path_map"][0]["path"] == "/[MASKED_PATH]"
    _assert_no_leaks("tg115_list_categories", cats)

    # 3. Task groups list & detail
    tg_list = _call_tool(client, tok, "tg115_list_task_groups", {"status": "all"})
    assert tg_list["isError"] is False
    assert tg_list["structuredContent"]["tasks"][0]["title"] == "[MASKED_TASK]"
    _assert_no_leaks("tg115_list_task_groups", tg_list)

    tg_detail = _call_tool(client, tok, "tg115_get_task_group", {"group_id": gid})
    assert tg_detail["isError"] is False
    assert tg_detail["structuredContent"]["display_name"] == "[MASKED_GROUP]"
    assert tg_detail["structuredContent"]["save_path"] == "/[MASKED_PATH]"
    assert tg_detail["structuredContent"]["items"][0]["name"] == "[MASKED_ITEM]"
    assert tg_detail["structuredContent"]["items"][0]["magnet"] == "magnet:?xt=urn:btih:[MASKED]"
    _assert_no_leaks("tg115_get_task_group", tg_detail)

    # 4. Cloud tasks
    ct = _call_tool(client, tok, "tg115_list_cloud_tasks", {"page": 1})
    assert ct["isError"] is False
    assert ct["structuredContent"]["tasks"][0]["name"] == "[MASKED_CLOUD_TASK]"
    assert ct["structuredContent"]["tasks"][0]["url"] == "magnet:?xt=urn:btih:[MASKED]"
    _assert_no_leaks("tg115_list_cloud_tasks", ct)

    # 5. Parse links
    pl = _call_tool(client, tok, "tg115_parse_links", {"raw_text": f"UltraPrivateFolder\n{m1}\n{ed2k1}"})
    assert pl["isError"] is False
    assert pl["structuredContent"]["link_count"] == 2
    assert pl["structuredContent"]["suggested_folder_name"] == "[MASKED_FOLDER]"
    _assert_no_leaks("tg115_parse_links", pl)

    # 6. Operation logs
    ops = _call_tool(client, tok, "tg115_list_operation_logs", {"limit": 20})
    assert ops["isError"] is False
    assert any(it["summary"] == "[MASKED_DETAIL]" for it in ops["structuredContent"]["items"])
    _assert_no_leaks("tg115_list_operation_logs", ops)

    # 7. Recent logs (privacy + secret redaction + anti keyword-oracle)
    logs = _call_tool(client, tok, "tg115_get_recent_logs", {"lines": 50})
    assert logs["isError"] is False
    assert logs["structuredContent"]["log_path"] == "/[MASKED_PATH]"
    assert len(logs["structuredContent"]["lines"]) == 2
    _assert_no_leaks("tg115_get_recent_logs", logs)

    # Keyword search must NOT oracle-match redacted private text
    logs_oracle = _call_tool(client, tok, "tg115_get_recent_logs", {"lines": 50, "keyword": "UltraPrivateVideo"})
    assert logs_oracle["structuredContent"]["returned_count"] == 0

    # 8. Submit download response also masks paths/folder
    with patch("app.web.services.download_executor.submit"):
        sub = _call_tool(
            client,
            tok,
            "tg115_submit_download",
            {"links": [m1], "save_path": "/PrivateCloud/Movies/VIP", "custom_folder_name": "UltraPrivateFolder"},
        )
        assert sub["isError"] is False
        assert sub["structuredContent"]["save_path"] == "/[MASKED_PATH]"
        assert sub["structuredContent"]["target_display_path"] == "/[MASKED_PATH]"
        assert sub["structuredContent"]["custom_folder_name"] == "[MASKED_FOLDER]"
        _assert_no_leaks("tg115_submit_download", sub)

    # 9. initialize icon.src uses relative path when mask_sensitive=True (no host leak)
    r_init_masked = _rpc(client, "initialize", {"protocolVersion": "2025-11-25"}, token=tok)
    assert r_init_masked.status_code == 200
    assert r_init_masked.json()["result"]["serverInfo"]["icons"][0]["src"] == "/mcp/icon.svg"


def test_06_web_mcp_management_api_and_config_put(mcp_env):
    client = mcp_env["client"]
    whdr = mcp_env["web_headers"]

    # Auth required on all /api/v1/mcp/* endpoints
    assert client.get("/api/v1/mcp/settings").status_code == 401
    assert client.patch("/api/v1/mcp/settings", json={"enabled": False}).status_code == 401
    assert client.post("/api/v1/mcp/token/rotate").status_code == 401

    # GET /api/v1/mcp/settings full schema verification
    r_get = client.get("/api/v1/mcp/settings", headers=whdr)
    assert r_get.status_code == 200
    body = r_get.json()
    for key in (
        "enabled",
        "mode",
        "allow_destructive",
        "mask_sensitive",
        "has_custom_token",
        "token_masked",
        "effective_token",
        "using_web_api_key",
        "endpoint_path",
        "icon_path",
        "protocol_versions",
        "tool_counts",
        "tools",
    ):
        assert key in body, f"Missing key in /api/v1/mcp/settings: {key}"
    assert body["endpoint_path"] == "/mcp"
    assert body["icon_path"] == "/mcp/icon.svg"
    assert body["protocol_versions"] == ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
    assert len(body["tools"]) == 25
    assert body["tool_counts"] == {"total": 25, "read_only": 14, "write": 11, "exposed": 25}

    # Invalid mode rejected with 400
    assert client.patch("/api/v1/mcp/settings", json={"mode": "superadmin"}, headers=whdr).status_code == 400

    # Rotate with empty body defaults to use_web_api_key=False (generates independent token)
    r_rot_empty = client.post("/api/v1/mcp/token/rotate", headers=whdr)
    assert r_rot_empty.status_code == 200
    assert r_rot_empty.json()["has_custom_token"] is True
    assert r_rot_empty.json()["effective_token"].startswith("t115_mcp_")

    # PUT /api/v1/config updates mcp fields cleanly
    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
        r_put = client.put(
            "/api/v1/config",
            json={"mcp": {"enabled": True, "mode": "read_only", "allow_destructive": False, "mask_sensitive": True}},
            headers=whdr,
        )
        assert r_put.status_code == 200
        assert r_put.json()["mcp"]["mode"] == "read_only"
        assert r_put.json()["mcp"]["mask_sensitive"] is True


def test_07_stdio_bridge_forwarding():
    bridge_path = os.path.join(ROOT_DIR, "scripts", "mcp_stdio_bridge.py")
    assert os.path.isfile(bridge_path)
    spec = importlib.util.spec_from_file_location("mcp_stdio_bridge", bridge_path)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    # 1. Normal 200 response -> single-line JSON string, Authorization set ONLY as unredirected header
    fake_200 = MagicMock()
    fake_200.status = 200
    fake_200.read.return_value = b'{"jsonrpc": "2.0", "id": 1, "result": {}}'
    fake_200.__enter__.return_value = fake_200
    fake_200.__exit__.return_value = False

    fake_opener_200 = MagicMock()
    fake_opener_200.open.return_value = fake_200
    with patch.object(bridge, "_build_safe_opener", return_value=fake_opener_200) as mock_builder:
        out = bridge.forward_message('{"jsonrpc":"2.0","id":1,"method":"ping"}', "http://127.0.0.1:8115/mcp", "tok_abc", 10.0)
        assert json.loads(out) == {"jsonrpc": "2.0", "id": 1, "result": {}}
        assert "\n" not in out
        mock_builder.assert_called_once_with(allow_same_origin=False)
        req_obj = fake_opener_200.open.call_args.args[0]
        assert req_obj.get_header("Authorization") == "Bearer tok_abc"
        assert "Authorization" in req_obj.unredirected_hdrs
        assert "Authorization" not in req_obj.headers

    # 2. HTTP 202 notification -> None (nothing written to stdout)
    fake_202 = MagicMock()
    fake_202.status = 202
    fake_202.read.return_value = b""
    fake_202.__enter__.return_value = fake_202
    fake_202.__exit__.return_value = False

    fake_opener_202 = MagicMock()
    fake_opener_202.open.return_value = fake_202
    with patch.object(bridge, "_build_safe_opener", return_value=fake_opener_202):
        out_notif = bridge.forward_message(
            '{"jsonrpc":"2.0","method":"notifications/initialized"}',
            "http://127.0.0.1:8115/mcp",
            "tok_abc",
            10.0,
        )
        assert out_notif is None

    # 2b. _SafeRedirectHandler blocks redirects by default to protect Bearer credentials
    handler = bridge._SafeRedirectHandler(allow_same_origin=False)
    sample_req = bridge.urllib.request.Request("https://127.0.0.1:8115/mcp", method="POST")
    with pytest.raises(bridge.urllib.error.HTTPError) as exc_redir:
        handler.redirect_request(sample_req, None, 302, "Found", {}, "https://evil.example.com/steal")
    assert exc_redir.value.code == 302
    assert "Redirect blocked" in str(exc_redir.value.reason)

    # 3. Invalid JSON input -> JSON-RPC -32700 parse error
    bad_out = bridge.forward_message("{broken", "http://127.0.0.1:8115/mcp", "tok_abc", 10.0)
    assert json.loads(bad_out)["error"]["code"] == -32700
