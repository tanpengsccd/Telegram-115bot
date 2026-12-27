# -*- coding: utf-8 -*-
"""Comprehensive tests for 115 OpenAPI cloud file management 3-piece suite:
- OpenAPI_115 low-level helpers (`move_files_by_ids`, `delete_files_by_ids`,
  `rename_file_by_id_with_detail`, `upload_file_to_cid`)
- MCP tools (`tg115_mv_cloud_file`, `tg115_delete_cloud_files`, `tg115_upload_cloud_file`)
- Protected directory atomic batch guards, `allow_destructive` gating,
  zero-data-loss 3-step `overwrite=true`, `mask_sensitive` privacy redaction, and audit logs.
"""

import base64
import hashlib
import json
import os
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init
from app.core.open_115 import OpenAPI_115, RateLimitAPIError, reset_rate_limit_cooldown

EXPECTED_OVERWRITE_WARNING = (
    "⚠️ 危险操作：overwrite=true 会在新文件上传后删除目标目录下原有同名文件（移入 115 回收站）并替换，"
    "除非明确知晓后果且确实必要，否则严禁启用；启用该参数需在设置页开启 mcp.allow_destructive。"
)


class _RecordingLogger:
    def __init__(self):
        self.messages = []

    def _rec(self, level, msg):
        self.messages.append(f"{level}: {msg}")

    def debug(self, msg, *a, **kw): self._rec("DEBUG", msg)
    def info(self, msg, *a, **kw): self._rec("INFO", msg)
    def warn(self, msg, *a, **kw): self._rec("WARN", msg)
    def warning(self, msg, *a, **kw): self._rec("WARN", msg)
    def error(self, msg, *a, **kw): self._rec("ERROR", msg)


def _create_official_theme(parent_dir: str, theme_id: str, title: str):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(f"<!doctype html><html><head><title>{title}</title></head><body>{theme_id}</body></html>")
    with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
        json.dump({"id": theme_id, "name": title, "title": title, "version": "1.0.0"}, f, ensure_ascii=False)


def _build_mock_cloud_fs():
    """Return a realistic fake OpenAPI_115 mock backed by an in-memory directory tree."""
    by_id = {
        "100": {
            "file_id": "100",
            "file_name": "PrivateCloud",
            "file_category": "0",
            "parent_id": "0",
            "paths": [{"file_id": "0", "file_name": "根目录"}],
        },
        "101": {
            "file_id": "101",
            "file_name": "媒体库",
            "file_category": "0",
            "parent_id": "0",
            "paths": [{"file_id": "0", "file_name": "根目录"}],
        },
        "110": {
            "file_id": "110",
            "file_name": "Movies",
            "file_category": "0",
            "parent_id": "100",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
            ],
        },
        "111": {
            "file_id": "111",
            "file_name": "VIP",
            "file_category": "0",
            "parent_id": "110",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "110", "file_name": "Movies"},
            ],
        },
        "112": {
            "file_id": "112",
            "file_name": "Docs",
            "file_category": "0",
            "parent_id": "100",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
            ],
        },
        "113": {
            "file_id": "113",
            "file_name": "4K",
            "file_category": "0",
            "parent_id": "112",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "112", "file_name": "Docs"},
            ],
        },
        "120": {
            "file_id": "120",
            "file_name": "OfflineInbox",
            "file_category": "0",
            "parent_id": "0",
            "paths": [{"file_id": "0", "file_name": "根目录"}],
        },
        "121": {
            "file_id": "121",
            "file_name": "Auto",
            "file_category": "0",
            "parent_id": "120",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "120", "file_name": "OfflineInbox"},
            ],
        },
        # Non-protected target directory & files
        "200": {
            "file_id": "200",
            "file_name": "Archive",
            "file_category": "0",
            "parent_id": "111",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "110", "file_name": "Movies"},
                {"file_id": "111", "file_name": "VIP"},
            ],
        },
        "201": {
            "file_id": "201",
            "file_name": "SubFolder",
            "file_category": "0",
            "parent_id": "200",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "110", "file_name": "Movies"},
                {"file_id": "111", "file_name": "VIP"},
                {"file_id": "200", "file_name": "Archive"},
            ],
        },
        "301": {
            "file_id": "301",
            "file_name": "SecretMovieA.mkv",
            "file_category": "1",
            "parent_id": "111",
            "size_byte": 102400,
            "pick_code": "pc_secret_301",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "110", "file_name": "Movies"},
                {"file_id": "111", "file_name": "VIP"},
            ],
        },
        "302": {
            "file_id": "302",
            "file_name": "SecretMovieB.mkv",
            "file_category": "1",
            "parent_id": "111",
            "size_byte": 204800,
            "pick_code": "pc_secret_302",
            "paths": [
                {"file_id": "0", "file_name": "根目录"},
                {"file_id": "100", "file_name": "PrivateCloud"},
                {"file_id": "110", "file_name": "Movies"},
                {"file_id": "111", "file_name": "VIP"},
            ],
        },
        # Directory without `paths` field (simulates minimal get_file_info_by_id payload)
        "901": {
            "file_id": "901",
            "file_name": "TopDirOnlyByPid",
            "file_category": "0",
            "parent_id": "0",
        },
        # Protected configured directory queried by file_id without `paths` field
        "902": {
            "file_id": "902",
            "file_name": "4K",
            "file_category": "0",
            "parent_id": "112",
        },
    }

    by_path = {
        "/PrivateCloud": by_id["100"],
        "/媒体库": by_id["101"],
        "/PrivateCloud/Movies": by_id["110"],
        "/PrivateCloud/Movies/VIP": by_id["111"],
        "/PrivateCloud/Docs": by_id["112"],
        "/PrivateCloud/Docs/4K": by_id["113"],
        "/OfflineInbox": by_id["120"],
        "/OfflineInbox/Auto": by_id["121"],
        "/PrivateCloud/Movies/VIP/Archive": by_id["200"],
        "/PrivateCloud/Movies/VIP/Archive/SubFolder": by_id["201"],
        "/PrivateCloud/Movies/VIP/SecretMovieA.mkv": by_id["301"],
        "/PrivateCloud/Movies/VIP/SecretMovieB.mkv": by_id["302"],
    }

    dir_listings = {
        "111": [
            {"fid": "200", "pid": "111", "fn": "Archive", "fc": "0", "fs": 0, "pc": "pc_dir_200"},
            {"fid": "301", "pid": "111", "fn": "SecretMovieA.mkv", "fc": "1", "fs": 102400, "pc": "pc_secret_301"},
            {"fid": "302", "pid": "111", "fn": "SecretMovieB.mkv", "fc": "1", "fs": 204800, "pc": "pc_secret_302"},
        ],
        "200": [
            {"fid": "201", "pid": "200", "fn": "SubFolder", "fc": "0", "fs": 0, "pc": "pc_dir_201"},
            {"fid": "401", "pid": "200", "fn": "existing.txt", "fc": "1", "fs": 64, "pc": "pc_old_401"},
        ],
    }

    fake = MagicMock()
    fake.access_token = "tok_acc_test_fileops"
    fake.refresh_token = "tok_ref_test_fileops"
    fake.get_file_info_by_id.side_effect = lambda fid: dict(by_id[str(fid)]) if str(fid) in by_id else None
    fake.get_file_info.side_effect = lambda path: dict(by_path[str(path)]) if str(path) in by_path else None

    def _get_file_list(params):
        cid = str(params.get("cid", "0"))
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 100))
        items = dir_listings.get(cid, [])
        return list(items[offset : offset + limit])

    fake.get_file_list.side_effect = _get_file_list

    def _create_dir_recursive(path):
        new_cid = str(500 + len(by_path))
        entry = {
            "file_id": new_cid,
            "file_name": path.rstrip("/").rsplit("/", 1)[-1],
            "file_category": "0",
            "parent_id": "111",
            "path": path,
        }
        by_id[new_cid] = entry
        by_path[path] = entry
        dir_listings[new_cid] = []

    fake.create_dir_recursive.side_effect = _create_dir_recursive
    fake.move_files_by_ids.return_value = (True, "")
    fake.delete_files_by_ids.return_value = (True, "")
    fake.rename_file_by_id_with_detail.return_value = (True, "")
    fake.upload_file_to_cid.return_value = {
        "ok": True,
        "instant_upload": True,
        "file_id": "7001",
        "error": "",
    }
    return fake, by_id, by_path, dir_listings


