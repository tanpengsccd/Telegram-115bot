# -*- coding: utf-8 -*-
"""Tests for zero-config boot, setup wizard, versioned atomic config.yaml store, v1->v2 migration, clean config/ dir, and export/import."""

import os
import shutil
import sqlite3
import sys
from unittest.mock import MagicMock, patch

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


def _make_isolated_data_dir(name: str):
    base = os.path.join(ROOT_DIR, "tmp", name)
    if os.path.exists(base):
        shutil.rmtree(base)
    cfg_dir = os.path.join(base, "config")
    tmp_dir = os.path.join(base, "tmp")
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(tmp_dir, exist_ok=True)
    return base, cfg_dir, tmp_dir


def test_zero_config_setup_wizard_and_full_visual_config():
    from fastapi.testclient import TestClient
    from app.core.config_store import CONFIG_VERSION, DB_SCHEMA_VERSION, load_config_from_disk, is_system_initialized
    from app.core.open_115 import OpenAPI_115
    from app.utils.sqlitelib import SqlLiteLib, get_db_user_version
    from app.web.app import create_web_app

    base, cfg_dir, tmp_dir = _make_isolated_data_dir("_test_cfg_v2_suite")
    old = (init.CONFIG, init.TEMP, init.CONFIG_FILE, init.DB_FILE, init.TOKEN_FILE, init.LOG_FILE, init.bot_config, init.openapi_115)
    try:
        init.CONFIG = cfg_dir
        init.TEMP = tmp_dir
        init.CONFIG_FILE = os.path.join(cfg_dir, "config.yaml")
        init.DB_FILE = os.path.join(cfg_dir, "db.db")
        init.TOKEN_FILE = os.path.join(cfg_dir, "115_tokens.json")
        init.LOG_FILE = os.path.join(tmp_dir, "115bot.log")
        init.logger = _DummyLogger()
        init.openapi_115 = None

        # 1. Zero-config boot: no config.yaml exists yet -> loads clean v2 defaults, NOT initialized
        cfg = load_config_from_disk()
        assert cfg["config_version"] == CONFIG_VERSION
        assert is_system_initialized() is False
        assert not os.path.exists(init.CONFIG_FILE)

        # Initialize DB and verify DELETE journal_mode & user_version == DB_SCHEMA_VERSION
        init.init_db()
        assert get_db_user_version() == DB_SCHEMA_VERSION
        with SqlLiteLib() as sqlite:
            jm = sqlite.query_one("PRAGMA journal_mode")
            assert str(jm).lower() == "delete"
        assert not os.path.exists(init.DB_FILE + "-wal")
        assert not os.path.exists(init.DB_FILE + "-shm")

        # Atomic token write leaves no temp files and enforces 0o600
        OpenAPI_115.save_token_to_file("acc_1", "ref_1", init.TOKEN_FILE)
        assert os.path.exists(init.TOKEN_FILE)
        if os.name == "posix":
            assert (os.stat(init.TOKEN_FILE).st_mode & 0o777) == 0o600
        assert not any(f.endswith(".tmp") or ".tmp." in f for f in os.listdir(cfg_dir))

        client = TestClient(create_web_app())

        # 2. Setup status reports uninitialized
        r_st = client.get("/api/v1/setup/status")
        assert r_st.status_code == 200
        assert r_st.json()["initialized"] is False
        assert r_st.json()["config_version"] == CONFIG_VERSION
        assert r_st.json()["db_schema_version"] == DB_SCHEMA_VERSION

        # 3. Setup QR start works before initialization when app_id_115 is passed
        fake_qr_resp = MagicMock(status_code=200)
        fake_qr_resp.json.return_value = {
            "data": {"uid": "u1", "time": 1700000000, "sign": "s1", "qrcode": "https://115.com/qr/test"}
        }
        fake_poll_resp = MagicMock(status_code=200)
        fake_poll_resp.json.return_value = {"state": 0}
        with patch("app.web.qr_auth.requests.post", return_value=fake_qr_resp), \
             patch("app.web.qr_auth.requests.get", return_value=fake_poll_resp):
            r_qr = client.post("/api/v1/setup/qr/start", json={"app_id_115": "100199999"})
            assert r_qr.status_code == 200
            assert r_qr.json()["qr_data_url"].startswith("data:image/png;base64,")

        # 4. Complete Setup Wizard -> creates config/config.yaml atomically, auto-logs in, syncs TG Bot
        with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "running", "running": True}) as mock_tg_sync:
            r_done = client.post(
                "/api/v1/setup/complete",
                json={
                    "username": "myadmin",
                    "password": "wizard_password_99",
                    "app_id_115": "100199999",
                    "tg_enabled": True,
                    "bot_token": "123456:FAKE_TOKEN_VALUE",
                    "allowed_users": "1001, 1002",
                    "default_save_path": "/115/Default",
                },
            )
            assert r_done.status_code == 200
            mock_tg_sync.assert_called_once()

        assert os.path.exists(init.CONFIG_FILE)
        assert is_system_initialized() is True
        assert client.get("/api/v1/auth/me").json()["username"] == "myadmin"

        # Second setup attempt must be rejected with 409 Conflict
        assert client.post("/api/v1/setup/complete", json={"username": "x", "password": "password123"}).status_code == 409

        # Verify on-disk config.yaml has version metadata & hashed password (no plaintext password!)
        disk_cfg = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        assert disk_cfg["config_version"] == CONFIG_VERSION
        assert disk_cfg["db_schema_version"] == DB_SCHEMA_VERSION
        assert disk_cfg["allowed_user"] == [1001, 1002]
        assert disk_cfg["web"]["password"] == ""
        assert disk_cfg["web"]["password_hash"].startswith("pbkdf2_sha256$")
        assert disk_cfg["web"]["api_key"].startswith("t115_")
        assert disk_cfg["default_save_path"] == "/115/Default"

        # 5. Full visual config GET & PUT -> atomically persists to config/config.yaml & hot-syncs TG
        r_cfg = client.get("/api/v1/config")
        assert r_cfg.status_code == 200
        assert r_cfg.json()["app_id_115"] == "100199999"
        assert "password_hash" not in r_cfg.json()["web"]

        with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}) as mock_sync2:
            r_put = client.put(
                "/api/v1/config",
                json={
                    "tg_enabled": False,
                    "auto_retry_enabled": True,
                    "retry_max_wait_hours": 96,
                    "clean_policy": {"switch": "off", "less_than": "200M"},
                    "category_folder": [
                        {
                            "name": "dramas",
                            "display_name": "剧集",
                            "path_map": [{"name": "美剧", "path": "/115/TV/US"}],
                        }
                    ],
                },
            )
            assert r_put.status_code == 200
            assert r_put.json()["auto_retry_enabled"] is True
            assert r_put.json()["retry_max_wait_hours"] == 96
            assert "自动重试使用说明" in (r_put.json().get("auto_retry_guide_html") or "")
            mock_sync2.assert_called_once()

        disk_cfg2 = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        assert disk_cfg2["tg_enabled"] is False
        assert disk_cfg2["auto_retry_enabled"] is True
        assert disk_cfg2["retry_max_wait_hours"] == 96
        assert disk_cfg2["category_folder"][0]["path_map"][0]["path"] == "/115/TV/US"

        # 6. Export versioned config.yaml: strips plaintext secrets by default while preserving non-sensitive settings,
        #    and re-importing the redacted export preserves live online credentials!
        orig_bot_token = disk_cfg2["bot_token"]
        orig_api_key = disk_cfg2["web"]["api_key"]
        orig_pwd_hash = disk_cfg2["web"]["password_hash"]
        orig_sess_secret = disk_cfg2["web"]["session_secret"]
        orig_mcp_token = disk_cfg2["mcp"]["token"]

        r_exp = client.get("/api/v1/config/export")
        assert r_exp.status_code == 200
        exported = yaml.safe_load(r_exp.text)
        assert exported["config_version"] == CONFIG_VERSION
        assert exported["db_schema_version"] == DB_SCHEMA_VERSION
        # Non-sensitive fields preserved intact
        assert exported["tg_enabled"] is False
        assert exported["auto_retry_enabled"] is True
        assert exported["retry_max_wait_hours"] == 96
        assert exported["default_save_path"] == "/115/Default"
        assert exported["category_folder"][0]["path_map"][0]["path"] == "/115/TV/US"
        assert exported["web"]["username"] == "myadmin"
        # Plaintext secrets stripped from default export
        assert "bot_token" not in exported
        assert "api_key" not in (exported.get("web") or {})
        assert "password_hash" not in (exported.get("web") or {})
        assert "session_secret" not in (exported.get("web") or {})
        assert "token" not in (exported.get("mcp") or {})
        for secret_val in (orig_bot_token, orig_api_key, orig_pwd_hash, orig_sess_secret, orig_mcp_token):
            if secret_val:
                assert secret_val not in r_exp.text

        # Re-importing the redacted export updates non-sensitive fields while preserving online credentials
        reimport_doc = dict(exported)
        reimport_doc["retry_max_wait_hours"] = 48
        reimport_yaml = yaml.safe_dump(reimport_doc, allow_unicode=True)
        csrf_hdr = {"X-Requested-With": "XMLHttpRequest"}
        with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
            r_reimp = client.post(
                "/api/v1/config/import",
                files={"file": ("redacted_export.yaml", reimport_yaml.encode("utf-8"), "application/x-yaml")},
                headers=csrf_hdr,
            )
            assert r_reimp.status_code == 200
        disk_after_reimp = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        assert disk_after_reimp["retry_max_wait_hours"] == 48
        assert disk_after_reimp["bot_token"] == orig_bot_token
        assert disk_after_reimp["web"]["api_key"] == orig_api_key
        assert disk_after_reimp["web"]["password_hash"] == orig_pwd_hash
        assert disk_after_reimp["web"]["session_secret"] == orig_sess_secret
        assert disk_after_reimp["mcp"]["token"] == orig_mcp_token

        # 7. Import legacy v1 config.yaml (with old bote_name typo) -> auto-migrates to v2 & backs up old file inside CONFIG dir (0o600)
        legacy_v1_yaml = yaml.safe_dump(
            {
                "log_level": "debug",
                "bot_token": "999999:NEW_IMPORTED_TOKEN",
                "allowed_user": 7777,
                "bote_name": "@legacy_bot",
                "115_app_id": "100188888",
                "auto_retry_enabled": False,
                "web": {
                    "username": "restored_user",
                    "password": "restored_password_123",
                    "api_key": "t115_restored_key_9999",
                },
            },
            allow_unicode=True,
        )
        with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "running", "running": True}):
            r_imp = client.post(
                "/api/v1/config/import",
                files={"file": ("config.yaml", legacy_v1_yaml.encode("utf-8"), "application/x-yaml")},
                headers=csrf_hdr,
            )
            assert r_imp.status_code == 200
            assert r_imp.json()["config_version"] == CONFIG_VERSION

        # Backup MUST be written inside CONFIG dir with 0o600 permissions, NEVER inside TEMP (/tmp)!
        bak_path = os.path.join(cfg_dir, "config.yaml.bak")
        assert os.path.exists(bak_path)
        assert not os.path.exists(os.path.join(tmp_dir, "config.yaml.bak"))
        if os.name == "posix":
            assert (os.stat(bak_path).st_mode & 0o777) == 0o600
            assert (os.stat(init.CONFIG_FILE).st_mode & 0o777) == 0o600
        # config/ dir must NOT contain runtime log files
        cfg_files = set(os.listdir(cfg_dir))
        assert "115bot.log" not in cfg_files

        disk_cfg3 = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        assert disk_cfg3["config_version"] == CONFIG_VERSION
        assert disk_cfg3["bot_name"] == "@legacy_bot"
        assert "bote_name" not in disk_cfg3
        assert disk_cfg3["allowed_user"] == [7777]
        assert disk_cfg3["web"]["username"] == "restored_user"
        assert disk_cfg3["web"]["api_key"] == "t115_restored_key_9999"

        # Verify restored API key works immediately
        assert client.get("/api/v1/auth/me", headers={"X-API-Key": "t115_restored_key_9999"}).status_code == 200

        # 8. Reject future config_version (v99) and invalid YAML cleanly
        future_yaml = "config_version: 99\nlog_level: info\n"
        r_future = client.post(
            "/api/v1/config/import",
            files={"file": ("future.yaml", future_yaml.encode("utf-8"), "application/x-yaml")},
            headers=csrf_hdr,
        )
        assert r_future.status_code == 400
        assert "高于当前程序" in r_future.json()["detail"]

        r_bad = client.post(
            "/api/v1/config/import",
            files={"file": ("bad.yaml", b"just_a_string_not_a_dict", "application/x-yaml")},
            headers=csrf_hdr,
        )
        assert r_bad.status_code == 400

        # 9. Verify Logger writes to tmp/115bot.log (outside config/)
        from app.utils.logger import Logger
        import logging
        # Clear handlers on root logger to test cleanly
        root_lg = logging.getLogger()
        orig_handlers = list(root_lg.handlers)
        root_lg.handlers.clear()
        try:
            lg = Logger(level=logging.INFO)
            lg.info("isolated_log_test_line")
            assert os.path.exists(init.LOG_FILE)
            assert not os.path.exists(os.path.join(cfg_dir, "115bot.log"))
            with open(init.LOG_FILE, "r", encoding="utf-8") as lf:
                assert "isolated_log_test_line" in lf.read()
        finally:
            for h in list(root_lg.handlers):
                try:
                    h.close()
                except Exception:
                    pass
            root_lg.handlers[:] = orig_handlers
    finally:
        (
            init.CONFIG,
            init.TEMP,
            init.CONFIG_FILE,
            init.DB_FILE,
            init.TOKEN_FILE,
            init.LOG_FILE,
            init.bot_config,
            init.openapi_115,
        ) = old
        if os.path.exists(base):
            shutil.rmtree(base)


if __name__ == "__main__":
    test_zero_config_setup_wizard_and_full_visual_config()
    print("All zero-config setup wizard, versioned atomic config.yaml, and clean-dir tests passed!")
