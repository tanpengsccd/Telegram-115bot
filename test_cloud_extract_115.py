# -*- coding: utf-8 -*-
"""
Comprehensive tests for 115 Cloud Online Extract (p115client + Hybrid OpenAPI architecture),
3A QR Cookie login, redaction/0600 security, split-archive blocking, single-task concurrency lock,
Web API routes, MCP tools & privacy masking, Telegram `/extract`, and P2 `theme_preview` fix.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init

SAMPLE_UID = "987654321_R2_1735000000"
SAMPLE_CID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
SAMPLE_SEID = "ffeeddccbbaa99887766554433221100aabbccdd11223344"
SAMPLE_KID = "99887766554433221100ffeeddccbbaa"
SAMPLE_COOKIE_RAW = (
    f"Cookie: acw_tc=ignore_me; UID={SAMPLE_UID}; CID={SAMPLE_CID}; "
    f"SEID={SAMPLE_SEID}; KID={SAMPLE_KID}; PHPSESSID=junk123"
)
SAMPLE_COOKIE_SECRETS = (SAMPLE_UID, SAMPLE_CID, SAMPLE_SEID, SAMPLE_KID)


class _RecordingLogger:
    def __init__(self):
        self.lines = []

    def debug(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def info(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def warn(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def warning(self, msg, *a, **kw):
        self.lines.append(str(msg))

    def error(self, msg, *a, **kw):
        self.lines.append(str(msg))


def _make_fake_openapi():
    fake = MagicMock()
    fake.access_token = "open_tok_a"
    fake.refresh_token = "open_tok_r"
    fake.get_user_info.return_value = {
        "user_id": 12345,
        "user_name": "OpenTestUser",
        "vip_info": {"level_name": "VIP", "expire": 253402271999},
        "rt_space_info": {
            "all_total": {"size": 1000, "size_format": "1TB"},
            "all_use": {"size": 100, "size_format": "100GB"},
            "all_remain": {"size": 900, "size_format": "900GB"},
        },
    }
    fake.get_quota_info.return_value = {"count": 500, "used": 10, "surplus": 490}
    fake.get_file_list.return_value = [
        {"fid": "1001", "pid": "0", "fn": "影视目录", "fc": "0", "pc": "dirpc01", "fs": 0},
        {"fid": "2001", "pid": "0", "fn": "movie_pack.zip", "fc": "1", "pc": "pc_zip_ok", "fs": 1024 * 1024 * 50},
        {"fid": "2002", "pid": "0", "fn": "series.7z", "fc": "1", "pc": "pc_7z_ok", "fs": 1024 * 1024 * 20},
        {"fid": "2003", "pid": "0", "fn": "split_a.part1.rar", "fc": "1", "pc": "pc_sp1", "fs": 5000},
        {"fid": "2004", "pid": "0", "fn": "split_b.r00", "fc": "1", "pc": "pc_sp2", "fs": 5000},
        {"fid": "2005", "pid": "0", "fn": "split_c.z01", "fc": "1", "pc": "pc_sp3", "fs": 5000},
        {"fid": "2006", "pid": "0", "fn": "split_c.zip", "fc": "1", "pc": "pc_sp3_main", "fs": 5000},
        {"fid": "2007", "pid": "0", "fn": "split_d.7z.001", "fc": "1", "pc": "pc_sp4", "fs": 5000},
        {"fid": "2008", "pid": "0", "fn": "split_e.zip.001", "fc": "1", "pc": "pc_sp5", "fs": 5000},
        {"fid": "2009", "pid": "0", "fn": "huge.rar", "fc": "1", "pc": "pc_huge", "fs": 25 * 1024**3},
        {"fid": "2010", "pid": "0", "fn": "backup.tar.gz", "fc": "1", "pc": "pc_tgz", "fs": 4096},
        {"fid": "2011", "pid": "0", "fn": "readme.txt", "fc": "1", "pc": "pc_txt", "fs": 128},
    ]

    folders = {"/影视": {"file_id": "1001", "parent_id": "0", "file_name": "影视"}}

    def _get_file_info(path: str):
        return folders.get(path)

    def _create_dir_recursive(path: str):
        folders[path] = {"file_id": "8888", "parent_id": "0", "file_name": os.path.basename(path)}

    fake.get_file_info.side_effect = _get_file_info
    fake.get_file_info_by_id.return_value = {"file_id": "1001", "parent_id": "0", "file_name": "影视"}
    fake.create_dir_recursive.side_effect = _create_dir_recursive
    return fake


def _make_fake_p115():
    fake = MagicMock()
    fake.login_status.return_value = True
    fake.user_my_info.return_value = {
        "state": True,
        "data": {"uname": "CloudVIPUser", "vip": {"level_name": "年费VIP"}},
    }
    fake.extract_push.return_value = {
        "state": True,
        "data": {"extract_status": {"unzip_status": 4, "progress": 100}},
    }
    fake.extract_push_progress.return_value = {
        "state": True,
        "data": {"extract_status": {"unzip_status": 4, "progress": 100}},
    }
    fake.extract_list.return_value = {
        "state": True,
        "data": {
            "next_marker": "",
            "list": [
                {"file_name": "SubFolder", "file_category": 0, "size": 0},
                {"file_name": "Episode01.mkv", "file_category": 1, "size": 1024 * 1024 * 800},
                {"file_name": "Episode02.mkv", "file_category": 1, "size": 1024 * 1024 * 750},
                {"file_name": "Subtitles.srt", "file_category": 1, "size": 45678},
            ],
        },
    }
    fake.extract_file.return_value = {
        "state": True,
        "data": {"extract_id": "ext_job_001"},
    }
    fake.extract_progress.return_value = {
        "state": True,
        "data": {"percent": 45, "status": 1, "extracted_count": 1, "total_count": 3},
    }
    return fake


@pytest.fixture()
def extract_env():
    from fastapi.testclient import TestClient
    from app.core import batch_task_manager as btm
    from app.core.cloud_extract_115 import reset_cloud_extract_runtime
    from app.core.config_store import save_config_atomic
    from app.handlers.cloud_extract_handler import reset_extract_tg_sessions
    from app.utils.operation_log import reset_operation_log_cache
    from app.web.app import create_web_app
    from app.web.auth import hash_password
    from app.web.mcp import reset_mcp_auth_rate_limiter
    from app.web.services import reset_web_caches

    old_cfg_dir = init.CONFIG
    old_cfg_file = init.CONFIG_FILE
    old_cookie_file = init.COOKIE_FILE
    old_db = init.DB_FILE
    old_temp = init.TEMP
    old_log = init.LOG_FILE
    old_logger = init.logger
    old_bot_cfg = init.bot_config
    old_openapi = init.openapi_115

    with tempfile.TemporaryDirectory() as tmpdir:
        cfg_dir = os.path.join(tmpdir, "config")
        log_dir = os.path.join(tmpdir, "tmp")
        os.makedirs(cfg_dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)

        init.CONFIG = cfg_dir
        init.CONFIG_FILE = os.path.join(cfg_dir, "config.yaml")
        init.COOKIE_FILE = os.path.join(cfg_dir, "115_cookie.json")
        init.DB_FILE = os.path.join(cfg_dir, "db.db")
        init.TEMP = log_dir
        init.LOG_FILE = os.path.join(log_dir, "115bot.log")
        logger = _RecordingLogger()
        init.logger = logger

        api_key = "t115_cloud_extract_test_key_0001"
        mcp_token = "t115_mcp_cloud_extract_test_token_0001"
        cfg = {
            "config_version": 2,
            "db_schema_version": 2,
            "allowed_user": [42],
            "115_app_id": "100199999",
            "default_save_path": "/影视/电影",
            "category_folder": [
                {
                    "name": "movies",
                    "display_name": "电影",
                    "path_map": [{"name": "外语", "path": "/影视/电影"}],
                }
            ],
            "web": {
                "enabled": True,
                "username": "admin",
                "password": "",
                "password_hash": hash_password("extract_test_pass_123"),
                "session_secret": "a" * 64,
                "api_key": api_key,
                "initialized": True,
                "active_theme": "obsidian-prism",
            },
            "mcp": {
                "enabled": True,
                "mode": "full",
                "allow_destructive": False,
                "mask_sensitive": False,
                "token": mcp_token,
            },
            "cloud_extract": {
                "enabled": False,
                "qr_app": "alipaymini",
                "min_interval_seconds": 3,
            },
        }
        save_config_atomic(cfg, config_file=init.CONFIG_FILE)
        reset_operation_log_cache()
        btm.initialize_batch_task_tables(reset_sql=False)
        reset_web_caches()
        reset_mcp_auth_rate_limiter()
        reset_cloud_extract_runtime()
        reset_extract_tg_sessions()

        fake_open = _make_fake_openapi()
        init.openapi_115 = fake_open
        client = TestClient(create_web_app())

        try:
            yield {
                "client": client,
                "headers": {"X-API-Key": api_key},
                "api_key": api_key,
                "mcp_token": mcp_token,
                "cfg_dir": cfg_dir,
                "cookie_file": init.COOKIE_FILE,
                "config_file": init.CONFIG_FILE,
                "log_file": init.LOG_FILE,
                "logger": logger,
                "fake_open": fake_open,
            }
        finally:
            reset_cloud_extract_runtime()
            reset_extract_tg_sessions()
            reset_web_caches()
            reset_mcp_auth_rate_limiter()
            init.CONFIG = old_cfg_dir
            init.CONFIG_FILE = old_cfg_file
            init.COOKIE_FILE = old_cookie_file
            init.DB_FILE = old_db
            init.TEMP = old_temp
            init.LOG_FILE = old_log
            init.logger = old_logger
            init.bot_config = old_bot_cfg
            init.openapi_115 = old_openapi


def _assert_no_cookie_leak(blob: str):
    for secret in SAMPLE_COOKIE_SECRETS:
        assert secret not in blob, f"Plaintext Cookie value leaked: {secret[:8]}..."


# ── 1. Cookie 0600 Persistence, Normalization, Dry-Run & Zero-Leak Redaction ──

def test_01_cookie_persistence_0600_dry_run_and_zero_leak(extract_env):
    from app.web.mcp import redact_log_secrets

    client = extract_env["client"]
    hdr = extract_env["headers"]
    cookie_file = extract_env["cookie_file"]
    config_file = extract_env["config_file"]
    fake_p115 = _make_fake_p115()

    # 1. Missing required cookie keys rejected with 400
    r_bad = client.post(
        "/api/v1/cloud/extract/cookie",
        json={"action": "save", "cookie": "UID=123_R2_1700; acw_tc=abc"},
        headers=hdr,
    )
    assert r_bad.status_code == 400
    assert "CID" in r_bad.json()["detail"] and "SEID" in r_bad.json()["detail"]
    assert not os.path.exists(cookie_file)

    # 2. Dry-run verification validates via p115client without writing disk
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        r_dry = client.post(
            "/api/v1/cloud/extract/cookie",
            json={"action": "save", "cookie": SAMPLE_COOKIE_RAW, "dry_run": True},
            headers=hdr,
        )
    assert r_dry.status_code == 200
    dry_body = r_dry.json()
    assert dry_body["ok"] is True
    assert dry_body["valid"] is True
    assert dry_body["dry_run"] is True
    assert dry_body["saved"] is False
    assert dry_body["masked_uid"] == "98****21 (R2)"
    assert dry_body["user_name"] == "CloudVIPUser"
    assert not os.path.exists(cookie_file)
    _assert_no_cookie_leak(json.dumps(dry_body, ensure_ascii=False))

    # 3. Invalid cookie fails online verify and refuses to save
    fake_invalid = _make_fake_p115()
    fake_invalid.login_status.return_value = False
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_invalid):
        r_fail = client.post(
            "/api/v1/cloud/extract/cookie",
            json={"action": "save", "cookie": SAMPLE_COOKIE_RAW, "verify": True},
            headers=hdr,
        )
    assert r_fail.status_code == 400
    assert r_fail.json()["code"] == "cookie_verification_failed"
    assert not os.path.exists(cookie_file)

    # 4. Valid cookie saves atomically with mode 0600 and auto_enable=True
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        r_save = client.post(
            "/api/v1/cloud/extract/cookie",
            json={"action": "save", "cookie": SAMPLE_COOKIE_RAW, "verify": True, "auto_enable": True},
            headers=hdr,
        )
    assert r_save.status_code == 200
    save_body = r_save.json()
    assert save_body["ok"] is True
    assert save_body["saved"] is True
    assert save_body["cookie"]["configured"] is True
    assert save_body["cookie"]["masked_uid"] == "98****21 (R2)"
    _assert_no_cookie_leak(json.dumps(save_body, ensure_ascii=False))

    assert os.path.isfile(cookie_file)
    mode = stat.S_IMODE(os.stat(cookie_file).st_mode)
    assert mode == 0o600, f"Expected 0600 for 115_cookie.json, got {oct(mode)}"

    # 5. config.yaml, GET /api/v1/config, GET /api/v1/config/export, GET /api/v1/cloud/extract/config MUST NOT leak cookie
    with open(config_file, "r", encoding="utf-8") as f:
        disk_yaml = f.read()
    _assert_no_cookie_leak(disk_yaml)

    r_ce_cfg = client.get("/api/v1/cloud/extract/config", headers=hdr)
    assert r_ce_cfg.status_code == 200
    assert r_ce_cfg.json()["enabled"] is True
    assert r_ce_cfg.json()["qr_app"] == "alipaymini"
    _assert_no_cookie_leak(r_ce_cfg.text)

    r_full_cfg = client.get("/api/v1/config", headers=hdr)
    assert r_full_cfg.status_code == 200
    assert r_full_cfg.json()["cloud_extract"]["enabled"] is True
    _assert_no_cookie_leak(r_full_cfg.text)

    # Attempt to smuggle cookie keys via PUT /api/v1/config -> must be stripped cleanly
    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled"}):
        r_smuggle = client.put(
            "/api/v1/config",
            json={"cloud_extract": {"enabled": True, "qr_app": "tv", "cookie": SAMPLE_COOKIE_RAW, "SEID": SAMPLE_SEID}},
            headers=hdr,
        )
    assert r_smuggle.status_code == 200
    assert r_smuggle.json()["cloud_extract"]["qr_app"] == "tv"
    _assert_no_cookie_leak(r_smuggle.text)

    r_export = client.get("/api/v1/config/export", headers=hdr)
    assert r_export.status_code == 200
    _assert_no_cookie_leak(r_export.text)

    # 6. Log redaction ALWAYS scrubs UID/CID/SEID/KID & archive secret
    dirty_log = (
        f"[INFO] headers Cookie: UID={SAMPLE_UID}; CID={SAMPLE_CID}; SEID={SAMPLE_SEID}; KID={SAMPLE_KID}\n"
        f"[INFO] payload {{\"secret\": \"TopSecretZipPwd99\", \"cookie\": \"{SAMPLE_COOKIE_RAW}\"}}\n"
    )
    redacted = redact_log_secrets(dirty_log)
    _assert_no_cookie_leak(redacted)
    assert "TopSecretZipPwd99" not in redacted

    with open(extract_env["log_file"], "w", encoding="utf-8") as f:
        f.write(dirty_log)
    r_logs = client.get("/api/v1/logs?lines=20", headers=hdr)
    assert r_logs.status_code == 200
    _assert_no_cookie_leak(r_logs.text)
    assert "TopSecretZipPwd99" not in r_logs.text

    # 7. Clear cookie removes file cleanly & idempotently
    r_clear = client.post("/api/v1/cloud/extract/cookie", json={"action": "clear"}, headers=hdr)
    assert r_clear.status_code == 200
    assert r_clear.json()["cleared"] is True
    assert not os.path.exists(cookie_file)


# ── 2. 3A QR Login State Machine (alipaymini default + IP anomaly handling) ──

def test_02_qr_cookie_login_state_machine_and_ip_anomaly(extract_env):
    from app.core.cloud_extract_115 import _poll_cookie_qr_session, start_cookie_qr_session

    client = extract_env["client"]
    hdr = extract_env["headers"]
    cookie_file = extract_env["cookie_file"]

    # 1. Default slot is alipaymini; waiting -> scanned -> authorized saves 0600 cookie without leaking plaintext
    status_seq = iter([
        {"state": 1, "data": {"status": 1}},
        {"state": 1, "data": {"status": 2}},
    ])
    with patch("app.core.cloud_extract_115.P115Client.login_qrcode_token", return_value={
        "state": 1,
        "data": {"uid": "qr_uid_001", "time": 1735000000, "sign": "sig_abc", "qrcode": "https://115.com/scan/dg-qr_uid_001"},
    }) as mock_tok, patch("app.core.cloud_extract_115.P115Client.login_qrcode_scan_status", side_effect=lambda _: next(status_seq)), \
         patch("app.core.cloud_extract_115.P115Client.login_qrcode_scan_result", return_value={
             "state": 1,
             "data": {
                 "user_name": "QrUser",
                 "cookie": {"UID": SAMPLE_UID, "CID": SAMPLE_CID, "SEID": SAMPLE_SEID, "KID": SAMPLE_KID},
             },
         }), patch("app.core.cloud_extract_115.time.sleep", return_value=None):
        sess = start_cookie_qr_session(start_poller=False)
        assert sess["app"] == "alipaymini"
        assert sess["qr_data_url"].startswith("data:image/png;base64,")
        assert mock_tok.call_args.kwargs["app"] == "alipaymini"
        _poll_cookie_qr_session(sess["session_id"])

    r_st = client.get(f"/api/v1/cloud/extract/qr/status/{sess['session_id']}", headers=hdr)
    assert r_st.status_code == 200
    st_body = r_st.json()
    assert st_body["status"] == "authorized"
    assert st_body["masked_uid"] == "98****21 (R2)"
    _assert_no_cookie_leak(r_st.text)
    assert os.path.isfile(cookie_file)
    assert stat.S_IMODE(os.stat(cookie_file).st_mode) == 0o600

    # 2. `web` slot hitting IP login anomaly returns actionable Chinese hint recommending alipaymini
    with patch("app.core.cloud_extract_115.P115Client.login_qrcode_token", return_value={
        "state": 1,
        "data": {"uid": "qr_uid_web", "time": 1735000001, "sign": "sig_web"},
    }), patch("app.core.cloud_extract_115.P115Client.login_qrcode_scan_status", return_value={
        "state": 1, "data": {"status": 2},
    }), patch("app.core.cloud_extract_115.P115Client.login_qrcode_scan_result", return_value={
        "state": 0, "errno": 40101017, "error": "IP登录异常，请更换网络环境",
    }), patch("app.core.cloud_extract_115.time.sleep", return_value=None):
        web_sess = start_cookie_qr_session(app="web", start_poller=False)
        assert web_sess["app"] == "web"
        assert web_sess["risk_level"] == "high"
        _poll_cookie_qr_session(web_sess["session_id"])

    r_web = client.get(f"/api/v1/cloud/extract/qr/status/{web_sess['session_id']}", headers=hdr)
    assert r_web.status_code == 200
    assert r_web.json()["status"] == "error"
    assert "IP登录异常" in r_web.json()["message"]
    assert "alipaymini" in r_web.json()["message"]

    # 3. Cancel via HTTP endpoint
    with patch("app.core.cloud_extract_115.P115Client.login_qrcode_token", return_value={
        "state": 1,
        "data": {"uid": "qr_uid_cancel", "time": 1735000002, "sign": "sig_c"},
    }), patch("app.core.cloud_extract_115._poll_cookie_qr_session") as mock_poller:
        r_start = client.post("/api/v1/cloud/extract/qr/start", json={"app": "wechatmini"}, headers=hdr)
        assert r_start.status_code == 200
        sid = r_start.json()["session_id"]
        assert r_start.json()["app"] == "wechatmini"
        assert mock_poller.call_count <= 1

    r_cancel = client.post(f"/api/v1/cloud/extract/qr/cancel/{sid}", headers=hdr)
    assert r_cancel.status_code == 200
    assert r_cancel.json()["cancelled"] is True
    assert client.get(f"/api/v1/cloud/extract/qr/status/{sid}", headers=hdr).json()["status"] == "cancelled"


# ── 3. Hybrid Cloud File Browsing & Split-Archive Blocking ───────────────────

def test_03_openapi_cloud_files_and_split_archive_blocking(extract_env):
    client = extract_env["client"]
    hdr = extract_env["headers"]

    # Cloud extract is disabled & no Cookie configured -> OpenAPI browsing MUST STILL WORK with zero p115client calls
    with patch("app.core.cloud_extract_115._build_p115_client") as mock_p115:
        r_all = client.get("/api/v1/cloud/files?cid=0", headers=hdr)
        assert r_all.status_code == 200
        mock_p115.assert_not_called()

    body = r_all.json()
    assert body["ok"] is True
    by_name = {it["name"]: it for it in body["items"]}

    assert by_name["影视目录"]["is_dir"] is True
    assert by_name["movie_pack.zip"]["extractable"] is True
    assert by_name["movie_pack.zip"]["is_archive"] is True
    assert by_name["movie_pack.zip"]["is_split_archive"] is False
    assert by_name["series.7z"]["extractable"] is True

    # All split archive variants (including companion main .zip alongside .z01) MUST be blocked
    for split_name in (
        "split_a.part1.rar",
        "split_b.r00",
        "split_c.z01",
        "split_c.zip",
        "split_d.7z.001",
        "split_e.zip.001",
    ):
        item = by_name[split_name]
        assert item["is_archive"] is True, split_name
        assert item["is_split_archive"] is True, split_name
        assert item["extractable"] is False, split_name
        assert "分卷" in item["extract_block_reason"], split_name

    # >20GB & unsupported archive formats blocked with clear Chinese reasons
    assert by_name["huge.rar"]["extractable"] is False
    assert "20GB" in by_name["huge.rar"]["extract_block_reason"]
    assert by_name["backup.tar.gz"]["is_archive"] is True
    assert by_name["backup.tar.gz"]["extractable"] is False
    assert by_name["readme.txt"]["is_archive"] is False

    # only_archives=true filters strictly to archives
    r_arch = client.get("/api/v1/cloud/files?only_archives=true", headers=hdr)
    assert r_arch.status_code == 200
    assert all(it["is_archive"] for it in r_arch.json()["items"])
    assert r_arch.json()["extractable_count"] == 2

    # Path browsing resolves via OpenAPI get_file_info
    r_path = client.get("/api/v1/cloud/files?path=/影视", headers=hdr)
    assert r_path.status_code == 200
    assert r_path.json()["cid"] == "1001"


# ── 4. Preview-First Extract Flow, Wrong Password, Single-Task Lock & Cooldown ──

def test_04_extract_flow_password_error_concurrency_lock_and_auto_mkdir(extract_env):
    from app.core.cloud_extract_115 import _save_cookie_record, normalize_cookie_string, reset_cloud_extract_runtime

    client = extract_env["client"]
    hdr = extract_env["headers"]
    fake_p115 = _make_fake_p115()

    # Disabled guard returns 403
    r_disabled = client.post("/api/v1/cloud/extract/push", json={"pick_code": "pc_zip_ok"}, headers=hdr)
    assert r_disabled.status_code == 403
    assert r_disabled.json()["code"] == "cloud_extract_disabled"

    # Enable channel & save cookie
    c_str, c_dict = normalize_cookie_string(SAMPLE_COOKIE_RAW)
    _save_cookie_record(c_dict, c_str, verified_ok=True)
    assert client.put(
        "/api/v1/cloud/extract/config",
        json={"enabled": True, "min_interval_seconds": 5},
        headers=hdr,
    ).status_code == 200

    # Split archive blocked before hitting p115client
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        r_sp = client.post(
            "/api/v1/cloud/extract/push",
            json={"pick_code": "pc_sp1", "archive_name": "movie.part1.rar"},
            headers=hdr,
        )
        assert r_sp.status_code == 422
        assert r_sp.json()["code"] == "split_archive_unsupported"
        fake_p115.extract_push.assert_not_called()

    # Wrong password returns 422 / need_password cleanly
    fake_pwd_err = _make_fake_p115()
    fake_pwd_err.extract_push.return_value = {"state": False, "errno": 50003, "error": "解压密码错误"}
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_pwd_err):
        r_bad_pwd = client.post(
            "/api/v1/cloud/extract/push",
            json={"pick_code": "pc_zip_ok", "secret": "wrongpwd"},
            headers=hdr,
        )
    assert r_bad_pwd.status_code == 422
    assert r_bad_pwd.json()["code"] == "wrong_password"
    assert "密码" in r_bad_pwd.json()["detail"]

    # Upstream 115 Cookie expiration returns HTTP 422 (NEVER 401, avoiding admin session logout collision)
    reset_cloud_extract_runtime()
    fake_cookie_exp = _make_fake_p115()
    fake_cookie_exp.extract_push.return_value = {"state": False, "errno": 99, "error": "请重新登录"}
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_cookie_exp):
        r_exp = client.post(
            "/api/v1/cloud/extract/push",
            json={"pick_code": "pc_zip_ok"},
            headers=hdr,
        )
    assert r_exp.status_code == 422
    assert r_exp.json()["code"] == "cookie_expired"
    assert "Cookie" in r_exp.json()["detail"]

    # Rapid second push triggers cooldown 429 + Retry-After
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        r_cool = client.post("/api/v1/cloud/extract/push", json={"pick_code": "pc_zip_ok"}, headers=hdr)
    assert r_cool.status_code == 429
    assert r_cool.json()["code"] == "extract_cooldown"
    assert int(r_cool.headers.get("retry-after", "0")) >= 1

    # Reset cooldown for happy path: push -> push-status -> entries -> start (auto mkdir)
    reset_cloud_extract_runtime()
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        r_push = client.post(
            "/api/v1/cloud/extract/push",
            json={"pick_code": "pc_zip_ok", "archive_name": "movie_pack.zip"},
            headers=hdr,
        )
        assert r_push.status_code == 200
        assert r_push.json()["ready"] is True

        r_ps = client.get("/api/v1/cloud/extract/push-status?pick_code=pc_zip_ok", headers=hdr)
        assert r_ps.status_code == 200
        assert r_ps.json()["status"] == "ready"

        r_ent = client.get("/api/v1/cloud/extract/entries?pick_code=pc_zip_ok", headers=hdr)
        assert r_ent.status_code == 200
        ent_body = r_ent.json()
        assert ent_body["dir_count"] == 1
        assert ent_body["file_count"] == 3
        assert ent_body["entries"][0]["is_dir"] is True
        assert ent_body["entries"][0]["name"] == "SubFolder"

        # Clear cooldown before start_extract
        from app.core import cloud_extract_115 as ce_mod
        ce_mod._last_extract_op_mono = 0.0

        # Empty selection without explicit extract_all=True MUST be rejected with HTTP 422
        r_start_empty = client.post(
            "/api/v1/cloud/extract/start",
            json={
                "pick_code": "pc_zip_ok",
                "to_path": "/新解压目录/剧集",
                "archive_name": "movie_pack.zip",
            },
            headers=hdr,
        )
        assert r_start_empty.status_code == 422
        fake_p115.extract_file.assert_not_called()

        # Destination `/新解压目录/剧集` does not exist -> auto-created via OpenAPI with explicit extract_all=True!
        r_start = client.post(
            "/api/v1/cloud/extract/start",
            json={
                "pick_code": "pc_zip_ok",
                "to_path": "/新解压目录/剧集",
                "archive_name": "movie_pack.zip",
                "extract_all": True,
            },
            headers=hdr,
        )
        assert r_start.status_code == 200
        start_body = r_start.json()
        assert start_body["extract_id"] == "ext_job_001"
        assert start_body["to_pid"] == "8888"
        assert start_body["target_path"] == "/新解压目录/剧集"
        extract_env["fake_open"].create_dir_recursive.assert_called_once_with("/新解压目录/剧集")

        # Active endpoint reports running task
        r_act = client.get("/api/v1/cloud/extract/active", headers=hdr)
        assert r_act.status_code == 200
        assert r_act.json()["has_active"] is True
        assert r_act.json()["task"]["extract_id"] == "ext_job_001"

        # Concurrent start_extract MUST be rejected with 409 Conflict by global single-task lock
        ce_mod._last_extract_op_mono = 0.0
        r_conflict = client.post(
            "/api/v1/cloud/extract/start",
            json={"pick_code": "pc_7z_ok", "to_pid": "0", "archive_name": "series.7z", "extract_all": True},
            headers=hdr,
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["code"] == "extract_in_progress"
        assert "不支持并发" in r_conflict.json()["detail"]

        # Progress reaches 100% -> automatically releases concurrency lock and records audit log
        fake_p115.extract_progress.return_value = {
            "state": True,
            "data": {"percent": 100, "status": 2, "extracted_count": 3, "total_count": 3},
        }
        r_prog = client.get("/api/v1/cloud/extract/progress/ext_job_001", headers=hdr)
        assert r_prog.status_code == 200
        assert r_prog.json()["status"] == "completed"
        assert r_prog.json()["percent"] == 100

        # Active is now free and a new task succeeds
        assert client.get("/api/v1/cloud/extract/active", headers=hdr).json()["has_active"] is False
        ce_mod._last_extract_op_mono = 0.0
        fake_p115.extract_file.return_value = {"state": True, "data": {"extract_id": "ext_job_002"}}
        r_next = client.post(
            "/api/v1/cloud/extract/start",
            json={"pick_code": "pc_7z_ok", "to_pid": "0", "archive_name": "series.7z", "extract_all": True},
            headers=hdr,
        )
        assert r_next.status_code == 200
        assert r_next.json()["extract_id"] == "ext_job_002"

    # Operation audit log recorded both start & completion cleanly without cookie leaks
    r_ops = client.get("/api/v1/operations?limit=20", headers=hdr)
    assert r_ops.status_code == 200
    actions = [op["action"] for op in r_ops.json()["items"]]
    assert "发起 115 云端解压" in actions
    assert "115 云端解压完成" in actions
    _assert_no_cookie_leak(r_ops.text)


# ── 5. MCP Tools Permission Boundary & Privacy Masking ───────────────────────

def test_05_mcp_cloud_extract_tools_permissions_and_masking(extract_env):
    from app.core import cloud_extract_115 as ce_mod

    client = extract_env["client"]
    hdr = extract_env["headers"]
    tok = extract_env["mcp_token"]
    fake_p115 = _make_fake_p115()

    c_str, c_dict = ce_mod.normalize_cookie_string(SAMPLE_COOKIE_RAW)
    ce_mod._save_cookie_record(c_dict, c_str, verified_ok=True)
    client.put("/api/v1/cloud/extract/config", json={"enabled": True, "min_interval_seconds": 1}, headers=hdr)

    # Web API key MUST NOT authenticate /mcp (strict independent MCP token isolation)
    r_webkey_mcp = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {extract_env['api_key']}", "Content-Type": "application/json"},
        json={"jsonrpc": "2.0", "id": 0, "method": "ping"},
    )
    assert r_webkey_mcp.status_code == 401

    def _mcp_call(name: str, arguments: dict):
        r = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        )
        assert r.status_code == 200
        return r.json()["result"]

    # 1. Switch MCP to read_only -> read tools succeed, write tool blocked
    assert client.patch("/api/v1/mcp/settings", json={"mode": "read_only"}, headers=hdr).status_code == 200

    res_files = _mcp_call("tg115_list_cloud_files", {"cid": "0", "only_archives": True})
    assert res_files["isError"] is False
    assert res_files["structuredContent"]["extractable_count"] == 2

    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        res_prev = _mcp_call("tg115_preview_cloud_archive", {"pick_code": "pc_zip_ok"})
        assert res_prev["isError"] is False
        assert res_prev["structuredContent"]["file_count"] == 3

        res_blocked = _mcp_call("tg115_extract_cloud_archive", {"pick_code": "pc_zip_ok", "to_pid": "0"})
        assert res_blocked["isError"] is True
        assert "只读模式" in res_blocked["content"][0]["text"]

    # 2. Switch to full + mask_sensitive=True -> write succeeds & all sensitive paths/names/pick_codes masked
    assert client.patch(
        "/api/v1/mcp/settings",
        json={"mode": "full", "mask_sensitive": True},
        headers=hdr,
    ).status_code == 200

    res_files_m = _mcp_call("tg115_list_cloud_files", {"path": "/影视"})
    assert res_files_m["isError"] is False
    files_blob = json.dumps(res_files_m["structuredContent"], ensure_ascii=False)
    assert "/影视" not in files_blob
    assert "movie_pack.zip" not in files_blob
    assert "pc_zip_ok" not in files_blob

    ce_mod._last_extract_op_mono = 0.0
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        res_prev_m = _mcp_call("tg115_preview_cloud_archive", {"pick_code": "pc_zip_ok", "skip_push": True})
        assert res_prev_m["isError"] is False
        prev_blob = json.dumps(res_prev_m["structuredContent"], ensure_ascii=False)
        assert "Episode01.mkv" not in prev_blob
        assert "pc_zip_ok" not in prev_blob

        # Empty selection without extract_all=True MUST be rejected cleanly by MCP (zero upstream calls)
        ce_mod._last_extract_op_mono = 0.0
        res_ext_empty = _mcp_call(
            "tg115_extract_cloud_archive",
            {"pick_code": "pc_zip_ok", "to_path": "/影视", "archive_name": "SecretPrivatePack.zip"},
        )
        assert res_ext_empty["isError"] is True
        fake_p115.extract_file.assert_not_called()

        # Explicit extract_all=True succeeds and redacts all sensitive paths/names/pick_codes
        ce_mod._last_extract_op_mono = 0.0
        res_ext_m = _mcp_call(
            "tg115_extract_cloud_archive",
            {
                "pick_code": "pc_zip_ok",
                "to_path": "/影视",
                "archive_name": "SecretPrivatePack.zip",
                "extract_all": True,
            },
        )
        assert res_ext_m["isError"] is False
        ext_blob = json.dumps(res_ext_m["structuredContent"], ensure_ascii=False)
        assert "SecretPrivatePack.zip" not in ext_blob
        assert "/影视" not in ext_blob
        assert "pc_zip_ok" not in ext_blob
        _assert_no_cookie_leak(ext_blob)

        # Single-task lock still enforced via MCP
        ce_mod._last_extract_op_mono = 0.0
        res_ext_conflict = _mcp_call(
            "tg115_extract_cloud_archive",
            {"pick_code": "pc_7z_ok", "to_pid": "0", "extract_all": True},
        )
        assert res_ext_conflict["isError"] is True
        assert res_ext_conflict["structuredContent"]["error"] == "extract_in_progress"


# ── 6. Telegram Bot `/extract` Guide, Expandable Preview, Semantic Buttons & Handlers ──

def test_06_telegram_extract_flow_collapsible_preview_and_handler_safety(extract_env):
    from telegram.ext import Application, CallbackQueryHandler
    from app.core import cloud_extract_115 as ce_mod
    from app.core.tg_bot_manager import get_bot_menu
    from app.handlers import cloud_extract_handler as ceh
    from app.utils.tg_ui import BTN_DANGER, BTN_PRIMARY, BTN_SUCCESS, get_button_style, has_balanced_blockquotes

    # 1. `/extract` registered in Bot menu & handler uses explicit pattern
    assert "extract" in [c.command for c in get_bot_menu()]
    app = Application.builder().token("123456:TESTTOKEN").build()
    ceh.register_cloud_extract_handlers(app)
    cb_handlers = [h for h in app.handlers[0] if isinstance(h, CallbackQueryHandler)]
    assert len(cb_handlers) == 1
    assert cb_handlers[0].pattern is not None

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=99))
    bot.set_message_reaction = AsyncMock(return_value=True)
    bot.delete_message = AsyncMock(return_value=True)

    # 2. When cloud_extract is disabled -> sends clear onboarding guide
    upd = MagicMock(
        message=MagicMock(message_id=10, reply_text=AsyncMock()),
        effective_user=MagicMock(id=42),
        effective_chat=MagicMock(id=100),
    )
    ctx = MagicMock(bot=bot, args=[], user_data={})
    asyncio.run(ceh.extract_command(upd, ctx))
    guide_html = bot.send_message.await_args.kwargs["text"]
    assert "尚未就绪" in guide_html and "alipaymini" in guide_html

    # 3. Enable & save cookie -> `/extract` renders directory browser with short prefixed callbacks
    c_str, c_dict = ce_mod.normalize_cookie_string(SAMPLE_COOKIE_RAW)
    ce_mod._save_cookie_record(c_dict, c_str, verified_ok=True)
    extract_env["client"].put(
        "/api/v1/cloud/extract/config",
        json={"enabled": True, "min_interval_seconds": 1},
        headers=extract_env["headers"],
    )

    bot.send_message.reset_mock()
    asyncio.run(ceh.extract_command(upd, ctx))
    browser_markup = bot.send_message.await_args.kwargs["reply_markup"]
    all_cbs = [btn.callback_data for row in browser_markup.inline_keyboard for btn in row]
    assert all(cb.startswith("cext:") and len(cb.encode("utf-8")) <= 64 for cb in all_cbs)

    # 4. Clicking archive previews contents inside `<blockquote expandable>` with green confirm, blue refresh, red cancel
    fake_p115 = _make_fake_p115()
    sess = ceh._get_session(100, 42)
    zip_idx = next(i for i, it in enumerate(sess["items"]) if it["name"] == "movie_pack.zip")

    q = MagicMock(data=f"cext:arch:{zip_idx}", answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(message_id=99, chat_id=100))
    upd_cb = MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100))
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_p115):
        asyncio.run(ceh.handle_extract_callback(upd_cb, ctx))

    prev_html = q.edit_message_text.await_args.kwargs["text"]
    prev_markup = q.edit_message_text.await_args.kwargs["reply_markup"]
    assert "<blockquote expandable>" in prev_html
    assert "Episode01.mkv" in prev_html
    assert has_balanced_blockquotes(prev_html)
    assert len(prev_html) <= 4096

    btn_styles = {btn.text: get_button_style(btn) for row in prev_markup.inline_keyboard for btn in row}
    assert any(st == BTN_SUCCESS for txt, st in btn_styles.items() if "确认解压" in txt)
    assert any(st == BTN_PRIMARY for txt, st in btn_styles.items() if "刷新" in txt)
    assert any(st == BTN_DANGER for txt, st in btn_styles.items() if "取消" in txt)

    # 5. Encrypted archive prompts for password, deletes user's password message, and previews on valid secret
    fake_enc = _make_fake_p115()
    call_cnt = {"n": 0}

    def _push_side_effect(payload):
        call_cnt["n"] += 1
        if not payload.get("secret"):
            return {"state": True, "data": {"extract_status": {"unzip_status": 2}}}
        assert payload["secret"] == "my_secret_123"
        return {"state": True, "data": {"extract_status": {"unzip_status": 4, "progress": 100}}}

    fake_enc.extract_push.side_effect = _push_side_effect
    ce_mod._last_extract_op_mono = 0.0
    q.edit_message_text.reset_mock()
    with patch("app.core.cloud_extract_115._build_p115_client", return_value=fake_enc):
        asyncio.run(ceh.handle_extract_callback(upd_cb, ctx))
        assert ctx.user_data.get("cext_await_pwd") is True
        assert "解压密码" in q.edit_message_text.await_args.kwargs["text"]

        ce_mod._last_extract_op_mono = 0.0
        bot.send_message.reset_mock()
        pwd_msg = MagicMock(message_id=777, text="my_secret_123")
        upd_pwd = MagicMock(message=pwd_msg, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100))
        asyncio.run(ceh.handle_extract_password_message(upd_pwd, ctx))

    assert not ctx.user_data.get("cext_await_pwd")
    bot.delete_message.assert_any_await(chat_id=100, message_id=777)
    assert "<blockquote expandable>" in bot.send_message.await_args.kwargs["text"]
    assert all("my_secret_123" not in ln for ln in extract_env["logger"].lines)


# ── 7. P2 Route Fix: Direct `GET /?theme_preview=<id>` Assets Without Preview Cookie (No CSRF Regression) ──

def test_07_p2_direct_theme_preview_assets_no_403_and_no_csrf_regression(extract_env):
    from fastapi.testclient import TestClient
    from app.web import themes as themes_mod
    from app.web.app import create_web_app

    with tempfile.TemporaryDirectory() as tdir:
        for tid, marker in (("obsidian-prism", "OBSIDIAN"), ("emerald-command", "EMERALD")):
            d = os.path.join(tdir, tid)
            os.makedirs(os.path.join(d, "assets"), exist_ok=True)
            with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as f:
                f.write(
                    f'<html><head><script src="/assets/{tid}-aabbccdd.js"></script>'
                    f'<link rel="stylesheet" href="/assets/{tid}-11223344.css"></head>'
                    f'<body>{marker}</body></html>'
                )
            with open(os.path.join(d, "assets", f"{tid}-aabbccdd.js"), "w", encoding="utf-8") as f:
                f.write(f"console.log('{tid}');")
            with open(os.path.join(d, "assets", f"{tid}-11223344.css"), "w", encoding="utf-8") as f:
                f.write("body{color:green;}")
            with open(os.path.join(d, "theme.json"), "w", encoding="utf-8") as f:
                json.dump({"id": tid, "name": tid, "title": tid}, f)

        old_dir = themes_mod.OFFICIAL_THEMES_DIR
        themes_mod.OFFICIAL_THEMES_DIR = tdir
        try:
            app = create_web_app()
            anon_client = TestClient(app)
            auth_client = TestClient(app)

            # 1. Anonymous user still blocked (403) on non-active theme JS/CSS
            assert anon_client.get("/__themes/emerald-command/assets/emerald-command-aabbccdd.js").status_code == 403
            assert anon_client.get("/__themes/emerald-command/assets/emerald-command-11223344.css").status_code == 403

            # 2. Logged-in browser opens `GET /?theme_preview=emerald-command` directly (WITHOUT preview cookie)
            r_login = auth_client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "extract_test_pass_123"},
            )
            assert r_login.status_code == 200

            r_prev = auth_client.get("/?theme_preview=emerald-command")
            assert r_prev.status_code == 200
            assert "EMERALD" in r_prev.text
            # CSRF guard preserved: GET MUST NOT write tg115_theme_override cookie
            assert "tg115_theme_override" not in (r_prev.headers.get("set-cookie") or "")
            assert "tg115_theme_override" not in auth_client.cookies

            # 3. Subsequent JS/CSS subresource requests succeed (200) with private Cache-Control (no 403!)
            r_js = auth_client.get(
                "/__themes/emerald-command/assets/emerald-command-aabbccdd.js",
                headers={"Sec-Fetch-Site": "same-origin"},
            )
            assert r_js.status_code == 200
            assert "emerald-command" in r_js.text
            assert "private" in (r_js.headers.get("cache-control") or "").lower()

            r_css = auth_client.get(
                "/__themes/emerald-command/assets/emerald-command-11223344.css",
                headers={"Sec-Fetch-Site": "same-origin"},
            )
            assert r_css.status_code == 200

            # 4. Cross-site subresource request & forbidden metadata/HTML files remain strictly 403
            assert auth_client.get(
                "/__themes/emerald-command/assets/emerald-command-aabbccdd.js",
                headers={"Sec-Fetch-Site": "cross-site"},
            ).status_code == 403
            assert auth_client.get("/__themes/emerald-command/index.html").status_code == 403
            assert auth_client.get("/__themes/emerald-command/theme.json").status_code == 403
        finally:
            themes_mod.OFFICIAL_THEMES_DIR = old_dir