@pytest.fixture
def fileops_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    official_dir = tmp_path / "official_themes"
    cfg_dir.mkdir()
    tmp_dir.mkdir()
    official_dir.mkdir()
    _create_official_theme(str(official_dir), "obsidian-prism", "Obsidian Prism")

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
    logger = _RecordingLogger()
    init.logger = logger

    fake_115, by_id, by_path, dir_listings = _build_mock_cloud_fs()
    init.openapi_115 = fake_115

    from app.core.config_store import build_default_config, save_config_atomic
    from app.web import themes as themes_mod
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches
    from app.web.app import create_web_app
    from fastapi.testclient import TestClient

    monkeypatch.setattr(themes_mod, "OFFICIAL_THEMES_DIR", str(official_dir))

    web_api_key = "t115_fileops_test_key_1234567890abcdef"
    mcp_token = "t115_mcp_fileops_test_token_1234567890"
    cfg = build_default_config()
    cfg.update({
        "allowed_user": [555666777],
        "default_save_path": "/PrivateCloud/Movies/VIP",
        "offline_path": "/OfflineInbox/Auto",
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
        "password_hash": hash_password("admin_test_pass_123"),
        "session_secret": "c" * 64,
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
    reset_web_caches()
    reset_rate_limit_cooldown()

    client = TestClient(create_web_app())
    web_headers = {"X-API-Key": web_api_key}

    try:
        yield {
            "client": client,
            "tok": mcp_token,
            "web_api_key": web_api_key,
            "whdr": web_headers,
            "fake_115": fake_115,
            "by_id": by_id,
            "by_path": by_path,
            "dir_listings": dir_listings,
            "logger": logger,
            "tmp_dir": tmp_dir,
        }
    finally:
        reset_web_caches()
        reset_rate_limit_cooldown()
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


def _rpc(client, method: str, params=None, *, token: str):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post(
        "/mcp",
        json=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def _call_tool(client, token: str, name: str, arguments=None):
    resp = _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, token=token)
    assert resp.status_code == 200
    data = resp.json()
    assert "result" in data, f"Unexpected RPC error: {data}"
    return data["result"]


# ── 1. Low-level OpenAPI_115 Files Mixin Unit Tests ──────────────────────────

def test_01_openapi_low_level_move_delete_rename_and_upload(tmp_path):
    old_logger = init.logger
    logger = _RecordingLogger()
    init.logger = logger
    reset_rate_limit_cooldown()

    try:
        api = OpenAPI_115.create_empty()
        api.access_token = "old_token_115"
        api.refresh_token = "ref_token_115"

        # 1a. move_files_by_ids: dedup CSV + token expiry auto-refresh retry
        calls = []

        def _fake_req_move(method, url, params=None, data=None, headers=None):
            calls.append((method, url, data))
            if len(calls) == 1:
                return {"state": False, "code": 40140125, "message": "token expired"}
            return {"state": True, "code": 0, "message": ""}

        api._make_api_request = MagicMock(side_effect=_fake_req_move)
        api.refresh_access_token = MagicMock(return_value=True)

        ok, err = api.move_files_by_ids(["301", "302", "301"], "200")
        assert (ok, err) == (True, "")
        assert api.refresh_access_token.call_count == 1
        assert calls[0][1].endswith("/open/ufile/move")
        assert calls[0][2] == {"file_ids": "301,302", "to_cid": "200"}

        # 1b. move_files_by_ids: API error returns clear message; refresh failure returns safe tuple
        api._make_api_request = MagicMock(return_value={"state": False, "code": 50001, "message": "目标目录不存在"})
        ok, err = api.move_files_by_ids("301", "999")
        assert ok is False
        assert "目标目录不存在" in err

        api._make_api_request = MagicMock(return_value={"state": False, "code": 40140125, "message": "expired"})
        api.refresh_access_token = MagicMock(return_value=False)
        ok, err = api.move_files_by_ids("301", "200")
        assert ok is False
        assert "Token" in err

        # 1c. delete_files_by_ids: success + 770004 raises RateLimitAPIError
        api._make_api_request = MagicMock(return_value={"state": True, "code": 0, "message": ""})
        ok, err = api.delete_files_by_ids(["301", "302"])
        assert (ok, err) == (True, "")
        args_used = api._make_api_request.call_args
        assert args_used.args[1].endswith("/open/ufile/delete")
        assert args_used.kwargs["data"] == {"file_ids": "301,302"}

        api._make_api_request = MagicMock(return_value={"state": False, "code": 770004, "message": "已达到当前访问上限"})
        with pytest.raises(RateLimitAPIError):
            api.delete_files_by_ids(["301"])
        reset_rate_limit_cooldown()

        # 1d. rename_file_by_id_with_detail + backward-compatible rename_by_id
        api._make_api_request = MagicMock(return_value={"state": True, "code": 0, "message": ""})
        assert api.rename_file_by_id_with_detail("301", "Renamed.mkv") == (True, "")
        assert api.rename_by_id("301", "Old.mkv", "New.mkv") is True

        api._make_api_request = MagicMock(return_value={"state": False, "code": 20004, "message": "文件名已存在"})
        ok, err = api.rename_file_by_id_with_detail("301", "Dup.mkv")
        assert ok is False and "文件名已存在" in err

        # 1e. upload_file_to_cid: two-step range check (sign_key/sign_check) -> instant upload (status==2)
        sample_file = tmp_path / "payload.bin"
        sample_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        sample_file.write_bytes(sample_bytes)
        expected_sha1 = hashlib.sha1(sample_bytes).hexdigest().upper()
        expected_range_sha1 = hashlib.sha1(sample_bytes[2:11]).hexdigest().upper()

        init_calls = []

        def _fake_req_instant(method, url, params=None, data=None, headers=None):
            init_calls.append(dict(data))
            if len(init_calls) == 1:
                return {
                    "code": 0,
                    "data": {"status": 7, "sign_key": "sk_range_01", "sign_check": "2-10"},
                }
            return {
                "code": 0,
                "data": {"status": 2, "file_id": "777001"},
            }

        api._make_api_request = MagicMock(side_effect=_fake_req_instant)
        up_res = api.upload_file_to_cid(
            file_path=str(sample_file),
            file_name="payload.bin",
            to_cid="200",
        )
        assert up_res == {"ok": True, "instant_upload": True, "file_id": "777001", "error": ""}
        assert init_calls[0]["target"] == "U_1_200"
        assert init_calls[0]["fileid"] == expected_sha1
        assert init_calls[1]["sign_key"] == "sk_range_01"
        assert init_calls[1]["sign_val"] == expected_range_sha1

        # 1f. upload_file_to_cid: OSS direct upload, NEVER logs STS credentials
        secret_ak = "STS_AK_DO_NOT_LOG_12345"
        secret_sk = "STS_SK_DO_NOT_LOG_67890"
        secret_tk = "STS_TOKEN_DO_NOT_LOG_ABCDE"

        api._make_api_request = MagicMock(return_value={
            "code": 0,
            "data": {
                "status": 1,
                "bucket": "f115-oss-bucket",
                "object": "obj/key/123",
                "callback": {"callback": '{"cb":1}', "callback_var": '{"x:var":2}'},
            },
        })
        api.get_upload_token = MagicMock(return_value={
            "AccessKeyId": secret_ak,
            "AccessKeySecret": secret_sk,
            "SecurityToken": secret_tk,
            "endpoint": "https://oss-cn-shenzhen.aliyuncs.com",
        })
        with patch("app.core.open_115.upload_file_to_oss", return_value=True) as mock_oss:
            oss_res = api.upload_file_to_cid(
                file_path=str(sample_file),
                file_name="payload.bin",
                to_cid="200",
                file_size=len(sample_bytes),
                fileid=expected_sha1,
            )
        assert oss_res["ok"] is True
        assert oss_res["instant_upload"] is False
        mock_oss.assert_called_once()
        joined_logs = "\n".join(logger.messages)
        for sec in (secret_ak, secret_sk, secret_tk):
            assert sec not in joined_logs, f"OSS STS secret leaked in logs: {sec}"
    finally:
        reset_rate_limit_cooldown()
        init.logger = old_logger


# ── 2. MCP `tg115_mv_cloud_file` Full Scenarios ──────────────────────────────

def test_02_mv_cloud_file_full_scenarios(fileops_env):
    client = fileops_env["client"]
    tok = fileops_env["tok"]
    fake_115 = fileops_env["fake_115"]

    # 2a. Single move by file_id -> to_cid
    r1 = _call_tool(client, tok, "tg115_mv_cloud_file", {"file_ids": ["301"], "to_cid": "200"})
    assert r1["isError"] is False
    sc1 = r1["structuredContent"]
    assert sc1["ok"] is True
    assert sc1["action"] == "move"
    assert sc1["moved"] is True
    assert sc1["renamed"] is False
    assert sc1["partial"] is False
    assert sc1["target_cid"] == "200"
    fake_115.move_files_by_ids.assert_called_once_with(["301"], "200")

    # 2b. Batch move by source_paths (with dedup) -> to_path
    fake_115.move_files_by_ids.reset_mock()
    r2 = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {
            "source_paths": [
                "/PrivateCloud/Movies/VIP/SecretMovieA.mkv",
                "/PrivateCloud/Movies/VIP/SecretMovieB.mkv",
                "/PrivateCloud/Movies/VIP/SecretMovieA.mkv",
            ],
            "to_path": "/PrivateCloud/Movies/VIP/Archive",
        },
    )
    assert r2["isError"] is False
    assert r2["structuredContent"]["count"] == 2
    fake_115.move_files_by_ids.assert_called_once_with(["301", "302"], "200")

    # 2c. In-place rename only
    fake_115.move_files_by_ids.reset_mock()
    fake_115.rename_file_by_id_with_detail.reset_mock()
    r3 = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "new_name": "RenamedA.mkv"},
    )
    assert r3["isError"] is False
    assert r3["structuredContent"]["action"] == "rename"
    assert r3["structuredContent"]["renamed"] is True
    assert r3["structuredContent"]["moved"] is False
    fake_115.move_files_by_ids.assert_not_called()
    fake_115.rename_file_by_id_with_detail.assert_called_once_with("301", "RenamedA.mkv")

    # 2d. Move + Rename (both succeed in order)
    call_order = []
    fake_115.move_files_by_ids.side_effect = lambda ids, cid: (call_order.append(("move", ids, cid)), (True, ""))[1]
    fake_115.rename_file_by_id_with_detail.side_effect = lambda fid, nn: (call_order.append(("rename", fid, nn)), (True, ""))[1]
    r4 = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_cid": "200", "new_name": "MovedAndRenamed.mkv"},
    )
    assert r4["isError"] is False
    sc4 = r4["structuredContent"]
    assert sc4["ok"] is True and sc4["moved"] is True and sc4["renamed"] is True and sc4["partial"] is False
    assert call_order == [("move", ["301"], "200"), ("rename", "301", "MovedAndRenamed.mkv")]

    # 2e. Partial failure: move succeeds, rename fails -> MUST report ok=False, partial=True, moved=True, renamed=False
    fake_115.move_files_by_ids.side_effect = None
    fake_115.move_files_by_ids.return_value = (True, "")
    fake_115.rename_file_by_id_with_detail.side_effect = None
    fake_115.rename_file_by_id_with_detail.return_value = (False, "同名冲突 (code=20004)")
    r5 = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_cid": "200", "new_name": "Conflict.mkv"},
    )
    assert r5["isError"] is False
    sc5 = r5["structuredContent"]
    assert sc5["ok"] is False
    assert sc5["partial"] is True
    assert sc5["moved"] is True
    assert sc5["renamed"] is False
    assert "同名冲突" in sc5["error"]

    # Reset mocks
    fake_115.rename_file_by_id_with_detail.return_value = (True, "")

    # 2f. Batch (>1 item) + new_name MUST be rejected
    fake_115.move_files_by_ids.reset_mock()
    r_batch_rename = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301", "302"], "to_cid": "200", "new_name": "Collide.mkv"},
    )
    assert r_batch_rename["isError"] is True
    assert "批量" in r_batch_rename["content"][0]["text"]
    fake_115.move_files_by_ids.assert_not_called()

    # 2g. Invalid new_name (/, \, .., control char) & missing both target and new_name
    for bad_name in ("a/b.mkv", "a\\b.mkv", "../evil.mkv", "foo..bar", "bad\x00name", "bad\nname"):
        rb = _call_tool(client, tok, "tg115_mv_cloud_file", {"file_ids": ["301"], "new_name": bad_name})
        assert rb["isError"] is True, f"bad new_name {bad_name!r} MUST be rejected"

    r_neither = _call_tool(client, tok, "tg115_mv_cloud_file", {"file_ids": ["301"]})
    assert r_neither["isError"] is True

    # 2h. Protected directory hard guards (root, top-level dir, configured category/default/offline & ancestors, mixed batch)
    fake_115.move_files_by_ids.reset_mock()
    protected_cases = [
        {"file_ids": ["0"], "to_cid": "200"},
        {"source_paths": ["/"], "to_cid": "200"},
        {"source_paths": ["/媒体库"], "to_cid": "200"},
        {"file_ids": ["901"], "to_cid": "200"},  # parent_id=="0", no paths
        {"source_paths": ["/PrivateCloud/Movies/VIP"], "to_cid": "200"},  # default_save_path
        {"source_paths": ["/PrivateCloud/Movies"], "to_cid": "200"},  # ancestor of default_save_path
        {"source_paths": ["/PrivateCloud/Docs/4K"], "to_cid": "200"},  # category_folder
        {"source_paths": ["/OfflineInbox/Auto"], "to_cid": "200"},  # offline_path
        {"file_ids": ["301", "113"], "to_cid": "200"},  # batch with 1 protected item -> whole batch rejected
    ]
    for case in protected_cases:
        rp = _call_tool(client, tok, "tg115_mv_cloud_file", case)
        assert rp["isError"] is True, f"Protected target MUST be blocked: {case}"
    fake_115.move_files_by_ids.assert_not_called()

    # 2i. Cannot move directory into itself or child
    r_self = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["200"], "to_path": "/PrivateCloud/Movies/VIP/Archive/SubFolder"},
    )
    assert r_self["isError"] is True
    assert "自身或子目录" in r_self["content"][0]["text"]

    # 2j. Missing to_path: create_dir=False errors; create_dir=True + dry_run=True marks will_create_dir without creating;
    #     create_dir=True + dry_run=False calls create_dir_recursive & moves
    fake_115.create_dir_recursive.reset_mock()
    fake_115.move_files_by_ids.reset_mock()
    new_dir = "/PrivateCloud/Movies/VIP/Season2026"

    r_nodir = _call_tool(
        client, tok, "tg115_mv_cloud_file", {"file_ids": ["301"], "to_path": new_dir, "create_dir": False}
    )
    assert r_nodir["isError"] is True
    assert "目标目录不存在" in r_nodir["content"][0]["text"]
    fake_115.create_dir_recursive.assert_not_called()

    r_dry = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_path": new_dir, "create_dir": True, "dry_run": True},
    )
    assert r_dry["isError"] is False
    sc_dry = r_dry["structuredContent"]
    assert sc_dry["dry_run"] is True
    assert sc_dry["executed"] is False
    assert sc_dry["will_create_dir"] is True
    assert sc_dry["dir_created"] is False
    fake_115.create_dir_recursive.assert_not_called()
    fake_115.move_files_by_ids.assert_not_called()

    r_create = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_path": new_dir, "create_dir": True, "dry_run": False},
    )
    assert r_create["isError"] is False
    sc_cr = r_create["structuredContent"]
    assert sc_cr["ok"] is True
    assert sc_cr["dir_created"] is True
    assert sc_cr["moved"] is True
    fake_115.create_dir_recursive.assert_called_once_with(new_dir)
    fake_115.move_files_by_ids.assert_called_once()


# ── 3. MCP `tg115_delete_cloud_files` Guards & Execution ─────────────────────

def test_03_delete_cloud_files_guards_and_execution(fileops_env):
    client = fileops_env["client"]
    tok = fileops_env["tok"]
    whdr = fileops_env["whdr"]
    fake_115 = fileops_env["fake_115"]
    by_id = fileops_env["by_id"]

    # 3a. allow_destructive=False -> dry_run=False MUST be hard blocked
    r_block = _call_tool(client, tok, "tg115_delete_cloud_files", {"file_ids": ["301"], "dry_run": False})
    assert r_block["isError"] is True
    assert r_block["structuredContent"]["error"] == "destructive_disabled"
    assert "allow_destructive" in r_block["structuredContent"]["message"]
    fake_115.delete_files_by_ids.assert_not_called()

    # Strict boolean validation
    r_bad_bool = _call_tool(client, tok, "tg115_delete_cloud_files", {"file_ids": ["301"], "dry_run": "true"})
    assert r_bad_bool["isError"] is True
    assert r_bad_bool["structuredContent"]["error"] == "invalid_params"

    # 3b. allow_destructive=False -> dry_run=True succeeds with preview & warning, zero deletion
    r_dry = _call_tool(client, tok, "tg115_delete_cloud_files", {"file_ids": ["301", "302"], "dry_run": True})
    assert r_dry["isError"] is False
    sc_dry = r_dry["structuredContent"]
    assert sc_dry["dry_run"] is True
    assert sc_dry["deleted"] is False
    assert sc_dry["destination"] == "115_recycle_bin"
    assert sc_dry["count"] == 2
    assert sc_dry["allowed_to_execute"] is False
    assert sc_dry["allow_destructive_required"] is True
    assert "allow_destructive" in sc_dry["warning"]
    fake_115.delete_files_by_ids.assert_not_called()

    # Enable allow_destructive=True
    assert client.patch("/api/v1/mcp/settings", json={"allow_destructive": True}, headers=whdr).status_code == 200

    # 3c. Protected targets MUST STILL be rejected even with allow_destructive=True
    # Also simulate minimal get_file_info_by_id without `paths` for protected category dir 113
    by_id["113_nopath"] = {"file_id": "113", "file_name": "4K", "file_category": "0", "parent_id": "112"}
    orig_get_by_id = fake_115.get_file_info_by_id.side_effect
    fake_115.get_file_info_by_id.side_effect = (
        lambda fid: dict(by_id["113_nopath"]) if str(fid) == "113" else orig_get_by_id(fid)
    )

    protected_deletes = [
        {"file_ids": ["0"]},
        {"paths": ["/"]},
        {"paths": ["/媒体库"]},
        {"file_ids": ["901"]},  # top-level dir by parent_id=="0"
        {"file_ids": ["113"]},  # category dir queried by file_id even without `paths`!
        {"paths": ["/PrivateCloud/Movies/VIP"]},  # default_save_path
        {"paths": ["/PrivateCloud/Movies"]},  # ancestor
        {"paths": ["/OfflineInbox/Auto"]},  # offline_path
        {"file_ids": ["301", "111"]},  # mixed batch -> atomic reject whole batch
    ]
    for case in protected_deletes:
        rp = _call_tool(client, tok, "tg115_delete_cloud_files", case)
        assert rp["isError"] is True, f"Protected delete MUST be blocked: {case}"
    fake_115.delete_files_by_ids.assert_not_called()
    fake_115.get_file_info_by_id.side_effect = orig_get_by_id

    # 3d. >50 items rejected
    over_50 = [str(1000 + i) for i in range(51)]
    r_over = _call_tool(client, tok, "tg115_delete_cloud_files", {"file_ids": over_50})
    assert r_over["isError"] is True
    assert "50" in r_over["content"][0]["text"]
    fake_115.delete_files_by_ids.assert_not_called()

    # 3e. Authorized delete to 115 recycle bin succeeds
    r_del = _call_tool(
        client,
        tok,
        "tg115_delete_cloud_files",
        {"paths": ["/PrivateCloud/Movies/VIP/SecretMovieA.mkv", "/PrivateCloud/Movies/VIP/SecretMovieB.mkv"]},
    )
    assert r_del["isError"] is False
    sc_del = r_del["structuredContent"]
    assert sc_del["ok"] is True
    assert sc_del["deleted"] is True
    assert sc_del["destination"] == "115_recycle_bin"
    assert sc_del["count"] == 2
    fake_115.delete_files_by_ids.assert_called_once_with(["301", "302"])


# ── 4. MCP `tg115_upload_cloud_file` Validation, Instant/OSS & Safe Overwrite ──

def test_04_upload_cloud_file_validation_and_overwrite(fileops_env):
    client = fileops_env["client"]
    tok = fileops_env["tok"]
    whdr = fileops_env["whdr"]
    fake_115 = fileops_env["fake_115"]
    dir_listings = fileops_env["dir_listings"]
    tmp_dir = fileops_env["tmp_dir"]

    # 4a. Schema MUST carry mandatory danger warning in both tool description and `overwrite` param description
    r_list = _rpc(client, "tools/list", token=tok)
    assert r_list.status_code == 200
    tools_map = {t["name"]: t for t in r_list.json()["result"]["tools"]}
    assert len(tools_map) == 25
    up_tool = tools_map["tg115_upload_cloud_file"]
    assert EXPECTED_OVERWRITE_WARNING in up_tool["description"]
    assert EXPECTED_OVERWRITE_WARNING in up_tool["inputSchema"]["properties"]["overwrite"]["description"]

    # 4b. Content validation: 0-byte, >10MB, both text & base64, invalid base64, LFI path args, bad file_name
    assert _call_tool(client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "content_text": ""})["isError"] is True
    assert _call_tool(client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "content_base64": ""})["isError"] is True
    assert _call_tool(client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt"})["isError"] is True
    assert _call_tool(
        client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "content_text": "hi", "content_base64": "aGk="}
    )["isError"] is True
    assert _call_tool(
        client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "content_base64": "!!!not-base64!!!"}
    )["isError"] is True
    assert _call_tool(
        client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "content_text": "x" * (10 * 1024 * 1024 + 1)}
    )["isError"] is True

    # Anti-LFI & bad file_name
    r_lfi = _call_tool(
        client, tok, "tg115_upload_cloud_file", {"file_name": "a.txt", "file_path": "/etc/passwd", "content_text": "x"}
    )
    assert r_lfi["isError"] is True
    assert r_lfi["structuredContent"]["error"] == "forbidden_path_arg"

    for bad_fn in ("sub/a.txt", "sub\\a.txt", "../a.txt", "a..b.txt", "a\x00.txt", "a\nb.txt"):
        assert _call_tool(client, tok, "tg115_upload_cloud_file", {"file_name": bad_fn, "content_text": "hi"})["isError"] is True

    # 4c. Default upload with content_text -> falls back to default_save_path (/PrivateCloud/Movies/VIP -> cid 111)
    hello_bytes = b"hello 115 world"
    hello_sha1 = hashlib.sha1(hello_bytes).hexdigest().upper()
    r_txt = _call_tool(
        client, tok, "tg115_upload_cloud_file", {"file_name": "note.txt", "content_text": "hello 115 world"}
    )
    assert r_txt["isError"] is False
    sc_txt = r_txt["structuredContent"]
    assert sc_txt["ok"] is True
    assert sc_txt["uploaded"] is True
    assert sc_txt["instant_upload"] is True
    assert sc_txt["sha1"] == hello_sha1
    assert sc_txt["size_bytes"] == len(hello_bytes)
    assert sc_txt["target_cid"] == "111"
    assert sc_txt["target_path"] == "/PrivateCloud/Movies/VIP"
    assert sc_txt["overwritten"] is False
    fake_115.delete_files_by_ids.assert_not_called()

    # Verify TemporaryDirectory cleaned up completely
    assert not [d for d in os.listdir(str(tmp_dir)) if d.startswith("cloud_up_")]

    # 4d. Base64 binary upload via OSS direct upload (instant_upload=False) + create_dir
    raw_bin = bytes([0, 1, 2, 255, 128, 64, 32])
    b64_bin = base64.b64encode(raw_bin).decode("ascii")
    fake_115.upload_file_to_cid.return_value = {"ok": True, "instant_upload": False, "file_id": "7002", "error": ""}
    r_bin = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {
            "file_name": "blob.bin",
            "content_base64": b64_bin,
            "to_path": "/PrivateCloud/Movies/VIP/UploadsNew",
            "create_dir": True,
        },
    )
    assert r_bin["isError"] is False
    sc_bin = r_bin["structuredContent"]
    assert sc_bin["ok"] is True
    assert sc_bin["instant_upload"] is False
    assert sc_bin["dir_created"] is True
    assert sc_bin["size_bytes"] == len(raw_bin)
    assert sc_bin["sha1"] == hashlib.sha1(raw_bin).hexdigest().upper()

    # 4e. overwrite=True blocked when allow_destructive=False (dry_run=False), allowed for dry_run=True preview
    r_ow_blocked = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "existing.txt", "content_text": "v2", "to_cid": "200", "overwrite": True, "dry_run": False},
    )
    assert r_ow_blocked["isError"] is True
    assert r_ow_blocked["structuredContent"]["error"] == "destructive_disabled"

    r_ow_dry = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "existing.txt", "content_text": "v2", "to_cid": "200", "overwrite": True, "dry_run": True},
    )
    assert r_ow_dry["isError"] is False
    sc_ow_dry = r_ow_dry["structuredContent"]
    assert sc_ow_dry["dry_run"] is True
    assert sc_ow_dry["will_overwrite"] is True
    assert sc_ow_dry["existing_same_name"]["file_id"] == "401"
    assert sc_ow_dry["allowed_to_execute"] is False
    assert "allow_destructive" in sc_ow_dry["warning"]

    # Enable allow_destructive=True
    assert client.patch("/api/v1/mcp/settings", json={"allow_destructive": True}, headers=whdr).status_code == 200

    # 4f. overwrite=True MUST refuse to overwrite an existing same-name FOLDER (fc == "0")
    r_ow_dir = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "SubFolder", "content_text": "cannot overwrite dir", "to_cid": "200", "overwrite": True},
    )
    assert r_ow_dir["isError"] is True
    assert "同名文件夹" in r_ow_dir["content"][0]["text"]

    # 4g. overwrite=True zero-data-loss 4-step transactional backup-rename & swap exact order:
    #     (1) upload under unique temp name .__tg115_ow_<8hex>_existing.txt
    #     (2) under lock, rename old file 401 to unique backup name .__tg115_bak_<8hex>_existing.txt
    #     (3) rename temp file 8888 to existing.txt
    #     (4) ONLY AFTER new file is in place, delete backup file 401 to recycle bin
    events = []

    def _step_upload(**kw):
        events.append(("upload", kw["file_name"], kw["to_cid"]))
        # Simulate OSS upload returning empty file_id so service locates temp file via get_file_list
        dir_listings["200"].append(
            {"fid": "8888", "pid": "200", "fn": kw["file_name"], "fc": "1", "fs": kw["file_size"], "pc": "pc_tmp"}
        )
        return {"ok": True, "instant_upload": False, "file_id": "", "error": ""}

    def _step_delete(ids):
        events.append(("delete", list(ids)))
        return True, ""

    def _step_rename(fid, new_name):
        events.append(("rename", fid, new_name))
        # Reflect remote rename in mock directory listing so Step 5a in-place verification sees new_fid at existing.txt
        for entry in dir_listings["200"]:
            if str(entry.get("fid")) == str(fid):
                entry["fn"] = new_name
        return True, ""

    fake_115.upload_file_to_cid.side_effect = _step_upload
    fake_115.delete_files_by_ids.side_effect = _step_delete
    fake_115.rename_file_by_id_with_detail.side_effect = _step_rename

    r_ow_ok = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "existing.txt", "content_text": "brand new v2", "to_cid": "200", "overwrite": True},
    )
    assert r_ow_ok["isError"] is False
    sc_ow = r_ow_ok["structuredContent"]
    assert sc_ow["ok"] is True
    assert sc_ow["uploaded"] is True
    assert sc_ow["overwritten"] is True
    assert sc_ow["old_deleted"] is True
    assert sc_ow["renamed"] is True
    assert sc_ow["old_file_id"] == "401"
    assert sc_ow["file_id"] == "8888"
    assert sc_ow["backup_file_name"].startswith(".__tg115_bak_") and sc_ow["backup_file_name"].endswith("_existing.txt")

    assert len(events) == 4
    assert events[0][0] == "upload"
    assert events[0][1].startswith(".__tg115_ow_") and events[0][1].endswith("_existing.txt")
    assert events[0][2] == "200"
    assert events[1][0] == "rename" and events[1][1] == "401"
    assert events[1][2].startswith(".__tg115_bak_") and events[1][2].endswith("_existing.txt")
    assert events[2] == ("rename", "8888", "existing.txt")
    assert events[3] == ("delete", ["401"])

    # Restore mock directory listing back to original `fid=401 -> existing.txt` for subsequent failure-path scenarios
    dir_listings["200"][:] = [e for e in dir_listings["200"] if str(e.get("fid")) != "8888"]
    for entry in dir_listings["200"]:
        if str(entry.get("fid")) == "401":
            entry["fn"] = "existing.txt"

    # 4h. Overwrite Step 1 failure -> MUST NOT touch or delete old file!
    events.clear()
    fake_115.upload_file_to_cid.side_effect = lambda **kw: (
        events.append(("upload_fail", kw["file_name"])),
        {"ok": False, "instant_upload": False, "file_id": "", "error": "OSS 超时"},
    )[1]
    r_fail1 = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "existing.txt", "content_text": "fail v3", "to_cid": "200", "overwrite": True},
    )
    assert r_fail1["isError"] is False
    sc_f1 = r_fail1["structuredContent"]
    assert sc_f1["ok"] is False
    assert sc_f1["stage"] == "upload_temp"
    assert sc_f1["old_deleted"] is False
    assert [e[0] for e in events] == ["upload_fail"]

    # 4i. Overwrite Step 3 rename failure -> auto-rollback restores old backup to existing.txt & NEVER deletes old file!
    rb_events = []

    def _upload_4i(**kw):
        dir_listings["200"] = [e for e in dir_listings["200"] if str(e.get("fid")) != "8899"]
        dir_listings["200"].append(
            {"fid": "8899", "pid": "200", "fn": kw["file_name"], "fc": "1", "fs": 2, "pc": "pc_new_4i"}
        )
        return {"ok": True, "instant_upload": True, "file_id": "8899", "error": ""}

    def _rename_fail_temp_then_rollback(fid, new_name):
        rb_events.append((fid, new_name))
        if fid == "401" and new_name.startswith(".__tg115_bak_"):
            for entry in dir_listings["200"]:
                if str(entry.get("fid")) == "401":
                    entry["fn"] = new_name
            return True, ""
        if fid == "8899" and new_name == "existing.txt":
            return False, "rename upstream error"
        if fid == "401" and new_name == "existing.txt":
            for entry in dir_listings["200"]:
                if str(entry.get("fid")) == "401":
                    entry["fn"] = new_name
            return True, ""
        return False, "unexpected"

    fake_115.upload_file_to_cid.side_effect = _upload_4i
    fake_115.delete_files_by_ids.reset_mock()
    fake_115.delete_files_by_ids.side_effect = None
    fake_115.delete_files_by_ids.return_value = (True, "")
    fake_115.rename_file_by_id_with_detail.side_effect = _rename_fail_temp_then_rollback
    r_fail3 = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "existing.txt", "content_text": "v4", "to_cid": "200", "overwrite": True},
    )
    assert r_fail3["isError"] is False
    sc_f3 = r_fail3["structuredContent"]
    assert sc_f3["ok"] is False
    assert sc_f3["partial"] is True
    assert sc_f3["old_deleted"] is False
    assert sc_f3["renamed"] is False
    assert sc_f3["stage"] == "rename_temp"
    assert sc_f3["rollback"]["attempted"] is True
    assert sc_f3["rollback"]["restored"] is True
    assert rb_events[-1] == ("401", "existing.txt")
    fake_115.delete_files_by_ids.assert_not_called()
    assert not [d for d in os.listdir(str(tmp_dir)) if d.startswith("cloud_up_")]


# ── 5. Privacy Masking (`mask_sensitive`), Read-Only Mode & Audit Logs ───────

def test_05_mask_sensitive_read_only_and_audit_logs(fileops_env):
    client = fileops_env["client"]
    tok = fileops_env["tok"]
    whdr = fileops_env["whdr"]

    # 5a. Read-only mode hides and blocks all 3 new tools
    assert client.patch("/api/v1/mcp/settings", json={"mode": "read_only"}, headers=whdr).status_code == 200
    ro_names = {t["name"] for t in _rpc(client, "tools/list", token=tok).json()["result"]["tools"]}
    assert len(ro_names) == 14
    for new_tool in ("tg115_mv_cloud_file", "tg115_delete_cloud_files", "tg115_upload_cloud_file"):
        assert new_tool not in ro_names
        res_ro = _call_tool(client, tok, new_tool, {})
        assert res_ro["isError"] is True
        assert "只读模式" in res_ro["content"][0]["text"]

    # Restore full + allow_destructive + mask_sensitive
    assert client.patch(
        "/api/v1/mcp/settings",
        json={"mode": "full", "allow_destructive": True, "mask_sensitive": True},
        headers=whdr,
    ).status_code == 200

    # 5b. mask_sensitive redacts filenames, paths, pick_codes across all 3 tools
    sensitive_needles = (
        "SecretMovieA.mkv",
        "/PrivateCloud/Movies/VIP",
        "pc_secret_301",
        "PrivateUploadDoc.txt",
        "pc_old_401",
        "existing.txt",
    )

    def _assert_masked(res_obj):
        dumped = json.dumps(res_obj, ensure_ascii=False)
        for needle in sensitive_needles:
            assert needle not in dumped, f"Sensitive value {needle!r} leaked when mask_sensitive=True: {dumped}"

    r_mv = _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_path": "/PrivateCloud/Movies/VIP/Archive", "new_name": "SecretMovieA.mkv"},
    )
    assert r_mv["isError"] is False
    assert r_mv["structuredContent"]["target_path"] == "/[MASKED_PATH]"
    assert r_mv["structuredContent"]["new_name"] == "[MASKED_FILE]"
    assert r_mv["structuredContent"]["items"][0]["name"] == "[MASKED_FILE]"
    assert r_mv["structuredContent"]["items"][0]["path"] == "/[MASKED_PATH]"
    assert r_mv["structuredContent"]["items"][0]["pick_code"] == "[MASKED_PC]"
    _assert_masked(r_mv)

    r_del = _call_tool(client, tok, "tg115_delete_cloud_files", {"file_ids": ["301"]})
    assert r_del["isError"] is False
    assert r_del["structuredContent"]["items"][0]["name"] == "[MASKED_FILE]"
    _assert_masked(r_del)

    r_up = _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "PrivateUploadDoc.txt", "content_text": "hello", "to_path": "/PrivateCloud/Movies/VIP"},
    )
    assert r_up["isError"] is False
    assert r_up["structuredContent"]["file_name"] == "[MASKED_FILE]"
    assert r_up["structuredContent"]["target_path"] == "/[MASKED_PATH]"
    _assert_masked(r_up)

    # Dry run does NOT write mutation audit logs; actual executions DO write MCP audit logs
    from app.utils.operation_log import list_recent_operations

    before_count = len(list_recent_operations(limit=100))
    _call_tool(
        client,
        tok,
        "tg115_upload_cloud_file",
        {"file_name": "dry_only.txt", "content_text": "abc", "dry_run": True},
    )
    _call_tool(
        client,
        tok,
        "tg115_mv_cloud_file",
        {"file_ids": ["301"], "to_cid": "200", "dry_run": True},
    )
    _call_tool(
        client,
        tok,
        "tg115_delete_cloud_files",
        {"file_ids": ["301"], "dry_run": True},
    )
    after_count = len(list_recent_operations(limit=100))
    assert after_count == before_count, "dry_run calls must not pollute mutation audit logs"

    ops = [op for op in list_recent_operations(limit=50) if op["source"] == "MCP"]
    actions = {op["action"] for op in ops}
    assert {"移动并重命名网盘文件", "删除网盘文件", "上传网盘文件"}.issubset(actions)


def test_06_cloud_file_ops_lock_serializes_move_and_delete(fileops_env):
    """Verify `_cloud_file_ops_lock` strictly serializes concurrent move/delete calls."""
    from app.web.services import delete_cloud_files_payload, mv_cloud_files_payload

    fake_115 = fileops_env["fake_115"]
    active = 0
    max_active = 0
    guard = threading.Lock()

    def _slow_move(ids, cid):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return True, ""

    def _slow_delete(ids):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return True, ""

    fake_115.move_files_by_ids.side_effect = _slow_move
    fake_115.delete_files_by_ids.side_effect = _slow_delete

    results = []
    t1 = threading.Thread(target=lambda: results.append(mv_cloud_files_payload(file_ids=["301"], to_cid="200")))
    t2 = threading.Thread(target=lambda: results.append(delete_cloud_files_payload(file_ids=["302"])))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(results) == 2
    assert all(r["ok"] is True for r in results)
    assert max_active == 1, f"Expected serialized move/delete (max_active=1), got {max_active}"
