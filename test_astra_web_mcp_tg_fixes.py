# -*- coding: utf-8 -*-
"""
Regression test suite for Domain 2 (Web / MCP / Telegram) and assigned Domain 1/3 security & robustness fixes.

Covers every fixed P0, P1, and targeted P2 item:
- P0-01 (D2/D1): /sync error abort, empty-list wipe guard, non-.strm preservation, rollback backup, dir lock
- P0-02 (D1) / P1-08 (D2): av_download_handler rename guard & download_batch verified-ownership auto_clean
- P0-03 (D1) / P1-21 (D1): redacted default config export, secret preservation on import, 115 token isolation
- P0-05 (D1): 0o600 bootstrap password file (no stderr/log plaintext) & auto-delete after login/password change
- P0-06 (D1) / P1-10 (D1): strict dry-run import validation & mandatory atomic backup precondition
- P1-01 (D2) / P2-04 (D2): auth YAML write failure propagation (no fake success) & UTF-8 compare_digest
- P1-02 (D2): fresh default MCP read_only + independent MCP token (no fallback to web.api_key)
- P1-03 (D2) / P1-01,P3-01 (D3): strict bool parsing, invalid mcp.mode 422, omit-preserve blocks, merge_window=0
- P1-04 (D2): fail-closed protected cloud dir resolution & metadata validation inside _cloud_file_ops_lock
- P1-05 (D2) / P1-01 (D1): overwrite=True backup-rename -> swap -> auto-rollback -> retain partial on RateLimitAPIError
- P1-06 (D2): qr_auth session version & lock re-check discards late responses after cancel/replace
- P1-07 (D2): cloud_extract cookie clear + dry_run=True has zero side effects
- P1-09 (D2): video_handler strict message_id / file_id / file_unique_id matching
- P1-10 (D2): download_confirm atomic claim before any await prevents double executor.submit()
- P1-11 (D2) / P0-04 (D1): TG log export streams via iter_redacted_log_chunks() with Bot Token redaction
- P1-08 (D1) / P2-08 (D2): batch mkdir fallback updates group target path & folder_strategy='none'
- P1-08 (D3): Web /api/v1/cloud/extract/start empty selection without extract_all=True returns 422
- P2-06, P2-11, P2-14/15 (D2) / P2-07 (D1) / P2-06 (D3): MCP masking, theme rollback backup, PTB filter, restart, SSE 200
"""

import asyncio
import copy
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

from fastapi.testclient import TestClient
import pytest
import yaml

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for _p in (ROOT_DIR, APP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import init


class _RecordingLogger:
    def __init__(self):
        self.records = []

    def debug(self, msg, *args, **kwargs):
        self.records.append(("DEBUG", str(msg)))

    def info(self, msg, *args, **kwargs):
        self.records.append(("INFO", str(msg)))

    def warn(self, msg, *args, **kwargs):
        self.records.append(("WARN", str(msg)))

    def warning(self, msg, *args, **kwargs):
        self.records.append(("WARN", str(msg)))

    def error(self, msg, *args, **kwargs):
        self.records.append(("ERROR", str(msg)))


@pytest.fixture()
def isolated_env(tmp_path):
    """Fully isolated config/db/temp/token workspace restoring global init state on teardown."""
    from app.core import batch_task_manager, config_store
    from app.handlers import cloud_extract_handler, menu_state
    from app.utils import bot_settings, operation_log
    from app.web import auth, mcp, qr_auth, services

    saved = {
        "CONFIG": getattr(init, "CONFIG", "config"),
        "CONFIG_FILE": getattr(init, "CONFIG_FILE", "config/config.yaml"),
        "DB_FILE": getattr(init, "DB_FILE", "config/db.db"),
        "TOKEN_FILE": getattr(init, "TOKEN_FILE", "config/115_tokens.json"),
        "TEMP": getattr(init, "TEMP", "tmp"),
        "LOG_FILE": getattr(init, "LOG_FILE", "tmp/115bot.log"),
        "bot_config": copy.deepcopy(getattr(init, "bot_config", {})),
        "bot_session": copy.deepcopy(getattr(init, "bot_session", {})),
        "openapi_115": getattr(init, "openapi_115", None),
        "tg_user_client": getattr(init, "tg_user_client", None),
        "logger": getattr(init, "logger", None),
    }

    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    init.CONFIG = str(cfg_dir)
    init.CONFIG_FILE = str(cfg_dir / "config.yaml")
    init.DB_FILE = str(cfg_dir / "db.db")
    init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
    init.TEMP = str(tmp_dir)
    init.LOG_FILE = str(tmp_dir / "115bot.log")
    init.logger = _RecordingLogger()
    init.bot_config = config_store.build_default_config()
    init.bot_session = {}
    init.openapi_115 = None
    init.tg_user_client = None

    init.init_db()
    auth.reset_auth_rate_limiter()
    mcp.reset_mcp_auth_rate_limiter()
    qr_auth.reset_qr_sessions()
    menu_state.reset_panel_states()
    cloud_extract_handler.reset_extract_tg_sessions()

    try:
        yield {
            "tmp_path": tmp_path,
            "cfg_dir": cfg_dir,
            "tmp_dir": tmp_dir,
            "cfg_file": cfg_dir / "config.yaml",
            "db_file": cfg_dir / "db.db",
            "token_file": cfg_dir / "115_tokens.json",
            "log_file": tmp_dir / "115bot.log",
        }
    finally:
        auth.reset_auth_rate_limiter()
        mcp.reset_mcp_auth_rate_limiter()
        qr_auth.reset_qr_sessions()
        menu_state.reset_panel_states()
        cloud_extract_handler.reset_extract_tg_sessions()
        services.invalidate_status_cache()
        services.invalidate_cloud_tasks_cache()
        for k, v in saved.items():
            setattr(init, k, v)


def _bootstrap_web_client(env):
    """Complete initial setup via service and return (TestClient, web_api_key, mcp_token, headers)."""
    from app.web.app import create_web_app
    from app.web.services import complete_initial_setup_payload

    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "stopped", "running": False}):
        res = complete_initial_setup_payload(
            username="admin",
            password="StrongPassword123!",
            app_id_115="100199999",
            tg_enabled=False,
            default_save_path="/Movies/Default",
        )
    app = create_web_app()
    client = TestClient(app)
    api_key = res["api_key"]
    mcp_token = res["mcp_token"]
    headers = {"X-API-Key": api_key}
    return client, api_key, mcp_token, headers


# =============================================================================
# 1. D2 P0-01 / D1 P0-01: /sync protection, non-.strm preservation & lock
# =============================================================================

def test_01_p0_sync_handler_errors_empty_guard_non_strm_preserve_and_lock(isolated_env):
    from app.core import open_115_files
    from app.handlers import sync_handler

    base_dir = isolated_env["tmp_path"]
    strm_root = base_dir / "strm"
    mount_root = base_dir / "mount"
    target_dir = strm_root / "Movies" / "Foreign"
    (target_dir / "subs").mkdir(parents=True, exist_ok=True)
    old_strm = target_dir / "old_movie.strm"
    old_strm.write_text("/mount/old_movie.mp4", encoding="utf-8")
    keep_nfo = target_dir / "movie.nfo"
    keep_nfo.write_text("<movie>keep</movie>", encoding="utf-8")
    keep_sub = target_dir / "subs" / "cn.ass"
    keep_sub.write_text("Dialogue: keep", encoding="utf-8")

    init.bot_config = {
        "allowed_user": [42],
        "mount_root": str(mount_root),
        "strm_root": str(strm_root),
        "category_folder": [
            {"name": "movies", "display_name": "电影", "path_map": [{"name": "外语", "path": "/Movies/Foreign"}]}
        ],
    }

    fake_115 = MagicMock()
    init.openapi_115 = fake_115

    # 1a. SyncDirFetchError or generic Exception -> abort without touching local directory
    fetch_err_cls = getattr(open_115_files, "SyncDirFetchError", RuntimeError)
    for err in (fetch_err_cls("page 2 failed"), RuntimeError("upstream timeout")):
        fake_115.get_sync_dir.side_effect = err
        q = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(
            sync_handler.select_sub_category_sync(
                MagicMock(callback_query=q, effective_user=MagicMock(id=42)),
                MagicMock(user_data={}),
            )
        )
        assert old_strm.exists() and keep_nfo.exists() and keep_sub.exists()
        assert "本地 strm 未受影响" in q.edit_message_text.await_args.kwargs["text"]

    # 1b. None returned -> abort without touching local directory
    fake_115.get_sync_dir.side_effect = None
    fake_115.get_sync_dir.return_value = None
    q_none = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(
        sync_handler.select_sub_category_sync(
            MagicMock(callback_query=q_none, effective_user=MagicMock(id=42)),
            MagicMock(user_data={}),
        )
    )
    assert old_strm.exists() and keep_nfo.exists() and keep_sub.exists()

    # 1c. Empty list [] when local dir is non-empty -> refuse wipe and abort
    fake_115.get_sync_dir.return_value = []
    q_empty = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(
        sync_handler.select_sub_category_sync(
            MagicMock(callback_query=q_empty, effective_user=MagicMock(id=42)),
            MagicMock(user_data={}),
        )
    )
    assert old_strm.exists() and keep_nfo.exists() and keep_sub.exists()
    assert "空视频列表" in q_empty.edit_message_text.await_args.kwargs["text"]

    # 1d. Directory-tree lock rejects rapid double-click concurrent sync
    from app.handlers.download_helpers import STRM_TREE_LOCK_MANAGER

    lock_tok = STRM_TREE_LOCK_MANAGER.acquire(target_dir, blocking=False)
    assert lock_tok is not None
    try:
        q_busy = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(
            sync_handler.select_sub_category_sync(
                MagicMock(callback_query=q_busy, effective_user=MagicMock(id=42)),
                MagicMock(user_data={}),
            )
        )
        assert "正在同步或写入中" in q_busy.edit_message_text.await_args.kwargs["text"]
    finally:
        STRM_TREE_LOCK_MANAGER.release(lock_tok)

    # 1e. Swap failure auto-restores original directory from backup
    real_rename = os.rename
    rename_calls = {"n": 0}

    def _fail_second_rename(src, dst):
        rename_calls["n"] += 1
        if rename_calls["n"] == 2:
            raise OSError("simulated swap failure")
        return real_rename(src, dst)

    with patch("app.handlers.sync_handler.os.rename", side_effect=_fail_second_rename):
        with pytest.raises(OSError):
            sync_handler._stage_and_swap_strm_files(
                strm_root.resolve(),
                mount_root.resolve(),
                target_dir.resolve(),
                Path("Movies/Foreign"),
                ["Sub/NewMovie.mkv"],
            )
    assert old_strm.exists() and keep_nfo.exists() and keep_sub.exists()

    # 1f. Normal sync replaces .strm, PRESERVES all non-.strm files, and retains manifest-tracked rollback backup
    fake_115.get_sync_dir.return_value = ["Sub/NewMovie.mkv"]
    q_ok = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(
        sync_handler.select_sub_category_sync(
            MagicMock(callback_query=q_ok, effective_user=MagicMock(id=42)),
            MagicMock(user_data={}),
        )
    )
    assert (target_dir / "Sub" / "NewMovie.strm").exists()
    assert not old_strm.exists()
    assert keep_nfo.exists() and keep_nfo.read_text(encoding="utf-8") == "<movie>keep</movie>"
    assert keep_sub.exists() and keep_sub.read_text(encoding="utf-8") == "Dialogue: keep"
    backup_area = strm_root / ".tg115_sync_backups"
    manifest = json.loads((backup_area / "manifest.json").read_text(encoding="utf-8"))
    rec_list = manifest["backups"][str(target_dir.resolve())]
    assert len(rec_list) == 1
    assert (Path(rec_list[0]["backup_path"]) / "old_movie.strm").exists()


# =============================================================================
# 2. D1 P0-02 + D2 P1-08: av_download_handler & download_batch auto_clean guards
# =============================================================================

def test_02_p0_av_and_batch_auto_clean_ownership_and_rename_guard(isolated_env):
    from app.handlers import av_download_handler, download_batch

    # 2a. AV handler: rename() returns False -> MUST skip auto_clean()
    m_av1 = "magnet:?xt=urn:btih:" + "a" * 40
    fake_av = MagicMock()
    fake_av.get_file_info.side_effect = lambda p: (
        {"file_id": "cid_av_root"}
        if p == "/AV"
        else (
            {"file_id": "cid_new_raw", "parent_id": "cid_av_root"}
            if p == "/AV/raw_name"
            else {"file_id": "cid_existing_old", "parent_id": "cid_av_root"}
        )
    )
    fake_av.get_file_list.return_value = [{"fid": "cid_existing_old", "fn": "OTHER-001", "fc": "0"}]
    fake_av.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_av_root",
        "results": [{"url": m_av1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_av_root"}],
    }
    fake_av.check_offline_download_success.return_value = (True, "raw_name")
    fake_av.rename.return_value = False
    av1_calls = {"n": 0}

    def _av1_tasks(urls, **kw):
        av1_calls["n"] += 1
        if av1_calls["n"] == 1:
            return []
        return [{"url": m_av1, "status": 2, "percentDone": 100, "info_hash": "a" * 40, "file_id": "cid_new_raw", "wp_path_id": "cid_av_root"}]

    fake_av.get_offline_tasks_for_links.side_effect = _av1_tasks
    init.openapi_115 = fake_av

    queued = []
    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "TestTitle")), \
         patch("app.utils.message_queue.add_task_to_queue", side_effect=lambda *a, **kw: queued.append((a, kw))):
        av_download_handler.download_task(
            [{"title": "t", "magnet": m_av1}],
            "SSIS-001",
            "/AV",
            42,
        )
    fake_av.auto_clean.assert_not_called()
    assert queued and "重命名失败" in queued[0][0][2]

    # 2b. AV handler: rename succeeds & target_fid confirmed new -> auto_clean invoked with verified params
    m_av2 = "magnet:?xt=urn:btih:" + "b" * 40
    fake_av2 = MagicMock()
    fake_av2.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_new": {"file_id": "cid_fresh_99", "parent_id": "cid_av_root"},
        "/AV/SSIS-002": {"file_id": "cid_fresh_99", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av2.get_file_list.return_value = [{"fid": "cid_old_1", "fn": "OLD-001", "fc": "0"}]
    fake_av2.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_av_root",
        "results": [{"url": m_av2, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_av_root"}],
    }
    fake_av2.check_offline_download_success.return_value = (True, "raw_new")
    fake_av2.rename.return_value = True
    av2_calls = {"n": 0}

    def _av2_tasks(urls, **kw):
        av2_calls["n"] += 1
        if av2_calls["n"] == 1:
            return []
        return [{"url": m_av2, "status": 2, "percentDone": 100, "info_hash": "b" * 40, "file_id": "cid_fresh_99", "wp_path_id": "cid_av_root"}]

    fake_av2.get_offline_tasks_for_links.side_effect = _av2_tasks
    init.openapi_115 = fake_av2

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "OK")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task(
            [{"title": "t", "magnet": m_av2}],
            "SSIS-002",
            "/AV",
            42,
        )
    fake_av2.auto_clean.assert_called_once()
    assert fake_av2.auto_clean.call_args.kwargs["expected_parent_cid"] == "cid_av_root"
    assert fake_av2.auto_clean.call_args.kwargs["verified_new_file_ids"] == ["cid_fresh_99"]

    # 2c. download_batch: shared dir where target name already existed or unmatched fallback -> skip batch_auto_clean
    fake_batch = MagicMock()
    fake_batch.get_file_info.return_value = {"file_id": "cid_shared"}
    fake_batch.get_file_list.side_effect = [
        # before download: SameName already exists!
        [{"fid": "fid_old_dir", "fn": "SameName", "fc": "0"}],
        # after download: fallback unmatched file
        [{"fid": "fid_old_dir", "fn": "SameName", "fc": "0"}, {"fid": "fid_mystery", "fn": "MysteryItem", "fc": "0"}],
    ]
    fake_batch.offline_download_specify_path_batch.return_value = True
    # Return empty list so task falls back to directory scan (new_files.pop(0) ambiguous fallback)
    fake_batch.get_offline_tasks_for_links.return_value = []
    init.openapi_115 = fake_batch
    init.bot_config["create_strm"] = False

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.poll_scheduler.INITIAL_WAIT_SECONDS", 0), \
         patch("app.handlers.download_batch.POLL_MISSING_GRACE_ROUNDS", 0), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": "magnet:?xt=urn:btih:" + "c" * 40}],
            "/Shared",
            42,
            "",
            notify_tg=False,
        )
    fake_batch.batch_auto_clean.assert_not_called()

    # 2d. download_batch: shared dir with verified new file_id & wp_path_id from cloud task -> passes verified_new_file_ids
    fake_batch_ok = MagicMock()
    fake_batch_ok.get_file_info.return_value = {"file_id": "cid_shared"}
    fake_batch_ok.get_file_list.return_value = [{"fid": "fid_old_dir", "fn": "OldMovie", "fc": "0"}]
    m_url = "magnet:?xt=urn:btih:" + "d" * 40
    fake_batch_ok.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_shared",
        "results": [{"url": m_url, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_shared"}],
    }
    b_calls = {"n": 0}

    def _b_ok_tasks(urls, **kw):
        b_calls["n"] += 1
        if b_calls["n"] == 1:
            return []
        return [
            {
                "url": m_url,
                "info_hash": "d" * 40,
                "name": "BrandNewMovie",
                "status": 2,
                "percentDone": 100,
                "file_id": "fid_brand_new_888",
                "wp_path_id": "cid_shared",
            }
        ]

    fake_batch_ok.get_offline_tasks_for_links.side_effect = _b_ok_tasks
    init.openapi_115 = fake_batch_ok

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.poll_scheduler.INITIAL_WAIT_SECONDS", 0), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m_url}],
            "/Shared",
            42,
            "",
            notify_tg=False,
        )
    fake_batch_ok.batch_auto_clean.assert_called_once()
    assert fake_batch_ok.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "cid_shared"
    assert fake_batch_ok.batch_auto_clean.call_args.kwargs["expected_parent_cid"] == "cid_shared"
    assert fake_batch_ok.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["fid_brand_new_888"]


# =============================================================================
# 3. D1 P0-03 + D1 P1-21: Redacted config export & secret-preserving import
# =============================================================================

def test_03_p0_config_export_strips_all_secrets_and_import_preserves_and_protects_115_tokens(isolated_env):
    from app.core import config_store
    from app.web import services

    client, api_key, mcp_token, headers = _bootstrap_web_client(isolated_env)

    # Populate all secret fields in config + rotated live 115 client & token file
    live_client = MagicMock()
    live_client.access_token = "LIVE_ROTATED_ACCESS_TOKEN_999"
    live_client.refresh_token = "LIVE_ROTATED_REFRESH_TOKEN_999"
    init.openapi_115 = live_client
    isolated_env["token_file"].write_text(
        json.dumps({"access_token": "LIVE_ROTATED_ACCESS_TOKEN_999", "refresh_token": "LIVE_ROTATED_REFRESH_TOKEN_999"}),
        encoding="utf-8",
    )

    def _seed_secrets(cfg):
        cfg["bot_token"] = "123456789:SUPER_SECRET_BOT_TOKEN_ABCDEFGH"
        cfg["tg_api_hash"] = "secret_tg_api_hash_value_12345"
        cfg["api_key"] = "emby_secret_key_value"
        cfg["access_token"] = "STALE_YAML_ACC_111"
        cfg["refresh_token"] = "STALE_YAML_REF_111"
        cfg["expires_at"] = 1999999999
        cfg["p115"] = {"access_token": "P115_SECRET_ACC", "cookie": "UID=1_A1_1; SEID=secretseid"}
        cfg["tg_proxy"] = "http://proxyuser:proxypass@192.0.2.50:8080"
        cfg["cloud_extract"]["cookie"] = "UID=999_A1_999; SEID=leaked_cookie_val"

    config_store.update_config_fields(_seed_secrets)
    orig_pwd_hash = init.bot_config["web"]["password_hash"]
    orig_sess_secret = init.bot_config["web"]["session_secret"]

    # 3a. Default export MUST NOT leak ANY plaintext credential
    r_exp = client.get("/api/v1/config/export", headers=headers)
    assert r_exp.status_code == 200
    exp_text = r_exp.text
    for secret_val in (
        "SUPER_SECRET_BOT_TOKEN_ABCDEFGH",
        "secret_tg_api_hash_value_12345",
        "emby_secret_key_value",
        "STALE_YAML_ACC_111",
        "STALE_YAML_REF_111",
        "P115_SECRET_ACC",
        "proxypass",
        "proxyuser",
        "leaked_cookie_val",
        api_key,
        mcp_token,
        orig_pwd_hash,
        orig_sess_secret,
    ):
        assert secret_val not in exp_text, f"Export leaked plaintext secret: {secret_val}"

    exp_parsed = yaml.safe_load(exp_text)
    assert "bot_token" not in exp_parsed
    assert "p115" not in exp_parsed
    assert exp_parsed.get("tg_proxy") == "http://192.0.2.50:8080"

    # 3b. Importing redacted export + stale 115 tokens preserves online secrets & NEVER overwrites rotated 115 tokens
    import_doc = copy.deepcopy(exp_parsed)
    import_doc["default_save_path"] = "/Movies/UpdatedAfterImport"
    import_doc["access_token"] = "OLD_EXPORTED_STALE_ACC"
    import_doc["refresh_token"] = "OLD_EXPORTED_STALE_REF"
    import_doc["bot_token"] = "[REDACTED]"
    import_yaml = yaml.safe_dump(import_doc, allow_unicode=True)

    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "stopped", "running": False}):
        res_imp = services.import_config_yaml_payload(import_yaml)
    assert res_imp["ok"] is True
    assert init.bot_config["default_save_path"] == "/Movies/UpdatedAfterImport"
    # Online secrets preserved!
    assert init.bot_config["bot_token"] == "123456789:SUPER_SECRET_BOT_TOKEN_ABCDEFGH"
    assert init.bot_config["tg_api_hash"] == "secret_tg_api_hash_value_12345"
    assert init.bot_config["web"]["api_key"] == api_key
    assert init.bot_config["web"]["password_hash"] == orig_pwd_hash
    assert init.bot_config["web"]["session_secret"] == orig_sess_secret
    assert init.bot_config["mcp"]["token"] == mcp_token
    # Rotated 115 runtime client & token file MUST remain untouched!
    assert live_client.access_token == "LIVE_ROTATED_ACCESS_TOKEN_999"
    assert live_client.refresh_token == "LIVE_ROTATED_REFRESH_TOKEN_999"
    live_client.set_tokens.assert_not_called()
    disk_tokens = json.loads(isolated_env["token_file"].read_text(encoding="utf-8"))
    assert disk_tokens["access_token"] == "LIVE_ROTATED_ACCESS_TOKEN_999"
    assert disk_tokens["refresh_token"] == "LIVE_ROTATED_REFRESH_TOKEN_999"


# =============================================================================
# 4. D1 P0-05: 0o600 bootstrap password file, zero stderr/log plaintext, auto-delete
# =============================================================================

def test_04_p0_bootstrap_password_file_0600_no_stderr_plaintext_and_auto_delete(isolated_env, capsys):
    from app.core import config_store
    from app.web import auth

    # Simulate legacy config with valid 115_app_id but NO web.password / password_hash
    legacy_cfg = config_store.build_default_config()
    legacy_cfg["115_app_id"] = "100188888"
    legacy_cfg["web"]["initialized"] = True
    config_store.save_config_atomic(legacy_cfg)

    res = auth.ensure_web_auth_initialized(allow_auto_generate_password=True)
    gen_pwd = res["generated_password"]
    pwd_file = res["bootstrap_password_file"]
    assert gen_pwd and len(gen_pwd) >= 10
    assert pwd_file and os.path.isfile(pwd_file)
    assert os.path.basename(pwd_file) == ".web_initial_password"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(pwd_file).st_mode) == 0o600

    # Plaintext password MUST exist in the 0o600 file, NEVER in stderr or logger!
    file_text = Path(pwd_file).read_text(encoding="utf-8")
    assert gen_pwd in file_text
    captured = capsys.readouterr()
    assert gen_pwd not in captured.err
    assert gen_pwd not in captured.out
    assert all(gen_pwd not in msg for _, msg in init.logger.records)

    # Successful login automatically deletes .web_initial_password
    assert auth.authenticate_user("admin", gen_pwd) is True
    assert not os.path.exists(pwd_file)

    # Re-create bootstrap file and verify password change also deletes it
    config_store.atomic_write_text(pwd_file, f"password={gen_pwd}\n")
    assert os.path.exists(pwd_file)
    auth.update_web_password("NewStrongPass456!")
    assert not os.path.exists(pwd_file)


# =============================================================================
# 5. D1 P0-06 + D1 P1-10: Import dry-run validation & mandatory backup precondition
# =============================================================================

def test_05_p0_config_import_dry_run_validation_and_mandatory_backup(isolated_env):
    from app.core import config_store

    client, api_key, _, headers = _bootstrap_web_client(isolated_env)
    orig_disk = isolated_env["cfg_file"].read_text(encoding="utf-8")

    # 5a. Reject empty/null log_level, invalid web.port, invalid mcp.mode, string bool
    bad_yamls = [
        "config_version: 2\nlog_level: null\n",
        "config_version: 2\nlog_level: ''\n",
        "config_version: 2\nlog_level: verbose_invalid\n",
        "config_version: 2\nlog_level: info\nweb:\n  port: 70000\n",
        "config_version: 2\nlog_level: info\nmcp:\n  mode: superuser\n",
        "config_version: 2\nlog_level: info\nmcp:\n  allow_destructive: 'false'\n",
    ]
    for bad_text in bad_yamls:
        with pytest.raises(ValueError):
            config_store.import_config_yaml(bad_text)
        # Disk config MUST remain untouched
        assert isolated_env["cfg_file"].read_text(encoding="utf-8") == orig_disk

    # 5b. Mandatory backup precondition: backup write failure MUST abort overwrite (HTTP 500)
    valid_yaml = "config_version: 2\nlog_level: debug\ndefault_save_path: /ShouldNotOverwrite\n"
    real_atomic = config_store.atomic_write_text

    def _fail_backup_only(file_path, content):
        if str(file_path).endswith("config.yaml.bak"):
            raise PermissionError("disk full / backup denied")
        return real_atomic(file_path, content)

    with patch("app.core.config_store.atomic_write_text", side_effect=_fail_backup_only):
        with pytest.raises(RuntimeError, match="备份失败"):
            config_store.import_config_yaml(valid_yaml)

        r_imp = client.post(
            "/api/v1/config/import",
            files={"file": ("config.yaml", valid_yaml.encode("utf-8"), "application/x-yaml")},
            headers=headers,
        )
        assert r_imp.status_code == 500

    # Original config.yaml remains completely intact!
    assert isolated_env["cfg_file"].read_text(encoding="utf-8") == orig_disk
    assert init.bot_config["default_save_path"] == "/Movies/Default"


# =============================================================================
# 6. D2 P1-01 + D2 P2-04: Auth YAML write failure (no fake success) & UTF-8 user
# =============================================================================

def test_06_p1_auth_yaml_write_failure_no_fake_success_and_non_ascii_username(isolated_env):
    from app.utils.bot_settings import get_setting
    from app.web import auth

    client, api_key, _, headers = _bootstrap_web_client(isolated_env)
    old_secret = init.bot_config["web"]["session_secret"]
    old_hash = init.bot_config["web"]["password_hash"]

    # Login to obtain session cookie for logout test
    r_login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "StrongPassword123!"},
    )
    assert r_login.status_code == 200
    cookie_jar = r_login.cookies

    with patch("app.core.config_store.update_config_fields", side_effect=PermissionError("read-only config.yaml")):
        # 6a. rotate_session_secret / logout MUST fail loudly (HTTP 500) & NOT corrupt SQLite
        with pytest.raises(PermissionError):
            auth.rotate_session_secret()
        assert get_setting(auth.WEB_SESSION_SECRET_KEY) == old_secret

        r_logout = client.post(
            "/api/v1/auth/logout",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_logout.status_code == 500
        assert get_setting(auth.WEB_SESSION_SECRET_KEY) == old_secret

        # 6b. rotate_api_key MUST fail (HTTP 500) & keep old API key intact
        r_rot = client.post("/api/v1/settings/api-key/rotate", headers=headers)
        assert r_rot.status_code == 500
        assert get_setting(auth.WEB_API_KEY_KEY) == api_key

        # 6c. update_web_password MUST fail (HTTP 500) & keep old password intact
        r_pwd = client.post(
            "/api/v1/settings/password",
            json={"current_password": "StrongPassword123!", "new_password": "AnotherPassword999!"},
            headers=headers,
        )
        assert r_pwd.status_code == 500
        assert get_setting(auth.WEB_PASSWORD_HASH_KEY) == old_hash

    # 6d. Non-ASCII / Chinese username MUST NOT crash hmac.compare_digest with TypeError
    auth.update_web_password("StrongPassword123!", new_username="管理员_测试")
    assert auth.authenticate_user("管理员_测试", "StrongPassword123!") is True
    assert auth.authenticate_user("普通用户_测试", "StrongPassword123!") is False


# =============================================================================
# 7. D2 P1-02: MCP default read_only + independent token (NO web.api_key fallback)
# =============================================================================

def test_07_p1_mcp_default_read_only_and_independent_token_isolation(isolated_env):
    from app.core import config_store
    from app.web import mcp

    client, api_key, mcp_token, headers = _bootstrap_web_client(isolated_env)

    # 7a. Fresh setup defaults to mcp.mode == 'read_only' with an independent t115_mcp_ token
    assert init.bot_config["mcp"]["mode"] == "read_only"
    assert mcp_token.startswith("t115_mcp_")
    assert mcp_token != api_key

    # Independent MCP token works on /mcp; Web API key is REJECTED on /mcp
    r_mcp_ok = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": f"Bearer {mcp_token}"},
    )
    assert r_mcp_ok.status_code == 200

    r_mcp_webkey = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert r_mcp_webkey.status_code == 401

    # 7b. Empty mcp.token MUST NOT fall back to web.api_key
    config_store.update_config_fields(lambda cfg: cfg.setdefault("mcp", {}).__setitem__("token", ""))
    ok, msg = mcp.verify_mcp_token(api_key)
    assert ok is False
    assert "not configured" in msg or "MCP token" in msg

    r_empty_fallback = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert r_empty_fallback.status_code == 401
    assert "not configured" in r_empty_fallback.json()["error"]["message"]

    # 7c. Attempting to switch back to reusing Web API key is rejected (HTTP 422)
    r_reuse = client.post("/api/v1/mcp/token/rotate", json={"use_web_api_key": True}, headers=headers)
    assert r_reuse.status_code == 422

    # 7d. Existing config explicitly setting mode='full' + independent token remains compatible
    config_store.update_config_fields(
        lambda cfg: cfg["mcp"].update({"mode": "full", "token": "t115_mcp_" + "f" * 40})
    )
    r_tools = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
        headers={"Authorization": "Bearer t115_mcp_" + "f" * 40},
    )
    assert r_tools.status_code == 200
    assert len(r_tools.json()["result"]["tools"]) == 25


# =============================================================================
# 8. D2 P1-03 + D3 P1-01 + D3 P3-01: Strict bool, invalid mcp.mode 422, omit-preserve, merge=0
# =============================================================================

def test_08_p1_full_config_strict_bool_invalid_mcp_mode_preserve_blocks_and_zero_merge_window(isolated_env):
    from app.core import config_store

    client, api_key, mcp_token, headers = _bootstrap_web_client(isolated_env)

    # Set independent values in mcp / cloud_extract / p115
    config_store.update_config_fields(
        lambda cfg: (
            cfg["mcp"].update({"mode": "full", "allow_destructive": False, "token": mcp_token}),
            cfg["cloud_extract"].update({"enabled": True, "qr_app": "tv", "min_interval_seconds": 9}),
            cfg.__setitem__("p115", {"marker": "keep_me"}),
        )
    )

    with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "stopped", "running": False}):
        # 8a. String "false" for allow_destructive MUST return 422 (never bool("false") == True!)
        r_str_bool = client.put(
            "/api/v1/config",
            json={"mcp": {"allow_destructive": "false"}},
            headers=headers,
        )
        assert r_str_bool.status_code == 422
        assert init.bot_config["mcp"]["allow_destructive"] is False

        # 8b. Invalid mcp.mode MUST return 422 (never silently fall back to "full")
        r_bad_mode = client.put(
            "/api/v1/config",
            json={"mcp": {"mode": "root_all"}},
            headers=headers,
        )
        assert r_bad_mode.status_code == 422
        assert init.bot_config["mcp"]["mode"] == "full"

        # 8c. Omitting mcp / cloud_extract / web.api_key / p115 preserves all independent values
        # AND explicit msgs_merge_interval=0 is preserved (NOT overwritten by `or 3000`)!
        r_save = client.put(
            "/api/v1/config",
            json={"default_save_path": "/Movies/New", "msgs_merge_interval": 0},
            headers=headers,
        )
        assert r_save.status_code == 200
        body = r_save.json()
        assert body["msgs_merge_interval"] == 0
        assert body["mcp"]["mode"] == "full"
        assert body["mcp"]["token"] == mcp_token
        assert body["cloud_extract"]["enabled"] is True
        assert body["cloud_extract"]["qr_app"] == "tv"
        assert body["cloud_extract"]["min_interval_seconds"] == 9
        assert body["web"]["api_key"] == api_key
        assert init.bot_config["p115"] == {"marker": "keep_me"}

        # GET /api/v1/config also preserves 0
        r_get = client.get("/api/v1/config", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["msgs_merge_interval"] == 0


# =============================================================================
# 9. D2 P1-04: Fail-closed protected cloud dir guard & _cloud_file_ops_lock atomicity
# =============================================================================

def test_09_p1_protected_cloud_dirs_fail_closed_and_lock_atomicity(isolated_env):
    from app.web import services

    init.bot_config["default_save_path"] = "/ProtectedVault/Movies"
    init.bot_config["category_folder"] = [
        {"name": "tv", "display_name": "剧集", "path_map": [{"name": "4K", "path": "/Media/TV/4K"}]}
    ]

    # 9a. Fail-closed when resolving protected dir IDs raises an error
    fake_115 = MagicMock()
    fake_115.get_file_info.side_effect = ConnectionError("115 openapi network error")
    fake_115.get_file_info_by_id.return_value = {
        "file_id": "501",
        "file_name": "item.mkv",
        "file_category": "1",
        "parent_id": "200",
    }
    init.openapi_115 = fake_115

    with pytest.raises(RuntimeError, match="受保护目录校验失败"):
        services.delete_cloud_files_payload(file_ids=["501"])
    fake_115.delete_files_by_ids.assert_not_called()

    # 9b. Fail-closed when target item metadata is missing parent_id or name
    fake_115.get_file_info.side_effect = None
    fake_115.get_file_info.return_value = {"not_found": True}
    fake_115.get_file_info_by_id.return_value = {
        "file_id": "502",
        "file_name": "orphan.mkv",
        "file_category": "1",
        # parent_id / pid intentionally missing!
    }
    with pytest.raises(ValueError, match="元数据不完整"):
        services.mv_cloud_files_payload(file_ids=["502"], to_cid="300")
    fake_115.move_files_by_ids.assert_not_called()

    # 9c. Non-dry-run delete executes resolution AND deletion inside _cloud_file_ops_lock
    observed_lock_held = []

    def _check_lock_on_lookup(fid):
        observed_lock_held.append(("lookup", services._cloud_file_ops_lock.locked()))
        return {"file_id": str(fid), "file_name": "ok.mkv", "file_category": "1", "parent_id": "200"}

    def _check_lock_on_delete(ids):
        observed_lock_held.append(("delete", services._cloud_file_ops_lock.locked()))
        return True, ""

    fake_115.get_file_info_by_id.side_effect = _check_lock_on_lookup
    fake_115.delete_files_by_ids.side_effect = _check_lock_on_delete
    res = services.delete_cloud_files_payload(file_ids=["503"], dry_run=False)
    assert res["ok"] is True
    assert observed_lock_held == [("lookup", True), ("delete", True)]


# =============================================================================
# 10. D2 P1-05 / D1 P1-01: Transactional overwrite=True with backup-rename & rollback
# =============================================================================

def test_10_p1_overwrite_upload_backup_rename_rollback_and_partial_on_rate_limit(isolated_env):
    from app.core.open_115 import RateLimitAPIError
    from app.web import services

    # 10a. Happy path exact order: upload temp -> lock re-query -> rename old to backup -> rename temp to target -> verify -> delete backup
    events = []
    dir_state = {
        "401": {"fid": "401", "pid": "200", "fn": "report.txt", "fc": "1", "fs": 10, "pc": "pc_old"}
    }
    fake_115 = MagicMock()
    fake_115.get_file_info_by_id.return_value = {
        "file_id": "200",
        "file_name": "Uploads",
        "file_category": "0",
        "parent_id": "100",
    }
    fake_115.get_file_list.side_effect = lambda params: list(dir_state.values())

    def _sim_upload(**kw):
        events.append(("upload", kw["file_name"]))
        dir_state["901"] = {"fid": "901", "pid": "200", "fn": kw["file_name"], "fc": "1", "fs": 14, "pc": "pc_new"}
        return {"ok": True, "instant_upload": False, "file_id": "901", "error": ""}

    def _sim_rename(fid, nm):
        events.append(("rename", fid, nm, services._cloud_file_ops_lock.locked()))
        if fid in dir_state:
            dir_state[fid]["fn"] = nm
        return True, ""

    fake_115.upload_file_to_cid.side_effect = _sim_upload
    fake_115.rename_file_by_id_with_detail.side_effect = _sim_rename
    fake_115.delete_files_by_ids.side_effect = lambda ids: (
        events.append(("delete", list(ids), services._cloud_file_ops_lock.locked())),
        (True, ""),
    )[1]
    init.openapi_115 = fake_115

    res_ok = services.upload_cloud_file_payload(
        file_name="report.txt",
        content_bytes=b"new content v2",
        to_cid="200",
        overwrite=True,
    )
    assert res_ok["ok"] is True
    assert res_ok["overwritten"] is True
    assert res_ok["old_deleted"] is True
    assert res_ok["partial"] is False
    assert events[0][0] == "upload" and events[0][1].startswith(".__tg115_ow_")
    assert events[1][0] == "rename" and events[1][1] == "401" and events[1][2].startswith(".__tg115_bak_") and events[1][3] is True
    assert events[2] == ("rename", "901", "report.txt", True)
    assert events[3] == ("delete", ["401"], True)

    # 10b. Step 3 rename raises RateLimitAPIError -> auto-rollback restores old file & preserves partial/rollback!
    dir_state.clear()
    dir_state["401"] = {"fid": "401", "pid": "200", "fn": "report.txt", "fc": "1", "fs": 10, "pc": "pc_old"}
    rb_events = []

    def _rename_rate_limit_then_restore(fid, nm):
        rb_events.append((fid, nm))
        if fid == "401" and nm.startswith(".__tg115_bak_"):
            dir_state["401"]["fn"] = nm
            return True, ""
        if fid == "901" and nm == "report.txt":
            raise RateLimitAPIError("rate limited on rename", code=770004)
        if fid == "401" and nm == "report.txt":
            dir_state["401"]["fn"] = nm
            return True, ""
        return False, "unexpected"

    fake_115.rename_file_by_id_with_detail.side_effect = _rename_rate_limit_then_restore
    fake_115.delete_files_by_ids.reset_mock()

    res_rl = services.upload_cloud_file_payload(
        file_name="report.txt",
        content_bytes=b"new content v3",
        to_cid="200",
        overwrite=True,
    )
    assert res_rl["ok"] is False
    assert res_rl["partial"] is True
    assert res_rl["rate_limited"] is True
    assert res_rl["old_deleted"] is False
    assert res_rl["rollback"]["attempted"] is True
    assert res_rl["rollback"]["restored"] is True
    assert rb_events[-1] == ("401", "report.txt")
    fake_115.delete_files_by_ids.assert_not_called()

    # 10c. Step 5 backup cleanup fails -> new file already in place, returns ok=True with clear warning
    dir_state.clear()
    dir_state["401"] = {"fid": "401", "pid": "200", "fn": "report.txt", "fc": "1", "fs": 10, "pc": "pc_old"}
    fake_115.rename_file_by_id_with_detail.side_effect = _sim_rename
    fake_115.delete_files_by_ids.side_effect = lambda ids: (False, "recycle bin busy")

    res_warn = services.upload_cloud_file_payload(
        file_name="report.txt",
        content_bytes=b"new content v4",
        to_cid="200",
        overwrite=True,
    )
    assert res_warn["ok"] is True
    assert res_warn["renamed"] is True
    assert res_warn["old_deleted"] is False
    assert "warning" in res_warn and "手动清理" in res_warn["warning"]


# =============================================================================
# 11. D2 P1-06: qr_auth cancel/replace discards late token response
# =============================================================================

def test_11_p1_qr_auth_cancel_and_replace_discards_late_token_response(isolated_env):
    from app.web import qr_auth

    init.bot_config["115_app_id"] = "100199999"
    started_token_req = threading.Event()
    release_token_req = threading.Event()

    def _fake_get(url, **kwargs):
        return MagicMock(status_code=200, json=lambda: {"state": 1, "data": {"status": 2}})

    def _fake_post(url, **kwargs):
        if "authDeviceCode" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {"state": 1, "data": {"uid": "uid_1", "time": 123, "sign": "sgn", "qrcode": "https://115.com/qr"}},
            )
        # Simulate slow deviceCodeToToken response during which user cancels the session
        started_token_req.set()
        release_token_req.wait(timeout=3.0)
        return MagicMock(
            status_code=200,
            json=lambda: {"state": 1, "data": {"access_token": "LATE_ACC", "refresh_token": "LATE_REF"}},
        )

    with patch("app.web.qr_auth.requests.get", side_effect=_fake_get), \
         patch("app.web.qr_auth.requests.post", side_effect=_fake_post), \
         patch("app.web.qr_auth._apply_qr_tokens") as mock_apply:
        sess = qr_auth.start_qr_session(client_ip="192.0.2.100")
        sid = sess["session_id"]
        assert started_token_req.wait(timeout=3.0)
        # Cancel while token exchange is in flight!
        assert qr_auth.cancel_qr_session(sid) is True
        release_token_req.set()
        time.sleep(0.15)

        mock_apply.assert_not_called()
        st = qr_auth.get_qr_session_status(sid)
        assert st is not None and st["status"] == "cancelled"


# =============================================================================
# 12. D2 P1-07: Cookie clear + dry_run=True has zero side effects
# =============================================================================

def test_12_p1_cookie_clear_with_dry_run_has_zero_side_effects(isolated_env):
    from app.web import services

    client, _, _, headers = _bootstrap_web_client(isolated_env)

    with patch("app.core.cloud_extract_115.clear_cookie") as mock_clear, \
         patch(
             "app.core.cloud_extract_115.get_cloud_extract_settings_payload",
             return_value={"cookie": {"configured": True, "masked_uid": "123***789"}},
         ):
        res = services.manage_cloud_extract_cookie_payload(action="clear", dry_run=True)
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert res["cleared"] is False
        assert res["would_clear"] is True
        mock_clear.assert_not_called()

        r_http = client.post(
            "/api/v1/cloud/extract/cookie",
            json={"action": "clear", "dry_run": True},
            headers=headers,
        )
        assert r_http.status_code == 200
        assert r_http.json()["cleared"] is False
        mock_clear.assert_not_called()


# =============================================================================
# 13. D2 P1-09: video_handler strict message_id / file_id / file_unique_id check
# =============================================================================

def test_13_p1_video_handler_strict_identity_matching(isolated_env):
    from app.handlers import video_handler

    init.bot_config = {
        "allowed_user": [42],
        "bot_name": "demo_bot",
        "category_folder": [
            {"name": "movies", "display_name": "影视", "path_map": [{"name": "收藏", "path": "/Movies"}]}
        ],
    }

    # 13a. save_video2115 records message_id, file_id, file_unique_id
    bot = MagicMock(send_message=AsyncMock(), set_message_reaction=AsyncMock(return_value=True))
    init.tg_user_client = MagicMock()
    vid_obj = SimpleNamespace(
        file_name="target_clip.mp4",
        file_id="FILE_ID_TARGET_001",
        file_unique_id="UNIQ_TARGET_001",
        file_size=12345,
        mime_type="video/mp4",
    )
    msg_in = MagicMock(
        message_id=777,
        from_user=MagicMock(id=42),
        video=vid_obj,
        document=None,
        reply_text=AsyncMock(),
    )
    ctx_save = MagicMock(bot=bot, user_data={})
    asyncio.run(
        video_handler.save_video2115(
            MagicMock(message=msg_in, effective_chat=MagicMock(id=100)),
            ctx_save,
        )
    )
    assert ctx_save.user_data["video"]["message_id"] == 777
    assert ctx_save.user_data["video"]["file_id"] == "FILE_ID_TARGET_001"
    assert ctx_save.user_data["video"]["file_unique_id"] == "UNIQ_TARGET_001"

    # 13b. Recent chat history has ANOTHER video first -> MUST pick exact matching message 777, never first media!
    downloaded_ids = []

    class _MultiVideoClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get_messages(self, bot_name, limit=20):
            wrong_first = SimpleNamespace(
                id=778,
                chat_id=100,
                media=True,
                video=True,
                file_id="FILE_ID_WRONG_002",
                file_unique_id="UNIQ_WRONG_002",
                file=SimpleNamespace(size=99999, name="wrong.mp4", mime_type="video/mp4"),
            )
            right_second = SimpleNamespace(
                id=777,
                chat_id=100,
                media=True,
                video=True,
                file_id="FILE_ID_TARGET_001",
                file_unique_id="UNIQ_TARGET_001",
                file=SimpleNamespace(size=12345, name="target_clip.mp4", mime_type="video/mp4"),
            )
            return [wrong_first, right_second]

        async def download_media(self, msg, file=None):
            downloaded_ids.append(msg.id)
            with open(file, "wb") as fp:
                fp.write(b"\x00\x00\x00\x18\x66\x74\x79\x70" + b"correct_video")
            return file

    init.tg_user_client = _MultiVideoClient()
    fake_115 = MagicMock()
    fake_115.upload_file.return_value = (True, True)
    init.openapi_115 = fake_115

    q = MagicMock(data="video:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(
        video_handler.select_sub_category_video(
            MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            ctx_save,
        )
    )
    assert downloaded_ids == [777]
    fake_115.upload_file.assert_called_once()

    # 13c. If message_id matches 777 but file_unique_id mismatches -> MUST abort without uploading!
    class _MismatchUniqueIdClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get_messages(self, bot_name, limit=20):
            return [
                SimpleNamespace(
                    id=777,
                    media=True,
                    file_id="FILE_ID_SPOOF",
                    file_unique_id="UNIQ_DIFFERENT",
                )
            ]

        async def download_media(self, msg, file=None):
            raise AssertionError("Should never download mismatched video")

    init.tg_user_client = _MismatchUniqueIdClient()
    fake_115.upload_file.reset_mock()
    asyncio.run(
        video_handler.select_sub_category_video(
            MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            ctx_save,
        )
    )
    fake_115.upload_file.assert_not_called()


# =============================================================================
# 14. D2 P1-10: download_confirm atomic claim BEFORE await prevents double submit
# =============================================================================

def test_14_p1_download_confirm_atomic_claim_prevents_double_submit(isolated_env):
    from app.handlers import download_confirm

    init.bot_config["allowed_user"] = [42]
    init.bot_config["default_save_path"] = "/Movies/Default"
    init.pending_file_confirmations = {}
    init.completed_file_confirmations = None

    async def _run_race():
        cid = download_confirm._register_pending_submission(
            user_id=42,
            chat_id=100,
            links=[{"link": "magnet:?xt=urn:btih:" + "e" * 40, "type": "magnet"}],
            custom_folder_name="RacePack",
            reaction_targets=[],
            file_name="race.txt",
        )

        bot = MagicMock()
        bot.send_message = AsyncMock()
        bot.edit_message_caption = AsyncMock()
        ctx = MagicMock(bot=bot, user_data={})

        # Schedule auto-download timer to fire in 0.01s
        timer_task = download_confirm._schedule_confirm_auto_download(bot, ctx, cid, 501, timeout_sec=0.01)

        # Manual callback yields inside slow query.answer() (0.06s > 0.01s timer!)
        async def _slow_answer(*a, **kw):
            await asyncio.sleep(0.06)

        query = MagicMock(
            data=f"fconfirm:go:{cid}",
            answer=AsyncMock(side_effect=_slow_answer),
            edit_message_text=AsyncMock(),
            edit_message_caption=AsyncMock(),
            message=MagicMock(chat_id=100, text="preview"),
        )
        upd = MagicMock(callback_query=query, effective_user=MagicMock(id=42))

        fake_exec = MagicMock()
        with patch("app.handlers.download_confirm.download_executor", fake_exec), \
             patch("app.handlers.download_handler.download_executor", fake_exec), \
             patch("app.handlers.menu_handler.refresh_bottom_panel_if_exists", AsyncMock()), \
             patch("app.handlers.menu_handler.schedule_bottom_panel_refresh"):
            await download_confirm.handle_file_confirm_callback(upd, ctx)
            if timer_task is not None:
                await asyncio.gather(timer_task, return_exceptions=True)

        # Atomic claim BEFORE await query.answer() guarantees executor.submit is called EXACTLY ONCE!
        assert fake_exec.submit.call_count == 1

    asyncio.run(_run_race())


# =============================================================================
# 15. D2 P1-11 + D1 P0-04: TG log export streaming redaction + Bot Token pattern
# =============================================================================

def test_15_p1_tg_log_export_redacts_bot_token_and_secrets_streaming(isolated_env):
    from app.handlers import menu_callbacks, menu_state

    init.bot_config["allowed_user"] = [42]
    secret_bot_token = "1234567890:AAH1234567890abcdef_GHIJKLMN"
    secret_api_key = "t115_supersecretapikey99999"
    secret_cookie_seid = "seid_secret_value_abcdef12345"

    isolated_env["log_file"].write_text(
        "\n".join([
            f"ERROR httpx: POST https://api.telegram.org/bot{secret_bot_token}/getMe 401 Unauthorized",
            f"WARN auth: access_token=MY_RAW_ACCESS_TOKEN_12345 refresh_token=MY_RAW_REFRESH_999",
            f"INFO web: X-API-Key: {secret_api_key}",
            f"DEBUG p115: UID=998877_A1_12345; CID=cidsecret123456; SEID={secret_cookie_seid}",
            "INFO normal: healthy heartbeat line",
        ]) + "\n",
        encoding="utf-8",
    )

    snap_path, caption, truncated = menu_state.prepare_log_snapshot()
    assert snap_path and os.path.isfile(snap_path)
    assert truncated is False
    assert "已脱敏" in caption
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(snap_path).st_mode) == 0o600

    content = Path(snap_path).read_text(encoding="utf-8")
    assert secret_bot_token not in content
    assert "MY_RAW_ACCESS_TOKEN_12345" not in content
    assert "MY_RAW_REFRESH_999" not in content
    assert secret_api_key not in content
    assert secret_cookie_seid not in content
    assert "healthy heartbeat line" in content
    os.remove(snap_path)

    # Group chat /log export is blocked
    bot = MagicMock(send_message=AsyncMock(), send_document=AsyncMock())
    upd_group = MagicMock(
        effective_user=MagicMock(id=42),
        effective_chat=MagicMock(id=-100999, type="supergroup"),
        message=MagicMock(message_id=12, from_user=MagicMock(id=42), reply_text=AsyncMock()),
    )
    asyncio.run(menu_callbacks.log_command(upd_group, MagicMock(bot=bot)))
    bot.send_document.assert_not_called()
    assert "私聊" in bot.send_message.await_args.kwargs["text"]


# =============================================================================
# 16. D1 P1-08 + D2 P2-08: Batch mkdir fallback target update & folder_strategy=none
# =============================================================================

def test_16_p1_batch_mkdir_fallback_updates_group_target_path_and_folder_strategy_none(isolated_env):
    from app.core import batch_task_manager
    from app.handlers import download_batch

    m1 = "magnet:?xt=urn:btih:" + "1" * 40
    m2 = "magnet:?xt=urn:btih:" + "2" * 40

    # 16a. Subdir creation fails -> falls back to parent & syncs group target path in DB
    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (False, False)
    fake_115.get_file_info.return_value = {"file_id": "cid_parent_777"}
    fake_115.get_file_list.return_value = []
    fake_115.offline_download_specify_path_batch.return_value = False
    init.openapi_115 = fake_115

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}],
            "/Movies/Parent",
            42,
            "PlannedSubfolder",
            notify_tg=False,
        )

    groups = batch_task_manager.get_recent_batch_task_groups(limit=10)
    assert len(groups) >= 1
    latest = groups[0]
    assert latest["save_path"] == "/Movies/Parent"
    assert latest["folder_name"] == ""
    assert latest.get("target_cid") == "cid_parent_777"
    assert batch_task_manager.get_group_actual_path(latest) == "/Movies/Parent"

    # 16b. Multi-link folder_strategy='none' MUST NOT create or auto-generate any subfolder
    fake_115_none = MagicMock()
    fake_115_none.get_file_info.return_value = {"file_id": "cid_flat"}
    fake_115_none.get_file_list.return_value = []
    fake_115_none.offline_download_specify_path_batch.return_value = False
    init.openapi_115 = fake_115_none

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}],
            "/Movies/FlatOnly",
            42,
            "ShouldBeIgnoredFolder",
            notify_tg=False,
            folder_strategy="none",
        )
    fake_115_none.create_dir_for_file_with_status.assert_not_called()
    fake_115_none.create_dir_for_file.assert_not_called()
    fake_115_none.offline_download_specify_path_batch.assert_called_once_with([m1, m2], "/Movies/FlatOnly")


# =============================================================================
# 17. D3 P1-08: Web /api/v1/cloud/extract/start empty selection requires extract_all=True (422)
# =============================================================================

def test_17_p1_web_cloud_extract_empty_selection_requires_extract_all_422(isolated_env):
    client, _, _, headers = _bootstrap_web_client(isolated_env)

    with patch("app.core.cloud_extract_115.start_extract", return_value={"ok": True, "extract_id": "ext_ok"}) as mock_start:
        # Empty files & dirs without extract_all=True -> HTTP 422
        r_empty_default = client.post(
            "/api/v1/cloud/extract/start",
            json={"pick_code": "pc_demo", "to_pid": "0", "files": [], "dirs": []},
            headers=headers,
        )
        assert r_empty_default.status_code == 422
        mock_start.assert_not_called()

        r_omitted = client.post(
            "/api/v1/cloud/extract/start",
            json={"pick_code": "pc_demo", "to_pid": "0"},
            headers=headers,
        )
        assert r_omitted.status_code == 422
        mock_start.assert_not_called()

        # Explicit extract_all=True -> allowed!
        r_all = client.post(
            "/api/v1/cloud/extract/start",
            json={"pick_code": "pc_demo", "to_pid": "0", "extract_all": True},
            headers=headers,
        )
        assert r_all.status_code == 200
        assert r_all.json()["extract_id"] == "ext_ok"
        mock_start.assert_called_once()


# =============================================================================
# 18. High-value P2 regressions: MCP masking, themes rollback, PTB filter, tg restart, SSE 200
# =============================================================================

def test_18_p2_mcp_masking_themes_rollback_extract_filter_tg_restart_and_sse_limit(isolated_env):
    from telegram.ext import Application
    from app.handlers import cloud_extract_handler, download_handler
    from app.web import mcp, themes

    # 18a. D2 P2-06: MCP masking scrubs push_status.pick_code, log keyword, and upload partial/backup filenames
    masked_prev = mcp._mask_tool_payload(
        "tg115_preview_cloud_archive",
        {
            "pick_code": "pc_secret_archive",
            "path": "/Private/Pack",
            "push_status": {"pick_code": "pc_secret_archive", "status": "ready", "message": "ok /Private/Pack"},
            "entries": [{"name": "ep1.mkv", "path": "/Private/Pack/ep1.mkv"}],
        },
    )
    prev_blob = json.dumps(masked_prev, ensure_ascii=False)
    assert "pc_secret_archive" not in prev_blob
    assert masked_prev["push_status"]["pick_code"] == "[MASKED_PC]"

    masked_logs = mcp._mask_tool_payload(
        "tg115_get_recent_logs",
        {"log_path": "/secret/path/115bot.log", "keyword": "SecretMovieTitle", "lines": []},
    )
    assert masked_logs["keyword"] == "[MASKED_KEYWORD]"
    assert "SecretMovieTitle" not in json.dumps(masked_logs, ensure_ascii=False)

    masked_up = mcp._mask_tool_payload(
        "tg115_upload_cloud_file",
        {
            "ok": False,
            "partial": True,
            "file_name": "ConfidentialDoc.pdf",
            "temp_file_name": ".__tg115_ow_12345678_ConfidentialDoc.pdf",
            "backup_file_name": ".__tg115_bak_87654321_ConfidentialDoc.pdf",
            "target_path": "/Secret/Folder",
            "rollback": {
                "attempted": True,
                "restored": False,
                "backup_file_name": ".__tg115_bak_87654321_ConfidentialDoc.pdf",
                "error": "failed restoring .__tg115_bak_87654321_ConfidentialDoc.pdf",
            },
            "error": "rename .__tg115_ow_12345678_ConfidentialDoc.pdf to ConfidentialDoc.pdf failed",
        },
    )
    up_blob = json.dumps(masked_up, ensure_ascii=False)
    assert "ConfidentialDoc.pdf" not in up_blob
    assert "__tg115_ow_" not in up_blob
    assert "__tg115_bak_" not in up_blob

    # 18b. D2 P2-11: Theme install retains backup directory if BOTH swap AND rollback rename fail
    installed_root = isolated_env["cfg_dir"] / "themes_installed"
    existing_theme = installed_root / "my-custom"
    existing_theme.mkdir(parents=True, exist_ok=True)
    (existing_theme / "index.html").write_text("<html>old</html>", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("index.html", "<html>new</html>")
        zf.writestr(
            "theme.json",
            json.dumps({"id": "my-custom", "name": "my-custom", "title": "Custom", "version": "2.0.0"}),
        )
    zip_bytes = buf.getvalue()

    real_rename = os.rename
    call_idx = {"n": 0}

    def _fail_swap_and_rollback(src, dst):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return real_rename(src, dst)  # backup move succeeds
        raise OSError("filesystem error during swap & rollback")

    with patch.object(themes, "get_installed_themes_dir", return_value=str(installed_root)), \
         patch("app.web.themes.os.rename", side_effect=_fail_swap_and_rollback):
        with pytest.raises(OSError):
            themes.install_theme_from_zip_bytes(zip_bytes, filename="my-custom.zip")

    remaining_backups = [p for p in installed_root.iterdir() if p.name.startswith(".backup_my-custom_")]
    assert len(remaining_backups) == 1
    assert (remaining_backups[0] / "index.html").read_text(encoding="utf-8") == "<html>old</html>"

    # 18c. D2 P2-14/P2-15: /extract password handler does NOT shadow group=1 manual rename when not awaiting password
    cloud_extract_handler.reset_extract_tg_sessions()
    app = Application.builder().token("123456:TESTTOKEN_FILTER").build()
    cloud_extract_handler.register_cloud_extract_handlers(app)
    download_handler.register_download_handlers(app)

    plain_msg = SimpleNamespace(
        text="RenamedFolderName",
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=42),
    )
    assert cloud_extract_handler._AWAITING_EXTRACT_PASSWORD_FILTER.filter(plain_msg) is False
    # After enabling awaiting password for (100, 42), ONLY that (chat_id, user_id) matches
    cloud_extract_handler._set_awaiting_password(100, 42, None, True)
    assert cloud_extract_handler._AWAITING_EXTRACT_PASSWORD_FILTER.filter(plain_msg) is True
    other_user_msg = SimpleNamespace(
        text="OtherUserText",
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=99),
    )
    assert cloud_extract_handler._AWAITING_EXTRACT_PASSWORD_FILTER.filter(other_user_msg) is False

    # When bot.delete_message fails on password message, user receives manual-delete privacy reminder
    bot_del_fail = MagicMock(
        delete_message=AsyncMock(side_effect=RuntimeError("no delete permission")),
        send_message=AsyncMock(return_value=MagicMock(message_id=55)),
    )
    sess = cloud_extract_handler._get_session(100, 42)
    sess["selected_archive"] = {"pick_code": "pc_enc", "name": "enc.zip"}
    sess["owner_user_id"] = 42
    cloud_extract_handler._set_awaiting_password(100, 42, None, True, archive_item=sess["selected_archive"])
    init.bot_config["allowed_user"] = [42]
    upd_pwd = MagicMock(
        message=MagicMock(message_id=888, text="secret_pw_123"),
        effective_user=MagicMock(id=42),
        effective_chat=MagicMock(id=100),
    )
    with patch(
        "app.handlers.cloud_extract_handler._push_and_preview_sync",
        return_value=("ready", "<b>预览就绪</b>", None),
    ), patch("app.handlers.cloud_extract_handler.refresh_bottom_panel_if_exists", AsyncMock()):
        asyncio.run(cloud_extract_handler.handle_extract_password_message(upd_pwd, MagicMock(bot=bot_del_fail, user_data={})))
    sent_text = bot_del_fail.send_message.await_args.kwargs["text"]
    assert "手动删除" in sent_text

    # 18d. D1 P2-07: POST /api/v1/tg/restart invokes tg_bot_manager.restart()
    client, _, _, headers = _bootstrap_web_client(isolated_env)
    with patch("app.web.routes.tg_bot_manager.restart", return_value={"state": "running", "running": True}) as mock_restart:
        r_rst = client.post("/api/v1/tg/restart", headers=headers)
        assert r_rst.status_code == 200
        mock_restart.assert_called_once()

    # 18e. D3 P2-06: Both HTTP /api/v1/tasks and SSE /api/v1/events/stream align default limit to 200
    with patch("app.web.routes.list_unified_tasks_payload", return_value={"tasks": [], "counts": {}}) as mock_list:
        r_http_tasks = client.get("/api/v1/tasks", headers=headers)
        assert r_http_tasks.status_code == 200
        assert mock_list.call_args.args == ("all", 200)

        mock_list.reset_mock()
        r_sse = client.get("/api/v1/events/stream?once=true", headers=headers)
        assert r_sse.status_code == 200
        assert mock_list.call_args.args == ("all", 200)


# =============================================================================
# ==================== ROUND 2 RE-AUDIT REGRESSION SUITE ======================
# =============================================================================

# 19. R2 P0-01: Manifest-only sync backup (never delete .foo_bak_manual) + os.walk onerror abort
def test_19_r2_p0_01_sync_manifest_backup_preserves_manual_bak_and_walk_onerror(isolated_env):
    from app.handlers import sync_handler

    base_dir = isolated_env["tmp_path"]
    strm_root = base_dir / "strm"
    mount_root = base_dir / "mount"
    target_dir = strm_root / "Movies" / "Foo"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "old.strm").write_text("/mount/old.mkv", encoding="utf-8")
    (target_dir / "poster.jpg").write_text("img", encoding="utf-8")

    # Pre-existing manual directory matching old prefix `.Foo_bak_*` MUST NEVER be touched!
    manual_bak = target_dir.parent / ".Foo_bak_manual"
    manual_bak.mkdir(parents=True, exist_ok=True)
    manual_marker = manual_bak / "precious.txt"
    manual_marker.write_text("DO_NOT_DELETE", encoding="utf-8")

    # Run TWO syncs to verify older program-created backup is pruned via manifest while manual dir stays untouched
    cnt1 = sync_handler._stage_and_swap_strm_files(
        strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/Foo"), ["A.mkv"]
    )
    assert cnt1 == 1
    assert manual_marker.exists() and manual_marker.read_text(encoding="utf-8") == "DO_NOT_DELETE"

    cnt2 = sync_handler._stage_and_swap_strm_files(
        strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/Foo"), ["B.mkv"]
    )
    assert cnt2 == 1
    assert manual_marker.exists() and manual_marker.read_text(encoding="utf-8") == "DO_NOT_DELETE"
    assert (target_dir / "poster.jpg").exists()

    manifest = json.loads((strm_root / ".tg115_sync_backups" / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["backups"][str(target_dir.resolve())]) == 1

    # Simulate os.walk encountering a permission error -> onerror callback MUST abort sync & keep original files
    real_walk = os.walk

    def _walk_with_perm_err(top, **kwargs):
        onerror = kwargs.get("onerror")
        if onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(top)))
        return real_walk(top, **kwargs)

    with patch("app.handlers.sync_handler.os.walk", side_effect=_walk_with_perm_err):
        with pytest.raises(PermissionError):
            sync_handler._stage_and_swap_strm_files(
                strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/Foo"), ["C.mkv"]
            )
    assert (target_dir / "B.strm").exists()
    assert not (target_dir / "C.strm").exists()
    assert (target_dir / "poster.jpg").exists()


# 20. R2 P1-01 + P1-02: Duplicate .strm collision abort, ancestor/descendant tree lock, worker-thread lock lifetime
def test_20_r2_p1_01_p1_02_sync_collision_abort_tree_lock_and_worker_thread_lifecycle(isolated_env):
    from app.handlers import download_helpers, sync_handler

    base_dir = isolated_env["tmp_path"]
    strm_root = base_dir / "strm"
    mount_root = base_dir / "mount"
    parent_dir = strm_root / "Movies"
    child_dir = parent_dir / "Foreign"
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "keep.strm").write_text("/mount/keep.mkv", encoding="utf-8")

    # 20a. Duplicate target .strm filename collision (Same.mp4 + Same.mkv -> Same.strm) MUST abort without modifying local dir
    with pytest.raises(ValueError, match="文件名冲突"):
        sync_handler._stage_and_swap_strm_files(
            strm_root.resolve(),
            mount_root.resolve(),
            child_dir.resolve(),
            Path("Movies/Foreign"),
            ["Same.mp4", "Same.mkv"],
        )
    assert (child_dir / "keep.strm").exists()
    assert not (child_dir / "Same.strm").exists()

    # Empty or path-traversal entry MUST also abort (never silently skip and overwrite)
    with pytest.raises(ValueError, match="空路径|非法"):
        sync_handler._stage_and_swap_strm_files(
            strm_root.resolve(),
            mount_root.resolve(),
            child_dir.resolve(),
            Path("Movies/Foreign"),
            ["Valid.mkv", "../escape.mkv"],
        )
    assert (child_dir / "keep.strm").exists()

    # 20b. Ancestor/descendant overlap lock shared with download_helpers.create_strm_file
    mgr = download_helpers.STRM_TREE_LOCK_MANAGER
    tok = mgr.acquire(parent_dir, blocking=False)
    assert tok is not None
    try:
        assert mgr.has_conflict(child_dir) is True
        assert mgr.acquire(child_dir, blocking=False) is None
    finally:
        mgr.release(tok)
    assert mgr.has_conflict(child_dir) is False

    # 20c. Coroutine cancellation while worker thread is still running MUST NOT release lock prematurely
    init.bot_config = {
        "allowed_user": [42],
        "mount_root": str(mount_root),
        "strm_root": str(strm_root),
        "category_folder": [
            {"name": "movies", "display_name": "电影", "path_map": [{"name": "外语", "path": "/Movies/Foreign"}]}
        ],
    }
    started_ev = threading.Event()
    release_ev = threading.Event()

    def _slow_get_sync_dir(path, depth):
        started_ev.set()
        release_ev.wait(timeout=5.0)
        return ["AfterCancel.mkv"]

    fake_115 = MagicMock()
    fake_115.get_sync_dir.side_effect = _slow_get_sync_dir
    init.openapi_115 = fake_115

    async def _run_cancel_race():
        q = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        task = asyncio.create_task(
            sync_handler.select_sub_category_sync(
                MagicMock(callback_query=q, effective_user=MagicMock(id=42)),
                MagicMock(user_data={}),
            )
        )
        for _ in range(100):
            if started_ev.is_set():
                break
            await asyncio.sleep(0.01)
        assert started_ev.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Worker thread is STILL running -> lock MUST still be held!
        assert mgr.has_conflict(child_dir) is True
        release_ev.set()
        for _ in range(100):
            if not mgr.has_conflict(child_dir):
                break
            await asyncio.sleep(0.01)
        assert mgr.has_conflict(child_dir) is False

    asyncio.run(_run_cancel_race())


# 21. R2 P0-02 + P1-06: AV full-pagination snapshot, pre-rename guard (no empty created_fid bypass), active cloud task protect
def test_21_r2_p0_02_p1_06_av_full_pagination_pre_rename_guard_and_active_task_protect(isolated_env):
    from app.handlers import av_download_handler

    m_active = "magnet:?xt=urn:btih:" + "c" * 40

    # 21a. Multi-page directory snapshot (>1000 items): item on page 2 is in before_fids -> skip BOTH rename & auto_clean!
    page1 = [{"fid": f"old_{i}", "fn": f"OLD-{i}", "fc": "0"} for i in range(1000)]
    page2 = [{"fid": "fid_on_page2", "fn": "raw_existing_p2", "fc": "0"}]
    fake_av = MagicMock()
    fake_av.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_existing_p2": {"file_id": "fid_on_page2", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av.get_file_list.side_effect = lambda params: page1 if params.get("offset", 0) == 0 else page2
    fake_av.offline_download_specify_path.return_value = True
    fake_av.check_offline_download_success.return_value = (True, "raw_existing_p2")
    # Pre-existing active cloud task (status=0) MUST NEVER be deleted in finally!
    fake_av.get_offline_tasks_for_links.return_value = [
        {"url": m_active, "info_hash": "c" * 40, "status": 0, "percentDone": 10}
    ]
    init.openapi_115 = fake_av

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "Title")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m_active}], "SSIS-555", "/AV", 42)

    fake_av.rename.assert_not_called()
    fake_av.auto_clean.assert_not_called()
    fake_av.del_faild_offline_task.assert_not_called()

    # 21b. Empty created_fid (get_file_info fails for source) MUST skip rename & auto_clean (no `not created_fid` bypass!)
    fake_av2 = MagicMock()
    fake_av2.get_file_info.side_effect = lambda p: {"file_id": "cid_av_root"} if p == "/AV" else None
    fake_av2.get_file_list.return_value = []
    fake_av2.offline_download_specify_path.return_value = True
    fake_av2.check_offline_download_success.return_value = (True, "unknown_dir")
    fake_av2.get_offline_tasks_for_links.return_value = []
    init.openapi_115 = fake_av2

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "Title")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": "magnet:?xt=urn:btih:" + "d" * 40}], "SSIS-556", "/AV", 42)

    fake_av2.rename.assert_not_called()
    fake_av2.auto_clean.assert_not_called()


# 22. R2 P0-02 + P1-06 + P1-08: Batch pre-submit snapshot, dedicated dir ID, no clear_cloud_task(0), fallback DB failure aborts
def test_22_r2_p0_02_p1_06_p1_08_batch_pre_submit_snap_dedicated_cid_no_clear0_and_fallback_db_error(isolated_env):
    from app.handlers import download_batch

    m1 = "magnet:?xt=urn:btih:" + "e" * 40
    m2 = "magnet:?xt=urn:btih:" + "f" * 40

    # 22a. Pre-download snapshot runs BEFORE offline_download_specify_path_batch_with_detail, and multi-link NEVER calls clear_cloud_task(0)
    call_order = []
    fake_115 = MagicMock()
    fake_115.get_file_info.return_value = {"file_id": "cid_shared_pre"}
    fake_115.get_file_list.side_effect = lambda params: (call_order.append("snapshot"), [])[1]
    fake_115.offline_download_specify_path_batch_with_detail.side_effect = lambda urls, path: (
        call_order.append("submit"),
        {
            "ok": True,
            "wp_path_id": "cid_shared_pre",
            "results": [
                {"url": m1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_shared_pre"},
                {"url": m2, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_shared_pre"},
            ],
        },
    )[1]
    # Pre-submit cloud tasks: empty; poll cloud tasks: both newly completed
    cloud_poll_calls = {"n": 0}

    def _cloud_tasks_for_links(urls, **kw):
        cloud_poll_calls["n"] += 1
        if cloud_poll_calls["n"] == 1:
            return []  # pre-existing snapshot before submit
        return [
            {"url": m1, "name": "NewA", "status": 2, "percentDone": 100, "info_hash": "e" * 40, "file_id": "fid_a", "wp_path_id": "cid_shared_pre"},
            {"url": m2, "name": "NewB", "status": 2, "percentDone": 100, "info_hash": "f" * 40, "file_id": "fid_b", "wp_path_id": "cid_shared_pre"},
        ]

    fake_115.get_offline_tasks_for_links.side_effect = _cloud_tasks_for_links
    init.openapi_115 = fake_115

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}],
            "/Movies/Shared",
            42,
            "",
            notify_tg=False,
            folder_strategy="none",
        )

    assert call_order.index("snapshot") < call_order.index("submit")
    fake_115.clear_cloud_task.assert_not_called()
    deleted_hashes = [c.args[0] for c in fake_115.del_faild_offline_task.call_args_list]
    assert set(deleted_hashes) == {"e" * 40, "f" * 40}

    # 22b. Fallback-to-parent DB persistence failure MUST abort before offline submission!
    fake_fb = MagicMock()
    fake_fb.create_dir_for_file_with_status.return_value = (False, False)
    fake_fb.get_file_info.return_value = {"file_id": "cid_parent"}
    init.openapi_115 = fake_fb

    with patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=False), \
         patch("app.core.batch_task_manager.update_group_target_path", return_value=False), \
         patch("app.utils.message_queue.add_task_to_queue"):
        res = download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}],
            "/Movies/Parent",
            42,
            "PlannedSub",
            notify_tg=False,
        )
    assert isinstance(res, dict) and res.get("ok") is False
    fake_fb.offline_download_specify_path_batch.assert_not_called()


# 23. R2 P0-03: Whitelist export scrubs emby_server/theme_store_url/theme_options + re-import preserves authenticated URLs
def test_23_r2_p0_03_export_whitelist_url_theme_options_redact_and_reimport_preserve(isolated_env):
    from app.core import config_store

    cfg = config_store.build_default_config()
    cfg["log_level"] = "info"
    cfg["emby_server"] = "https://embyuser:embypass@emby.example.com:8096/emby?api_key=EMBY_QUERY_SECRET&keep=1"
    cfg["proxy"] = "http://proxyuser:proxypass@proxy.example.com:8080"
    cfg["custom_unknown_secret"] = "SHOULD_NOT_EXPORT_UNKNOWN_KEY"
    cfg["web"]["initialized"] = True
    cfg["web"]["api_key"] = "t115_" + "a" * 40
    cfg["web"]["theme_store_url"] = "https://storeuser:storepass@themes.example.com/index.json?token=STORE_TOKEN_999"
    cfg["web"]["theme_options"] = {
        "obsidian-prism": {
            "accent": "#22d3ee",
            "token": "THEME_OPT_SECRET_111",
            "nested": {"api_key": "NESTED_SECRET_222", "webhook": "https://u:p@hook.example.com/cb?sig=SIG999"},
        }
    }
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    exported = config_store.export_config_yaml()
    for leaked in (
        "embyuser",
        "embypass",
        "EMBY_QUERY_SECRET",
        "proxyuser",
        "proxypass",
        "STORE_TOKEN_999",
        "storeuser",
        "storepass",
        "THEME_OPT_SECRET_111",
        "NESTED_SECRET_222",
        "SIG999",
        "SHOULD_NOT_EXPORT_UNKNOWN_KEY",
    ):
        assert leaked not in exported

    exp_parsed = yaml.safe_load(exported)
    assert exp_parsed["proxy"] == "http://proxy.example.com:8080"
    # Non-whitelisted query params (api_key AND arbitrary keep) are stripped on safe export
    assert exp_parsed["emby_server"] == "https://emby.example.com:8096/emby"
    assert exp_parsed["web"]["theme_store_url"] == "https://themes.example.com/index.json"
    # Unstructured theme_options are omitted completely from default safe export
    assert "theme_options" not in exp_parsed["web"]

    # Re-importing the safe-exported YAML MUST preserve authenticated proxy / emby / store URLs AND theme_options!
    restored = config_store.import_config_yaml(exported, config_file=str(isolated_env["cfg_file"]))
    assert restored["proxy"] == "http://proxyuser:proxypass@proxy.example.com:8080"
    assert restored["emby_server"] == "https://embyuser:embypass@emby.example.com:8096/emby?api_key=EMBY_QUERY_SECRET&keep=1"
    assert restored["web"]["theme_store_url"] == "https://storeuser:storepass@themes.example.com/index.json?token=STORE_TOKEN_999"
    assert restored["web"]["theme_options"]["obsidian-prism"]["token"] == "THEME_OPT_SECRET_111"


# 24. R2 P1-03: Protected path returning None & missing fc/file_category BOTH fail-closed
def test_24_r2_p1_03_protected_path_none_and_missing_fc_fail_closed(isolated_env):
    from app.web import services

    init.bot_config["default_save_path"] = "/ProtectedRoot/Movies"
    fake_115 = MagicMock()
    # Protected path returns None (indistinguishable from API failure) -> MUST fail closed!
    fake_115.get_file_info.return_value = None
    fake_115.get_file_info_by_id.return_value = {
        "file_id": "701",
        "file_name": "item.mkv",
        "file_category": "1",
        "parent_id": "200",
    }
    init.openapi_115 = fake_115

    with pytest.raises(RuntimeError, match="受保护目录校验失败"):
        services.delete_cloud_files_payload(file_ids=["701"])
    fake_115.delete_files_by_ids.assert_not_called()

    # Target missing `fc` / `file_category` (e.g. top-level dir with omitted type) -> MUST fail closed!
    fake_115.get_file_info.return_value = {"not_found": True}
    fake_115.get_file_info_by_id.return_value = {
        "file_id": "702",
        "file_name": "TopDir",
        "parent_id": "0",
        # file_category / fc intentionally omitted!
    }
    with pytest.raises(ValueError, match="缺少有效文件类型"):
        services.delete_cloud_files_payload(file_ids=["702"])
    fake_115.delete_files_by_ids.assert_not_called()

    # Overwrite upload same-name scan missing `fc` -> MUST fail closed!
    fake_115.get_file_info_by_id.return_value = {"file_id": "200", "file_name": "Uploads", "file_category": "0", "parent_id": "100"}
    fake_115.get_file_list.return_value = [{"fid": "801", "pid": "200", "fn": "ambiguous.dat"}]
    with pytest.raises(ValueError, match="缺少有效类型字段"):
        services.upload_cloud_file_payload(
            file_name="ambiguous.dat",
            content_bytes=b"hello",
            to_cid="200",
            overwrite=True,
        )


# 25. R2 P1-04 + P1-05: Overwrite concurrent ID conflict, post-upload unified partial guard, 770004 deferred recovery file
def test_25_r2_p1_04_p1_05_overwrite_conflict_post_upload_partial_and_770004_recovery_file(isolated_env):
    from app.core.open_115 import RateLimitAPIError
    from app.web import services

    # 25a. Concurrent old_fid change (101 -> 102) inside lock -> abort with conflict, NEVER delete 102!
    list_calls = {"n": 0}
    fake_115 = MagicMock()
    fake_115.get_file_info_by_id.return_value = {"file_id": "200", "file_name": "Uploads", "file_category": "0", "parent_id": "100"}

    def _changing_file_list(params):
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            return [{"fid": "101", "pid": "200", "fn": "doc.txt", "fc": "1", "fs": 5}]
        return [{"fid": "102", "pid": "200", "fn": "doc.txt", "fc": "1", "fs": 9}]

    fake_115.get_file_list.side_effect = _changing_file_list
    fake_115.upload_file_to_cid.return_value = {"ok": True, "file_id": "103", "instant_upload": False}
    init.openapi_115 = fake_115

    res_conflict = services.upload_cloud_file_payload(
        file_name="doc.txt", content_bytes=b"abc", to_cid="200", overwrite=True
    )
    assert res_conflict["ok"] is False
    assert res_conflict["uploaded"] is True
    assert res_conflict["partial"] is True
    assert res_conflict["stage"] == "verify_target_conflict"
    assert res_conflict["temp_file_id"] == "103"
    fake_115.delete_files_by_ids.assert_not_called()
    fake_115.rename_file_by_id_with_detail.assert_not_called()

    # 25b. Exception during post-upload re-query -> unified guard preserves uploaded=True, partial=True, temp_file_id
    list_calls["n"] = 0

    def _fail_second_list(params):
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            return [{"fid": "101", "pid": "200", "fn": "doc.txt", "fc": "1", "fs": 5}]
        raise RuntimeError("transient network drop after upload")

    fake_115.get_file_list.side_effect = _fail_second_list
    res_post_err = services.upload_cloud_file_payload(
        file_name="doc.txt", content_bytes=b"abc", to_cid="200", overwrite=True
    )
    assert res_post_err["ok"] is False
    assert res_post_err["uploaded"] is True
    assert res_post_err["partial"] is True
    assert res_post_err["temp_file_id"] == "103"

    # 25c. Step 3 rename hits 770004 RateLimitAPIError AND immediate rollback ALSO hits RateLimitAPIError (cooldown)
    # -> status == "deferred_rate_limited" AND persists 0o600 recovery record!
    temp_25c = {"name": ""}

    def _upload_25c(**kw):
        temp_25c["name"] = kw["file_name"]
        return {"ok": True, "file_id": "103", "instant_upload": False}

    fake_115.upload_file_to_cid.side_effect = _upload_25c
    fake_115.get_file_list.side_effect = lambda params: (
        [{"fid": "101", "pid": "200", "fn": "doc.txt", "fc": "1", "fs": 5}]
        + ([{"fid": "103", "pid": "200", "fn": temp_25c["name"], "fc": "1", "fs": 3}] if temp_25c["name"] else [])
    )

    def _rename_770004_then_cooldown(fid, nm):
        if fid == "101" and nm.startswith(".__tg115_bak_"):
            return True, ""
        raise RateLimitAPIError("code=770004 cooldown active", code=770004)

    fake_115.rename_file_by_id_with_detail.side_effect = _rename_770004_then_cooldown
    res_defer = services.upload_cloud_file_payload(
        file_name="doc.txt", content_bytes=b"abc", to_cid="200", overwrite=True
    )
    assert res_defer["ok"] is False
    assert res_defer["uploaded"] is True
    assert res_defer["partial"] is True
    assert res_defer["rate_limited"] is True
    assert res_defer["rollback"]["status"] == "deferred_rate_limited"
    rec_file = Path(res_defer["rollback"]["recovery_file"])
    assert rec_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(rec_file).st_mode) == 0o600
    rec_data = json.loads(rec_file.read_text(encoding="utf-8"))
    assert rec_data["records"][-1]["old_file_id"] == "101"
    assert rec_data["records"][-1]["temp_file_id"] == "103"


# 26. R2 P1-10 + P1-16: QR token persist failure -> error (never authorized); pre-reserved version & deadline check
def test_26_r2_p1_10_p1_16_qr_persist_failure_version_prereserve_and_deadline(isolated_env):
    from app.web import qr_auth

    qr_auth.reset_qr_sessions()
    fake_client = MagicMock()
    fake_client.set_tokens.return_value = False  # Simulate disk persistence failure!
    fake_client._persist_pending = True
    init.openapi_115 = fake_client

    sid = "qr_persist_fail"
    with qr_auth._lock:
        qr_auth._session_version_seq = 1
        qr_auth._active_session_version = 1
        qr_auth._sessions[sid] = {
            "session_id": sid,
            "version": 1,
            "uid": "u_fail",
            "time": "1",
            "sign": "s",
            "verifier": "v",
            "qr_data_url": "data:image/png;base64,AA==",
            "status": "waiting",
            "message": "waiting",
            "created_at": time.time(),
            "deadline": time.time() + 180,
            "finished_at": None,
        }

    resp_status = MagicMock(status_code=200)
    resp_status.json.return_value = {"state": 1, "data": {"status": 2}}
    resp_token = MagicMock(status_code=200)
    resp_token.json.return_value = {"data": {"access_token": "acc_x", "refresh_token": "ref_x"}}

    with patch("app.web.qr_auth.requests.get", return_value=resp_status), \
         patch("app.web.qr_auth.requests.post", return_value=resp_token):
        qr_auth._poll_qr_session(sid)

    st = qr_auth.get_qr_session_status(sid)
    assert st["status"] == "error"
    assert "持久化失败" in st["message"]

    # Pre-reserved monotonic version: slower earlier start_qr_session cannot overwrite newer concurrent start!
    qr_auth.reset_qr_sessions()
    init.openapi_115 = None
    init.bot_config["115_app_id"] = "app_test_123"
    ev_s1_in_net = threading.Event()
    ev_s2_done = threading.Event()
    results = {}

    def _mock_post(url, **kw):
        r = MagicMock(status_code=200)
        if not ev_s1_in_net.is_set():
            ev_s1_in_net.set()
            ev_s2_done.wait(timeout=5.0)
            r.json.return_value = {"data": {"uid": "uid_1", "time": "1", "sign": "s1", "qrcode": "qr1"}}
        else:
            r.json.return_value = {"data": {"uid": "uid_2", "time": "2", "sign": "s2", "qrcode": "qr2"}}
        return r

    RealThread = threading.Thread
    with patch("app.web.qr_auth.requests.post", side_effect=_mock_post), \
         patch("app.web.qr_auth.threading.Thread") as mock_thread:
        t1 = RealThread(target=lambda: results.__setitem__("s1", qr_auth.start_qr_session("app_test_123", client_ip="192.0.2.1")))
        t1.start()
        assert ev_s1_in_net.wait(timeout=3.0)
        results["s2"] = qr_auth.start_qr_session("app_test_123", client_ip="192.0.2.2")
        ev_s2_done.set()
        t1.join(timeout=5.0)

    assert results["s2"]["status"] == "waiting"
    assert results["s1"]["status"] == "cancelled"
    assert mock_thread.call_count == 1

    # Expired deadline inside commit lock discards late token response!
    qr_auth.reset_qr_sessions()
    fake_client2 = MagicMock()
    init.openapi_115 = fake_client2
    sid_exp = "qr_exp_late"
    with qr_auth._lock:
        qr_auth._session_version_seq = 1
        qr_auth._active_session_version = 1
        qr_auth._sessions[sid_exp] = {
            "session_id": sid_exp,
            "version": 1,
            "uid": "u_exp",
            "time": "1",
            "sign": "s",
            "verifier": "v",
            "qr_data_url": "data:image/png;base64,AA==",
            "status": "waiting",
            "message": "waiting",
            "created_at": time.time(),
            "deadline": time.time() + 10,
            "finished_at": None,
        }

    def _expire_during_token_exchange(url, **kw):
        with qr_auth._lock:
            qr_auth._sessions[sid_exp]["deadline"] = time.time() - 1
        r = MagicMock(status_code=200)
        r.json.return_value = {"data": {"access_token": "late_acc", "refresh_token": "late_ref"}}
        return r

    with patch("app.web.qr_auth.requests.get", return_value=resp_status), \
         patch("app.web.qr_auth.requests.post", side_effect=_expire_during_token_exchange):
        qr_auth._poll_qr_session(sid_exp)

    fake_client2.set_tokens.assert_not_called()
    assert qr_auth.get_qr_session_status(sid_exp)["status"] != "authorized"


# 27. R2 P1-11: Bootstrap password file write failure aborts WITHOUT committing password_hash/initialized
def test_27_r2_p1_11_bootstrap_password_file_write_fail_aborts_without_committing_hash(isolated_env):
    from app.core import config_store
    from app.web import auth

    cfg = config_store.build_default_config()
    cfg["web"]["password"] = ""
    cfg["web"]["password_hash"] = ""
    cfg["web"]["initialized"] = False
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    with patch("app.web.auth.atomic_write_text", side_effect=OSError("disk full on bootstrap file")):
        with pytest.raises(OSError, match="disk full"):
            auth.ensure_web_credentials(allow_auto_generate_password=True)

    # Hash and initialized MUST NOT be committed when bootstrap file write failed!
    on_disk = yaml.safe_load(isolated_env["cfg_file"].read_text(encoding="utf-8"))
    assert not on_disk["web"].get("password_hash")
    assert on_disk["web"].get("initialized") is False

    # Retry once disk is healthy -> succeeds and writes 0o600 file!
    res = auth.ensure_web_credentials(allow_auto_generate_password=True)
    assert res["bootstrap_password_file"] and os.path.isfile(res["bootstrap_password_file"])


# 28. R2 P1-12 + P1-13: Import validates password_hash, hashes plaintext pre-write, rotates session_secret, preserves omitted mcp
def test_28_r2_p1_12_p1_13_import_password_hash_validation_session_rotate_and_mcp_preserve(isolated_env):
    from app.core import config_store
    from app.web import auth

    cfg = config_store.build_default_config()
    cfg["web"].update({
        "username": "admin",
        "password": "",
        "password_hash": auth.hash_password("OldPass123!"),
        "session_secret": "old_session_secret_" + "1" * 32,
        "api_key": "t115_" + "2" * 40,
        "initialized": True,
    })
    cfg["mcp"] = {
        "enabled": False,
        "mode": "full",
        "allow_destructive": False,
        "mask_sensitive": True,
        "token": "t115_mcp_" + "3" * 40,
    }
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))
    auth.apply_imported_web_credentials()
    old_session_tok = auth.create_session_token("admin")
    assert auth.verify_session_token(old_session_tok) is not None

    # 28a. Malformed password_hash MUST be rejected in dry-run!
    with pytest.raises(ValueError, match="password_hash"):
        config_store.import_config_yaml(
            "config_version: 2\nlog_level: info\nweb:\n  password_hash: not_a_valid_hash\n",
            config_file=str(isolated_env["cfg_file"]),
        )

    # 28b. Import with new plaintext password + omitted `mcp` block:
    # - Plaintext password is hashed BEFORE atomic write (never written to disk!)
    # - `session_secret` is rotated so `old_session_tok` is immediately invalidated!
    # - Omitted `mcp` preserves `enabled=False`, `mask_sensitive=True`, `mode="full"`, `token`!
    migrated = config_store.import_config_yaml(
        "config_version: 2\nlog_level: info\nweb:\n  username: admin\n  password: NewSecretPass456!\n",
        config_file=str(isolated_env["cfg_file"]),
    )
    auth.apply_imported_web_credentials()
    raw_disk = isolated_env["cfg_file"].read_text(encoding="utf-8")
    assert "NewSecretPass456!" not in raw_disk
    assert migrated["web"]["session_secret"] != "old_session_secret_" + "1" * 32
    assert auth.verify_session_token(old_session_tok) is None
    assert auth.authenticate_user("admin", "NewSecretPass456!") is True

    assert migrated["mcp"]["enabled"] is False
    assert migrated["mcp"]["mask_sensitive"] is True
    assert migrated["mcp"]["mode"] == "full"
    assert migrated["mcp"]["token"] == "t115_mcp_" + "3" * 40


# 29. R2 P1-14 + P1-15: Example YAMLs default read_only, mcp.token == web.api_key rejected everywhere, StrictBool 422
def test_29_r2_p1_14_p1_15_mcp_token_isolation_example_yaml_and_strict_bool_422(isolated_env):
    from app.core import config_store
    from app.web import mcp, services

    # 29a. Official example YAML templates default mcp.mode to read_only
    repo_root = Path(__file__).resolve().parent
    for rel_path in ("config/config.yaml.example", "app/config.yaml.example"):
        p = repo_root / rel_path
        parsed_ex = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert parsed_ex["mcp"]["mode"] == "read_only"

    # 29b. Reject mcp.token == web.api_key across ALL entry points
    client, api_key, _, headers = _bootstrap_web_client(isolated_env)

    with pytest.raises(ValueError, match="不得与 Web API Key 相同"):
        mcp.validate_custom_mcp_token(api_key)

    r_cfg_same = client.put("/api/v1/config", json={"mcp": {"token": api_key}}, headers=headers)
    assert r_cfg_same.status_code == 422

    with pytest.raises(ValueError, match="mcp.token 不得与 web.api_key 相同"):
        config_store.import_config_yaml(
            f"config_version: 2\nlog_level: info\nmcp:\n  token: {api_key}\n",
            config_file=str(isolated_env["cfg_file"]),
        )

    ok_ver, _ = mcp.verify_mcp_token(api_key, mcp_cfg={"token": api_key})
    assert ok_ver is False

    # 29c. StrictBool rejects "yes" and 1 with HTTP 422 across MCP & CloudExtract endpoints
    assert client.patch("/api/v1/mcp/settings", json={"allow_destructive": "yes"}, headers=headers).status_code == 422
    assert client.patch("/api/v1/mcp/settings", json={"enabled": 1}, headers=headers).status_code == 422
    assert client.post(
        "/api/v1/cloud/extract/start",
        json={"pick_code": "pc1", "to_pid": "0", "extract_all": "yes"},
        headers=headers,
    ).status_code == 422
    assert client.put("/api/v1/cloud/extract/config", json={"enabled": "yes"}, headers=headers).status_code == 422
    assert client.post(
        "/api/v1/cloud/extract/cookie",
        json={"action": "test", "dry_run": 1},
        headers=headers,
    ).status_code == 422
    # Service-layer defense in depth: non-bool extract_all rejected
    with pytest.raises(services.ExtractSelectionRequiredError):
        services.start_cloud_extract_payload(pick_code="pc1", to_pid="0", extract_all="yes")  # type: ignore[arg-type]


# 30. R2 P1-18: Group chat dual-user /extract password isolation
def test_30_r2_p1_18_group_chat_dual_user_extract_password_isolation(isolated_env):
    from app.handlers import cloud_extract_handler

    cloud_extract_handler.reset_extract_tg_sessions()
    init.bot_config["allowed_user"] = [101, 202]
    chat_id = -100777

    # User 101 selects Archive A and awaits password
    sess_a = cloud_extract_handler._get_session(chat_id, 101)
    arch_a = {"pick_code": "pc_arch_A", "name": "archive_A.zip", "extractable": True}
    sess_a["items"] = [arch_a]
    q_a = MagicMock(data="cext:arch:0", answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(chat_id=chat_id, message_id=10))
    upd_a = MagicMock(callback_query=q_a, effective_user=MagicMock(id=101), effective_chat=MagicMock(id=chat_id))
    ctx_a = MagicMock(bot=MagicMock(send_message=AsyncMock()), user_data={})

    # User 202 in SAME group selects Archive B afterwards
    sess_b = cloud_extract_handler._get_session(chat_id, 202)
    arch_b = {"pick_code": "pc_arch_B", "name": "archive_B.zip", "extractable": True}
    sess_b["items"] = [arch_b]
    q_b = MagicMock(data="cext:arch:0", answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(chat_id=chat_id, message_id=11))
    upd_b = MagicMock(callback_query=q_b, effective_user=MagicMock(id=202), effective_chat=MagicMock(id=chat_id))
    ctx_b = MagicMock(bot=MagicMock(send_message=AsyncMock()), user_data={})

    with patch("app.handlers.cloud_extract_handler._is_cloud_extract_ready", return_value=True), \
         patch("app.handlers.cloud_extract_handler._push_and_preview_sync", return_value=("need_password", "<b>需密码</b>", None)), \
         patch("app.handlers.cloud_extract_handler.set_message_reaction_safe", AsyncMock()), \
         patch("app.handlers.cloud_extract_handler.clear_message_reaction_safe", AsyncMock()):
        asyncio.run(cloud_extract_handler.handle_extract_callback(upd_a, ctx_a))
        asyncio.run(cloud_extract_handler.handle_extract_callback(upd_b, ctx_b))

    # User 101 submits password -> MUST decrypt archive_A.zip (NEVER archive_B.zip!)
    pwd_calls = []

    def _capture_push(cid, item, *, secret="", user_id=None):
        pwd_calls.append((cid, item["pick_code"], secret, user_id))
        return ("ready", "<b>OK</b>", None)

    upd_pwd_a = MagicMock(
        message=MagicMock(message_id=99, text="pw_for_A"),
        effective_user=MagicMock(id=101),
        effective_chat=MagicMock(id=chat_id),
    )
    bot_mock = MagicMock(delete_message=AsyncMock(), send_message=AsyncMock(return_value=MagicMock(message_id=120)))
    with patch("app.handlers.cloud_extract_handler._push_and_preview_sync", side_effect=_capture_push), \
         patch("app.handlers.cloud_extract_handler.refresh_bottom_panel_if_exists", AsyncMock()):
        asyncio.run(cloud_extract_handler.handle_extract_password_message(upd_pwd_a, MagicMock(bot=bot_mock, user_data=ctx_a.user_data)))

    assert pwd_calls == [(chat_id, "pc_arch_A", "pw_for_A", 101)]
    # User 202's waiting state MUST still be intact!
    assert cloud_extract_handler._is_awaiting_password(chat_id, 202) is True


# 31. R2 P1-22: Video candidate missing ALL media identity fields or wrong chat/type is rejected
def test_31_r2_p1_22_video_candidate_missing_all_media_identity_rejected(isolated_env):
    from app.handlers import video_handler

    meta = {
        "chat_id": 42,
        "message_id": 500,
        "media_kind": "video",
        "file_id": "fid_target_500",
        "file_unique_id": "uid_target_500",
        "file_size": 204800,
    }

    # Candidate matching message_id + media=True but missing ALL real media identity fields -> REJECT!
    bare_candidate = SimpleNamespace(id=500, chat_id=42, media=True, video=SimpleNamespace())
    assert video_handler._match_telegram_video_message(bare_candidate, meta) is False

    # Candidate with wrong chat_id -> REJECT!
    wrong_chat = SimpleNamespace(
        id=500, chat_id=999, media=True, video=SimpleNamespace(file_unique_id="uid_target_500", file_size=204800)
    )
    assert video_handler._match_telegram_video_message(wrong_chat, meta) is False

    # Candidate with non-video media (photo) -> REJECT!
    photo_cand = SimpleNamespace(
        id=500, chat_id=42, media=True, photo=SimpleNamespace(), file_unique_id="uid_target_500"
    )
    assert video_handler._match_telegram_video_message(photo_cand, meta) is False

    # Candidate matching chat_id, message_id, video type, and real file_size/unique_id -> ACCEPT!
    valid_cand = SimpleNamespace(
        id=500, chat_id=42, media=True, video=SimpleNamespace(file_unique_id="uid_target_500", file_size=204800)
    )
    assert video_handler._match_telegram_video_message(valid_cand, meta) is True


# 32. R2 P1-23: query.answer() failure restores pending entry; post-submit panel failure NEVER restores/double-submits
def test_32_r2_p1_23_confirm_answer_fail_restores_and_post_submit_panel_fail_no_resubmit(isolated_env):
    from app.handlers import download_confirm

    init.bot_config["allowed_user"] = [42]
    init.bot_config["default_save_path"] = "/Movies/Default"
    init.bot_session = {"movie_last_save": "/Movies/Default", "user_last_save": {42: "/Movies/Default"}}

    cid = "cid_r2_commit"
    download_confirm._get_pending_file_confirmations().clear()
    download_confirm._get_completed_confirm_ids().clear()
    download_confirm._get_pending_file_confirmations()[cid] = {
        "user_id": 42,
        "chat_id": 42,
        "links": [{"link": "magnet:?xt=urn:btih:" + "9" * 40}],
        "custom_folder_name": "",
        "reaction_targets": [],
        "file_name": "test.txt",
        "state": "pending",
        "created_at": time.time(),
    }

    fake_exec = MagicMock()
    # 32a. query.answer() fails BEFORE executor.submit() -> pending entry MUST be restored!
    q_ans_fail = MagicMock(
        data=f"fconfirm:go:{cid}",
        answer=AsyncMock(side_effect=RuntimeError("telegram answer timeout")),
        message=MagicMock(chat_id=42, text="preview"),
    )
    with patch("app.handlers.download_confirm.download_executor", fake_exec), \
         patch("app.handlers.download_handler.download_executor", fake_exec):
        with pytest.raises(RuntimeError, match="answer timeout"):
            asyncio.run(
                download_confirm.handle_file_confirm_callback(
                    MagicMock(callback_query=q_ans_fail, effective_user=MagicMock(id=42)),
                    MagicMock(bot=MagicMock(), user_data={}),
                )
            )
    fake_exec.submit.assert_not_called()
    assert cid in download_confirm._get_pending_file_confirmations()
    assert download_confirm._get_pending_file_confirmations()[cid]["state"] == "pending"

    # 32b. Retry succeeds in executor.submit(), then refresh_bottom_panel_if_exists() throws -> MUST NOT restore or resubmit!
    q_ok = MagicMock(
        data=f"fconfirm:go:{cid}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=42, text="preview"),
    )
    with patch("app.handlers.download_confirm.download_executor", fake_exec), \
         patch("app.handlers.download_handler.download_executor", fake_exec), \
         patch("app.handlers.menu_handler.refresh_bottom_panel_if_exists", AsyncMock(side_effect=RuntimeError("panel err"))):
        asyncio.run(
            download_confirm.handle_file_confirm_callback(
                MagicMock(callback_query=q_ok, effective_user=MagicMock(id=42)),
                MagicMock(bot=MagicMock(), user_data={}),
            )
        )
        # Clicking again MUST NOT submit a second time!
        asyncio.run(
            download_confirm.handle_file_confirm_callback(
                MagicMock(callback_query=q_ok, effective_user=MagicMock(id=42)),
                MagicMock(bot=MagicMock(), user_data={}),
            )
        )
    assert fake_exec.submit.call_count == 1
    assert cid not in download_confirm._get_pending_file_confirmations()


# 33. R2 P1-24: panel:log blocked in group/unknown chat + URL inline creds & passkey/token/sig redacted in logs
def test_33_r2_p1_24_panel_log_group_blocked_and_url_passkey_redacted(isolated_env):
    from app.handlers import menu_callbacks, menu_state
    from app.web import mcp, services

    init.bot_config["allowed_user"] = [42]
    isolated_env["log_file"].write_text(
        "INFO dl: https://alice:SuperSecret99@tracker.example.com/get?passkey=PK_SECRET_888&token=TOK_777&sig=SIG_666&id=1\n"
        "INFO proxy: socks5h://puser:ppass@proxy.example.com:1080/ok?apikey=EMBY_AK_555\n",
        encoding="utf-8",
    )

    # 33a. URL inline creds & sensitive query params are scrubbed by BOTH mcp & services log redactors
    redacted_stream = b"".join(services.iter_redacted_log_chunks(str(isolated_env["log_file"]))).decode("utf-8")
    for sec in ("alice:SuperSecret99", "PK_SECRET_888", "TOK_777", "SIG_666", "puser:ppass", "EMBY_AK_555"):
        assert sec not in redacted_stream
        assert sec not in mcp.redact_log_secrets(isolated_env["log_file"].read_text(encoding="utf-8"))

    # 33b. Direct `_send_log_file` refuses group / channel / unknown chat types
    bot = MagicMock(send_message=AsyncMock(), send_document=AsyncMock())
    assert asyncio.run(menu_state._send_log_file(bot, -100555, chat=SimpleNamespace(type="group"))) is False
    assert asyncio.run(menu_state._send_log_file(bot, -100555, chat=SimpleNamespace(type=""))) is False
    bot.send_document.assert_not_called()

    # 33c. `panel:log` callback in group chat is blocked!
    q_grp = MagicMock(
        data="panel:log",
        answer=AsyncMock(),
        message=MagicMock(chat_id=-100555, message_id=77, chat=SimpleNamespace(id=-100555, type="supergroup")),
    )
    upd_grp = MagicMock(
        callback_query=q_grp,
        effective_user=MagicMock(id=42),
        effective_chat=SimpleNamespace(id=-100555, type="supergroup"),
    )
    with patch("app.handlers.menu_callbacks.ensure_bottom_panel", AsyncMock()), \
         patch("app.handlers.menu_callbacks.set_message_reaction_safe", AsyncMock()), \
         patch("app.handlers.menu_callbacks.clear_message_reaction_safe", AsyncMock()):
        asyncio.run(menu_callbacks.handle_panel_callback(upd_grp, MagicMock(bot=bot)))
    bot.send_document.assert_not_called()


# 34. R2 P1-25 + Frontend R2 P1-03: /auth background non-blocking + _cloud_page_cache account/version isolation
def test_34_r2_p1_25_and_fe_p1_03_auth_bg_nonblocking_and_cloud_cache_account_isolation(isolated_env):
    from app.handlers import auth_handler
    from app.web import services

    # 34a. /auth returns immediately while auth_pkce blocks in background thread (never stalls serial PTB loop)
    auth_handler.reset_active_auth_tasks()
    init.bot_config["allowed_user"] = [42]
    init.bot_config["115_app_id"] = "app_demo_1"
    auth_started = threading.Event()
    auth_release = threading.Event()

    def _blocking_auth(uid, app_id):
        auth_started.set()
        auth_release.wait(timeout=5.0)
        return True

    fake_115 = MagicMock()
    fake_115.auth_pkce.side_effect = _blocking_auth
    init.openapi_115 = fake_115

    async def _run_auth_nonblocking():
        msg = MagicMock(message_id=10, reply_text=AsyncMock())
        upd = MagicMock(message=msg, effective_user=MagicMock(id=42), effective_chat=SimpleNamespace(id=42, type="private"))
        bot = MagicMock(send_message=AsyncMock())
        ctx = MagicMock(bot=bot)

        t0 = time.monotonic()
        with patch("app.handlers.auth_handler.set_message_reaction_safe", AsyncMock()):
            ret = await auth_handler.auth_pkce_115(upd, ctx)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.5  # Returned immediately without waiting for blocking auth_pkce!
            assert ret == auth_handler.ConversationHandler.END

            # Duplicate /auth while still active is rejected cleanly
            msg2 = MagicMock(message_id=11, reply_text=AsyncMock())
            upd2 = MagicMock(message=msg2, effective_user=MagicMock(id=42), effective_chat=SimpleNamespace(id=42, type="private"))
            await auth_handler.auth_pkce_115(upd2, ctx)
            assert "已有进行中" in msg2.reply_text.await_args.args[0]

            auth_release.set()
            # Wait for background task to complete cleanly
            with auth_handler._AUTH_TASKS_LOCK:
                bg = auth_handler._ACTIVE_AUTH_TASKS.get(42)
            if bg is not None:
                await asyncio.wait_for(bg, timeout=3.0)
            assert any("授权成功" in str(c.kwargs.get("text") or "") for c in bot.send_message.await_args_list)

    asyncio.run(_run_auth_nonblocking())
    auth_handler.reset_active_auth_tasks()

    # 34b. Frontend R2 P1-03 backend: _cloud_page_cache isolates accounts & rejects stale in-flight writeback
    services.invalidate_cloud_tasks_cache()
    acct_a = SimpleNamespace(access_token="acc_A", refresh_token="ref_A", user_id="1001")
    acct_b = SimpleNamespace(access_token="acc_B", refresh_token="ref_B", user_id="2002")
    init.openapi_115 = acct_a

    # Simulate in-flight fetch for Account A during which Account switches to Account B + invalidates cache!
    def _stale_fetch(page=1):
        init.openapi_115 = acct_b
        services.invalidate_cloud_tasks_cache()
        return ([{"info_hash": "ih_a", "name": "TaskFromAccountA", "status": 2, "percentDone": 100}], 1, 1)

    with patch("app.web.services._fetch_cloud_tasks_page", side_effect=_stale_fetch):
        res_a = services.get_cloud_tasks_payload(page=1, force=False)
        # R5 R4-P1-01: Account switched mid-flight -> MUST NOT return ok=True or Account A's stale tasks!
        assert res_a["ok"] is False
        assert res_a.get("account_switched") is True
        assert res_a["tasks"] == []

    # Account B MUST NOT receive Account A's stale cached tasks!
    with patch(
        "app.web.services._fetch_cloud_tasks_page",
        return_value=([{"info_hash": "ih_b", "name": "TaskFromAccountB", "status": 2, "percentDone": 100}], 1, 1),
    ) as mock_fetch_b:
        res_b = services.get_cloud_tasks_payload(page=1, force=False)
        assert res_b["cached"] is False
        assert res_b["tasks"][0]["name"] == "TaskFromAccountB"
        mock_fetch_b.assert_called_once()


# =============================================================================
# ==================== ROUND 3 FINAL RE-AUDIT REGRESSION SUITE ================
# =============================================================================

# 35. R3 P0-01 + R3-P1-01: Symlink/inode lstat guard in backup prune + unified 3-step rollback & exact backup path on rollback fail
def test_35_r3_p0_01_p1_01_sync_lstat_symlink_inode_guard_and_unified_rollback(isolated_env):
    from app.handlers import sync_handler

    base_dir = isolated_env["tmp_path"]
    strm_root = base_dir / "strm"
    mount_root = base_dir / "mount"
    target_dir = strm_root / "Movies" / "R3"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "orig.strm").write_text("/mount/orig.mkv", encoding="utf-8")

    # 35a. Initial sync creates manifest record with st_dev & st_ino
    sync_handler._stage_and_swap_strm_files(
        strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/R3"), ["V1.mkv"]
    )
    backup_area = strm_root / ".tg115_sync_backups"
    manifest_file = backup_area / "manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    rec0 = manifest["backups"][str(target_dir.resolve())][0]
    assert isinstance(rec0["st_dev"], int) and isinstance(rec0["st_ino"], int)

    # Inject a symlink entry & an inode-mismatched entry as older records into manifest.json
    outside_precious = base_dir / "outside_precious_dir"
    outside_precious.mkdir(parents=True, exist_ok=True)
    (outside_precious / "keep.txt").write_text("SACRED", encoding="utf-8")

    symlink_bak = backup_area / "R3_sym_attack"
    os.symlink(str(outside_precious), str(symlink_bak))

    replaced_bak = backup_area / "R3_inode_mismatch"
    replaced_bak.mkdir(parents=True, exist_ok=True)
    (replaced_bak / "keep_real.txt").write_text("KEEP_ME", encoding="utf-8")
    real_st = os.lstat(str(replaced_bak))

    manifest["backups"][str(target_dir.resolve())] = [
        {
            "backup_name": symlink_bak.name,
            "target_dir": str(target_dir.resolve()),
            "backup_path": str(symlink_bak),
            "st_dev": real_st.st_dev,
            "st_ino": real_st.st_ino,
            "created_at": 1,
        },
        {
            "backup_name": replaced_bak.name,
            "target_dir": str(target_dir.resolve()),
            "backup_path": str(replaced_bak),
            "st_dev": real_st.st_dev,
            "st_ino": real_st.st_ino + 999999,  # mismatched inode!
            "created_at": 2,
        },
        rec0,
    ]
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    # Run another sync -> prune MUST skip symlink AND skip inode-mismatched dir!
    sync_handler._stage_and_swap_strm_files(
        strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/R3"), ["V2.mkv"]
    )
    assert (outside_precious / "keep.txt").read_text(encoding="utf-8") == "SACRED"
    assert (replaced_bak / "keep_real.txt").read_text(encoding="utf-8") == "KEEP_ME"

    # 35b. R3-P1-01: Manifest write failure after moving target -> backup MUST immediately restore target_dir!
    with patch("app.handlers.sync_handler._record_sync_backup", side_effect=OSError("disk full on manifest")):
        with pytest.raises(OSError, match="disk full"):
            sync_handler._stage_and_swap_strm_files(
                strm_root.resolve(), mount_root.resolve(), target_dir.resolve(), Path("Movies/R3"), ["V3.mkv"]
            )
    assert (target_dir / "V2.strm").exists()
    assert not (target_dir / "V3.strm").exists()

    # 35c. R3-P1-01: When rollback ALSO fails, handler MUST expose exact backup path & NEVER claim "本地 strm 未受影响"
    init.bot_config = {
        "allowed_user": [42],
        "mount_root": str(mount_root),
        "strm_root": str(strm_root),
        "category_folder": [
            {"name": "movies", "display_name": "电影", "path_map": [{"name": "R3", "path": "/Movies/R3"}]}
        ],
    }
    fake_115 = MagicMock()
    fake_115.get_sync_dir.return_value = ["V4.mkv"]
    init.openapi_115 = fake_115

    real_rename = os.rename
    rename_n = {"n": 0}

    def _fail_swap_and_restore(src, dst):
        rename_n["n"] += 1
        if rename_n["n"] == 1:
            return real_rename(src, dst)  # target -> backup succeeds
        raise OSError("rename broken for swap & restore")

    q_fail = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
    with patch("app.handlers.sync_handler.os.rename", side_effect=_fail_swap_and_restore):
        asyncio.run(
            sync_handler.select_sub_category_sync(
                MagicMock(callback_query=q_fail, effective_user=MagicMock(id=42)),
                MagicMock(user_data={}),
            )
        )
    reply_txt = q_fail.edit_message_text.await_args.kwargs["text"]
    assert "本地 strm 未受影响" not in reply_txt
    assert ".tg115_sync_backups" in reply_txt and "手动" in reply_txt and "备份路径" in reply_txt


# 36. R3 P0-02: Real create_dir_for_file_with_id chain, shared dir parent_cid drift guard, AV missing parent_id & ID-based rename
def test_36_r3_p0_02_batch_create_dir_with_id_parent_drift_and_av_parent_id_rename_by_id(isolated_env):
    from app.handlers import av_download_handler, download_batch

    m1 = "magnet:?xt=urn:btih:" + "1" * 40
    m2 = "magnet:?xt=urn:btih:" + "2" * 40

    # 36a. download_batch calls create_dir_for_file_with_id and preserves authentic CID; empty CID skips clean (no get_file_info forgery!)
    fake_no_cid = MagicMock()
    fake_no_cid.create_dir_for_file_with_id.return_value = (True, True, "")  # empty CID!
    fake_no_cid.get_file_info.return_value = {"file_id": "forged_path_cid_999"}
    fake_no_cid.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [
            {"url": m1, "status": "created", "owned_by_current_submit": True},
            {"url": m2, "status": "created", "owned_by_current_submit": True},
        ],
    }
    fake_no_cid.get_offline_tasks_for_links.return_value = [
        {"url": m1, "name": "A", "status": 2, "percentDone": 100, "info_hash": "1" * 40, "file_id": "f1"},
        {"url": m2, "name": "B", "status": 2, "percentDone": 100, "info_hash": "2" * 40, "file_id": "f2"},
    ]
    init.openapi_115 = fake_no_cid
    init.bot_config["create_strm"] = False

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}], "/Movies", 42, "DedicatedNoCid", notify_tg=False
        )
    fake_no_cid.create_dir_for_file_with_id.assert_called_once_with("/Movies", "DedicatedNoCid")
    fake_no_cid.batch_auto_clean.assert_not_called()

    # With authentic non-empty CID returned by create_dir_for_file_with_id -> passes exact CID & verified IDs to batch_auto_clean
    fake_with_cid = MagicMock()
    fake_with_cid.create_dir_for_file_with_id.return_value = (True, True, "cid_authentic_777")
    fake_with_cid.get_file_info.return_value = {"file_id": "cid_authentic_777"}
    fake_with_cid.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_authentic_777",
        "results": [
            {"url": m1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_authentic_777"},
            {"url": m2, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_authentic_777"},
        ],
    }
    ded_calls = {"n": 0}

    def _ded_tasks(urls, **kw):
        ded_calls["n"] += 1
        if ded_calls["n"] == 1:
            return []
        return [
            {"url": m1, "name": "A", "status": 2, "percentDone": 100, "info_hash": "1" * 40, "file_id": "f1", "wp_path_id": "cid_authentic_777"},
            {"url": m2, "name": "B", "status": 2, "percentDone": 100, "info_hash": "2" * 40, "file_id": "f2", "wp_path_id": "cid_authentic_777"},
        ]

    fake_with_cid.get_offline_tasks_for_links.side_effect = _ded_tasks
    init.openapi_115 = fake_with_cid

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}], "/Movies", 42, "DedicatedRealCid", notify_tg=False
        )
    fake_with_cid.batch_auto_clean.assert_called_once()
    assert fake_with_cid.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "cid_authentic_777"
    assert set(fake_with_cid.batch_auto_clean.call_args.kwargs["verified_new_file_ids"]) == {"f1", "f2"}

    # 36b. Shared dir parent CID changes between pre-submit and post-download -> skips batch_auto_clean!
    fake_drift = MagicMock()
    fake_drift.get_file_info.side_effect = [
        {"file_id": "cid_before_100"},
        {"file_id": "cid_after_999_REPLACED"},
    ]
    fake_drift.get_file_list.return_value = []
    fake_drift.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [
            {"url": m1, "status": "created", "owned_by_current_submit": True},
            {"url": m2, "status": "created", "owned_by_current_submit": True},
        ],
    }
    # Only m1 matched -> m2 unmatched triggers post-download get_file_info -> detects parent CID drift!
    fake_drift.get_offline_tasks_for_links.return_value = [
        {"url": m1, "name": "NewItem", "status": 2, "percentDone": 100, "file_id": "fid_new_1", "wp_path_id": "cid_before_100"}
    ]
    init.openapi_115 = fake_drift

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.handlers.download_batch.POLL_MISSING_GRACE_ROUNDS", 0), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}], "/SharedDrift", 42, "", notify_tg=False, folder_strategy="none"
        )
    fake_drift.batch_auto_clean.assert_not_called()

    # 36c. AV handler: missing parent_id -> MUST skip BOTH rename & auto_clean!
    fake_av_no_pid = MagicMock()
    fake_av_no_pid.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_nopid": {"file_id": "cid_new_nopid"},  # parent_id missing!
    }.get(p)
    fake_av_no_pid.get_file_list.return_value = []
    fake_av_no_pid.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m1, "status": "created", "owned_by_current_submit": True}],
    }
    fake_av_no_pid.check_offline_download_success.return_value = (True, "raw_nopid")
    fake_av_no_pid.rename_file_by_id_with_detail.return_value = (True, "")
    fake_av_no_pid.get_offline_tasks_for_links.return_value = []
    init.openapi_115 = fake_av_no_pid

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "T")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m1}], "SSIS-801", "/AV", 42)
    fake_av_no_pid.rename_file_by_id_with_detail.assert_not_called()
    fake_av_no_pid.rename.assert_not_called()
    fake_av_no_pid.auto_clean.assert_not_called()

    # 36d. AV handler: verified parent_id & cloud task binding -> calls ID-based rename_file_by_id_with_detail (NOT path-based rename!)
    fake_av_id = MagicMock()
    fake_av_id.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_ok": {"file_id": "cid_new_ok", "parent_id": "cid_av_root"},
        "/AV/SSIS-802": {"file_id": "cid_new_ok", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av_id.get_file_list.return_value = []
    fake_av_id.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_av_root",
        "results": [{"url": m1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_av_root"}],
    }
    fake_av_id.check_offline_download_success.return_value = (True, "raw_ok")
    fake_av_id.rename_file_by_id_with_detail.return_value = (True, "")
    av36_calls = {"n": 0}

    def _av36_tasks(urls, **kw):
        av36_calls["n"] += 1
        if av36_calls["n"] == 1:
            return []
        return [{"url": m1, "status": 2, "percentDone": 100, "info_hash": "1" * 40, "file_id": "cid_new_ok", "wp_path_id": "cid_av_root"}]

    fake_av_id.get_offline_tasks_for_links.side_effect = _av36_tasks
    init.openapi_115 = fake_av_id

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "T")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m1}], "SSIS-802", "/AV", 42)
    fake_av_id.rename_file_by_id_with_detail.assert_called_once_with("cid_new_ok", "SSIS-802")
    fake_av_id.rename.assert_not_called()
    fake_av_id.auto_clean.assert_called_once()


# 37. R3 P0-03: X-API-Key normalization, query whitelist strip, omit theme_options, recursive preserve dict proxy & theme_options
def test_37_r3_p0_03_x_api_key_strip_omit_theme_options_and_recursive_dict_proxy_preserve(isolated_env):
    from app.core import config_store

    cfg = config_store.build_default_config()
    cfg["log_level"] = "info"
    cfg["proxy"] = {
        "http": "http://puser:ppass@proxy.example.com:8080?X-API-Key=PROXY_XKEY_111",
        "https": "https://puser:ppass@proxy.example.com:8443?auth-token=PROXY_AUTH_222",
        "X-API-Key": "PROXY_DICT_XKEY_333",
        "password": "PROXY_DICT_PASS_444",
    }
    cfg["web"]["initialized"] = True
    cfg["web"]["api_key"] = "t115_" + "c" * 40
    cfg["web"]["theme_store_url"] = "https://store.example.com/catalog.json?X-API-Key=STORE_XKEY_555&v=2"
    cfg["web"]["theme_options"] = {
        "custom-theme": {
            "X-API-Key": "THEME_XKEY_666",
            "auth-token": "THEME_AUTH_777",
            "endpoint": "https://u:p@api.example.com/hook?x_api_key=HOOK_XKEY_888",
            "title": "PublicTitle",
        }
    }
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    exported = config_store.export_config_yaml()
    for secret_str in (
        "puser",
        "ppass",
        "PROXY_XKEY_111",
        "PROXY_AUTH_222",
        "PROXY_DICT_XKEY_333",
        "PROXY_DICT_PASS_444",
        "STORE_XKEY_555",
        "THEME_XKEY_666",
        "THEME_AUTH_777",
        "HOOK_XKEY_888",
        "PublicTitle",
    ):
        assert secret_str not in exported

    exp_parsed = yaml.safe_load(exported)
    assert exp_parsed["web"]["theme_store_url"] == "https://store.example.com/catalog.json?v=2"
    assert "theme_options" not in exp_parsed["web"]
    assert exp_parsed["proxy"] == {
        "http": "http://proxy.example.com:8080",
        "https": "https://proxy.example.com:8443",
    }

    # Re-importing the safe-exported YAML MUST recursively restore dict proxy & theme_options credentials!
    restored = config_store.import_config_yaml(exported, config_file=str(isolated_env["cfg_file"]))
    assert restored["proxy"]["http"] == "http://puser:ppass@proxy.example.com:8080?X-API-Key=PROXY_XKEY_111"
    assert restored["proxy"]["https"] == "https://puser:ppass@proxy.example.com:8443?auth-token=PROXY_AUTH_222"
    assert restored["proxy"]["X-API-Key"] == "PROXY_DICT_XKEY_333"
    assert restored["proxy"]["password"] == "PROXY_DICT_PASS_444"
    assert restored["web"]["theme_store_url"] == "https://store.example.com/catalog.json?X-API-Key=STORE_XKEY_555&v=2"
    assert restored["web"]["theme_options"]["custom-theme"]["X-API-Key"] == "THEME_XKEY_666"
    assert restored["web"]["theme_options"]["custom-theme"]["auth-token"] == "THEME_AUTH_777"
    assert restored["web"]["theme_options"]["custom-theme"]["endpoint"] == "https://u:p@api.example.com/hook?x_api_key=HOOK_XKEY_888"


# 38. R3 P1-04 + R3 P1-05: Initial-absent -> late_existing conflict abort + recovery_persisted=False warning + reconcile helper
def test_38_r3_p1_04_p1_05_overwrite_late_existing_conflict_recovery_persisted_and_reconcile(isolated_env):
    from app.core.open_115 import RateLimitAPIError
    from app.web import services

    # 38a. Initial pre-check sees NO file -> inside lock a same-name file appears -> MUST return conflict without overwriting/deleting!
    fake_late = MagicMock()
    fake_late.get_file_info_by_id.return_value = {"file_id": "200", "file_name": "Dir", "file_category": "0"}
    scan_n = {"n": 0}

    def _late_list(params):
        scan_n["n"] += 1
        if scan_n["n"] == 1:
            return []  # initial check: absent!
        return [{"fid": "999", "pid": "200", "fn": "race.txt", "fc": "1", "fs": 10}]

    fake_late.get_file_list.side_effect = _late_list
    init.openapi_115 = fake_late

    res_late = services.upload_cloud_file_payload(
        file_name="race.txt",
        content_bytes=b"hello",
        to_cid="200",
        overwrite=True,
    )
    assert res_late["ok"] is False
    assert res_late["uploaded"] is False
    assert res_late["stage"] == "verify_target_conflict"
    fake_late.upload_file_to_cid.assert_not_called()
    fake_late.rename_file_by_id_with_detail.assert_not_called()
    fake_late.delete_files_by_ids.assert_not_called()

    # 38b. Rollback fails under 770004 AND recovery journal disk write fails -> recovery_persisted=False + ⚠️ warning (no false claim!)
    fake_rec = MagicMock()
    fake_rec.token_version = 1
    fake_rec.refresh_token = "rt_38"
    fake_rec.access_token = "at_38"
    fake_rec.get_file_info_by_id.return_value = {"file_id": "200", "file_name": "Dir", "file_category": "0"}
    temp_38b = {"name": ""}

    def _upload_38b(**kw):
        temp_38b["name"] = kw["file_name"]
        return {"ok": True, "file_id": "99", "instant_upload": False}

    fake_rec.upload_file_to_cid.side_effect = _upload_38b
    fake_rec.get_file_list.side_effect = lambda params: (
        [{"fid": "88", "pid": "200", "fn": "doc.txt", "fc": "1", "fs": 20}]
        + ([{"fid": "99", "pid": "200", "fn": temp_38b["name"], "fc": "1", "fs": 8}] if temp_38b["name"] else [])
    )
    ren_calls = {"n": 0}

    def _ren_fail_770004(fid, new_name):
        ren_calls["n"] += 1
        if ren_calls["n"] == 1:
            return (True, "")  # backup rename succeeds
        raise RateLimitAPIError(code=770004, api_message="rate limited")

    fake_rec.rename_file_by_id_with_detail.side_effect = _ren_fail_770004
    init.openapi_115 = fake_rec

    with patch("app.core.config_store.atomic_write_text", side_effect=OSError("read-only disk")):
        res_fail = services.upload_cloud_file_payload(
            file_name="doc.txt",
            content_bytes=b"new data",
            to_cid="200",
            overwrite=True,
        )
    assert res_fail["ok"] is False
    assert res_fail["partial"] is True
    assert res_fail["recovery_persisted"] is False
    assert res_fail["rollback"]["recovery_persisted"] is False
    assert "⚠️" in res_fail["error"]
    assert "已写入待恢复记录" not in res_fail["error"]
    assert "99" in res_fail["error"] and "88" in res_fail["error"]

    # 38c. Normal persistence writes record -> post-cooldown reconcile_pending_overwrite_recoveries() restores backup & marks resolved!
    ren_calls["n"] = 0
    res_persisted = services.upload_cloud_file_payload(
        file_name="doc.txt",
        content_bytes=b"new data",
        to_cid="200",
        overwrite=True,
    )
    assert res_persisted["recovery_persisted"] is True
    assert res_persisted["rollback"]["recovery_persisted"] is True
    bak_name = res_persisted["backup_file_name"]

    # Simulate post-cooldown state: target slot empty, backup 88 present -> reconcile restores it & post-verifies!
    dir_38c = [{"fid": "88", "pid": "200", "fn": bak_name, "fc": "1", "fs": 20}]
    fake_rec.get_file_list.side_effect = lambda params: list(dir_38c)
    fake_rec.rename_file_by_id_with_detail.reset_mock()

    def _ren_38c(fid, new_name, **_kw):
        for it in dir_38c:
            if it["fid"] == str(fid):
                it["fn"] = new_name
        return (True, "")

    fake_rec.rename_file_by_id_with_detail.side_effect = _ren_38c
    rec_res = services.reconcile_pending_overwrite_recoveries()
    assert rec_res["ok"] is True
    assert rec_res["resolved"] == 1
    assert rec_res["pending"] == 0
    assert fake_rec.rename_file_by_id_with_detail.call_count == 1
    assert fake_rec.rename_file_by_id_with_detail.call_args.args == ("88", "doc.txt")

    # 38d. Unresolved recovery records MUST NEVER be silently truncated even when >105 resolved records exist!
    rec_path = services.get_cloud_overwrite_recovery_file_path()
    bulk = [{"recovery_id": f"unres_{i}", "status": "deferred_rate_limited"} for i in range(110)]
    bulk.extend({"recovery_id": f"res_{i}", "status": "resolved"} for i in range(120))
    with services._overwrite_recovery_lock:
        services._save_overwrite_recovery_records_locked(rec_path, bulk)
    saved_recs = json.loads(Path(rec_path).read_text(encoding="utf-8"))["records"]
    saved_unres = [r for r in saved_recs if r["status"] != "resolved"]
    saved_res = [r for r in saved_recs if r["status"] == "resolved"]
    assert len(saved_unres) == 110
    assert len(saved_res) == 100


# 39. R3 P1-06: Request-scoped submit detail immune to concurrent last_offline_submit_detail overwrite + AV unknown status skip
def test_39_r3_p1_06_request_scoped_submit_detail_and_av_unknown_status_guard(isolated_env):
    from app.handlers import av_download_handler, download_batch

    m_reused = "magnet:?xt=urn:btih:" + "a" * 40
    m_new = "magnet:?xt=urn:btih:" + "b" * 40

    # 39a. Batch submit uses request-scoped return value even when shared `last_offline_submit_detail` is overwritten!
    fake_batch = MagicMock()
    fake_batch.get_file_info.return_value = {"file_id": "cid_s"}
    fake_batch.get_file_list.return_value = []

    def _batch_with_detail(urls, path):
        # Simulate another thread clobbering shared `last_offline_submit_detail` with all-created!
        fake_batch.last_offline_submit_detail = {
            "results": [{"url": u, "status": "created", "owned_by_current_submit": True} for u in urls],
            "newly_created_urls": list(urls),
            "preexisting_urls": [],
        }
        return {
            "ok": True,
            "wp_path_id": "cid_s",
            "results": [
                {"url": m_reused, "status": "existing_done", "owned_by_current_submit": False, "wp_path_id": "cid_s"},
                {"url": m_new, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_s"},
            ],
            "newly_created_urls": [m_new],
            "preexisting_urls": [m_reused],
        }

    fake_batch.offline_download_specify_path_batch_with_detail.side_effect = _batch_with_detail
    fake_batch.get_offline_tasks_for_links.side_effect = [
        [],
        [
            {"url": m_reused, "name": "OldDone", "status": 2, "percentDone": 100, "info_hash": "a" * 40, "file_id": "f_old", "wp_path_id": "cid_s"},
            {"url": m_new, "name": "BrandNew", "status": 2, "percentDone": 100, "info_hash": "b" * 40, "file_id": "f_new", "wp_path_id": "cid_s"},
        ],
    ]
    init.openapi_115 = fake_batch
    init.bot_config["create_strm"] = False

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m_reused}, {"link": m_new}], "/Shared", 42, "", notify_tg=False, folder_strategy="none"
        )
    deleted_hashes = [c.args[0] for c in fake_batch.del_faild_offline_task.call_args_list]
    assert deleted_hashes == ["b" * 40]  # ONLY m_new deleted; m_reused strictly protected despite clobbered shared field!

    # 39b. AV cleanup MUST NOT delete tasks with unknown status (status=None / unexpected) or owned_by_current_submit=False!
    fake_av = MagicMock()
    fake_av.get_file_info.return_value = {"file_id": "cid_av"}
    fake_av.get_file_list.return_value = []
    fake_av.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_new, "status": "created", "owned_by_current_submit": True}],
        "newly_created_urls": [m_new],
    }
    fake_av.check_offline_download_success.return_value = (False, "")
    # Unknown status (status=None, percentDone=0) -> MUST NOT be deleted!
    fake_av.get_offline_tasks_for_links.return_value = [
        {"url": m_new, "info_hash": "b" * 40, "status": None, "percentDone": 0}
    ]
    init.openapi_115 = fake_av

    with patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m_new}], "SSIS-900", "/AV", 42)
    fake_av.del_faild_offline_task.assert_not_called()


# 40. R3 P1-08: Outer download_tasks_batch finally skips mark_pending_items_failed when fallback DB persistence fails
def test_40_r3_p1_08_outer_finally_skips_mark_pending_failed_on_fallback_db_error(isolated_env):
    from app.core import batch_task_manager
    from app.handlers import download_batch

    m1 = "magnet:?xt=urn:btih:" + "7" * 40
    m2 = "magnet:?xt=urn:btih:" + "8" * 40
    fake_fb = MagicMock()
    fake_fb.create_dir_for_file_with_id.return_value = (False, False, "")
    fake_fb.get_file_info.return_value = {"file_id": "cid_parent"}
    init.openapi_115 = fake_fb

    with patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=False), \
         patch("app.core.batch_task_manager.update_group_target_path", return_value=False), \
         patch("app.core.batch_task_manager.mark_pending_items_failed") as mock_mark_failed, \
         patch("app.core.batch_task_manager.mark_group_items_path_unconfirmed", wraps=getattr(batch_task_manager, "mark_group_items_path_unconfirmed", None)) as mock_unconfirmed, \
         patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch.download_tasks_batch(
            [{"link": m1}, {"link": m2}],
            "/Movies/Parent",
            42,
            "PlannedSub",
            notify_tg=False,
        )
    mock_mark_failed.assert_not_called()
    if hasattr(batch_task_manager, "mark_group_items_path_unconfirmed"):
        mock_unconfirmed.assert_called_once()
    fake_fb.offline_download_specify_path_batch_with_detail.assert_not_called()
    fake_fb.offline_download_specify_path_batch.assert_not_called()


# 41. R3 P1-11 + R3 P1-12: SQLite cache failure preserves .web_initial_password; YAML password change force-rotates session_secret
def test_41_r3_p1_11_p1_12_bootstrap_keeps_file_on_sqlite_fail_and_import_always_rotates_session_secret(isolated_env):
    from app.core import config_store
    from app.web import auth

    # 41a. R3 P1-11: YAML commit succeeds + SQLite cache write fails -> .web_initial_password MUST be preserved!
    cfg = config_store.build_default_config()
    cfg["web"]["password"] = ""
    cfg["web"]["password_hash"] = ""
    cfg["web"]["initialized"] = True
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    real_set_setting = auth.set_setting

    def _fail_only_pwd_hash_cache(k, v):
        if k == auth.WEB_PASSWORD_HASH_KEY:
            raise RuntimeError("sqlite cache locked")
        return real_set_setting(k, v)

    with patch("app.web.auth.set_setting", side_effect=_fail_only_pwd_hash_cache):
        res = auth.ensure_web_credentials(allow_auto_generate_password=True)
    boot_file = res["bootstrap_password_file"]
    assert boot_file and os.path.exists(boot_file)
    assert init.bot_config["web"]["password_hash"].startswith("pbkdf2_sha256$")

    # 41b. R3 P1-12: Import YAML changing password hash WHILE passing the OLD session_secret STILL force-rotates session_secret!
    old_secret = init.bot_config["web"]["session_secret"]
    assert old_secret
    new_hash = auth.hash_password("BrandNewPass999!")
    yaml_with_old_secret = yaml.safe_dump({
        "log_level": "info",
        "web": {
            "username": "admin",
            "password_hash": new_hash,
            "session_secret": old_secret,
        },
    })
    updated = config_store.import_config_yaml(yaml_with_old_secret, config_file=str(isolated_env["cfg_file"]))
    assert updated["web"]["password_hash"] == new_hash
    assert updated["web"]["session_secret"] != old_secret
    assert len(updated["web"]["session_secret"]) >= 32


# 42. R3 P1-13 + R3 P1-15: Explicit mcp null rejected; DELETE delete_source=yes/1/on -> 422; clean_policy.switch strict check
def test_42_r3_p1_13_p1_15_mcp_explicit_null_strict_delete_query_and_clean_policy_switch(isolated_env):
    from app.core import config_store

    client, _, _, headers = _bootstrap_web_client(isolated_env)

    # 42a. R3 P1-13: Explicit `mcp: null` and `mcp.<control>: null` MUST be rejected by dry-run validation!
    for bad_doc in (
        {"log_level": "info", "mcp": None},
        {"log_level": "info", "mcp": {"enabled": None}},
        {"log_level": "info", "mcp": {"mode": None}},
        {"log_level": "info", "mcp": {"allow_destructive": None}},
        {"log_level": "info", "mcp": {"mask_sensitive": None}},
    ):
        with pytest.raises(ValueError):
            config_store.import_config_yaml(yaml.safe_dump(bad_doc), config_file=str(isolated_env["cfg_file"]))

    # 42b. R3 P1-15: clean_policy.switch strict validation
    for bad_sw in ("yes", "1", 1, None, "maybe"):
        with pytest.raises(ValueError, match="clean_policy.switch"):
            config_store.validate_config_dry_run({"log_level": "info", "clean_policy": {"switch": bad_sw}})
    for good_sw in (True, False, "on", "off", "true", "false"):
        config_store.validate_config_dry_run({"log_level": "info", "clean_policy": {"switch": good_sw}})

    # 42c. R3 P1-15: DELETE /api/v1/cloud/tasks/{info_hash} strictly accepts ONLY true/false (rejects yes/1/on with 422!)
    fake_115 = MagicMock()
    fake_115.del_faild_offline_task.return_value = True
    init.openapi_115 = fake_115

    for bad_qs in ("delete_source=yes", "delete_source=1", "delete_source=on", "delete_source_file=yes", "delete_source_file=1"):
        r_bad = client.delete(f"/api/v1/cloud/tasks/{'a' * 40}?{bad_qs}", headers=headers)
        assert r_bad.status_code == 422
    fake_115.del_faild_offline_task.assert_not_called()

    r_ok = client.delete(f"/api/v1/cloud/tasks/{'a' * 40}?delete_source=true", headers=headers)
    assert r_ok.status_code == 200 and r_ok.json()["delete_source"] is True
    fake_115.del_faild_offline_task.assert_called_once_with("a" * 40, True)


# 43. R3 P1-22: video_handler rejects missing chat_id, missing media_kind, and file_size-only matches
def test_43_r3_p1_22_video_handler_mandatory_chat_media_type_and_no_size_only_match(isolated_env):
    from app.handlers import video_handler

    meta = {
        "chat_id": 100,
        "message_id": 777,
        "media_kind": "video",
        "file_id": "FID_REAL",
        "file_unique_id": "UNIQ_REAL",
        "file_size": 55555,
        "mime_type": "video/mp4",
        "file_name": "demo.mp4",
        "duration": 120,
    }

    # Missing chat_id -> REJECT
    msg_no_chat = SimpleNamespace(
        id=777, media=True, video=True, file_id="FID_REAL", file_unique_id="UNIQ_REAL",
        file=SimpleNamespace(size=55555, name="demo.mp4", mime_type="video/mp4"),
    )
    assert video_handler._match_telegram_video_message(msg_no_chat, meta) is False

    # Missing media_kind -> REJECT
    msg_no_kind = SimpleNamespace(
        id=777, chat_id=100, media=True, file_id="FID_REAL", file_unique_id="UNIQ_REAL",
        file=SimpleNamespace(size=55555, name="demo.mp4", mime_type="video/mp4"),
    )
    assert video_handler._match_telegram_video_message(msg_no_kind, meta) is False

    # Size-only match (no file_unique_id, no file_id, no mime_type/name/duration composite) -> REJECT
    msg_size_only = SimpleNamespace(
        id=777, chat_id=100, media=True, video=True, file=SimpleNamespace(size=55555),
    )
    assert video_handler._match_telegram_video_message(msg_size_only, meta) is False

    # Cross-client MTProto composite match (chat_id + msg_id + media_kind + size + mime_type + duration) -> ACCEPT
    msg_composite = SimpleNamespace(
        id=777, chat_id=100, media=True, video=True,
        file=SimpleNamespace(size=55555, mime_type="video/mp4", duration=120),
    )
    assert video_handler._match_telegram_video_message(msg_composite, meta) is True


# 44. R3 P1-23: CancelledError restores claimed confirmation + cat menu send failure resets cat_prompted=False
def test_44_r3_p1_23_download_confirm_cancelled_error_and_cat_prompted_reset(isolated_env):
    from app.handlers import download_confirm

    init.bot_config["allowed_user"] = [42]
    init.bot_config["default_save_path"] = "/Movies/Default"
    init.pending_file_confirmations = {}
    init.completed_file_confirmations = None

    async def _run_cases():
        # 44a. CancelledError during query.answer() MUST restore claimed pending confirmation!
        cid = download_confirm._register_pending_submission(
            user_id=42,
            chat_id=100,
            links=[{"link": "magnet:?xt=urn:btih:" + "9" * 40, "type": "magnet"}],
            custom_folder_name="CancelRestore",
            reaction_targets=[],
            file_name="cancel.txt",
        )
        q_cancel = MagicMock(
            data=f"fconfirm:go:{cid}",
            answer=AsyncMock(side_effect=asyncio.CancelledError()),
            message=MagicMock(chat_id=100, text="preview"),
        )
        upd = MagicMock(callback_query=q_cancel, effective_user=MagicMock(id=42))
        ctx = MagicMock(bot=MagicMock(send_message=AsyncMock()), user_data={})

        with pytest.raises(asyncio.CancelledError):
            await download_confirm.handle_file_confirm_callback(upd, ctx)
        assert cid in init.pending_file_confirmations
        assert init.pending_file_confirmations[cid]["state"] == "pending"

        # 44b. Category selection (`cat`) send_message failure MUST reset cat_prompted=False so user can retry!
        q_cat = MagicMock(
            data=f"fconfirm:cat:{cid}",
            answer=AsyncMock(),
            edit_message_caption=AsyncMock(),
            message=MagicMock(chat_id=100, text="preview"),
        )
        upd_cat = MagicMock(callback_query=q_cat, effective_user=MagicMock(id=42))
        ctx_cat = MagicMock(bot=MagicMock(send_message=AsyncMock(side_effect=RuntimeError("tg send fail"))), user_data={})
        with pytest.raises(RuntimeError, match="tg send fail"):
            await download_confirm.handle_file_confirm_callback(upd_cat, ctx_cat)
        assert init.pending_file_confirmations[cid]["cat_prompted"] is False

    asyncio.run(_run_cases())


# 45. R3 P1-25 + R3-P1-02: /auth duplicate request never holds _AUTH_TASKS_LOCK across await + cross-TG/Web OAuth version guard
def test_45_r3_p1_25_and_r3_p1_02_auth_no_lock_across_await_and_cross_tg_web_oauth_guard(isolated_env):
    from app.core.open_115 import OpenAPI_115
    from app.handlers import auth_handler
    from app.web import qr_auth

    # 45a. Duplicate `/auth` MUST NOT hold `_AUTH_TASKS_LOCK` while awaiting `reply_text()`!
    auth_handler.reset_active_auth_tasks()
    init.bot_config["allowed_user"] = [42]
    init.bot_config["115_app_id"] = "app_demo_1"
    release_ev = threading.Event()
    fake_115 = MagicMock()
    fake_115.auth_pkce.side_effect = lambda uid, aid: (release_ev.wait(timeout=3.0), True)[1]
    init.openapi_115 = fake_115

    lock_was_free_during_await = {"free": False}

    async def _check_lock_free_reply(*args, **kwargs):
        acquired = auth_handler._AUTH_TASKS_LOCK.acquire(blocking=False)
        if acquired:
            lock_was_free_during_await["free"] = True
            auth_handler._AUTH_TASKS_LOCK.release()

    async def _run_dup_auth():
        msg1 = MagicMock(message_id=1, reply_text=AsyncMock())
        upd1 = MagicMock(message=msg1, effective_user=MagicMock(id=42), effective_chat=SimpleNamespace(id=42, type="private"))
        ctx = MagicMock(bot=MagicMock(send_message=AsyncMock()))
        with patch("app.handlers.auth_handler.set_message_reaction_safe", AsyncMock()):
            await auth_handler.auth_pkce_115(upd1, ctx)

            msg2 = MagicMock(message_id=2, reply_text=AsyncMock(side_effect=_check_lock_free_reply))
            upd2 = MagicMock(message=msg2, effective_user=MagicMock(id=42), effective_chat=SimpleNamespace(id=42, type="private"))
            await auth_handler.auth_pkce_115(upd2, ctx)
            assert lock_was_free_during_await["free"] is True

            release_ev.set()
            with auth_handler._AUTH_TASKS_LOCK:
                bg = auth_handler._ACTIVE_AUTH_TASKS.get(42)
            if bg is not None:
                await asyncio.wait_for(bg, timeout=3.0)

    asyncio.run(_run_dup_auth())
    auth_handler.reset_active_auth_tasks()

    # 45b. R3-P1-02: Cross-TG/Web unified OAuth coordinator prevents older Web QR from overwriting newer TG OAuth tokens!
    qr_auth.reset_qr_sessions()
    real_client = OpenAPI_115.create_empty()
    init.openapi_115 = real_client
    init.bot_config["115_app_id"] = "100199999"

    token_exchange_started = threading.Event()
    token_exchange_release = threading.Event()

    def _fake_get(url, **kwargs):
        return MagicMock(status_code=200, json=lambda: {"state": 1, "data": {"status": 2}})

    def _fake_post(url, **kwargs):
        if "authDeviceCode" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {"state": 1, "data": {"uid": "uid_web", "time": 100, "sign": "s", "qrcode": "https://115.com/qr"}},
            )
        token_exchange_started.set()
        token_exchange_release.wait(timeout=3.0)
        return MagicMock(
            status_code=200,
            json=lambda: {"state": 1, "data": {"access_token": "STALE_WEB_ACC", "refresh_token": "STALE_WEB_REF"}},
        )

    with patch("app.web.qr_auth.requests.get", side_effect=_fake_get), \
         patch("app.web.qr_auth.requests.post", side_effect=_fake_post):
        web_sess = qr_auth.start_qr_session(client_ip="192.0.2.55")
        sid = web_sess["session_id"]
        assert token_exchange_started.wait(timeout=3.0)

        # While Web QR token exchange is in flight, TG starts a NEWER OAuth session & commits newer tokens!
        tg_ver, tg_cancel = real_client.begin_oauth_session()
        committed_tg, reason_tg = real_client.commit_oauth_tokens(
            tg_ver, "NEWER_TG_ACC", "NEWER_TG_REF", deadline=time.time() + 180, cancel_event=tg_cancel, persist=True
        )
        assert committed_tg is True and reason_tg == "ok"

        # Now release the stale Web QR response -> MUST be rejected & MUST NOT overwrite NEWER_TG_ACC!
        token_exchange_release.set()
        time.sleep(0.15)

        assert real_client.access_token == "NEWER_TG_ACC"
        assert real_client.refresh_token == "NEWER_TG_REF"
        st = qr_auth.get_qr_session_status(sid)
        assert st is not None and st["status"] != "authorized"


# =============================================================================
# 46. R4 P0-02 A/B: Shared all-matched still re-reads CID & requires wp_path_id;
#     dedicated dir blocks reused existing_done and requires verified_new_file_ids
# =============================================================================
def test_46_r4_p0_02_shared_all_matched_rechecks_cid_and_dedicated_blocks_reused_task(isolated_env):
    from app.handlers import download_batch

    m1 = "magnet:?xt=urn:btih:" + "a1" * 20
    m2 = "magnet:?xt=urn:btih:" + "b2" * 20

    # 46a-1: Shared dir where ALL links match cloud tasks (zero unmatched!), yet dir CID drifts 10 -> 12 -> MUST skip clean!
    fake_drift_all = MagicMock()
    fake_drift_all.get_file_info.side_effect = [
        {"file_id": "cid_shared_10"},
        {"file_id": "cid_shared_12_DRIFTED"},
    ]
    fake_drift_all.get_file_list.return_value = []
    fake_drift_all.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m1, "status": "created", "owned_by_current_submit": True}],
    }
    calls_1 = {"n": 0}

    def _tasks_1(urls, **kw):
        calls_1["n"] += 1
        if calls_1["n"] == 1:
            return []
        return [{"url": m1, "name": "Movie1", "status": 2, "percentDone": 100, "file_id": "fid_m1", "wp_path_id": "cid_shared_10"}]

    fake_drift_all.get_offline_tasks_for_links.side_effect = _tasks_1
    init.openapi_115 = fake_drift_all
    init.bot_config["create_strm"] = False

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}], "/SharedAllMatched", 42, "", notify_tg=False, folder_strategy="none"
        )
    assert fake_drift_all.get_file_info.call_count >= 2  # Unconditionally re-read even when all links matched!
    fake_drift_all.batch_auto_clean.assert_not_called()

    # 46a-2: Shared dir with consistent CID but missing wp_path_id on cloud task -> MUST skip clean!
    fake_no_wp = MagicMock()
    fake_no_wp.get_file_info.return_value = {"file_id": "cid_shared_10"}
    fake_no_wp.get_file_list.return_value = []
    fake_no_wp.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m1, "status": "created", "owned_by_current_submit": True}],
    }
    calls_2 = {"n": 0}

    def _tasks_2(urls, **kw):
        calls_2["n"] += 1
        if calls_2["n"] == 1:
            return []
        return [{"url": m1, "name": "Movie1", "status": 2, "percentDone": 100, "file_id": "fid_m1"}]  # missing wp_path_id!

    fake_no_wp.get_offline_tasks_for_links.side_effect = _tasks_2
    init.openapi_115 = fake_no_wp

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}], "/SharedAllMatched", 42, "", notify_tg=False, folder_strategy="none"
        )
    fake_no_wp.batch_auto_clean.assert_not_called()

    # 46a-3: Shared dir with consistent CID + matching wp_path_id + owned_by_current_submit -> passes expected_dir_cid & verified_new_file_ids
    fake_ok_shared = MagicMock()
    fake_ok_shared.get_file_info.return_value = {"file_id": "cid_shared_10"}
    fake_ok_shared.get_file_list.return_value = []
    fake_ok_shared.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_shared_10",
        "results": [{"url": m1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_shared_10"}],
    }
    calls_3 = {"n": 0}

    def _tasks_3(urls, **kw):
        calls_3["n"] += 1
        if calls_3["n"] == 1:
            return []
        return [{"url": m1, "info_hash": "a1" * 20, "name": "Movie1", "status": 2, "percentDone": 100, "file_id": "fid_ok_1", "wp_path_id": "cid_shared_10"}]

    fake_ok_shared.get_offline_tasks_for_links.side_effect = _tasks_3
    init.openapi_115 = fake_ok_shared

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}], "/SharedAllMatched", 42, "", notify_tg=False, folder_strategy="none"
        )
    fake_ok_shared.batch_auto_clean.assert_called_once()
    assert fake_ok_shared.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "cid_shared_10"
    assert fake_ok_shared.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["fid_ok_1"]

    # 46b-1: Dedicated dir where task is existing_done (owned_by_current_submit=False) -> MUST skip batch_auto_clean!
    fake_ded_reused = MagicMock()
    fake_ded_reused.create_dir_for_file_with_id.return_value = (True, True, "cid_ded_7")
    fake_ded_reused.get_file_info.return_value = {"file_id": "cid_ded_7"}
    fake_ded_reused.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [
            {"url": m1, "status": "existing_done", "owned_by_current_submit": False},
            {"url": m2, "status": "existing_done", "owned_by_current_submit": False},
        ],
    }
    fake_ded_reused.get_offline_tasks_for_links.return_value = [
        {"url": m1, "name": "OldA", "status": 2, "percentDone": 100, "file_id": "fid_old_a", "wp_path_id": "cid_ded_7"},
        {"url": m2, "name": "OldB", "status": 2, "percentDone": 100, "file_id": "fid_old_b", "wp_path_id": "cid_ded_7"},
    ]
    init.openapi_115 = fake_ded_reused

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}], "/Movies", 42, "DedicatedReused", notify_tg=False
        )
    fake_ded_reused.batch_auto_clean.assert_not_called()

    # 46b-2: Dedicated dir with owned_by_current_submit=True & verified file_id -> passes expected_dir_cid & verified_new_file_ids!
    fake_ded_ok = MagicMock()
    fake_ded_ok.create_dir_for_file_with_id.return_value = (True, True, "cid_ded_7")
    fake_ded_ok.get_file_info.return_value = {"file_id": "cid_ded_7"}
    fake_ded_ok.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "cid_ded_7",
        "results": [
            {"url": m1, "status": "created", "owned_by_current_submit": True, "wp_path_id": "cid_ded_7"},
            {"url": m2, "status": "existing_done", "owned_by_current_submit": False, "wp_path_id": "cid_ded_7"},
        ],
    }
    calls_ded = {"n": 0}

    def _tasks_ded(urls, **kw):
        calls_ded["n"] += 1
        if calls_ded["n"] == 1:
            return []
        return [
            {"url": m1, "info_hash": "a1" * 20, "name": "NewDedA", "status": 2, "percentDone": 100, "file_id": "fid_ded_1", "wp_path_id": "cid_ded_7"},
            {"url": m2, "info_hash": "b2" * 20, "name": "ReusedB", "status": 2, "percentDone": 100, "file_id": "fid_reused_2", "wp_path_id": "cid_ded_7"},
        ]

    fake_ded_ok.get_offline_tasks_for_links.side_effect = _tasks_ded
    init.openapi_115 = fake_ded_ok

    with patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch._download_tasks_batch_impl(
            [{"link": m1}, {"link": m2}], "/Movies", 42, "DedicatedPartialOwned", notify_tg=False
        )
    fake_ded_ok.batch_auto_clean.assert_called_once()
    assert fake_ded_ok.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "cid_ded_7"
    assert fake_ded_ok.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["fid_ded_1"]


# =============================================================================
# 47. R4 P0-02 C + P1-06: AV strict ownership + task file_id binding,
#     status=1 & percentDone=100 conflict NOT terminal, NO ownership inference
# =============================================================================
def test_47_r4_p0_02_p1_06_av_strict_ownership_binding_and_status_conflict_rejection(isolated_env):
    from app.handlers import av_download_handler, download_batch

    m_av = "magnet:?xt=urn:btih:" + "c3" * 20

    # 47a. AV owned_submit=False (reused task) -> skips BOTH rename AND auto_clean!
    fake_av_reused = MagicMock()
    fake_av_reused.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_reused": {"file_id": "cid_av_item", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av_reused.get_file_list.return_value = []
    fake_av_reused.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_av, "status": "existing_done", "owned_by_current_submit": False}],
    }
    fake_av_reused.check_offline_download_success.return_value = (True, "raw_reused")
    fake_av_reused.get_offline_tasks_for_links.return_value = [
        {"url": m_av, "status": 2, "percentDone": 100, "info_hash": "c3" * 20, "file_id": "cid_av_item"}
    ]
    init.openapi_115 = fake_av_reused

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "T")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m_av}], "SSIS-470", "/AV", 42)
    fake_av_reused.rename_file_by_id_with_detail.assert_not_called()
    fake_av_reused.rename.assert_not_called()
    fake_av_reused.auto_clean.assert_not_called()
    fake_av_reused.del_faild_offline_task.assert_not_called()

    # 47b. AV owned_submit=True but cloud task file_id mismatches created_fid -> skips BOTH rename AND auto_clean!
    fake_av_mismatch = MagicMock()
    fake_av_mismatch.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_mismatch": {"file_id": "cid_av_item_A", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av_mismatch.get_file_list.return_value = []
    fake_av_mismatch.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_av, "status": "created", "owned_by_current_submit": True}],
    }
    fake_av_mismatch.check_offline_download_success.return_value = (True, "raw_mismatch")
    c_mis = {"n": 0}

    def _tasks_mis(urls, **kw):
        c_mis["n"] += 1
        if c_mis["n"] == 1:
            return []
        return [{"url": m_av, "status": 2, "percentDone": 100, "info_hash": "c3" * 20, "file_id": "cid_OTHER_B"}]

    fake_av_mismatch.get_offline_tasks_for_links.side_effect = _tasks_mis
    init.openapi_115 = fake_av_mismatch

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "T")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m_av}], "SSIS-471", "/AV", 42)
    fake_av_mismatch.rename_file_by_id_with_detail.assert_not_called()
    fake_av_mismatch.auto_clean.assert_not_called()

    # 47c. AV status=1 & percentDone=100 (status conflict!) -> NOT terminal, skips rename, auto_clean, AND del_faild_offline_task!
    fake_av_conflict = MagicMock()
    fake_av_conflict.get_file_info.side_effect = lambda p: {
        "/AV": {"file_id": "cid_av_root"},
        "/AV/raw_conf": {"file_id": "cid_av_conf", "parent_id": "cid_av_root"},
    }.get(p)
    fake_av_conflict.get_file_list.return_value = []
    fake_av_conflict.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_av, "status": "created", "owned_by_current_submit": True}],
    }
    fake_av_conflict.check_offline_download_success.return_value = (True, "raw_conf")
    c_conf = {"n": 0}

    def _tasks_conf(urls, **kw):
        c_conf["n"] += 1
        if c_conf["n"] == 1:
            return []
        return [{"url": m_av, "status": 1, "percentDone": 100, "info_hash": "c3" * 20, "file_id": "cid_av_conf"}]

    fake_av_conflict.get_offline_tasks_for_links.side_effect = _tasks_conf
    init.openapi_115 = fake_av_conflict

    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "T")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task([{"title": "t", "magnet": m_av}], "SSIS-472", "/AV", 42)
    fake_av_conflict.rename_file_by_id_with_detail.assert_not_called()
    fake_av_conflict.auto_clean.assert_not_called()
    fake_av_conflict.del_faild_offline_task.assert_not_called()

    # 47d. Strict status helpers reject status=1 + percentDone=100 conflict
    assert download_batch._is_explicit_terminal_success({"status": 1, "percentDone": 100}) is False
    assert download_batch._is_explicit_terminal_success({"status": 0, "percentDone": 100}) is False
    assert download_batch._is_explicit_terminal_success({"status": 2, "percentDone": 100}) is True
    assert av_download_handler._is_explicit_terminal_success({"status": 1, "percentDone": 100}) is False

    # 47e. NO ownership inference from status="created" without owned_by_current_submit, newly_created_urls, or plain True
    fake_infer = MagicMock()
    fake_infer.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_av, "status": "created"}],  # missing owned_by_current_submit!
        "newly_created_urls": [m_av],
    }
    ok_b, owned_b, _, _ = download_batch._submit_offline_batch_with_detail(fake_infer, [m_av], "/Movies")
    assert ok_b is True and owned_b == set()

    fake_infer_plain = MagicMock()
    fake_infer_plain.offline_download_specify_path_batch.return_value = True
    ok_p, owned_p, _, _ = download_batch._submit_offline_batch_with_detail(fake_infer_plain, [m_av], "/Movies")
    assert ok_p is True and owned_p == set()

    fake_av_infer = MagicMock()
    fake_av_infer.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "results": [{"url": m_av, "status": "created"}],
        "newly_created_urls": [m_av],
    }
    ok_a, owned_a, _ = av_download_handler._submit_av_offline_with_detail(fake_av_infer, m_av, "/AV")
    assert ok_a is True and owned_a is False


# =============================================================================
# 48. R4 P0-03: Schemeless URL scrubbing, dict proxy whitelist blocking `pass`,
#     and preserving int `port` & bool `enabled` across export/re-import roundtrip
# =============================================================================
def test_48_r4_p0_03_schemeless_url_proxy_pass_strip_and_int_port_roundtrip(isolated_env):
    from app.core import config_store

    # 48a. _sanitize_export_url handles schemeless, protocol-relative, and rejects unparseable strings fail-closed
    assert config_store._sanitize_export_url("example.com/feed?token=TOP_SECRET&v=2") == "example.com/feed?v=2"
    assert config_store._sanitize_export_url("//cdn.example.com/list?api_key=KEY_SECRET&lang=zh") == "//cdn.example.com/list?lang=zh"
    assert config_store._sanitize_export_url("user:pw@proxy.example.com:8080/p?secret=1") == "proxy.example.com:8080/p"
    assert config_store._sanitize_export_url("not a valid url ?secret=LEAK") == ""

    # 48b. Dict proxy with `pass` + `user` + int `port: 7890` + bool `enabled: True`
    cfg = config_store.build_default_config()
    cfg["log_level"] = "info"
    cfg["emby_server"] = "emby.example.com:8096/emby?api_key=SCHEMELESS_EMBY_SECRET&v=1"
    cfg["proxy"] = {
        "enabled": True,
        "type": "http",
        "host": "proxy.example.com",
        "port": 7890,
        "user": "proxy_user_1",
        "pass": "PROXY_PASS_SECRET_777",
        "auth_header": "Bearer SECRET_HDR",
    }
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    exported = config_store.export_config_yaml()
    for leaked in ("PROXY_PASS_SECRET_777", "proxy_user_1", "SECRET_HDR", "SCHEMELESS_EMBY_SECRET"):
        assert leaked not in exported

    parsed_exp = yaml.safe_load(exported)
    assert parsed_exp["emby_server"] == "emby.example.com:8096/emby?v=1"
    assert parsed_exp["proxy"]["host"] == "proxy.example.com"
    assert parsed_exp["proxy"]["port"] == 7890 and type(parsed_exp["proxy"]["port"]) is int
    assert parsed_exp["proxy"]["enabled"] is True
    assert "pass" not in parsed_exp["proxy"] and "user" not in parsed_exp["proxy"]

    # Roundtrip re-import preserves BOTH numeric port & online credentials (`user`/`pass` + authenticated emby_server)
    imported = config_store.import_config_yaml(exported, config_file=str(isolated_env["cfg_file"]))
    assert imported["proxy"]["port"] == 7890 and type(imported["proxy"]["port"]) is int
    assert imported["proxy"]["enabled"] is True
    assert imported["proxy"]["user"] == "proxy_user_1"
    assert imported["proxy"]["pass"] == "PROXY_PASS_SECRET_777"
    assert imported["emby_server"] == "emby.example.com:8096/emby?api_key=SCHEMELESS_EMBY_SECRET&v=1"


# =============================================================================
# 49. R4 P1-04: Overwrite upload with dir_created=True still rechecks in-lock,
#     and three-state directory scan fails closed on truncation/None/missing fid
# =============================================================================
def test_49_r4_p1_04_overwrite_dir_created_rechecks_and_three_state_dir_scan(isolated_env):
    from app.web import services

    # 49a. Three-state _find_same_name_in_dir_checked distinguishes found / not_found / unknown
    fake_api = MagicMock()
    init.openapi_115 = fake_api

    fake_api.get_file_list.return_value = None
    assert services._find_same_name_in_dir_checked("cid_1", "target.bin")["status"] == "unknown"

    fake_api.get_file_list.return_value = [{"fn": "target.bin", "fc": "1"}]  # missing fid!
    assert services._find_same_name_in_dir_checked("cid_1", "target.bin")["status"] == "unknown"

    # Hitting page scan cap without exhausting directory -> unknown (truncated!)
    fake_api.get_file_list.side_effect = lambda p: [
        {"fid": str(100000 + p["offset"] + i), "fn": f"other_{p['offset']}_{i}.bin", "fc": "1"}
        for i in range(p["limit"])
    ]
    with patch.object(services, "_MAX_DIR_SCAN_PAGES", 2):
        trunc_res = services._find_same_name_in_dir_checked("101", "target.bin")
        assert trunc_res["status"] == "unknown"

    # 49b. upload_cloud_file_payload with create_dir=True (dir_created=True) STILL rechecks in-lock and rejects late conflict!
    fake_dir_new = MagicMock()
    info_calls = {"brand_new": 0}

    def _info_dir_new(p):
        if p == "/Uploads/BrandNew":
            info_calls["brand_new"] += 1
            return None if info_calls["brand_new"] == 1 else {"file_id": "201", "file_name": "BrandNew"}
        return {"file_id": "200", "file_name": "Uploads"}

    fake_dir_new.get_file_info.side_effect = _info_dir_new
    fake_dir_new.create_dir_for_file.return_value = True
    uploaded_tmp = {"name": ""}

    def _fake_upload_file(**kw):
        uploaded_tmp["name"] = kw.get("file_name", "")
        return (True, False)

    fake_dir_new.upload_file.side_effect = _fake_upload_file
    scan_calls = {"n": 0}

    def _scan_dir_new(params):
        scan_calls["n"] += 1
        # Pre-check inside newly created dir: empty; in-lock recheck after temp upload: raced file appeared!
        if scan_calls["n"] == 1:
            return []
        return [
            {"fid": "301", "fn": uploaded_tmp["name"], "fc": "1", "pid": "201"},
            {"fid": "302", "fn": "fresh_upload.bin", "fc": "1", "pid": "201"},
        ]

    fake_dir_new.get_file_list.side_effect = _scan_dir_new
    init.openapi_115 = fake_dir_new

    res_conflict = services.upload_cloud_file_payload(
        file_name="fresh_upload.bin",
        content_bytes=b"hello overwrite check",
        to_path="/Uploads/BrandNew",
        overwrite=True,
        create_dir=True,
    )
    assert res_conflict["ok"] is False
    assert scan_calls["n"] >= 2  # Rechecked even though dir_created=True!
    fake_dir_new.delete_files_by_ids_with_detail.assert_not_called()

    # 49c. upload_cloud_file_payload hard-rejects when pre-check directory scan is truncated (unknown)
    fake_trunc = MagicMock()
    fake_trunc.get_file_info.return_value = {"file_id": "401", "file_name": "Big"}
    fake_trunc.get_file_list.side_effect = lambda p: [
        {"fid": str(200000 + p["offset"] + i), "fn": f"n_{p['offset']}_{i}", "fc": "1"} for i in range(p["limit"])
    ]
    init.openapi_115 = fake_trunc
    with patch.object(services, "_MAX_DIR_SCAN_PAGES", 2):
        with pytest.raises(RuntimeError, match="无法确认"):
            services.upload_cloud_file_payload(
                file_name="fresh_upload.bin",
                content_bytes=b"hello overwrite check",
                to_path="/Big",
                overwrite=True,
            )
    fake_trunc.upload_file.assert_not_called()


# =============================================================================
# 50. R4 P1-05: Corrupt recovery journal fails closed without overwriting;
#     reconcile merges by recovery_id preserving concurrently appended record B
# =============================================================================
def test_50_r4_p1_05_corrupt_recovery_fail_closed_and_concurrent_merge_by_recovery_id(isolated_env):
    from app.web import services

    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_bytes = "{broken_json_corrupt_payload:::"
    rec_path.write_text(corrupt_bytes, encoding="utf-8")

    # 50a. Corrupt journal -> persist fails closed AND reconcile returns corrupt=True without touching file!
    fake_api = MagicMock()
    fake_api.token_version = 1
    fake_api.refresh_token = "rt_50"
    fake_api.access_token = "at_50"
    init.openapi_115 = fake_api
    _, fp_50, ver_50, _ = services._capture_active_115_account_snapshot()

    ok_p, _, err_p = services._persist_cloud_overwrite_recovery_record({"target_cid": "1", "file_name": "a.txt"})
    assert ok_p is False and err_p
    assert rec_path.read_text(encoding="utf-8") == corrupt_bytes

    rec_res = services.reconcile_pending_overwrite_recoveries()
    assert rec_res["ok"] is False and rec_res.get("corrupt") is True
    assert rec_path.read_text(encoding="utf-8") == corrupt_bytes

    # 50b. Concurrency merge by recovery_id: record B appended while A is being reconciled is NEVER lost!
    rec_path.unlink()
    ok_a, _, _ = services._persist_cloud_overwrite_recovery_record({
        "recovery_id": "owrec_A",
        "status": "pending",
        "account_fingerprint": fp_50,
        "account_token_version": ver_50,
        "target_cid": "501",
        "file_name": "report.pdf",
        "old_file_id": "601",
        "backup_file_name": ".__tg115_bak_A_report.pdf",
        "temp_file_id": "701",
    })
    assert ok_a is True

    appended_b = {"done": False}
    dir_50b = [{"fid": "601", "pid": "501", "fn": ".__tg115_bak_A_report.pdf", "fc": "1"}]

    def _list_and_append_b(params):
        if not appended_b["done"]:
            appended_b["done"] = True
            # Concurrently append record B while reconcile is executing remote calls!
            ok_b, _, _ = services._persist_cloud_overwrite_recovery_record({
                "recovery_id": "owrec_B",
                "status": "pending",
                "account_fingerprint": fp_50,
                "account_token_version": ver_50,
                "target_cid": "502",
                "file_name": "other.pdf",
                "old_file_id": "602",
                "backup_file_name": ".__tg115_bak_B_other.pdf",
                "temp_file_id": "702",
            })
            assert ok_b is True
        return [dict(x) for x in dir_50b]

    def _ren_50b(fid, new_name, **_kw):
        for it in dir_50b:
            if it["fid"] == str(fid):
                it["fn"] = new_name
        return (True, "")

    fake_api.get_file_list.side_effect = _list_and_append_b
    fake_api.rename_file_by_id_with_detail.side_effect = _ren_50b

    with patch("app.core.open_115_auth._check_rate_limit_cooldown", return_value=None):
        out = services.reconcile_pending_overwrite_recoveries()
    assert out["ok"] is True and out["resolved"] == 1 and out["pending"] == 1

    saved = json.loads(rec_path.read_text(encoding="utf-8"))["records"]
    by_id = {r["recovery_id"]: r for r in saved}
    assert set(by_id.keys()) == {"owrec_A", "owrec_B"}
    assert by_id["owrec_A"]["status"] == "resolved"
    assert by_id["owrec_B"]["status"] == "pending"  # Concurrently appended record B preserved intact!


# =============================================================================
# 51. R4 P1-08: Initial path_unconfirmed quarantine survives consecutive DB failures
# =============================================================================
def test_51_r4_p1_08_initial_path_unconfirmed_and_double_db_failure_stays_quarantined(isolated_env):
    from app.core import batch_task_manager
    from app.handlers import download_batch

    m1 = "magnet:?xt=urn:btih:" + "51" * 20
    m2 = "magnet:?xt=urn:btih:" + "52" * 20

    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_id.return_value = (False, False, "")
    fake_115.get_file_info.return_value = {"file_id": "cid_parent_51"}
    init.openapi_115 = fake_115

    # Simulate DOUBLE consecutive DB failure: BOTH confirm_group_effective_target_path AND mark_group_items_path_unconfirmed fail!
    with patch("app.core.batch_task_manager.confirm_group_effective_target_path", side_effect=RuntimeError("db locked #1")), \
         patch("app.core.batch_task_manager.mark_group_items_path_unconfirmed", side_effect=RuntimeError("db locked #2")), \
         patch("app.handlers.download_batch.time.sleep"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_batch.download_tasks_batch(
            [{"link": m1}, {"link": m2}],
            "/Movies/Parent51",
            42,
            "PlannedSub51",
            notify_tg=False,
        )

    groups = batch_task_manager.get_recent_batch_task_groups(limit=5)
    assert len(groups) == 1
    grp = groups[0]
    assert grp["status"] == "path_unconfirmed"
    items = batch_task_manager.get_batch_task_items(grp["group_id"])
    assert len(items) == 2 and all(it["status"] == "path_unconfirmed" for it in items)
    # Neither retry scheduler nor orphan pending recovery picks them up!
    assert batch_task_manager.get_pending_retry_tasks() == []
    assert batch_task_manager.get_orphaned_pending_tasks(stale_seconds=0) == []


# =============================================================================
# 52. R4 P1-11 + P1-15: Persistent SQLite write failure still authenticates via YAML hash;
#     DELETE query bool rejects TRUE / whitespace / duplicate keys with HTTP 422
# =============================================================================
def test_52_r4_p1_11_p1_15_sqlite_fail_still_authenticates_and_strict_delete_query_params(isolated_env):
    from app.core import config_store
    from app.web import auth

    # 52a. R4 P1-11: YAML hash exists; persistent SQLite write failure NEVER blocks authenticate_user()!
    cfg = config_store.build_default_config()
    cfg["web"]["password"] = ""
    cfg["web"]["password_hash"] = ""
    cfg["web"]["initialized"] = True
    config_store.save_config_atomic(cfg, config_file=str(isolated_env["cfg_file"]))

    boot = auth.ensure_web_credentials(allow_auto_generate_password=True)
    boot_lines = Path(boot["bootstrap_password_file"]).read_text(encoding="utf-8").splitlines()
    raw_pwd = next(line.split("=", 1)[1].strip() for line in boot_lines if line.startswith("password="))

    with patch("app.web.auth.set_setting", side_effect=RuntimeError("sqlite permanently read-only")):
        creds = auth.ensure_web_credentials(allow_auto_generate_password=False)
        assert creds["username"] == "admin"
        assert init.bot_config["web"]["password_hash"].startswith("pbkdf2_sha256$")
        assert auth.authenticate_user("admin", raw_pwd) is True
        assert auth.authenticate_user("admin", "WrongPassword123!") is False

    # 52b. R4 P1-15: DELETE /api/v1/cloud/tasks/{ih} strictly accepts ONLY exact "true"/"false" with zero duplicate keys
    from app.web.app import create_web_app

    client = TestClient(create_web_app())
    headers = {"X-API-Key": creds["api_key"]}
    fake_115 = MagicMock()
    fake_115.del_faild_offline_task.return_value = True
    init.openapi_115 = fake_115
    ih = "d" * 40

    for bad_qs in (
        "delete_source=TRUE",
        "delete_source=False",
        "delete_source=%20true%20",
        "delete_source=false&delete_source=true",
        "delete_source=false&delete_source=false",
        "delete_source_file=true&delete_source_file=true",
    ):
        resp = client.delete(f"/api/v1/cloud/tasks/{ih}?{bad_qs}", headers=headers)
        assert resp.status_code == 422, f"Expected 422 for ?{bad_qs}, got {resp.status_code}"

    ok_t = client.delete(f"/api/v1/cloud/tasks/{ih}?delete_source=true", headers=headers)
    ok_f = client.delete(f"/api/v1/cloud/tasks/{ih}?delete_source=false", headers=headers)
    assert ok_t.status_code == 200 and ok_f.status_code == 200


# =============================================================================
# 53. R4 P1-22: Real Telethon private-chat video bidirectional match passes,
#     while group mismatch, wrong sender, missing chat_id, and size-only fail
# =============================================================================
def test_53_r4_p1_22_telethon_private_video_bidirectional_match_and_spoof_reject(isolated_env):
    from datetime import datetime, timezone
    from telethon.tl.types import (
        Document,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        Message,
        MessageMediaDocument,
        PeerUser,
    )
    from app.handlers import video_handler

    bot_peer_id = 999888777
    user_id = 424242

    doc = Document(
        id=55667788,
        access_hash=11223344,
        file_reference=b"ref",
        date=datetime.now(timezone.utc),
        mime_type="video/mp4",
        size=12345678,
        dc_id=1,
        attributes=[
            DocumentAttributeVideo(duration=120, w=1920, h=1080),
            DocumentAttributeFilename(file_name="private_clip.mp4"),
        ],
    )
    real_tg_msg = Message(
        id=77,
        peer_id=PeerUser(user_id=bot_peer_id),
        date=datetime.now(timezone.utc),
        message="",
        out=True,
        media=MessageMediaDocument(document=doc),
    )

    # 53a. Private chat bidirectional match: Bot saw chat_id=user_id, Telethon sees peer_id=bot_peer_id & out=True -> PASSES!
    private_meta = {
        "message_id": 77,
        "chat_id": user_id,
        "chat_type": "private",
        "user_id": user_id,
        "media_kind": "video",
        "file_size": 12345678,
        "mime_type": "video/mp4",
        "file_name": "private_clip.mp4",
        "duration": 120,
        "width": 1920,
        "height": 1080,
    }
    assert video_handler._match_telegram_video_message(
        real_tg_msg, private_meta, bot_peer_id=bot_peer_id
    ) is True

    # 53b. Group chat with mismatched msg.chat_id=bot_peer_id -> REJECTED!
    group_meta = dict(private_meta, chat_id=-100999111, chat_type="supergroup")
    assert video_handler._match_telegram_video_message(
        real_tg_msg, group_meta, bot_peer_id=bot_peer_id
    ) is False

    # 53c. Private chat message NOT outgoing (`out=False`) and wrong sender -> REJECTED!
    incoming_spoof = Message(
        id=77,
        peer_id=PeerUser(user_id=bot_peer_id),
        from_id=PeerUser(user_id=888888),
        date=datetime.now(timezone.utc),
        message="",
        out=False,
        media=MessageMediaDocument(document=doc),
    )
    assert video_handler._match_telegram_video_message(
        incoming_spoof, private_meta, bot_peer_id=bot_peer_id
    ) is False

    # 53d. Missing chat_id or size-only candidate -> STILL REJECTED!
    size_only = SimpleNamespace(id=77, chat_id=user_id, media=True, video=SimpleNamespace(file_size=12345678))
    assert video_handler._match_telegram_video_message(
        size_only,
        {"message_id": 77, "chat_id": user_id, "chat_type": "private", "user_id": user_id, "media_kind": "video", "file_size": 12345678},
    ) is False
    missing_chat = SimpleNamespace(id=77, media=True, video=SimpleNamespace(file_unique_id="u1", file_size=12345678))
    assert video_handler._match_telegram_video_message(
        missing_chat,
        {"message_id": 77, "chat_id": user_id, "chat_type": "private", "user_id": user_id, "media_kind": "video", "file_unique_id": "u1"},
    ) is False


# =============================================================================
# 54. R4 P1-23 + R3-P1-01: Category menu failure keeps confirmation keyboard intact;
#     sync rollback when target reappears does NOT overwrite target & protects backup
# =============================================================================
def test_54_r4_p1_23_and_r3_p1_01_cat_fail_preserves_keyboard_and_sync_rollback_target_reappeared(isolated_env):
    from app.handlers import download_confirm, sync_handler

    # 54a. R4 P1-23: Category menu send failure/CancelledError MUST NOT clear original confirmation keyboard!
    async def _run_cat_guard():
        init.bot_config["allowed_user"] = [42]
        init.bot_config["category_folder"] = [{"display_name": "影视", "name": "movie", "path_map": [{"name": "电影", "path": "/Movies"}]}]
        init.pending_file_confirmations = {}
        cid = download_confirm._register_pending_submission(
            user_id=42,
            chat_id=100,
            links=[{"link": "magnet:?xt=urn:btih:" + "6" * 40}],
            custom_folder_name="Folder54",
            reaction_targets=[],
            file_name="list.txt",
        )
        # Arm an auto-timer so we verify it gets re-armed on failure
        bot_ok = MagicMock(send_message=AsyncMock(), edit_message_caption=AsyncMock())
        ctx_arm = MagicMock(bot=bot_ok, user_data={})
        download_confirm._schedule_confirm_auto_download(
            bot_ok, ctx_arm, cid, preview_message_id=501, timeout_sec=120.0
        )

        q_cat = MagicMock(
            data=f"fconfirm:cat:{cid}",
            answer=AsyncMock(),
            edit_message_caption=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=MagicMock(chat_id=100, caption="preview caption", text=None),
        )
        upd_cat = MagicMock(callback_query=q_cat, effective_user=MagicMock(id=42))
        ctx_fail = MagicMock(bot=MagicMock(send_message=AsyncMock(side_effect=RuntimeError("menu send error"))), user_data={})

        with pytest.raises(RuntimeError, match="menu send error"):
            await download_confirm.handle_file_confirm_callback(upd_cat, ctx_fail)

        # Original keyboard MUST remain untouched, cat_prompted reset, and timer re-armed!
        q_cat.edit_message_caption.assert_not_called()
        q_cat.edit_message_text.assert_not_called()
        entry = init.pending_file_confirmations[cid]
        assert entry["cat_prompted"] is False
        assert entry.get("auto_timer_task") is not None and not entry["auto_timer_task"].done()

        # Also verify CancelledError keeps keyboard untouched & resets cat_prompted & re-arms timer!
        ctx_cancel = MagicMock(bot=MagicMock(send_message=AsyncMock(side_effect=asyncio.CancelledError())), user_data={})
        with pytest.raises(asyncio.CancelledError):
            await download_confirm.handle_file_confirm_callback(upd_cat, ctx_cancel)
        q_cat.edit_message_caption.assert_not_called()
        assert entry["cat_prompted"] is False
        assert entry.get("auto_timer_task") is not None and not entry["auto_timer_task"].done()
        download_confirm._cancel_confirm_timer(entry)

    asyncio.run(_run_cat_guard())

    # 54b. R3-P1-01: Sync moved_orig=True, manifest write fails AND sync_path concurrently reappears!
    strm_root = isolated_env["tmp_path"] / "strm_root_54"
    mount_root = isolated_env["tmp_path"] / "mount_root_54"
    mount_root.mkdir(parents=True)
    target_dir = strm_root / "Movies"
    target_dir.mkdir(parents=True)
    (target_dir / "original_movie.strm").write_text("http://example.com/orig", encoding="utf-8")

    init.bot_config["strm_root"] = str(strm_root)
    init.bot_config["mount_root"] = str(mount_root)
    init.bot_config["allowed_user"] = [42]
    init.bot_config["category_folder"] = [{"display_name": "影视", "name": "movie", "path_map": [{"name": "电影", "path": "/Movies"}]}]

    def _fail_manifest_and_recreate_target(*args, **kwargs):
        # Concurrently recreate target_dir with brand-new content before rollback runs!
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "concurrent_new.txt").write_text("do_not_overwrite", encoding="utf-8")
        raise OSError("manifest disk full")

    with patch.object(sync_handler, "_record_sync_backup", side_effect=_fail_manifest_and_recreate_target):
        with pytest.raises(sync_handler._SyncRollbackFailedError) as exc_info:
            sync_handler._stage_and_swap_strm_files(
                strm_root.resolve(),
                mount_root.resolve(),
                target_dir.resolve(),
                Path("Movies"),
                ["/Movies/new_movie.mkv"],
            )
    err = exc_info.value
    assert err.restore_status == "target_reappeared"
    assert Path(err.backup_path).exists()
    # Newly recreated target_dir was NOT overwritten by rollback!
    assert (target_dir / "concurrent_new.txt").read_text(encoding="utf-8") == "do_not_overwrite"
    # Backup was marked pending_manual_recovery in manifest and survives future pruning!
    manifest_file = sync_handler._get_backup_area(strm_root.resolve()) / sync_handler._SYNC_BACKUP_MANIFEST_NAME
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    target_recs = manifest_data.get("backups", {}).get(str(target_dir.resolve()), [])
    protected = [r for r in target_recs if r.get("backup_path") == err.backup_path]
    assert protected and protected[0].get("pending_manual_recovery") is True
    sync_handler._prune_recorded_sync_backups(strm_root.resolve(), target_dir.resolve(), keep_backup=None)
    assert Path(err.backup_path).exists()

    # Verify Telegram handler reply NEVER claims "本地 strm 未受影响" on rollback failure
    fake_115 = MagicMock()
    fake_115.get_sync_dir.return_value = ["/Movies/new_movie.mkv"]
    init.openapi_115 = fake_115
    edited = []

    async def _run_sync_cb():
        q = MagicMock(
            data="sync:sub:0:0",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(side_effect=lambda *a, **kw: edited.append(kw.get("text") or (a[0] if a else ""))),
        )
        upd = MagicMock(callback_query=q, effective_user=MagicMock(id=42))
        ctx = MagicMock(user_data={})
        with patch.object(sync_handler, "_stage_and_swap_strm_files", side_effect=err):
            await sync_handler.select_sub_category_sync(upd, ctx)

    asyncio.run(_run_sync_cb())
    assert edited
    final_msg = edited[-1]
    assert "未受影响" not in final_msg and err.backup_path in final_msg


# =============================================================================
# 55. R4 R3-P1-02: TG /auth pre-reserves OAuth version synchronously & task cancel
#     immediately cancels worker thread so commit_oauth_tokens is blocked!
# =============================================================================
def test_55_r4_r3_p1_02_tg_auth_pre_reserve_and_cancel_blocks_thread_commit(isolated_env):
    from app.core.open_115 import OpenAPI_115
    from app.handlers import auth_handler

    auth_handler.reset_active_auth_tasks()
    real_client = OpenAPI_115.create_empty()
    init.openapi_115 = real_client
    init.bot_config["allowed_user"] = [42]
    init.bot_config["115_app_id"] = "100199999"

    thread_entered = threading.Event()
    allow_commit = threading.Event()
    commit_outcome = {}

    def _racing_auth_pkce(uid, app_id, *, oauth_session_version=None, cancel_event=None, deadline=None):
        commit_outcome["ver"] = oauth_session_version
        commit_outcome["cancel_event"] = cancel_event
        commit_outcome["deadline"] = deadline
        thread_entered.set()
        allow_commit.wait(timeout=3.0)
        ok, reason = real_client.commit_oauth_tokens(
            oauth_session_version,
            "CANCELLED_TG_ACC",
            "CANCELLED_TG_REF",
            deadline=deadline,
            cancel_event=cancel_event,
            persist=True,
        )
        commit_outcome["committed"] = ok
        commit_outcome["reason"] = reason
        return ok

    real_client.auth_pkce = _racing_auth_pkce

    async def _run_cancel_race():
        bot = MagicMock(send_message=AsyncMock())
        started, bg_task, pre_ver = auth_handler.start_tg_oauth_background(
            bot, chat_id=42, origin_msg_id=None, usr_id=42, app_id="100199999", timeout_sec=180.0
        )
        assert started is True and bg_task is not None and pre_ver is not None and pre_ver > 0
        # Wait until worker thread enters with the exact pre-reserved version
        assert await asyncio.to_thread(thread_entered.wait, 3.0)
        assert commit_outcome["ver"] == pre_ver
        assert commit_outcome["cancel_event"] is not None

        # Cancel the outer asyncio task while worker thread is still running!
        bg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bg_task

        # Cancel signal MUST propagate immediately to worker thread's cancel_event!
        assert commit_outcome["cancel_event"].is_set() is True

        # Now let the racing worker thread try to commit tokens -> MUST be rejected!
        allow_commit.set()
        await asyncio.sleep(0.15)
        assert commit_outcome.get("committed") is False
        assert commit_outcome.get("reason") in ("session_cancelled", "session_superseded")
        assert real_client.access_token == ""
        assert real_client.refresh_token == ""

    asyncio.run(_run_cancel_race())
    auth_handler.reset_active_auth_tasks()

    # Also verify menu_callbacks `panel:auth` delegates through unified `start_tg_oauth_background`
    from app.handlers import menu_handler

    menu_handler.reset_panel_states()
    panel_client = OpenAPI_115.create_empty()
    panel_got = {}

    def _panel_auth_pkce(uid, app_id, *, oauth_session_version=None, cancel_event=None, deadline=None):
        panel_got["ver"] = oauth_session_version
        panel_got["has_evt"] = cancel_event is not None
        panel_got["deadline"] = deadline
        return False

    panel_client.auth_pkce = _panel_auth_pkce
    init.openapi_115 = panel_client

    async def _run_panel_auth():
        sent = []

        async def _cap(**kw):
            sent.append(kw.get("text", ""))
            return MagicMock(message_id=len(sent) + 10)

        pbot = MagicMock(
            send_message=AsyncMock(side_effect=_cap),
            delete_message=AsyncMock(return_value=True),
            set_message_reaction=AsyncMock(return_value=True),
        )
        q = MagicMock(data="panel:auth", answer=AsyncMock(), message=MagicMock(chat_id=100, message_id=5))
        await menu_handler.handle_panel_callback(
            MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=pbot),
        )
        await asyncio.sleep(0.08)
        assert panel_got.get("ver") and panel_got["ver"] > 0
        assert panel_got.get("has_evt") is True
        assert any("授权未完成" in t for t in sent)

    asyncio.run(_run_panel_auth())
    auth_handler.reset_active_auth_tasks()


# =============================================================================
# Round 5 Astra Final Audit Regression Tests (test_56 .. test_65)
# =============================================================================

def test_56_r5_p0_02_batch_submit_cid_mismatch_and_post_submit_account_switch(isolated_env):
    """R5 P0-02 + P1-06 + R4-P0-01: batch shared/dedicated cleanup & cloud record deletion reject submit CID mismatch, cloud wp_path_id mismatch, and post-submit account switch."""
    from app.handlers import download_batch
    from app.core import batch_task_manager

    batch_task_manager.initialize_batch_task_tables()
    init.bot_config["clean_policy"] = {"switch": "on", "byte_min": 0}
    init.bot_config["auto_retry"] = False
    init.bot_config["create_folder_for_batch"] = False

    magnet_a = "magnet:?xt=urn:btih:5656565656565656565656565656565656565656"

    # Case A: Shared dir — pre CID=10, submit actual wp_path_id=99, post CID=10, cloud task wp_path_id=10
    # -> MUST block BOTH batch_auto_clean AND del_faild_offline_task!
    c_a = MagicMock()
    c_a.token_version = 1
    c_a.refresh_token = "rt_acct_a"
    c_a.access_token = "at_acct_a"
    c_a.get_quota_info.return_value = {"count": 100, "used": 0}
    c_a.get_file_info.return_value = {"file_id": "10", "fid": "10", "file_name": "shared"}
    calls_a = {"n": 0}

    def _pages_a(cid, **kw):
        calls_a["n"] += 1
        if calls_a["n"] == 1:
            return ([{"fid": "100", "fn": "old.mkv", "pid": "10"}], True)
        return ([{"fid": "100", "fn": "old.mkv", "pid": "10"}, {"fid": "201", "fn": "new.mkv", "pid": "10"}], True)

    c_a.get_file_list_all_pages.side_effect = _pages_a
    c_a.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "99",
        "account_token_version": 1,
        "results": [{
            "url": magnet_a,
            "owned_by_current_submit": True,
            "wp_path_id": "99",
            "account_token_version": 1,
        }],
    }
    c_a.get_offline_tasks_for_links.return_value = [{
        "url": magnet_a,
        "status": 2,
        "percentDone": 100,
        "name": "new.mkv",
        "file_id": "201",
        "wp_path_id": "10",
        "info_hash": "hash_56_a",
    }]
    c_a.batch_auto_clean = MagicMock()
    c_a.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_a

    with patch("app.handlers.download_batch.time.sleep", return_value=None):
        download_batch.download_tasks_batch(
            [{"link": magnet_a, "name": "new.mkv"}],
            "/shared",
            42,
            notify_tg=False,
            folder_strategy="none",
        )
    c_a.batch_auto_clean.assert_not_called()
    c_a.del_faild_offline_task.assert_not_called()

    # Case B: Shared dir — CID=10 everywhere, but account switches mid-flight (token_version 1 -> 2 & refresh_token changes)
    # -> MUST block BOTH batch_auto_clean AND del_faild_offline_task!
    c_b = MagicMock()
    c_b.token_version = 1
    c_b.refresh_token = "rt_before_switch"
    c_b.access_token = "at_before_switch"
    c_b.get_quota_info.return_value = {"count": 100, "used": 0}
    c_b.get_file_info.return_value = {"file_id": "10", "fid": "10", "file_name": "shared"}
    calls_b = {"n": 0}

    def _pages_b(cid, **kw):
        calls_b["n"] += 1
        if calls_b["n"] == 1:
            return ([], True)
        return ([{"fid": "202", "fn": "switched.mkv", "pid": "10"}], True)

    c_b.get_file_list_all_pages.side_effect = _pages_b
    c_b.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "10",
        "account_token_version": 1,
        "results": [{
            "url": magnet_a,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "account_token_version": 1,
        }],
    }

    def _poll_switch(links, use_cache=False):
        # Simulate account switch right after submit!
        c_b.token_version = 2
        c_b.refresh_token = "rt_after_switch"
        return [{
            "url": magnet_a,
            "status": 2,
            "percentDone": 100,
            "name": "switched.mkv",
            "file_id": "202",
            "wp_path_id": "10",
            "info_hash": "hash_56_b",
        }]

    c_b.get_offline_tasks_for_links.side_effect = _poll_switch
    c_b.batch_auto_clean = MagicMock()
    c_b.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_b

    with patch("app.handlers.download_batch.time.sleep", return_value=None):
        download_batch.download_tasks_batch(
            [{"link": magnet_a, "name": "switched.mkv"}],
            "/shared",
            42,
            notify_tg=False,
            folder_strategy="none",
        )
    c_b.batch_auto_clean.assert_not_called()
    c_b.del_faild_offline_task.assert_not_called()

    # Case C: Dedicated dir — created CID=10, submit wp_path_id=99, cloud task wp_path_id=10
    # -> MUST block BOTH batch_auto_clean AND del_faild_offline_task!
    c_c = MagicMock()
    c_c.token_version = 1
    c_c.refresh_token = "rt_ded"
    c_c.access_token = "at_ded"
    c_c.get_quota_info.return_value = {"count": 100, "used": 0}
    c_c.create_dir_for_file_with_id.return_value = (True, False, "10")
    c_c.get_file_info.return_value = {"file_id": "10", "fid": "10", "file_name": "DedPack"}
    c_c.get_file_list_all_pages.return_value = ([{"fid": "203", "fn": "ded.mkv", "pid": "10"}], True)
    c_c.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "99",
        "account_token_version": 1,
        "results": [{
            "url": magnet_a,
            "owned_by_current_submit": True,
            "wp_path_id": "99",
            "account_token_version": 1,
        }],
    }
    c_c.get_offline_tasks_for_links.return_value = [{
        "url": magnet_a,
        "status": 2,
        "percentDone": 100,
        "name": "ded.mkv",
        "file_id": "203",
        "wp_path_id": "10",
        "info_hash": "hash_56_c",
    }]
    c_c.batch_auto_clean = MagicMock()
    c_c.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_c

    with patch("app.handlers.download_batch.time.sleep", return_value=None):
        download_batch.download_tasks_batch(
            [{"link": magnet_a, "name": "ded.mkv"}],
            "/movies",
            42,
            custom_folder_name="DedPack",
            notify_tg=False,
            force_subfolder=True,
        )
    c_c.batch_auto_clean.assert_not_called()
    c_c.del_faild_offline_task.assert_not_called()

    # Case D: Cloud task wp_path_id=99 vs submit/target CID=10 -> MUST block del_faild_offline_task!
    c_d = MagicMock()
    c_d.token_version = 1
    c_d.refresh_token = "rt_d"
    c_d.access_token = "at_d"
    c_d.get_quota_info.return_value = {"count": 100, "used": 0}
    c_d.get_file_info.return_value = {"file_id": "10", "fid": "10", "file_name": "shared"}
    c_d.get_file_list_all_pages.return_value = ([], True)
    c_d.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "10",
        "account_token_version": 1,
        "results": [{
            "url": magnet_a,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "account_token_version": 1,
        }],
    }
    c_d.get_offline_tasks_for_links.return_value = [{
        "url": magnet_a,
        "status": -1,
        "percentDone": 0,
        "name": "other_dir.mkv",
        "wp_path_id": "99",
        "info_hash": "hash_56_d",
    }]
    c_d.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_d

    with patch("app.handlers.download_batch.time.sleep", return_value=None):
        download_batch.download_tasks_batch(
            [{"link": magnet_a, "name": "other_dir.mkv"}],
            "/shared",
            42,
            notify_tg=False,
            folder_strategy="none",
        )
    c_d.del_faild_offline_task.assert_not_called()


def test_57_r5_p0_02_p1_06_av_submit_cid_missing_wp_and_status_progress_conflict(isolated_env):
    """R5 P0-02 + P1-06: AV blocks submit CID mismatch, missing wp_path_id, and status=2/percentDone=15; Web maps status=1/100 and status=2/15 to running (never completed)."""
    from app.handlers import av_download_handler, download_batch
    from app.web import services

    # 1. Batch terminal helper rejects status=2, percentDone=15 AND status=1, percentDone=100
    assert download_batch._is_explicit_terminal_success({"status": 2, "percentDone": 15}) is False
    assert download_batch._is_explicit_terminal_success({"status": 1, "percentDone": 100}) is False
    assert download_batch._is_explicit_terminal_success({"status": 2, "percentDone": 100}) is True

    # 2. Web get_cloud_tasks_payload maps status=1,percentDone=100 and status=2,percentDone=15 to non-completed running
    fake_client = MagicMock()
    fake_client.token_version = 1
    fake_client.refresh_token = "rt_web_status"
    fake_client.access_token = "at_web_status"
    fake_client.get_offline_tasks_by_page.return_value = {
        "tasks": [
            {"info_hash": "h_c1", "name": "act100", "status": 1, "percentDone": 100},
            {"info_hash": "h_c2", "name": "done15", "status": 2, "percentDone": 15},
            {"info_hash": "h_ok", "name": "real100", "status": 2, "percentDone": 100},
        ],
        "count": 3,
        "page_count": 1,
    }
    init.openapi_115 = fake_client
    services.invalidate_cloud_tasks_cache()
    res = services.get_cloud_tasks_payload(page=1, force=True)
    assert res["ok"] is True
    by_hash = {t["info_hash"]: t for t in res["tasks"]}
    assert by_hash["h_c1"]["status_state"] == "running"
    assert by_hash["h_c1"]["status_label"] != "已完成"
    assert by_hash["h_c2"]["status_state"] == "running"
    assert by_hash["h_c2"]["status_label"] != "已完成"
    assert by_hash["h_ok"]["status_state"] == "completed"
    assert by_hash["h_ok"]["status_label"] == "已完成"

    # 3. AV handler probes: submit CID mismatch, missing cloud wp_path_id, status=2 & percentDone=15
    magnet_av = "magnet:?xt=urn:btih:5757575757575757575757575757575757575757"
    init.bot_config["clean_policy"] = {"switch": "on", "byte_min": 0}

    def _run_av_case(*, submit_wp: str, cloud_task: dict):
        client = MagicMock()
        client.token_version = 1
        client.refresh_token = "rt_av_57"
        client.access_token = "at_av_57"
        client.get_file_info.return_value = {"file_id": "10", "fid": "10", "file_name": "av_dir"}
        seq = {"n": 0}

        def _list_pages(cid, **kw):
            seq["n"] += 1
            if seq["n"] == 1:
                return ([], True)
            return ([{"fid": "701", "fn": "AV-570", "pid": "10"}], True)

        client.get_file_list_all_pages.side_effect = _list_pages
        client.offline_download_specify_path_with_detail.return_value = {
            "ok": True,
            "wp_path_id": submit_wp,
            "account_token_version": 1,
            "results": [{
                "url": magnet_av,
                "owned_by_current_submit": True,
                "wp_path_id": submit_wp,
                "account_token_version": 1,
            }],
        }
        client.get_offline_tasks_for_links.side_effect = [[], [cloud_task], [cloud_task], [cloud_task]]
        client.rename_file_by_id_with_detail = MagicMock(return_value=(True, ""))
        client.rename = MagicMock(return_value=True)
        client.auto_clean = MagicMock()
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        with patch("time.sleep", return_value=None), \
             patch("app.utils.message_queue.add_task_to_queue", return_value=None):
            av_download_handler.download_task(
                [{"magnet": magnet_av, "name": "AV-570"}],
                "AV-570",
                "/av_dir",
                42,
            )
        return client

    # Probe 3a: submit wp_path_id=99 vs parent_cid=10
    c_3a = _run_av_case(
        submit_wp="99",
        cloud_task={
            "url": magnet_av,
            "status": 2,
            "percentDone": 100,
            "name": "AV-570",
            "file_id": "701",
            "wp_path_id": "10",
            "info_hash": "ih_av_57a",
        },
    )
    c_3a.rename_file_by_id_with_detail.assert_not_called()
    c_3a.rename.assert_not_called()
    c_3a.auto_clean.assert_not_called()
    c_3a.del_faild_offline_task.assert_not_called()

    # Probe 3b: cloud task missing wp_path_id
    c_3b = _run_av_case(
        submit_wp="10",
        cloud_task={
            "url": magnet_av,
            "status": 2,
            "percentDone": 100,
            "name": "AV-570",
            "file_id": "701",
            "info_hash": "ih_av_57b",
        },
    )
    c_3b.rename_file_by_id_with_detail.assert_not_called()
    c_3b.rename.assert_not_called()
    c_3b.auto_clean.assert_not_called()
    c_3b.del_faild_offline_task.assert_not_called()

    # Probe 3c: status=2 & percentDone=15 conflict
    c_3c = _run_av_case(
        submit_wp="10",
        cloud_task={
            "url": magnet_av,
            "status": 2,
            "percentDone": 15,
            "name": "AV-570",
            "file_id": "701",
            "wp_path_id": "10",
            "info_hash": "ih_av_57c",
        },
    )
    c_3c.rename_file_by_id_with_detail.assert_not_called()
    c_3c.rename.assert_not_called()
    c_3c.auto_clean.assert_not_called()
    c_3c.del_faild_offline_task.assert_not_called()


def test_58_r5_p0_03_single_label_hosts_cors_localhost_token_rdns_and_proxy_list_roundtrip(isolated_env):
    """R5 P0-03: nested localhost:8080?token=... redaction, single-label Docker host preservation, dict proxy rdns & list proxy auth URL roundtrip."""
    from app.core import config_store

    cfg = config_store.load_config_from_disk()
    cfg["emby_server"] = "http://emby:8096"
    cfg["proxy"] = {
        "enabled": True,
        "type": "socks5",
        "host": "emby",
        "port": 1080,
        "rdns": True,
        "user": "proxy_user_secret",
        "pass": "proxy_pass_secret",
    }
    cfg.setdefault("web", {})["cors_origins"] = [
        "localhost:8080?token=demo_token_placeholder",
        "http://emby:8096/admin?api_key=demo_token_placeholder",
    ]
    config_store.save_config_atomic(cfg)

    exported_yaml = config_store.export_config_yaml()
    assert "demo_token_placeholder" not in exported_yaml
    assert "proxy_user_secret" not in exported_yaml
    assert "proxy_pass_secret" not in exported_yaml

    exported = yaml.safe_load(exported_yaml)
    assert exported["emby_server"] == "http://emby:8096"
    assert exported["proxy"]["host"] == "emby"
    assert exported["proxy"]["port"] == 1080
    assert exported["proxy"]["rdns"] is True
    assert "pass" not in exported["proxy"] and "user" not in exported["proxy"]
    assert exported["web"]["cors_origins"] == ["localhost:8080", "http://emby:8096/admin"]

    # Roundtrip re-import preserves rdns, port, single-label emby_server, AND restores proxy creds & cors query secrets!
    res = config_store.import_config_yaml(exported_yaml)
    assert isinstance(res, dict)
    after = config_store.load_config_from_disk()
    assert after["emby_server"] == "http://emby:8096"
    assert after["proxy"]["rdns"] is True
    assert after["proxy"]["port"] == 1080
    assert after["proxy"]["user"] == "proxy_user_secret"
    assert after["proxy"]["pass"] == "proxy_pass_secret"
    assert after["web"]["cors_origins"][0] == "localhost:8080?token=demo_token_placeholder"

    # List-typed proxy URLs with credentials & single-label host: strip on export, restore on re-import!
    cfg2 = config_store.load_config_from_disk()
    cfg2["proxy"] = [
        "http://u1:p1_secret@proxy.example.com:8080/gate?token=demo_token_placeholder",
        "socks5://u2:p2_secret@emby:1080",
    ]
    config_store.save_config_atomic(cfg2)

    exported_list_yaml = config_store.export_config_yaml()
    assert "p1_secret" not in exported_list_yaml
    assert "p2_secret" not in exported_list_yaml
    assert "demo_token_placeholder" not in exported_list_yaml
    exported_list = yaml.safe_load(exported_list_yaml)
    assert exported_list["proxy"] == [
        "http://proxy.example.com:8080/gate",
        "socks5://emby:1080",
    ]

    res2 = config_store.import_config_yaml(exported_list_yaml)
    assert isinstance(res2, dict)
    after_list = config_store.load_config_from_disk()
    assert after_list["proxy"] == [
        "http://u1:p1_secret@proxy.example.com:8080/gate?token=demo_token_placeholder",
        "socks5://u2:p2_secret@emby:1080",
    ]


def test_59_r5_r4_p0_01_legacy_offline_task_handler_guards_active_and_timeout_records(isolated_env):
    """R5 R4-P0-01: legacy offline_task_handler NEVER deletes active (45%), timed-out, cross-dir, or unowned cloud tasks; owned same-dir terminal deletes with delete_source_file=False."""
    from app.handlers import offline_task_handler
    from app.utils.sqlitelib import SqlLiteLib

    with SqlLiteLib() as sqlite:
        sqlite.execute_sql(
            """
            CREATE TABLE IF NOT EXISTS offline_task (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                magnet TEXT,
                save_path TEXT,
                is_download INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                completed_at TEXT
            )
            """,
            (),
        )
        m_active = "magnet:?xt=urn:btih:5901590159015901590159015901590159015901"
        m_cross = "magnet:?xt=urn:btih:5902590259025902590259025902590259025902"
        m_unowned = "magnet:?xt=urn:btih:5903590359035903590359035903590359035903"
        m_owned_fail = "magnet:?xt=urn:btih:5904590459045904590459045904590459045904"
        for title, mag in [
            ("active45", m_active),
            ("crossdir", m_cross),
            ("unowned", m_unowned),
            ("ownedfail", m_owned_fail),
        ]:
            sqlite.execute_sql(
                "INSERT INTO offline_task (title, magnet, save_path, is_download) VALUES (?, ?, ?, 0)",
                (title, mag, "/downloads"),
            )
        active_id = sqlite.query_one("SELECT id FROM offline_task WHERE title = 'active45'")

    # 1. retry_single_offline_task_now on active 45% task -> NEVER calls del_faild_offline_task!
    c_single = MagicMock()
    c_single.token_version = 1
    c_single.refresh_token = "rt_59"
    c_single.access_token = "at_59"
    c_single.get_file_info.return_value = {"file_id": "10", "fid": "10"}
    c_single.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "10",
        "account_token_version": 1,
        "results": [{
            "url": m_active,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "account_token_version": 1,
        }],
    }
    ih_59_active = "5901590159015901590159015901590159015901"
    ih_59_cross = "5902590259025902590259025902590259025902"
    ih_59_unowned = "5903590359035903590359035903590359035903"
    ih_59_owned_fail = "5904590459045904590459045904590459045904"
    c_single.get_offline_tasks_for_links.return_value = [{
        "url": m_active,
        "status": 1,
        "percentDone": 45,
        "name": "active45.mkv",
        "wp_path_id": "10",
        "info_hash": ih_59_active,
    }]
    c_single.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_single

    with patch("app.handlers.offline_task_handler.time.sleep", return_value=None):
        res_single = offline_task_handler.retry_single_offline_task_now(int(active_id))
    assert res_single["ok"] is True and res_single["completed"] is False
    c_single.del_faild_offline_task.assert_not_called()

    # 2. try_to_offline2115_again across active 45%, cross-dir, unowned, and owned same-dir terminal failed
    c_batch = MagicMock()
    c_batch.token_version = 1
    c_batch.refresh_token = "rt_59b"
    c_batch.access_token = "at_59b"
    c_batch.get_quota_info.return_value = {"count": 100, "used": 0}
    c_batch.get_file_info.return_value = {"file_id": "10", "fid": "10"}
    c_batch.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "10",
        "account_token_version": 1,
        "results": [
            {"url": m_active, "owned_by_current_submit": True, "wp_path_id": "10", "account_token_version": 1},
            {"url": m_cross, "owned_by_current_submit": True, "wp_path_id": "10", "account_token_version": 1},
            {"url": m_unowned, "owned_by_current_submit": False, "wp_path_id": "10", "account_token_version": 1},
            {"url": m_owned_fail, "owned_by_current_submit": True, "wp_path_id": "10", "account_token_version": 1, "info_hash": ih_59_owned_fail},
        ],
    }
    c_batch.get_offline_tasks_for_links.return_value = [
        {"url": m_active, "status": 1, "percentDone": 45, "wp_path_id": "10", "info_hash": ih_59_active},
        {"url": m_cross, "status": -1, "percentDone": 0, "wp_path_id": "99", "info_hash": ih_59_cross},
        {"url": m_unowned, "status": -1, "percentDone": 0, "wp_path_id": "10", "info_hash": ih_59_unowned},
        {"url": m_owned_fail, "status": -1, "percentDone": 0, "wp_path_id": "10", "info_hash": ih_59_owned_fail},
    ]
    c_batch.del_faild_offline_task = MagicMock(return_value=True)
    init.openapi_115 = c_batch

    with patch("app.handlers.offline_task_handler.time.sleep", return_value=None), \
         patch("app.handlers.offline_task_handler.add_task_to_queue", return_value=None):
        offline_task_handler.try_to_offline2115_again()

    assert c_batch.del_faild_offline_task.call_count == 1
    args, kwargs = c_batch.del_faild_offline_task.call_args
    assert args[0] == ih_59_owned_fail
    del_src = kwargs.get("delete_source_file", args[1] if len(args) > 1 else None)
    assert del_src is False


def test_60_r5_p1_04_overwrite_short_page_truncation_returns_unknown_and_blocks_upload(isolated_env, tmp_path):
    """R5 P1-04: real OpenAPI_115.get_file_list_page_checked short-page truncation (count=2, len=1) returns status='unknown' and hard-blocks overwrite upload."""
    from app.core.open_115 import OpenAPI_115
    from app.web import services

    real_client = OpenAPI_115.create_empty()
    real_client.set_tokens("at_short_page", "rt_short_page", persist=False)
    real_client.expires_at = time.time() + 3600

    # Upstream claims count=2 but only returns 1 non-matching item (short page truncation!)
    def _fake_api(method, url, params=None, **kw):
        if "/open/ufile/files" in url:
            return {
                "code": 0,
                "count": 2,
                "data": [{"fid": "101", "fn": "other.bin", "fc": "1", "pid": "50"}],
            }
        if "/open/folder/get_info" in url:
            return {"code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0"}}
        return {"code": 0, "data": {}}

    real_client._make_api_request = MagicMock(side_effect=_fake_api)
    real_client.upload_file = MagicMock()
    real_client.upload_file_to_cid = MagicMock()
    init.openapi_115 = real_client

    chk = services._find_same_name_in_dir_checked("50", "target.bin")
    assert chk["status"] == "unknown"
    assert chk.get("item") is None

    # Full overwrite upload MUST fail closed BEFORE uploading!
    with pytest.raises(RuntimeError, match="同名"):
        services.upload_cloud_file_payload(
            file_name="target.bin",
            content_bytes=b"payload-data",
            to_cid="50",
            overwrite=True,
        )
    real_client.upload_file.assert_not_called()
    real_client.upload_file_to_cid.assert_not_called()

    # Also verify explicit mock get_file_list_page_checked returning truncated=True -> status='unknown'
    m_client = MagicMock()
    m_client.get_file_list_page_checked = MagicMock(
        return_value={"ok": False, "items": [], "count": 2, "has_more": True, "truncated": True, "error": "short_page_truncated"}
    )
    init.openapi_115 = m_client
    chk_m = services._find_same_name_in_dir_checked("50", "target.bin")
    assert chk_m["status"] == "unknown"


def test_61_r5_p1_05_recovery_legacy_id_persist_no_dup_and_51st_item_no_starvation(isolated_env):
    """R5 P1-05: legacy recovery records without recovery_id get persisted UUIDs with zero duplicates; 51st record is scheduled on next pass without starvation."""
    from app.web import services

    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)

    # Part A: Legacy entry MISSING recovery_id (with valid account proof) -> after reconcile, ONLY 1 record exists on disk (resolved, no duplicate pending copy!)
    c_leg = MagicMock()
    c_leg.token_version = 1
    c_leg.refresh_token = "rt_61_leg"
    c_leg.access_token = "at_61_leg"
    dir_61_leg = [{"fid": "6101", "fn": ".__tg115_bak_legacy.bin", "fc": "1", "pid": "50"}]
    c_leg.get_file_list_page_checked = MagicMock(
        side_effect=lambda **kw: {
            "ok": True,
            "items": [dict(x) for x in dir_61_leg],
            "count": len(dir_61_leg),
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )

    def _ren_61_leg(fid, new_name, **_kw):
        for it in dir_61_leg:
            if it["fid"] == str(fid):
                it["fn"] = new_name
        return (True, "")

    c_leg.rename_file_by_id_with_detail.side_effect = _ren_61_leg
    init.openapi_115 = c_leg
    _, fp_61_leg, ver_61_leg, _ = services._capture_active_115_account_snapshot()

    legacy_payload = [{
        "created_at": 1700000001,
        "account_fingerprint": fp_61_leg,
        "account_token_version": ver_61_leg,
        "target_cid": "50",
        "file_name": "legacy.bin",
        "old_file_id": "6101",
        "backup_file_name": ".__tg115_bak_legacy.bin",
        "temp_file_id": "6102",
        "temp_file_name": ".__tg115_tmp_legacy.bin",
        "reason": "rate_limited",
        "status": "pending",
    }]
    rec_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    r_leg = services.reconcile_pending_overwrite_recoveries()
    assert r_leg["ok"] is True
    assert r_leg["resolved"] == 1
    assert r_leg["pending"] == 0
    disk_after_leg = json.loads(rec_path.read_text(encoding="utf-8"))["records"]
    assert len(disk_after_leg) == 1
    assert disk_after_leg[0]["status"] == "resolved"
    assert str(disk_after_leg[0].get("recovery_id") or "").strip() != ""

    # Part B: 51 pending records (#1..#50 persistently fail rename, #51 succeeds) -> Round 2 MUST schedule & resolve #51!
    c_51 = MagicMock()
    c_51.token_version = 1
    c_51.refresh_token = "rt_61_51"
    c_51.access_token = "at_61_51"
    init.openapi_115 = c_51
    _, fp_61_51, ver_61_51, _ = services._capture_active_115_account_snapshot()

    records_51 = []
    bak_items_51 = []
    for i in range(1, 52):
        records_51.append({
            "recovery_id": f"rec-{i:03d}",
            "created_at": 1700000000 + i,
            "account_fingerprint": fp_61_51,
            "account_token_version": ver_61_51,
            "target_cid": "50",
            "file_name": f"file_{i:03d}.bin",
            "old_file_id": str(7000 + i),
            "backup_file_name": f".__tg115_bak_{i:03d}.bin",
            "temp_file_id": str(8000 + i),
            "temp_file_name": f".__tg115_tmp_{i:03d}.bin",
            "reason": "rate_limited",
            "status": "pending",
        })
        bak_items_51.append({"fid": str(7000 + i), "fn": f".__tg115_bak_{i:03d}.bin", "fc": "1", "pid": "50"})
    rec_path.write_text(json.dumps(records_51), encoding="utf-8")

    c_51.get_file_list_page_checked = MagicMock(
        side_effect=lambda **kw: {
            "ok": True,
            "items": [dict(x) for x in bak_items_51],
            "count": len(bak_items_51),
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )

    def _rename_51(fid, new_name, **_kw):
        if fid == "7051":
            for it in bak_items_51:
                if it["fid"] == "7051":
                    it["fn"] = new_name
            return (True, "")
        return (False, "temporary_failure")

    c_51.rename_file_by_id_with_detail.side_effect = _rename_51

    # Round 1: processes #1..#50 (all fail, last_checked_at stamped)
    r1 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert r1["checked"] == 50
    assert r1["resolved"] == 0
    assert r1["pending"] == 51

    # Round 2: #51 has last_checked_at=0 so it is scheduled FIRST and resolved!
    r2 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert r2["resolved"] == 1
    assert r2["pending"] == 50
    disk_after_51 = json.loads(rec_path.read_text(encoding="utf-8"))["records"]
    rec_51_entry = [r for r in disk_after_51 if r["recovery_id"] == "rec-051"][0]
    assert rec_51_entry["status"] == "resolved"


def test_62_r5_p1_22_out_true_wrong_sender_rejected_and_bot_identity_validates_msg(isolated_env, tmp_path):
    """R5 P1-22: out=True NEVER overrides conflicting sender_id; Bot MTProto download path enforces strict chat_id/message_id/media_validator before streaming."""
    from telethon.tl.types import Document, DocumentAttributeFilename, DocumentAttributeVideo, Message, MessageMediaDocument, PeerUser
    from app.handlers import video_handler
    from app.utils import tg_file_downloader

    bot_id = 777001
    expected_uid = 42001
    wrong_uid = 99999

    doc = Document(
        id=12345678,
        access_hash=1,
        file_reference=b"ref",
        date=None,
        mime_type="video/mp4",
        size=8888,
        dc_id=1,
        attributes=[
            DocumentAttributeFilename(file_name="clip.mp4"),
            DocumentAttributeVideo(duration=12, w=1280, h=720),
        ],
    )
    meta = {
        "chat_id": expected_uid,
        "user_id": expected_uid,
        "message_id": 77,
        "media_kind": "video",
        "mime_type": "video/mp4",
        "file_name": "clip.mp4",
        "duration": 12,
        "width": 1280,
        "height": 720,
        "file_size": 8888,
        "file_id": "",
        "file_unique_id": "",
    }

    # 1. Telethon private message with out=True BUT from_id=WRONG_USER -> MUST reject!
    msg_wrong_sender = Message(
        id=77,
        peer_id=PeerUser(user_id=bot_id),
        from_id=PeerUser(user_id=wrong_uid),
        date=None,
        message="",
        out=True,
        media=MessageMediaDocument(document=doc),
    )
    assert video_handler._match_telegram_video_message(msg_wrong_sender, meta, bot_peer_id=bot_id) is False

    # Control: same message with matching sender_id=expected_uid -> accepted
    msg_right_sender = Message(
        id=77,
        peer_id=PeerUser(user_id=bot_id),
        from_id=PeerUser(user_id=expected_uid),
        date=None,
        message="",
        out=True,
        media=MessageMediaDocument(document=doc),
    )
    assert video_handler._match_telegram_video_message(msg_right_sender, meta, bot_peer_id=bot_id) is True

    # 2. Bot identity download path: wrong chat_id / wrong media MUST fail validation BEFORE _stream_download_msg_to_path!
    init.bot_config["bot_token"] = "123456789:demo_bot_token_placeholder_xyz12345"
    init.bot_config["tg_api_id"] = 123456
    init.bot_config["tg_api_hash"] = "demo_api_hash_placeholder_0000"

    wrong_chat_msg = Message(
        id=77,
        peer_id=PeerUser(user_id=wrong_uid),
        from_id=PeerUser(user_id=wrong_uid),
        date=None,
        message="",
        out=False,
        media=MessageMediaDocument(document=doc),
    )
    # Also test same chat_id + message_id but mismatched media metadata (wrong mime/name/duration)
    wrong_doc = Document(
        id=99999999,
        access_hash=1,
        file_reference=b"ref2",
        date=None,
        mime_type="video/webm",
        size=8888,
        dc_id=1,
        attributes=[
            DocumentAttributeFilename(file_name="other.webm"),
            DocumentAttributeVideo(duration=99, w=640, h=480),
        ],
    )
    wrong_media_msg = Message(
        id=77,
        peer_id=PeerUser(user_id=expected_uid),
        from_id=PeerUser(user_id=expected_uid),
        date=None,
        message="",
        out=False,
        media=MessageMediaDocument(document=wrong_doc),
    )

    async def _run_bot_dl_check(candidate_msg):
        fake_mtproto = MagicMock()
        fake_mtproto.get_messages = AsyncMock(return_value=candidate_msg)
        stream_mock = AsyncMock(return_value=str(tmp_path / "out.mp4"))
        state = {
            "lock": asyncio.Lock(),
            "download_sem": asyncio.Semaphore(1),
            "client": fake_mtproto,
            "ref_count": 0,
            "broken": False,
            "creds": None,
        }
        with patch.object(tg_file_downloader, "_get_loop_state", return_value=state), \
             patch.object(tg_file_downloader, "_acquire_mtproto_client_locked", new=AsyncMock(return_value=fake_mtproto)), \
             patch.object(tg_file_downloader, "_release_mtproto_client_locked", new=AsyncMock(return_value=None)), \
             patch.object(tg_file_downloader, "_stream_download_msg_to_path", new=stream_mock):
            res = await video_handler._try_download_video_via_bot_identity(meta, str(tmp_path / "out.mp4"))
            return res, stream_mock

    res_wc, stream_wc = asyncio.run(_run_bot_dl_check(wrong_chat_msg))
    assert res_wc is None
    stream_wc.assert_not_called()

    res_wm, stream_wm = asyncio.run(_run_bot_dl_check(wrong_media_msg))
    assert res_wm is None
    stream_wm.assert_not_called()


def test_63_r5_r3_p1_01_backup_protected_at_registration_survives_inaccessible_and_mark_fail(isolated_env, tmp_path):
    """R5 R3-P1-01: backup is registered with pending_manual_recovery=True BEFORE swap; survives inaccessible rollback and mark failure; cleared only after swap succeeds."""
    from app.handlers import sync_handler

    # Case A: swap fails + backup appears inaccessible during rollback -> raises _SyncRollbackFailedError,
    # manifest ALREADY has pending_manual_recovery=True -> subsequent prune NEVER deletes backup!
    strm_a = tmp_path / "strm_a"
    target_a = strm_a / "movies"
    target_a.mkdir(parents=True)
    (target_a / "poster.jpg").write_bytes(b"keep-me-a")

    real_rename = os.rename
    real_exists = Path.exists

    def _fail_stage_rename_a(src, dst):
        if Path(dst) == target_a and "_stage_" in str(src):
            raise OSError("simulated swap failure A")
        return real_rename(src, dst)

    def _hide_backup_exists(self):
        if ".tg115_sync_backups" in str(self) and self.name.startswith("bak_"):
            return False
        return real_exists(self)

    mnt_root = (tmp_path / "mnt").resolve()

    with patch("app.handlers.sync_handler.os.rename", side_effect=_fail_stage_rename_a), \
         patch.object(Path, "exists", _hide_backup_exists):
        with pytest.raises(sync_handler._SyncRollbackFailedError):
            sync_handler._stage_and_swap_strm_files(
                strm_a.resolve(), mnt_root, target_a, Path("movies"), ["/movies/a.mkv"]
            )

    manifest_a = strm_a.resolve() / ".tg115_sync_backups" / "manifest.json"
    data_a = json.loads(manifest_a.read_text(encoding="utf-8"))
    entries_a = data_a["backups"][str(target_a.resolve())]
    assert len(entries_a) == 1
    assert entries_a[0]["pending_manual_recovery"] is True
    bak_a = strm_a.resolve() / ".tg115_sync_backups" / entries_a[0]["backup_name"]
    assert bak_a.exists() and (bak_a / "poster.jpg").read_bytes() == b"keep-me-a"

    # Pruning with keep_backup=None MUST still preserve protected backup!
    sync_handler._prune_recorded_sync_backups(strm_a.resolve(), target_a, keep_backup=None)
    assert bak_a.exists()

    # Case B: swap fails + _mark_sync_backup_protected fails (returns False) -> backup STILL protected!
    strm_b = tmp_path / "strm_b"
    target_b = strm_b / "shows"
    target_b.mkdir(parents=True)
    (target_b / "nfo.xml").write_text("<show/>", encoding="utf-8")

    def _fail_swap_and_rollback_b(src, dst):
        if Path(dst) == target_b:
            raise OSError("simulated swap & rollback failure B")
        return real_rename(src, dst)

    with patch("app.handlers.sync_handler.os.rename", side_effect=_fail_swap_and_rollback_b), \
         patch.object(sync_handler, "_mark_sync_backup_protected", return_value=False):
        with pytest.raises(sync_handler._SyncRollbackFailedError):
            sync_handler._stage_and_swap_strm_files(
                strm_b.resolve(), mnt_root, target_b, Path("shows"), ["/shows/ep1.mkv"]
            )

    manifest_b = strm_b.resolve() / ".tg115_sync_backups" / "manifest.json"
    entries_b = json.loads(manifest_b.read_text(encoding="utf-8"))["backups"][str(target_b.resolve())]
    assert entries_b[0]["pending_manual_recovery"] is True
    bak_b = strm_b.resolve() / ".tg115_sync_backups" / entries_b[0]["backup_name"]
    assert bak_b.exists()
    sync_handler._prune_recorded_sync_backups(strm_b.resolve(), target_b, keep_backup=None)
    assert bak_b.exists()

    # Case C: normal successful sync clears pending_manual_recovery to False -> older unprotected backups rotate normally
    strm_c = tmp_path / "strm_c"
    target_c = strm_c / "anime"
    target_c.mkdir(parents=True)
    (target_c / "old.strm").write_text("/mnt/anime/old.mkv", encoding="utf-8")

    sync_handler._stage_and_swap_strm_files(
        strm_c.resolve(), mnt_root, target_c, Path("anime"), ["/anime/ep1.mkv"]
    )
    manifest_c = strm_c.resolve() / ".tg115_sync_backups" / "manifest.json"
    entries_c = json.loads(manifest_c.read_text(encoding="utf-8"))["backups"][str(target_c.resolve())]
    assert len(entries_c) == 1
    assert entries_c[0]["pending_manual_recovery"] is False
    bak_c = strm_c.resolve() / ".tg115_sync_backups" / entries_c[0]["backup_name"]
    sync_handler._prune_recorded_sync_backups(strm_c.resolve(), target_c, keep_backup=None)
    assert not bak_c.exists()


def test_64_r5_r3_p1_02_web_qr_setup_and_console_cancel_blocks_worker_commit(isolated_env):
    """R5 R3-P1-02: cancelling EITHER /setup/qr/start OR /115/qr/start coroutine immediately cancels pre-reserved OAuth version & blocks worker commit."""
    from app.core.open_115 import OpenAPI_115
    from app.web import qr_auth, routes

    def _run_route_cancel_case(route_kind: str):
        qr_auth._sessions.clear()
        qr_auth._ip_start_timestamps.clear()
        real_client = OpenAPI_115.create_empty()
        real_client.app_id = "100199999"
        init.openapi_115 = real_client
        init.bot_config["115_app_id"] = "100199999"

        worker_in_post = threading.Event()
        release_post = threading.Event()
        captured_reserved = {}

        orig_reserve = routes.reserve_web_oauth_session

        def _spy_reserve(*args, **kwargs):
            ver, evt, dl = orig_reserve(*args, **kwargs)
            captured_reserved["ver"] = ver
            captured_reserved["evt"] = evt
            return ver, evt, dl

        def _blocking_post(url, *args, **kwargs):
            if "authDeviceCode" in url:
                worker_in_post.set()
                release_post.wait(timeout=3.0)
                resp = MagicMock()
                resp.json.return_value = {
                    "state": 1,
                    "data": {"uid": "uid_cancel_test", "time": int(time.time()), "sign": "sig_test", "qrcode": "https://example.com/qr"},
                }
                return resp
            if "deviceCodeToToken" in url:
                resp = MagicMock()
                resp.json.return_value = {
                    "state": 1,
                    "data": {"access_token": "at_should_not_commit", "refresh_token": "rt_should_not_commit", "expires_in": 7200},
                }
                return resp
            resp = MagicMock()
            resp.json.return_value = {"state": 1, "data": {}}
            return resp

        fake_req = MagicMock()
        fake_req.client = SimpleNamespace(host="198.51.100.10")
        fake_req.headers = {}

        async def _drive():
            with patch.object(routes, "reserve_web_oauth_session", side_effect=_spy_reserve), \
                 patch.object(routes, "is_system_initialized", return_value=False), \
                 patch("app.web.qr_auth.requests.post", side_effect=_blocking_post):
                if route_kind == "setup":
                    coro = routes.api_setup_qr_start(fake_req, routes.SetupQrStartRequest(app_id_115="100199999"))
                else:
                    coro = routes.api_qr_start(fake_req, {"username": "admin", "auth_type": "session"})
                task = asyncio.create_task(coro)
                assert await asyncio.to_thread(worker_in_post.wait, 3.0)
                assert captured_reserved.get("ver") and captured_reserved["ver"] > 0
                assert captured_reserved["evt"].is_set() is False

                # Cancel the Web route coroutine while authDeviceCode is in flight!
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                # Cancel event MUST be set immediately!
                assert captured_reserved["evt"].is_set() is True

                # Release the racing worker thread and wait briefly for it to exit
                release_post.set()
                await asyncio.sleep(0.15)

                # Even if a late caller tries commit_oauth_tokens with that version, coordinator MUST reject it!
                committed, reason = real_client.commit_oauth_tokens(
                    captured_reserved["ver"],
                    "at_should_not_commit",
                    "rt_should_not_commit",
                    cancel_event=captured_reserved["evt"],
                )
                assert committed is False
                assert reason in ("session_cancelled", "session_superseded")
                assert real_client.access_token == ""
                assert real_client.refresh_token == ""
                # No active authorized session left in qr_auth._sessions
                assert all(s.get("status") != "authorized" for s in qr_auth._sessions.values())

        asyncio.run(_drive())

    _run_route_cancel_case("setup")
    _run_route_cancel_case("console")


def test_65_r5_r4_p1_01_and_r5_p2_01_web_cloud_switch_and_path_unconfirmed_display(isolated_env):
    """R5 R4-P1-01 + R5-P2-01: Web cloud tasks never return ok=True/stale data on account switch; path_unconfirmed displays '目标目录待确认' (never done/全部完成)."""
    from app.core import batch_task_manager
    from app.handlers import menu_views
    from app.web import services

    # Part A (R4-P1-01): 3 mid-flight switch modes all return ok=False, account_switched=True, tasks=[]
    # Mode 1: token_version increments mid-fetch
    c1 = MagicMock()
    c1.token_version = 1
    c1.refresh_token = "rt_m1"
    c1.access_token = "at_m1"

    def _fetch_m1(page=1):
        c1.token_version = 2
        c1.refresh_token = "rt_m1_new"
        return {"tasks": [{"info_hash": "stale_1", "name": "old", "status": 2, "percentDone": 100}], "count": 1, "page_count": 1}

    c1.get_offline_tasks_by_page.side_effect = _fetch_m1
    init.openapi_115 = c1
    services.invalidate_cloud_tasks_cache()
    res1 = services.get_cloud_tasks_payload(page=1, force=True)
    assert res1["ok"] is False
    assert res1.get("account_switched") is True
    assert res1["tasks"] == []
    assert services._cloud_page_cache == {}

    # Mode 2: init.openapi_115 client instance replaced mid-fetch
    c2_old = MagicMock()
    c2_old.token_version = 1
    c2_old.refresh_token = "rt_old"
    c2_old.access_token = "at_old"
    c2_new = MagicMock()
    c2_new.token_version = 1
    c2_new.refresh_token = "rt_new"
    c2_new.access_token = "at_new"

    def _fetch_m2(page=1):
        init.openapi_115 = c2_new
        return {"tasks": [{"info_hash": "stale_2", "name": "old2", "status": 2, "percentDone": 100}], "count": 1, "page_count": 1}

    c2_old.get_offline_tasks_by_page.side_effect = _fetch_m2
    init.openapi_115 = c2_old
    services.invalidate_cloud_tasks_cache()
    res2 = services.get_cloud_tasks_payload(page=1, force=True)
    assert res2["ok"] is False
    assert res2.get("account_switched") is True
    assert res2["tasks"] == []

    # Mode 3: get_offline_tasks_by_page directly returns {"account_switched": True, "tasks": [...]}
    c3 = MagicMock()
    c3.token_version = 1
    c3.refresh_token = "rt_m3"
    c3.access_token = "at_m3"
    c3.get_offline_tasks_by_page.return_value = {
        "account_switched": True,
        "tasks": [{"info_hash": "stale_3", "name": "old3", "status": 2, "percentDone": 100}],
    }
    init.openapi_115 = c3
    services.invalidate_cloud_tasks_cache()
    res3 = services.get_cloud_tasks_payload(page=1, force=True)
    assert res3["ok"] is False
    assert res3.get("account_switched") is True
    assert res3["tasks"] == []

    # Part B (R5-P2-01): path_unconfirmed group/items MUST NOT show as 'done' or '全部完成' in TG & Web!
    batch_task_manager.initialize_batch_task_tables()
    gid = batch_task_manager.create_batch_task_group(
        folder_name="UnconfirmedPack",
        save_path="/movies",
        total_count=1,
        chat_id=42,
        initial_status="path_unconfirmed",
    )
    batch_task_manager.save_batch_task_items(
        gid,
        [{"link": "magnet:?xt=urn:btih:6565656565656565656565656565656565656565", "name": "ep1.mkv"}],
        initial_status="path_unconfirmed",
    )

    groups = menu_views._load_queue_groups(limit=50)
    g_match = [g for g in groups if g["group_id"] == gid]
    assert len(g_match) == 1
    assert g_match[0]["category"] != "done"
    assert g_match[0]["category"] == "fail"
    assert g_match[0]["stage_override"] == "目标目录待确认"
    assert g_match[0]["group_status"] == "path_unconfirmed"
    assert g_match[0]["u"] == 1

    # Web unified tasks queue
    web_queue = services.list_unified_tasks_payload(filter_key="all", limit=50)
    web_items = [e for e in web_queue["tasks"] if e.get("batch_group_id") == gid]
    assert len(web_items) == 1
    assert web_items[0]["category"] != "done"
    assert web_items[0]["category"] == "fail"
    assert web_items[0]["stage"] == "目标目录待确认"
    assert "全部完成" not in web_items[0]["stage"]
    assert web_items[0]["path_unconfirmed"] == 1
    web_done = services.list_unified_tasks_payload(filter_key="done", limit=50)
    assert not any(e.get("batch_group_id") == gid for e in web_done["tasks"])

    # TG tasks view & detail view
    tg_text, tg_kb = menu_views.build_tasks_view("all")
    btn_labels = [b.text for row in tg_kb.inline_keyboard for b in row]
    assert any("目标目录待确认" in lbl for lbl in btn_labels)
    assert not any("已完成" in lbl and "UnconfirmedPack" in lbl for lbl in btn_labels)

    detail_text, _ = menu_views.build_batch_group_detail_view(gid)
    assert "目标目录待确认" in detail_text
    assert "全部完成" not in detail_text


# =============================================================================
# Round 6 Astra Final Audit Regression Tests (test_66 .. test_73)
# =============================================================================

def test_66_r6_p0_02_r4_p0_01_task_id_mutation_8_to_9_and_account_scope_forwarded_to_core_clean(isolated_env):
    """R8 P0-02 + R4-P0-01: real submit/poll/clean/delete chain with positive controls + sub-item state=False/code=10008/existing + id alias mutation/conflict + real pre-submit snapshot + mid-clean account switch."""
    from app.core import batch_task_manager
    from app.core.open_115 import OpenAPI_115
    from app.handlers import av_download_handler, download_batch, offline_task_handler

    batch_task_manager.initialize_batch_task_tables()
    init.bot_config["clean_policy"] = {"switch": "on", "less_than": "100M"}
    init.bot_config["auto_retry"] = False
    init.bot_config["create_folder_for_batch"] = False

    magnet_66 = "magnet:?xt=urn:btih:6666666666666666666666666666666666666666"

    def _run_real_batch_probe(
        *,
        dedicated: bool,
        submit_data: list,
        poll_sequence: list,
        pre_submit_tasks=None,
    ):
        """Run REAL OpenAPI_115 pre-submit snapshot + submit + poll + batch_auto_clean + safe_delete_cloud_offline_record."""
        real_c = OpenAPI_115.create_empty()
        real_c.set_tokens("at_66_real", "rt_66_real", persist=False)
        del_file_calls = []
        del_task_calls = []
        effective_seq = [list(pre_submit_tasks or [])] + list(poll_sequence)
        poll_idx = {"n": 0}
        list_calls = {"n": 0}
        snapshot_hits = {"n": 0}

        def _fake_api(method, url, params=None, data=None, headers=None, **kw):
            if "/open/offline/get_quota_info" in url:
                return {"state": True, "code": 0, "data": {"count": 100, "used": 0}}
            if "/open/folder/get_info" in url:
                req_p = str((params or {}).get("path") or "/shared")
                req_segs = [s for s in req_p.split("/") if s]
                req_name = req_segs[-1] if req_segs else "shared"
                req_pid = "0" if len(req_segs) <= 1 else "5"
                return {"state": True, "code": 0, "data": {"file_id": "10", "file_name": req_name, "file_category": "0", "parent_id": req_pid}}
            if "/open/offline/add_task_urls" in url:
                return {"state": True, "code": 0, "data": submit_data}
            if "/open/offline/get_task_list" in url:
                i = poll_idx["n"]
                poll_idx["n"] += 1
                tasks_now = effective_seq[min(i, len(effective_seq) - 1)]
                return {"state": True, "code": 0, "data": {"count": len(tasks_now), "page_count": 1, "tasks": tasks_now}}
            if "/open/ufile/files" in url:
                list_calls["n"] += 1
                if (not dedicated) and list_calls["n"] == 1:
                    return {"state": True, "code": 0, "count": 0, "data": []}
                return {
                    "state": True,
                    "code": 0,
                    "count": 1,
                    "data": [{"fid": "37", "fn": "junk.txt", "fc": "1", "fs": 10, "pid": "10"}],
                }
            if "/open/ufile/delete" in url:
                del_file_calls.append((method, url, data or params))
                return {"state": True, "code": 0}
            if "/open/offline/del_task" in url:
                del_task_calls.append((method, url, data or params))
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        real_c._make_api_request = MagicMock(side_effect=_fake_api)
        if dedicated:
            # Explicitly return (True, True, "10") so REAL newly-created dedicated folder branch is exercised!
            real_c.create_dir_for_file_with_id = MagicMock(return_value=(True, True, "10"))
        init.openapi_115 = real_c

        orig_snap = download_batch._snapshot_preexisting_cloud_tasks_for_batch

        def _counting_snap(cli, urls):
            snapshot_hits["n"] += 1
            assert len(urls) >= 1
            return orig_snap(cli, urls)

        with patch("app.handlers.download_batch._snapshot_preexisting_cloud_tasks_for_batch", side_effect=_counting_snap), \
             patch("app.handlers.download_batch.time.sleep", return_value=None), \
             patch("app.utils.poll_scheduler.INITIAL_WAIT_SECONDS", 0), \
             patch("app.utils.message_queue.add_task_to_queue", return_value=None):
            if dedicated:
                download_batch.download_tasks_batch(
                    [{"link": magnet_66, "name": "junk.txt"}],
                    "/movies",
                    42,
                    custom_folder_name="Ded66New",
                    notify_tg=False,
                    force_subfolder=True,
                )
            else:
                download_batch.download_tasks_batch(
                    [{"link": magnet_66, "name": "junk.txt"}],
                    "/shared",
                    42,
                    notify_tg=False,
                    folder_strategy="none",
                )
        assert snapshot_hits["n"] >= 1, "Real pre-submit snapshot MUST execute before batch submission!"
        return del_file_calls, del_task_calls

    btih_66 = "6" * 40
    btih_88 = "8" * 40
    other_magnet_66 = f"magnet:?xt=urn:btih:{btih_88}"

    # 0. POSITIVE CONTROLS (shared dir & dedicated dir): valid owned submit (task_id=8, info_hash=btih_66) + matching poll
    #    MUST actually delete file 37 and delete cloud record (proves negative controls below are non-vacuous!)
    df_pos, dt_pos = _run_real_batch_probe(
        dedicated=False,
        submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
        ],
    )
    assert len(df_pos) >= 1 and len(dt_pos) >= 1

    df_pos_ded, dt_pos_ded = _run_real_batch_probe(
        dedicated=True,
        submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
        ],
    )
    assert len(df_pos_ded) >= 1 and len(dt_pos_ded) >= 1

    # 1a. Shared dir (REAL submit chain): submit returns task_id="8", poll returns task_id="9" -> 0 file delete, 0 task delete!
    df, dt = _run_real_batch_probe(
        dedicated=False,
        submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
        ],
    )
    assert df == [] and dt == []

    # 1b. Shared dir (REAL submit omits identity): poll 1 binds task_id="8", poll 2 mutates to task_id="9" -> 0 delete!
    df, dt = _run_real_batch_probe(
        dedicated=False,
        submit_data=[{"state": True, "code": 0, "url": magnet_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 1, "percentDone": 40, "name": "junk.txt", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
        ],
    )
    assert df == [] and dt == []

    # 1c. Shared dir (REAL submit omits identity): poll 1 binds info_hash=btih_66, poll 2 mutates to btih_88 -> 0 delete!
    df, dt = _run_real_batch_probe(
        dedicated=False,
        submit_data=[{"state": True, "code": 0, "url": magnet_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 1, "percentDone": 50, "name": "junk.txt", "wp_path_id": "10", "info_hash": btih_66}],
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "info_hash": btih_88}],
        ],
    )
    assert df == [] and dt == []

    # 1d. Shared dir: neither submit nor poll supplies credible task_id/info_hash -> empty expected identity NEVER passes!
    df, dt = _run_real_batch_probe(
        dedicated=False,
        submit_data=[{"state": True, "code": 0, "url": magnet_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10"}],
        ],
    )
    assert df == [] and dt == []

    # 1e. R9/R12 P0-02: Outer submit succeeds, sub-item explicitly `state=False, code=10008`, `status='existing'`,
    #     boolean/float reuse flags (`existing=True`, `duplicate=1.0`), `ok=False`, `error=True`,
    #     URL vs info_hash conflict (`url=magnet_66, info_hash=btih_88`), `url` vs `link` alias conflict -> 0 delete!
    for ded_flag in (False, True):
        for bad_sub_item in (
            {"state": False, "code": 10008, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "status": "existing", "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "existing": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "duplicate": 1.0, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "ok": False, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "error": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "preexisting": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "reused": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "message": "离线任务已存在", "url": magnet_66, "task_id": "8", "info_hash": btih_66},
            {"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_88},
            {"state": True, "code": 0, "url": magnet_66, "link": other_magnet_66, "task_id": "8", "info_hash": btih_66},
        ):
            df, dt = _run_real_batch_probe(
                dedicated=ded_flag,
                submit_data=[bad_sub_item],
                poll_sequence=[
                    [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
                ],
            )
            assert df == [] and dt == []

        # R12 P0-02 & P1-07: Non-vacuous negative controls where submit AND poll share exact matching `btih_66`
        # (proving EVERY single guard independently blocks delete, zero hash-mismatch false positives!):
        for outer_override, snap_fail, poll_task_override, poll_data_extra in (
            ({"state": True, "code": 0, "ok": False, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, None, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, True, None, {}),
            ({"state": True, "code": 0, "data": []}, False, None, {}),
            ({"state": True, "code": 0, "data": [{}]}, False, None, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": other_magnet_66, "task_id": "8", "info_hash": btih_88}]}, False, None, {}),
            ({"state": True, "code": 0, "url": other_magnet_66, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, None, {}),
            ({"state": True, "code": 0, "data": {"ok": False, "tasks": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}}, False, None, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "errNo": 1, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, None, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "owned_by_current_submit": "false", "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, None, {}),
            # Polling-side P1-07 probes (valid submit with btih_66, poisoned polling task/page):
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, {"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66, "ok": False, "err_code": 1}, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, {"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66, "hash": btih_88}, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, {"url": other_magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}, {}),
            ({"state": True, "code": 0, "data": [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}]}, False, None, {"truncated": True}),
        ):
            real_c2 = OpenAPI_115.create_empty()
            real_c2.set_tokens("at_66_r10", "rt_66_r10", persist=False)
            d_files2, d_tasks2 = [], []
            p_n = {"n": 0}
            l_n = {"n": 0}

            def _fake_api_r10(
                method, url, params=None, data=None, headers=None,
                _ov=outer_override, _sf=snap_fail, _pto=poll_task_override, _pde=poll_data_extra, **kw
            ):
                if "/open/offline/get_quota_info" in url:
                    return {"state": True, "code": 0, "data": {"count": 100, "used": 0}}
                if "/open/folder/get_info" in url:
                    return {"state": True, "code": 0, "data": {"file_id": "10", "file_name": "target", "file_category": "0", "parent_id": "0"}}
                if "/open/offline/add_task_urls" in url:
                    return _ov
                if "/open/offline/get_task_list" in url:
                    p_n["n"] += 1
                    if p_n["n"] == 1:
                        if _sf:
                            return {"state": False, "code": 500, "error": "snapshot_down"}
                        return {"state": True, "code": 0, "data": {"count": 0, "page_count": 1, "tasks": []}}
                    t_item = _pto if _pto is not None else {
                        "url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt",
                        "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66,
                    }
                    return {"state": True, "code": 0, "data": {"count": 1, "page_count": 1, "tasks": [t_item], **_pde}}
                if "/open/ufile/files" in url:
                    l_n["n"] += 1
                    if (not ded_flag) and l_n["n"] == 1:
                        return {"state": True, "code": 0, "count": 0, "data": []}
                    return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": "junk.txt", "fc": "1", "fs": 10, "pid": "10"}]}
                if "/open/ufile/delete" in url:
                    d_files2.append(data or params)
                    return {"state": True, "code": 0}
                if "/open/offline/del_task" in url:
                    d_tasks2.append(data or params)
                    return {"state": True, "code": 0}
                return {"state": True, "code": 0, "data": {}}

            real_c2._make_api_request = MagicMock(side_effect=_fake_api_r10)
            if ded_flag:
                real_c2.create_dir_for_file_with_id = MagicMock(return_value=(True, True, "10"))
            init.openapi_115 = real_c2
            with patch("app.handlers.download_batch.time.sleep", return_value=None), \
                 patch("app.utils.poll_scheduler.INITIAL_WAIT_SECONDS", 0), \
                 patch("app.utils.message_queue.add_task_to_queue", return_value=None):
                if ded_flag:
                    download_batch.download_tasks_batch(
                        [{"link": magnet_66, "name": "junk.txt"}], "/movies", 42,
                        custom_folder_name="DedR10", notify_tg=False, force_subfolder=True,
                    )
                else:
                    download_batch.download_tasks_batch(
                        [{"link": magnet_66, "name": "junk.txt"}], "/shared", 42,
                        notify_tg=False, folder_strategy="none",
                    )
            assert d_files2 == [] and d_tasks2 == []

        # Pre-existing completed task present BEFORE submit -> real pre-submit snapshot protects file 37 & task record!
        df_pre, dt_pre = _run_real_batch_probe(
            dedicated=ded_flag,
            submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            pre_submit_tasks=[
                {"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66},
            ],
            poll_sequence=[
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        )
        assert df_pre == [] and dt_pre == []

    # R9 P0-02: SQLite save_batch_task_items persists `id=8` alias into `task_id="8"` (and revokes ownership on conflict!)
    gid_id8 = batch_task_manager.create_batch_task_group("IdAlias8", "/dl", 2)
    batch_task_manager.save_batch_task_items(gid_id8, [
        {"link": magnet_66, "owned_by_current_submit": True, "id": 8, "wp_path_id": "10", "info_hash": "ih_id8"},
        {"link": "magnet:?xt=urn:btih:" + "7" * 40, "owned_by_current_submit": True, "task_id": "8", "id": "9", "wp_path_id": "10"},
    ])
    rows_id8 = batch_task_manager.get_batch_task_items(gid_id8)
    by_mag = {r["magnet"]: r for r in rows_id8}
    assert by_mag[magnet_66]["task_id"] == "8"
    assert by_mag[magnet_66]["owned_by_current_submit"] == 1
    assert by_mag["magnet:?xt=urn:btih:" + "7" * 40]["task_id"] == ""
    assert by_mag["magnet:?xt=urn:btih:" + "7" * 40]["owned_by_current_submit"] == 0

    # 1f. R8 P0-02: Polling uses `id` alias (`id: "8"` -> `id: "9"`, `task_id: "", id: "9"`, or conflicting `task_id: "8", id: "9"`)
    #     across BOTH shared and dedicated dirs -> 0 delete!
    for ded_flag in (False, True):
        # Submit binds id="8", poll mutates via id="9"
        df, dt = _run_real_batch_probe(
            dedicated=ded_flag,
            submit_data=[{"state": True, "code": 0, "url": magnet_66, "id": "8", "info_hash": "ih_66_alias"}],
            poll_sequence=[
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "id": "9", "info_hash": "ih_66_alias"}],
            ],
        )
        assert df == [] and dt == []

        # Submit omits id, poll 1 binds via `id: "8"`, poll 2 mutates via `id: "9"`
        df, dt = _run_real_batch_probe(
            dedicated=ded_flag,
            submit_data=[{"state": True, "code": 0, "url": magnet_66}],
            poll_sequence=[
                [{"url": magnet_66, "status": 1, "percentDone": 30, "name": "junk.txt", "wp_path_id": "10", "id": "8", "info_hash": "ih_66_alias"}],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "id": "9", "info_hash": "ih_66_alias"}],
            ],
        )
        assert df == [] and dt == []

        # Poll carries BOTH conflicting task_id="8" AND id="9" -> immediate identity_conflict -> 0 delete!
        df, dt = _run_real_batch_probe(
            dedicated=ded_flag,
            submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": "ih_66_alias"}],
            poll_sequence=[
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "8", "id": "9", "info_hash": "ih_66_alias"}],
            ],
        )
        assert df == [] and dt == []

    # Handler-level defense-in-depth: even if upstream detail falsely sets owned_by_current_submit=True
    # alongside state=False/code=10008, download_batch & av_download_handler MUST reject ownership!
    assert download_batch._is_submit_item_rejected_or_existing(
        {"url": magnet_66, "owned_by_current_submit": True, "state": False, "code": 10008}
    ) is True
    assert download_batch._is_submit_item_rejected_or_existing(
        {"url": magnet_66, "owned_by_current_submit": True, "existing": True}
    ) is True
    assert download_batch._is_submit_item_rejected_or_existing(
        {"url": magnet_66, "owned_by_current_submit": True, "task_id": "8", "id": "9"}
    ) is True
    assert av_download_handler._is_submit_item_rejected_or_existing(
        {"url": magnet_66, "owned_by_current_submit": True, "state": False, "code": 10008}
    ) is True
    assert av_download_handler._is_submit_item_rejected_or_existing(
        {"url": magnet_66, "owned_by_current_submit": True, "existing": True}
    ) is True
    assert av_download_handler._extract_task_id_and_conflict({"task_id": "", "id": "9"}) == ("9", False)
    assert av_download_handler._extract_task_id_and_conflict({"task_id": "8", "id": "9"}) == ("", True)

    # Real pre-submit snapshot helper captures existing active/completed keys & info_hashes cleanly
    snap_cli = MagicMock()
    snap_cli.get_offline_tasks_for_links.return_value = [
        {"url": magnet_66, "id": "8", "info_hash": btih_66, "wp_path_id": "10", "status": 2, "percentDone": 100}
    ]
    pre_keys, pre_hashes = download_batch._snapshot_preexisting_cloud_tasks_for_batch(snap_cli, [magnet_66])
    assert len(pre_keys) == 1 and btih_66 in pre_hashes

    # 2a & 2b. Dedicated dir (REAL newly-created branch (True, True, "10")): submit 8->9 AND poll1 8 -> poll2 9 -> 0 delete!
    df, dt = _run_real_batch_probe(
        dedicated=True,
        submit_data=[{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
        ],
    )
    assert df == [] and dt == []

    df, dt = _run_real_batch_probe(
        dedicated=True,
        submit_data=[{"state": True, "code": 0, "url": magnet_66}],
        poll_sequence=[
            [{"url": magnet_66, "status": 1, "percentDone": 40, "name": "junk.txt", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "junk.txt", "file_id": "37", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
        ],
    )
    assert df == [] and dt == []

    # 3. AV download (REAL OpenAPI_115 submit + pre-submit snapshot + poll + rename + clean + record delete):
    #    3a. POSITIVE CONTROL: valid owned submit + matching task_id=8 DOES rename RAW-66 -> AV-660!
    def _run_real_av_probe(submit_d: list, poll_seq: list):
        real_av = OpenAPI_115.create_empty()
        real_av.set_tokens("at_66_av", "rt_66_av", persist=False)
        av_renames, av_file_dels, av_task_dels = [], [], []
        av_poll = {"n": 0}
        av_list = {"n": 0}

        def _fake_av_api(method, url, params=None, data=None, headers=None, **kw):
            if "/open/folder/get_info" in url:
                p = str((params or {}).get("path") or "")
                if p.endswith("/RAW-66"):
                    return {"state": True, "code": 0, "data": {"file_id": "74", "file_name": "RAW-66", "file_category": "0", "parent_id": "10"}}
                return {"state": True, "code": 0, "data": {"file_id": "10", "file_name": "av_dir", "file_category": "0", "parent_id": "0"}}
            if "/open/offline/add_task_urls" in url:
                return {"state": True, "code": 0, "data": submit_d}
            if "/open/offline/get_task_list" in url:
                i = av_poll["n"]
                av_poll["n"] += 1
                tasks_now = poll_seq[min(i, len(poll_seq) - 1)]
                return {"state": True, "code": 0, "data": {"count": len(tasks_now), "page_count": 1, "tasks": tasks_now}}
            if "/open/ufile/files" in url:
                av_list["n"] += 1
                if av_list["n"] == 1:
                    return {"state": True, "code": 0, "count": 0, "data": []}
                return {"state": True, "code": 0, "count": 1, "data": [{"fid": "74", "fn": "RAW-66", "fc": "0", "pid": "10"}]}
            if "/open/ufile/update" in url:
                av_renames.append(data or params)
                return {"state": True, "code": 0}
            if "/open/ufile/delete" in url:
                av_file_dels.append(data or params)
                return {"state": True, "code": 0}
            if "/open/offline/del_task" in url:
                av_task_dels.append(data or params)
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        real_av._make_api_request = MagicMock(side_effect=_fake_av_api)
        init.openapi_115 = real_av
        with patch("app.handlers.av_download_handler.time.sleep", return_value=None), \
             patch("app.handlers.av_download_handler.get_av_cover", return_value=(None, "AV-660")), \
             patch("app.utils.message_queue.add_task_to_queue", return_value=None):
            av_download_handler.download_task([{"magnet": magnet_66, "name": "RAW-66"}], "AV-660", "/av_dir", 42)
        return av_renames, av_file_dels, av_task_dels

    av_rn_pos, _, _ = _run_real_av_probe(
        [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
        [
            [],  # REAL AV pre-submit snapshot
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
        ],
    )
    assert len(av_rn_pos) >= 1

    # 3b. AV negative controls (all using matching btih_66 except explicit hash-conflict cases):
    for submit_d, poll_seq in (
        (
            [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_88}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66, "link": other_magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "duplicate": 1.0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66}],
            [
                [],
                [{"url": magnet_66, "status": 1, "percentDone": 35, "name": "RAW-66", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "9", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66}],
            [
                [],
                [{"url": magnet_66, "status": 1, "percentDone": 35, "name": "RAW-66", "wp_path_id": "10", "info_hash": btih_66}],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "info_hash": btih_88}],
            ],
        ),
        (
            [{"state": False, "code": 10008, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "existing": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "ok": False, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "error": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "preexisting": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "reused": True, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": other_magnet_66, "task_id": "8", "info_hash": btih_88}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "errNo": 1, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "owned_by_current_submit": "false", "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66, "id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "id": "9", "info_hash": btih_66}],
            ],
        ),
        (
            [{"state": True, "code": 0, "url": magnet_66, "task_id": "8", "info_hash": btih_66}],
            [
                [],
                [{"url": magnet_66, "status": 2, "percentDone": 100, "name": "RAW-66", "file_id": "74", "wp_path_id": "10", "task_id": "8", "id": "9", "info_hash": btih_66}],
            ],
        ),
    ):
        av_renames, av_file_dels, av_task_dels = _run_real_av_probe(submit_d, poll_seq)
        assert av_renames == []
        assert av_file_dels == []
        assert av_task_dels == []

    # 4. Real OpenAPI_115 mid-clean pagination account switch with REAL `less_than` policy:
    #    MUST actually hit `/open/ufile/files` pagination AND emit ZERO `/open/ufile/delete` requests on Account B!
    real_c = OpenAPI_115.create_empty()
    real_c.set_tokens("at_acct_A", "rt_acct_A", persist=False)
    ver_a, fp_a = real_c._current_account_cache_scope()
    delete_requests = []
    files_list_hits = []

    def _real_api(method, url, params=None, data=None, **kw):
        if "/open/ufile/delete" in url:
            delete_requests.append((real_c.access_token, data or params))
            return {"code": 0, "state": True}
        if "/open/ufile/files" in url:
            files_list_hits.append(params or {})
            # Switch account mid-pagination inside batch_auto_clean!
            real_c.set_tokens("at_acct_B", "rt_acct_B", persist=False)
            return {
                "code": 0,
                "count": 2,
                "data": [
                    {"fid": "37", "fn": "junk.txt", "fc": "1", "fs": 10, "pid": "10"},
                    {"fid": "38", "fn": "movie.mkv", "fc": "1", "fs": 1000000000, "pid": "10"},
                ],
            }
        if "/open/folder/get_info" in url:
            return {"code": 0, "data": {"file_id": "10", "file_name": "shared", "file_category": "0"}}
        return {"code": 0, "data": {}}

    real_c._make_api_request = MagicMock(side_effect=_real_api)
    init.openapi_115 = real_c
    init.bot_config["clean_policy"] = {"switch": "on", "less_than": "100M"}
    download_batch._call_batch_auto_clean_compat(
        real_c,
        "/shared",
        ["junk.txt"],
        is_dedicated_folder=False,
        expected_dir_cid="10",
        expected_parent_cid="10",
        verified_new_file_ids=["37"],
        expected_account_fp=fp_a,
        expected_token_version=ver_a,
    )
    assert len(files_list_hits) >= 1  # Confirms clean policy actually entered real pagination!
    assert delete_requests == []

    # 5. Legacy offline_task_handler task_id mismatch blocked through unified safe_delete_cloud_offline_record
    assert offline_task_handler._safe_delete_legacy_cloud_record(
        {"info_hash": "ih_leg", "task_id": "9", "status": -1, "percentDone": 0, "wp_path_id": "10"},
        expected_wp_path_id="10",
        binding={"owned_by_current_submit": True, "submit_wp_path_id": "10", "task_id": "8", "info_hash": "ih_leg"},
        submit_client=real_c,
        submit_scope=real_c._current_account_cache_scope(),
    ) is False


def test_67_r6_p0_03_positional_proxy_fragment_ref_nested_url_and_unique_endpoint_list_merge(isolated_env):
    """R8 P0-03: real 1..18-layer encoded ref, whole percent-encoded auth URLs in cors_origins/proxy.no_proxy/URL paths, and nested/duplicate proxy list roundtrip preservation."""
    from urllib.parse import quote
    from app.core import config_store

    def _encode_layers(text: str, depth: int) -> str:
        cur = text
        for _ in range(depth):
            cur = quote(cur, safe="")
        return cur

    # 1. Positional PySocks proxy list + single-label #fragment + REAL 1..18-layer encoded whitelisted ?ref= nested auth URL!
    nested_raw = "http://u4_secret:p4_super_secret@evil.example.com/?token=demo_tok_4layer"
    for depth in (1, 4, 10, 12, 18):
        enc_ref = _encode_layers(nested_raw, depth)
        cfg_d = config_store.load_config_from_disk()
        cfg_d["emby_server"] = f"http://emby:8096/web?ref={enc_ref}&v=1#frag_secret"
        config_store.save_config_atomic(cfg_d)
        exp_d = config_store.export_config_yaml()
        for tok in ("u4_secret", "p4_super_secret", "demo_tok_4layer", "frag_secret", "ref="):
            assert tok not in exp_d, f"Leaked {tok} at depth={depth}"
        assert yaml.safe_load(exp_d)["emby_server"] == "http://emby:8096/web?v=1"

    # 1b. Whole percent-encoded auth URLs (1-layer, 2-layer, 12-layer) in cors_origins, proxy.no_proxy (str & list), AND URL paths!
    whole_1 = _encode_layers("http://u_w1:p_w1_sec@evil.example.com/p", 1)
    whole_2 = _encode_layers("http://u_w2:p_w2_sec@evil.example.com/p", 2)
    whole_12 = _encode_layers("http://u_w12:p_w12_sec@evil.example.com/p", 12)
    path_enc = _encode_layers("http://u_path:p_path_sec@evil.example.com/k", 2)

    cfg = config_store.load_config_from_disk()
    cfg["proxy"] = ["socks5", "localhost", 1080, True, "demouser", "demopassword"]
    cfg["emby_server"] = f"http://emby:8096/web?ref={_encode_layers(nested_raw, 4)}&extra={_encode_layers('http://u12:p12@e.test/?k=s12', 12)}&page=1#frag_secret"
    cfg.setdefault("web", {})["cors_origins"] = [
        "https://safe.example.com",
        "localhost:8080#token=demo_frag_secret",
        "http://emby:8096/path?ref=https%3A%2F%2Fu2%3Ap2%40other.example.com%2F%3Fkey%3Dsec2",
        whole_1,
        whole_2,
        whole_12,
        f"https://origin.example.com/proxy/{path_enc}",
    ]
    cfg["web"]["theme_store_url"] = f"https://themes.example.com/r/{path_enc}"
    config_store.save_config_atomic(cfg)

    exported_yaml = config_store.export_config_yaml()
    for secret_tok in (
        "demouser",
        "demopassword",
        "u4_secret",
        "p4_super_secret",
        "demo_tok_4layer",
        "u12",
        "p12",
        "frag_secret",
        "demo_frag_secret",
        "sec2",
        "u2:p2",
        "u_w1",
        "p_w1_sec",
        "u_w2",
        "p_w2_sec",
        "u_w12",
        "p_w12_sec",
        "u_path",
        "p_path_sec",
        "ref=",
        "extra=",
    ):
        assert secret_tok not in exported_yaml
    exported = yaml.safe_load(exported_yaml)
    assert "proxy" not in exported
    assert exported["emby_server"] == "http://emby:8096/web"
    assert exported["web"]["theme_store_url"] == ""
    assert exported["web"]["cors_origins"] == ["https://safe.example.com", "localhost:8080", "http://emby:8096/path"]

    # Re-importing safe export preserves live positional proxy & restores original emby_server/theme_store_url
    config_store.import_config_yaml(exported_yaml)
    after = config_store.load_config_from_disk()
    assert after["proxy"] == ["socks5", "localhost", 1080, True, "demouser", "demopassword"]
    assert after["emby_server"].startswith("http://emby:8096/web?ref=")

    # 1c. proxy.no_proxy (both comma-separated string & list) strips whole percent-encoded auth URLs and >10-layer tokens
    for np_val in (
        f"localhost,{whole_1},{whole_2},{whole_12},.internal.lan",
        ["localhost", whole_1, whole_2, whole_12, ".internal.lan"],
    ):
        cfg_np = config_store.load_config_from_disk()
        cfg_np["proxy"] = {"http": "http://u_np:p_np@proxy.example.com:8080", "no_proxy": np_val}
        config_store.save_config_atomic(cfg_np)
        exp_np = config_store.export_config_yaml()
        for tok in ("u_np", "p_np", "u_w1", "p_w1_sec", "u_w2", "p_w2_sec", "u_w12", "p_w12_sec", "%3A", "%25"):
            assert tok not in exp_np
        exp_np_dict = yaml.safe_load(exp_np)["proxy"]
        assert exp_np_dict["http"] == "http://proxy.example.com:8080"
        if isinstance(np_val, str):
            assert exp_np_dict["no_proxy"] == "localhost,.internal.lan"
        else:
            assert exp_np_dict["no_proxy"] == ["localhost", ".internal.lan"]

    # 2. Mixed anonymous + authenticated same-address proxy URL list -> roundtrip MUST preserve BOTH slot 0 (anon) AND slot 1 (auth)!
    cfg2 = config_store.load_config_from_disk()
    cfg2["proxy"] = [
        "http://proxy.example.com:8080",
        "http://u_auth:p_auth_secret@proxy.example.com:8080",
    ]
    config_store.save_config_atomic(cfg2)
    exp2 = config_store.export_config_yaml()
    assert "p_auth_secret" not in exp2
    assert yaml.safe_load(exp2)["proxy"] == ["http://proxy.example.com:8080", "http://proxy.example.com:8080"]
    config_store.import_config_yaml(exp2)
    after2 = config_store.load_config_from_disk()
    assert after2["proxy"][0] == "http://proxy.example.com:8080"
    assert after2["proxy"][1] == "http://u_auth:p_auth_secret@proxy.example.com:8080"

    # Ambiguous modified duplicate-endpoint redacted proxy list (cannot safely restore creds) MUST be rejected with ValueError!
    exp2_ambig = yaml.safe_load(exp2)
    exp2_ambig["proxy"] = [
        "http://proxy.example.com:8080",
        "http://proxy.example.com:8080",
        "http://proxy-extra.example.com:9090",
    ]
    with pytest.raises(ValueError, match="重复端点"):
        config_store.import_config_yaml(yaml.safe_dump(exp2_ambig, allow_unicode=True))
    assert config_store.load_config_from_disk()["proxy"][1] == "http://u_auth:p_auth_secret@proxy.example.com:8080"

    # 2b. R8 P0-03: Nested & duplicate-endpoint proxy lists (dict->proxies, dict->servers, list->dict->proxies)
    #     export strips ALL creds; safe roundtrip restores ALL creds in exact positions (including 2nd & nested items)!
    nested_cases = [
        {
            "enabled": True,
            "proxies": [
                "http://proxy.example.com:8080",
                "http://u_nest2:p_nest2_sec@proxy.example.com:8080",
            ],
        },
        {
            "enabled": True,
            "proxies": [
                "http://proxy.example.com:8080",
                "http://alice:p%40ss_enc_sec@proxy.example.com:8080",
            ],
        },
        {
            "enabled": True,
            "servers": [
                {"type": "socks5", "host": "proxy.example.com", "port": 1080, "pass": "p_srv_1_sec"},
                {"type": "socks5", "host": "proxy.example.com", "port": 1080, "pass": "p_srv_2_sec"},
            ],
        },
        [
            {"proxies": ["http://proxy.example.com:8080", "http://u_na:p_na_sec@proxy.example.com:8080"]},
            {"proxies": ["http://proxy.example.com:8080", "http://u_nb:p_nb_sec@proxy.example.com:8080"]},
        ],
    ]
    for nested_proxy in nested_cases:
        cfg_n = config_store.load_config_from_disk()
        cfg_n["proxy"] = copy.deepcopy(nested_proxy)
        config_store.save_config_atomic(cfg_n)
        exp_n = config_store.export_config_yaml()
        for sec in ("p_nest2_sec", "p%40ss_enc_sec", "p_srv_1_sec", "p_srv_2_sec", "p_na_sec", "p_nb_sec"):
            assert sec not in exp_n
        config_store.import_config_yaml(exp_n)
        restored_n = config_store.load_config_from_disk()["proxy"]
        assert restored_n == nested_proxy

    # Ambiguous modification of nested duplicate-endpoint proxy list MUST still raise ValueError!
    cfg_n_amb = config_store.load_config_from_disk()
    cfg_n_amb["proxy"] = {
        "enabled": True,
        "proxies": [
            "http://proxy.example.com:8080",
            "http://u_nest2:p_nest2_sec@proxy.example.com:8080",
        ],
    }
    config_store.save_config_atomic(cfg_n_amb)
    exp_n_amb = yaml.safe_load(config_store.export_config_yaml())
    exp_n_amb["proxy"]["proxies"].append("http://proxy-extra.example.com:9090")
    with pytest.raises(ValueError, match="重复端点"):
        config_store.import_config_yaml(yaml.safe_dump(exp_n_amb, allow_unicode=True))
    assert config_store.load_config_from_disk()["proxy"]["proxies"][1] == "http://u_nest2:p_nest2_sec@proxy.example.com:8080"

    # 3. Single proxy dict changing host A -> B MUST NEVER transplant A's username/pass to B!
    cfg_single = config_store.load_config_from_disk()
    cfg_single["proxy"] = {
        "type": "socks5",
        "host": "proxy-a.example.com",
        "port": 1080,
        "username": "user_host_A",
        "pass": "secret_host_A",
    }
    config_store.save_config_atomic(cfg_single)
    exp_single = yaml.safe_load(config_store.export_config_yaml())
    assert "username" not in exp_single["proxy"] and "pass" not in exp_single["proxy"]

    # Same host A -> A still restores omitted credentials
    config_store.import_config_yaml(yaml.safe_dump(exp_single, allow_unicode=True))
    after_same = config_store.load_config_from_disk()
    assert after_same["proxy"]["username"] == "user_host_A"
    assert after_same["proxy"]["pass"] == "secret_host_A"

    # Changing host A -> B MUST NOT inherit A's credentials!
    exp_single_b = copy.deepcopy(exp_single)
    exp_single_b["proxy"]["host"] = "proxy-b.example.com"
    config_store.import_config_yaml(yaml.safe_dump(exp_single_b, allow_unicode=True))
    after_b = config_store.load_config_from_disk()
    assert after_b["proxy"]["host"] == "proxy-b.example.com"
    assert "username" not in after_b["proxy"]
    assert "pass" not in after_b["proxy"]
    assert "user" not in after_b["proxy"]
    assert "password" not in after_b["proxy"]

    # 4. Reordered proxy dict list -> credentials bind ONLY to matching unique endpoint (NEVER cross-host swap!)
    cfg3 = config_store.load_config_from_disk()
    cfg3["proxy"] = [
        {"type": "socks5", "host": "proxy-a.example.com", "port": 1080, "pass": "secret_host_A"},
        {"type": "socks5", "host": "proxy-b.example.com", "port": 2080, "pass": "secret_host_B"},
    ]
    config_store.save_config_atomic(cfg3)
    exp3 = yaml.safe_load(config_store.export_config_yaml())
    assert "pass" not in exp3["proxy"][0] and "pass" not in exp3["proxy"][1]
    # Reorder [B, A] in imported YAML
    exp3["proxy"] = [exp3["proxy"][1], exp3["proxy"][0]]
    config_store.import_config_yaml(yaml.safe_dump(exp3, allow_unicode=True))
    after3 = config_store.load_config_from_disk()
    by_host = {d["host"]: d for d in after3["proxy"]}
    assert by_host["proxy-a.example.com"]["pass"] == "secret_host_A"
    assert by_host["proxy-b.example.com"]["pass"] == "secret_host_B"

    # Replacing proxy-a with a new host proxy-c MUST NOT transplant secret_host_A!
    exp3["proxy"] = [
        {"type": "socks5", "host": "proxy-c.example.com", "port": 1080},
        {"type": "socks5", "host": "proxy-b.example.com", "port": 2080},
    ]
    config_store.import_config_yaml(yaml.safe_dump(exp3, allow_unicode=True))
    after3c = config_store.load_config_from_disk()
    by_host_c = {d["host"]: d for d in after3c["proxy"]}
    assert "pass" not in by_host_c["proxy-c.example.com"]
    assert by_host_c["proxy-b.example.com"]["pass"] == "secret_host_B"


def test_68_r6_p0_01_tg_cloud_cache_and_delete_source_button_blocked_after_account_switch(isolated_env):
    """R7 R6-P0-01: one-time server-side nonce buttons block legacy/replayed callbacks, B refreshing same hash, task_id 8->9, wp_path_id 10->99, stale clear_task confirm, and final TOCTOU header switch."""
    from app.core.open_115 import OpenAPI_115
    from app.handlers import menu_handler, menu_views

    def _find_cb(kb, prefix: str) -> str:
        for row in kb.inline_keyboard:
            for btn in row:
                cb = str(btn.callback_data or "")
                if cb.startswith(prefix):
                    assert len(cb.encode("utf-8")) <= 64
                    return cb
        return ""

    def _click_cb(cb_data: str, msg_id: int = 200):
        q = MagicMock()
        q.data = cb_data
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        q.message = MagicMock(chat_id=100, message_id=msg_id)
        bot = MagicMock(set_message_reaction=AsyncMock(return_value=True))
        asyncio.run(
            menu_handler.handle_panel_callback(
                MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
                MagicMock(bot=bot),
            )
        )
        return q

    menu_handler.reset_panel_states()
    real_client = OpenAPI_115.create_empty()
    ver1, evt1 = real_client.begin_oauth_session()
    ok1, _ = real_client.commit_oauth_tokens(ver1, "at_account_A", "rt_account_A", cancel_event=evt1, persist=False)
    assert ok1 is True

    task_a = {
        "info_hash": "aaaa1111bbbb2222cccc3333dddd4444eeee5555",
        "task_id": "8",
        "wp_path_id": "10",
        "name": "AccountA_Secret_Video.mkv",
        "status": 2,
        "percentDone": 100,
        "url": "magnet:?xt=urn:btih:aaaa1111bbbb2222cccc3333dddd4444eeee5555",
    }
    real_client.get_offline_tasks_by_page = MagicMock(return_value={"count": 1, "page_count": 1, "tasks": [task_a]})
    real_client.del_faild_offline_task = MagicMock(return_value=True)
    real_client.clear_cloud_task = MagicMock(return_value=True)
    init.openapi_115 = real_client
    init.bot_config["allowed_user"] = [42]

    # 1. Account A opens cloud list & item detail -> gets nonce-bound delete-with-source callback
    text_a, list_kb_a = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    assert "AccountA_Secret_Video.mkv" in text_a
    hp = task_a["info_hash"][:16]
    item_text_a, item_kb_a = menu_views.build_cloud_item_view(100, 1, "1", hp)
    assert "AccountA_Secret_Video.mkv" in item_text_a
    del_src_cb_a = _find_cb(item_kb_a, f"panel:cloud_del:1:1:{hp}:1:")
    assert del_src_cb_a and del_src_cb_a != f"panel:cloud_del:1:1:{hp}:1"

    # Legacy nonce-less callback MUST always be rejected!
    q_legacy = _click_cb(f"panel:cloud_del:1:1:{hp}:1", msg_id=199)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_legacy.edit_message_text.await_args.kwargs["text"]

    # Account A opens clear-all ask button & receives confirm button bound to Account A!
    clear_ask_cb_a = _find_cb(list_kb_a, "panel:cloud_clear_ask:1:1:")
    assert clear_ask_cb_a
    q_ask = _click_cb(clear_ask_cb_a, msg_id=200)
    clear_confirm_kb_a = q_ask.edit_message_text.await_args.kwargs["reply_markup"]
    clear_confirm_cb_a = _find_cb(clear_confirm_kb_a, "panel:cloud_clear:1:1:")
    assert clear_confirm_cb_a

    # 2. Switch to Account B via commit_oauth_tokens -> B refreshes SAME info_hash task -> clicking A's old buttons MUST be blocked!
    ver2, evt2 = real_client.begin_oauth_session()
    ok2, _ = real_client.commit_oauth_tokens(ver2, "at_account_B", "rt_account_B", cancel_event=evt2, persist=False)
    assert ok2 is True

    # Account B refreshes cloud list containing the EXACT SAME info_hash & name!
    stale_item_before_b, _ = menu_views.build_cloud_item_view(100, 1, "1", hp)
    assert "AccountA_Secret_Video.mkv" not in stale_item_before_b
    menu_views.build_cloud_tasks_view(chat_id=100, page=1)

    # Clicking A's old delete-source button even AFTER B rebuilt cache with SAME hash -> 0 calls!
    q_stale_del = _click_cb(del_src_cb_a, msg_id=201)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_stale_del.edit_message_text.await_args.kwargs["text"]

    # Clicking A's old clear_task(flag=1) confirm button after switching to B -> 0 calls!
    q_stale_clear = _click_cb(clear_confirm_cb_a, msg_id=202)
    real_client.clear_cloud_task.assert_not_called()
    assert "拒绝" in q_stale_clear.edit_message_text.await_args.kwargs["text"]

    # 3. Same account B, SAME hash & SAME name, but task_id mutates 8 -> 9 -> blocked (0 calls)!
    _, item_kb_b1 = menu_views.build_cloud_item_view(100, 1, "1", hp)
    del_src_cb_b1 = _find_cb(item_kb_b1, f"panel:cloud_del:1:1:{hp}:1:")
    assert del_src_cb_b1
    real_client.get_offline_tasks_by_page.return_value = {
        "count": 1,
        "page_count": 1,
        "tasks": [{**task_a, "task_id": "9"}],
    }
    q_tid = _click_cb(del_src_cb_b1, msg_id=203)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_tid.edit_message_text.await_args.kwargs["text"]

    # 4. Same account B, SAME hash & SAME name & SAME task_id=8, but wp_path_id mutates 10 -> 99 -> blocked (0 calls)!
    real_client.get_offline_tasks_by_page.return_value = {"count": 1, "page_count": 1, "tasks": [task_a]}
    menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    _, item_kb_b2 = menu_views.build_cloud_item_view(100, 1, "1", hp)
    del_src_cb_b2 = _find_cb(item_kb_b2, f"panel:cloud_del:1:1:{hp}:1:")
    real_client.get_offline_tasks_by_page.return_value = {
        "count": 1,
        "page_count": 1,
        "tasks": [{**task_a, "wp_path_id": "99"}],
    }
    q_wp = _click_cb(del_src_cb_b2, msg_id=204)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_wp.edit_message_text.await_args.kwargs["text"]

    # 5. Same account B, name changes before click -> blocked AND nonce replay rejected!
    real_client.get_offline_tasks_by_page.return_value = {"count": 1, "page_count": 1, "tasks": [task_a]}
    menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    _, item_kb_b3 = menu_views.build_cloud_item_view(100, 1, "1", hp)
    del_src_cb_b3 = _find_cb(item_kb_b3, f"panel:cloud_del:1:1:{hp}:1:")
    real_client.get_offline_tasks_by_page.return_value = {
        "count": 1,
        "page_count": 1,
        "tasks": [{**task_a, "name": "Different_Task_Name.mkv"}],
    }
    q_name = _click_cb(del_src_cb_b3, msg_id=205)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_name.edit_message_text.await_args.kwargs["text"]

    # Replay of already-consumed nonce even after restoring matching task -> MUST be rejected!
    real_client.get_offline_tasks_by_page.return_value = {"count": 1, "page_count": 1, "tasks": [task_a]}
    q_replay = _click_cb(del_src_cb_b3, msg_id=206)
    real_client.del_faild_offline_task.assert_not_called()
    assert "拒绝" in q_replay.edit_message_text.await_args.kwargs["text"]

    # 6. Final TOCTOU probe using REAL OpenAPI_115.del_faild_offline_task:
    #    account switches to C AFTER callback's final Python check, RIGHT BEFORE _resolve_bound_headers reads headers!
    real_toctou = OpenAPI_115.create_empty()
    ver_a, evt_a = real_toctou.begin_oauth_session()
    real_toctou.commit_oauth_tokens(ver_a, "at_toctou_A", "rt_toctou_A", cancel_event=evt_a, persist=False)
    http_del_auths = []

    def _fake_toctou_api(method, url, params=None, data=None, headers=None, **kw):
        if "/open/offline/get_task_list" in url:
            return {"state": True, "code": 0, "data": {"count": 1, "page_count": 1, "tasks": [task_a]}}
        if "/open/offline/del_task" in url:
            auth = (headers or {}).get("Authorization", "")
            http_del_auths.append(auth)
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    real_toctou._make_api_request = MagicMock(side_effect=_fake_toctou_api)
    init.openapi_115 = real_toctou
    menu_handler.reset_panel_states()
    menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    _, item_kb_t = menu_views.build_cloud_item_view(100, 1, "1", hp)
    del_src_cb_t = _find_cb(item_kb_t, f"panel:cloud_del:1:1:{hp}:1:")

    orig_resolve = real_toctou._resolve_bound_headers

    def _switch_right_before_headers(*args, **kwargs):
        v_c, e_c = real_toctou.begin_oauth_session()
        real_toctou.commit_oauth_tokens(v_c, "at_toctou_C", "rt_toctou_C", cancel_event=e_c, persist=False)
        return orig_resolve(*args, **kwargs)

    real_toctou._resolve_bound_headers = _switch_right_before_headers
    q_toctou = _click_cb(del_src_cb_t, msg_id=207)
    assert http_del_auths == []  # ZERO HTTP delete requests sent with Bearer C!
    assert "拒绝" in q_toctou.edit_message_text.await_args.kwargs["text"]

    # 7. R8 R6-P0-01: Switch A -> B AFTER consuming A's `panel:cloud_clear_ask` nonce and BEFORE issuing confirm nonce ->
    #    MUST refuse to rebind B or issue `panel:cloud_clear:` confirm button (0 clear_cloud_task calls)!
    from app.handlers import menu_callbacks, menu_state
    real_ask = OpenAPI_115.create_empty()
    v_ask_a, e_ask_a = real_ask.begin_oauth_session()
    real_ask.commit_oauth_tokens(v_ask_a, "at_ask_A", "rt_ask_A", cancel_event=e_ask_a, persist=False)
    real_ask.get_offline_tasks_by_page = MagicMock(return_value={"count": 1, "page_count": 1, "tasks": [task_a]})
    real_ask.clear_cloud_task = MagicMock(return_value=True)
    init.openapi_115 = real_ask
    menu_handler.reset_panel_states()

    _, list_kb_ask = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    ask_cb_a = _find_cb(list_kb_ask, "panel:cloud_clear_ask:1:1:")
    assert ask_cb_a

    orig_consume = menu_state._consume_cloud_action_nonce

    def _consume_then_switch_to_b(*args, **kwargs):
        res_entry, err_reason = orig_consume(*args, **kwargs)
        # Switch active 115 account from A -> B RIGHT AFTER ask nonce is consumed, BEFORE confirm nonce is issued!
        v_ask_b, e_ask_b = real_ask.begin_oauth_session()
        real_ask.commit_oauth_tokens(v_ask_b, "at_ask_B", "rt_ask_B", cancel_event=e_ask_b, persist=False)
        return res_entry, err_reason

    with patch.object(menu_callbacks, "_consume_cloud_action_nonce", side_effect=_consume_then_switch_to_b):
        q_ask_sw = _click_cb(ask_cb_a, msg_id=208)
    edited_kw = q_ask_sw.edit_message_text.await_args.kwargs
    assert "切换" in edited_kw["text"] or "拒绝" in edited_kw["text"]
    confirm_after_sw = _find_cb(edited_kw["reply_markup"], "panel:cloud_clear:")
    assert confirm_after_sw == ""  # MUST NOT issue confirm button bound to Account B!
    real_ask.clear_cloud_task.assert_not_called()

    # 8. R8 R4-P1-01: Switch A -> B DURING `await bot.delete_message` inside `send_panel_result` (while holding panel lock) ->
    #    MUST drop Account A's rendered text and send neutral switched-account prompt instead!
    real_del_sw = OpenAPI_115.create_empty()
    v_ds_a, e_ds_a = real_del_sw.begin_oauth_session()
    real_del_sw.commit_oauth_tokens(v_ds_a, "at_delsw_A", "rt_delsw_A", cancel_event=e_ds_a, persist=False)
    real_del_sw.get_offline_tasks_by_page = MagicMock(return_value={"count": 1, "page_count": 1, "tasks": [task_a]})
    init.openapi_115 = real_del_sw
    menu_handler.reset_panel_states()
    st_ds = menu_state.get_chat_panel_state(100)
    st_ds["minimal_mode"] = True
    st_ds["last_result_message_id"] = 555

    sent_texts = []

    async def _delete_switches_to_b(chat_id, message_id):
        v_ds_b, e_ds_b = real_del_sw.begin_oauth_session()
        real_del_sw.commit_oauth_tokens(v_ds_b, "at_delsw_B", "rt_delsw_B", cancel_event=e_ds_b, persist=False)
        return True

    async def _capture_send(chat_id, text, **kw):
        sent_texts.append(text)
        return MagicMock(message_id=556)

    bot_ds = MagicMock()
    bot_ds.delete_message = AsyncMock(side_effect=_delete_switches_to_b)
    bot_ds.send_message = AsyncMock(side_effect=_capture_send)
    bot_ds.set_message_reaction = AsyncMock(return_value=True)
    upd_ds = MagicMock(
        effective_user=MagicMock(id=42),
        effective_chat=MagicMock(id=100),
        message=MagicMock(chat_id=100, message_id=554),
    )
    asyncio.run(menu_callbacks.cloud_tasks_command(upd_ds, MagicMock(bot=bot_ds)))
    assert bot_ds.delete_message.await_count == 1
    assert len(sent_texts) == 1
    assert "AccountA_Secret_Video.mkv" not in sent_texts[0]
    assert "切换" in sent_texts[0]


def test_69_r6_p1_04_overwrite_and_reconcile_reject_missing_name_alias_conflict_and_wrong_pid(isolated_env):
    """R6 P1-04: missing filename, fn!=file_name contradiction, and wrong pid=99 all return status='unknown', blocking BOTH overwrite upload and backup recovery rename."""
    from app.web import services

    bad_pages = [
        # Missing filename
        [{"fid": "101", "fc": "1", "pid": "50"}],
        # Contradictory fn vs file_name
        [{"fid": "101", "fn": "alpha.bin", "file_name": "beta.bin", "fc": "1", "pid": "50"}],
        # Wrong parent pid=99 when scanning cid=50
        [{"fid": "101", "fn": "other.bin", "fc": "1", "pid": "99"}],
    ]
    for bad_items in bad_pages:
        c = MagicMock()
        c.get_file_info_by_id.return_value = {"file_id": "50", "file_name": "uploads", "file_category": "0"}
        c.get_file_list_page_checked = MagicMock(
            return_value={"ok": True, "items": bad_items, "count": 1, "has_more": False, "truncated": False, "error": ""}
        )
        c.upload_file = MagicMock()
        c.upload_file_to_cid = MagicMock()
        init.openapi_115 = c

        chk = services._find_same_name_in_dir_checked("50", "target.bin")
        assert chk["status"] == "unknown"
        with pytest.raises(RuntimeError, match="同名"):
            services.upload_cloud_file_payload(
                file_name="target.bin",
                content_bytes=b"hello",
                to_cid="50",
                overwrite=True,
            )
        c.upload_file.assert_not_called()
        c.upload_file_to_cid.assert_not_called()

    # Reconcile recovery for target_cid=51 when backup entry carries pid=99 -> MUST NOT rename file 37!
    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    c_rec = MagicMock()
    c_rec.token_version = 1
    c_rec.refresh_token = "rt_69"
    c_rec.access_token = "at_69"
    c_rec.get_file_list_page_checked = MagicMock(
        return_value={
            "ok": True,
            "items": [{"fid": "37", "fn": ".__tg115_bak_movie.mkv", "fc": "1", "pid": "99"}],
            "count": 1,
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )
    c_rec.rename_file_by_id_with_detail = MagicMock(return_value=(True, ""))
    init.openapi_115 = c_rec
    _, fp_69, ver_69, _ = services._capture_active_115_account_snapshot()
    rec_path.write_text(
        json.dumps([{
            "recovery_id": "rec-pid99",
            "created_at": 1700000010,
            "account_fingerprint": fp_69,
            "account_token_version": ver_69,
            "target_cid": "51",
            "file_name": "movie.mkv",
            "old_file_id": "37",
            "backup_file_name": ".__tg115_bak_movie.mkv",
            "temp_file_id": "38",
            "temp_file_name": ".__tg115_tmp_movie.mkv",
            "status": "pending",
        }]),
        encoding="utf-8",
    )
    r_rec = services.reconcile_pending_overwrite_recoveries()
    assert r_rec["resolved"] == 0
    assert any(it.get("outcome") == "scan_incomplete" for it in r_rec["results"])
    c_rec.rename_file_by_id_with_detail.assert_not_called()


def test_70_r6_p1_05_recovery_bad_timestamp_no_crash_and_rate_limit_rotates_head_item(isolated_env):
    """R6 P1-05: last_checked_at='bad'/NaN never crashes reconcile; RateLimitAPIError on item #1 persists rotated last_checked_at so item #2 runs next round."""
    from app.core.open_115 import RateLimitAPIError
    from app.web import services

    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Malformed timestamps ('bad', 'NaN', 'inf') MUST NOT raise ValueError!
    c_badts = MagicMock()
    c_badts.token_version = 1
    c_badts.refresh_token = "rt_70_a"
    c_badts.access_token = "at_70_a"
    dir_70a = [{"fid": "7001", "fn": ".__tg115_bak_ok.bin", "fc": "1", "pid": "50"}]
    c_badts.get_file_list_page_checked = MagicMock(
        side_effect=lambda **kw: {
            "ok": True,
            "items": [dict(x) for x in dir_70a],
            "count": len(dir_70a),
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )

    def _ren_70a(fid, new_name, **_kw):
        for it in dir_70a:
            if it["fid"] == str(fid):
                it["fn"] = new_name
        return (True, "")

    c_badts.rename_file_by_id_with_detail.side_effect = _ren_70a
    init.openapi_115 = c_badts
    _, fp_70a, ver_70a, _ = services._capture_active_115_account_snapshot()
    rec_path.write_text(
        json.dumps([{
            "recovery_id": "rec-bad-ts",
            "created_at": "NaN",
            "last_checked_at": "bad",
            "account_fingerprint": fp_70a,
            "account_token_version": ver_70a,
            "target_cid": "50",
            "file_name": "ok.bin",
            "old_file_id": "7001",
            "backup_file_name": ".__tg115_bak_ok.bin",
            "temp_file_id": "7002",
            "temp_file_name": ".__tg115_tmp_ok.bin",
            "status": "pending",
        }]),
        encoding="utf-8",
    )
    res_badts = services.reconcile_pending_overwrite_recoveries()
    assert res_badts["ok"] is True
    assert res_badts["resolved"] == 1

    # 2. 51 records: head item #1 ALWAYS triggers RateLimitAPIError; item #2 succeeds -> Round 2 MUST rotate to #2!
    c_rl = MagicMock()
    c_rl.token_version = 1
    c_rl.refresh_token = "rt_70_b"
    c_rl.access_token = "at_70_b"
    init.openapi_115 = c_rl
    _, fp_70b, ver_70b, _ = services._capture_active_115_account_snapshot()

    recs = []
    for i in range(1, 52):
        recs.append({
            "recovery_id": f"rec-rl-{i:03d}",
            "created_at": 1700000000 + i,
            "account_fingerprint": fp_70b,
            "account_token_version": ver_70b,
            "target_cid": str(i),
            "file_name": f"f_{i}.bin",
            "old_file_id": str(8000 + i),
            "backup_file_name": f".__tg115_bak_{i}.bin",
            "temp_file_id": str(9000 + i),
            "temp_file_name": f".__tg115_tmp_{i}.bin",
            "status": "pending",
        })
    rec_path.write_text(json.dumps(recs), encoding="utf-8")

    visited_cids = []
    renamed_70b: dict = {}

    def _page_rl(cid="0", **kw):
        cid_s = str(cid)
        visited_cids.append(cid_s)
        if cid_s == "1":
            raise RateLimitAPIError("rate limited on cid 1", code=770004)
        idx_int = int(cid_s)
        fid_s = str(8000 + idx_int)
        fn_now = renamed_70b.get(fid_s, f".__tg115_bak_{cid_s}.bin")
        return {
            "ok": True,
            "items": [{"fid": fid_s, "fn": fn_now, "fc": "1", "pid": cid_s}],
            "count": 1,
            "has_more": False,
            "truncated": False,
            "error": "",
        }

    def _ren_70b(fid, new_name, **_kw):
        renamed_70b[str(fid)] = new_name
        return (True, "")

    c_rl.get_file_list_page_checked = MagicMock(side_effect=_page_rl)
    c_rl.rename_file_by_id_with_detail.side_effect = _ren_70b

    # Round 1: hits cid="1" -> rate_limited=True, rotates & persists last_checked_at for rec-rl-001
    r1 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert r1["rate_limited"] is True
    assert r1["checked"] == 1
    assert visited_cids == ["1"]

    # Round 2 (cooldown cleared): rec-rl-001 moved to tail -> immediately visits cid="2" and resolves!
    visited_cids.clear()
    r2 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert "2" in visited_cids
    assert r2["resolved"] >= 1
    assert r2["pending"] < 51


def test_71_r6_p1_06_tg_status_icon_conflicts_and_web_decimal_percent_14_5(isolated_env):
    """R6 P1-06: TG _cloud_status_icon rejects 2/15% & 1/100% as completed; Web get_cloud_tasks_payload handles decimal percentDone='14.5' cleanly."""
    from app.handlers import menu_state, menu_views
    from app.web import services

    # 1. TG status icon mapping unified with core predicates
    _, lbl_2_15 = menu_state._cloud_status_icon(2, 15)
    _, lbl_1_100 = menu_state._cloud_status_icon(1, 100)
    _, lbl_dec = menu_state._cloud_status_icon(1, "14.5")
    _, lbl_done = menu_state._cloud_status_icon(2, 100)
    assert lbl_2_15 != "已完成" and "同步中" in lbl_2_15
    assert lbl_1_100 != "已完成" and "同步中" in lbl_1_100
    assert "14.5%" in lbl_dec
    assert lbl_done == "已完成"

    # 2. Web + TG cloud task list handles decimal "14.5" and conflict states without crashing
    c = MagicMock()
    c.token_version = 1
    c.refresh_token = "rt_71"
    c.access_token = "at_71"
    c.get_offline_tasks_by_page.return_value = {
        "count": 3,
        "page_count": 1,
        "tasks": [
            {"info_hash": "ih_71_a", "name": "DecTask", "status": 1, "percentDone": "14.5"},
            {"info_hash": "ih_71_b", "name": "Conf2_15", "status": 2, "percentDone": 15},
            {"info_hash": "ih_71_c", "name": "Conf1_100", "status": 1, "percentDone": 100},
        ],
    }
    init.openapi_115 = c
    services.invalidate_cloud_tasks_cache()

    web_res = services.get_cloud_tasks_payload(page=1, force=True)
    assert web_res["ok"] is True
    by_ih = {t["info_hash"]: t for t in web_res["tasks"]}
    assert by_ih["ih_71_a"]["percent"] == 14.5
    assert "14.5%" in by_ih["ih_71_a"]["status_label"]
    assert by_ih["ih_71_b"]["status_state"] == "running"
    assert by_ih["ih_71_c"]["status_state"] == "running"

    tg_text, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    assert "已完成 <b>0</b>" in tg_text
    assert "进行中 <b>3</b>" in tg_text
    assert "14.5%" in tg_text


def test_72_r6_r3_p1_02_clientless_web_qr_cancel_zero_persist_and_delayed_worker_preserves_new_session(isolated_env):
    """R6 R3-P1-02: when init.openapi_115 is None, reserve creates real version & cancel during blocked create_empty() yields 0 persists; delayed worker never cancels newer waiting session."""
    from app.core.open_115 import OpenAPI_115
    from app.web import qr_auth, routes

    # Part A: init.openapi_115 is None + blocking OpenAPI_115.create_empty() + concurrent cancel -> 0 persist & status='cancelled'
    qr_auth.reset_qr_sessions()
    init.openapi_115 = None
    init.bot_config["115_app_id"] = "100199999"

    ver, evt, dl = qr_auth.reserve_web_oauth_session()
    assert isinstance(ver, int) and ver > 0
    assert isinstance(evt, threading.Event)

    in_create_empty = threading.Event()
    release_create_empty = threading.Event()
    orig_create_empty = OpenAPI_115.create_empty
    persist_calls = []

    def _blocking_create_empty():
        in_create_empty.set()
        release_create_empty.wait(timeout=3.0)
        cli = orig_create_empty()
        orig_commit = cli.commit_oauth_tokens
        orig_set = cli.set_tokens

        def _spy_commit(*a, **kw):
            ok, reason = orig_commit(*a, **kw)
            if ok:
                persist_calls.append(("commit", ok, reason))
            return ok, reason

        def _spy_set(*a, **kw):
            persist_calls.append(("set_tokens", a, kw))
            return orig_set(*a, **kw)

        cli.commit_oauth_tokens = _spy_commit
        cli.set_tokens = _spy_set
        return cli

    def _fake_post(url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "authDeviceCode" in url:
            resp.json.return_value = {
                "state": 1,
                "data": {"uid": "uid_none_1", "time": int(time.time()), "sign": "sig_none", "qrcode": "https://example.com/qr_none"},
            }
        else:
            resp.json.return_value = {
                "state": 1,
                "data": {"access_token": "at_never_save", "refresh_token": "rt_never_save", "expires_in": 7200},
            }
        return resp

    def _fake_get(url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"state": 1, "data": {"status": 2}}
        return resp

    with patch("app.web.qr_auth.requests.post", side_effect=_fake_post), \
         patch("app.web.qr_auth.requests.get", side_effect=_fake_get), \
         patch.object(OpenAPI_115, "create_empty", side_effect=_blocking_create_empty):
        started = qr_auth.start_qr_session(
            "100199999",
            client_ip="198.51.100.72",
            pre_reserved_oauth_version=ver,
            pre_reserved_cancel_event=evt,
            pre_reserved_deadline=dl,
        )
        sid = started["session_id"]
        # Wait until poll thread enters blocked OpenAPI_115.create_empty()
        assert in_create_empty.wait(timeout=3.0)
        # Cancel while client creation is blocked!
        qr_auth.cancel_reserved_web_oauth_session(ver, evt)
        assert evt.is_set() is True
        release_create_empty.set()
        time.sleep(0.15)

        st = qr_auth.get_qr_session_status(sid)
        assert st is not None and st["status"] == "cancelled"
        assert persist_calls == []
        assert init.openapi_115 is None

    # Part B: Delayed old Request A enters start_qr_session AFTER Request B already started waiting -> B MUST remain waiting!
    qr_auth.reset_qr_sessions()
    init.openapi_115 = None
    ver_a, evt_a, dl_a = qr_auth.reserve_web_oauth_session()
    ver_b, evt_b, dl_b = qr_auth.reserve_web_oauth_session()
    assert ver_b > ver_a
    assert evt_a.is_set() is True  # superseded by B immediately!

    with patch("app.web.qr_auth.requests.post", side_effect=_fake_post), \
         patch("app.web.qr_auth.requests.get", side_effect=lambda *a, **kw: MagicMock(status_code=200, json=lambda: {"state": 1, "data": {"status": 0}})):
        res_b = qr_auth.start_qr_session(
            "100199999",
            client_ip="198.51.100.73",
            pre_reserved_oauth_version=ver_b,
            pre_reserved_cancel_event=evt_b,
            pre_reserved_deadline=dl_b,
        )
        sid_b = res_b["session_id"]
        assert qr_auth.get_qr_session_status(sid_b)["status"] == "waiting"

        # Now delayed Request A finally reaches worker thread -> MUST raise & NEVER cancel Request B!
        with pytest.raises(qr_auth._OAuthSessionSupersededError):
            qr_auth.start_qr_session(
                "100199999",
                client_ip="198.51.100.73",
                pre_reserved_oauth_version=ver_a,
                pre_reserved_cancel_event=evt_a,
                pre_reserved_deadline=dl_a,
            )
        assert qr_auth.get_qr_session_status(sid_b)["status"] == "waiting"
        qr_auth.cancel_qr_session(sid_b)


def test_73_r6_r4_p1_01_tg_single_page_switch_and_r5_p2_01_zero_item_unconfirmed_detail_filter(isolated_env):
    """R6 R4-P1-01 + R5-P2-01: TG single-page query discards old account tasks on mid-flight switch & bad pagination; 0-item path_unconfirmed detail never shows done & failed filter includes path_unconfirmed."""
    from app.core import batch_task_manager
    from app.handlers import menu_handler, menu_views
    from app.web import services

    # Part A (R4-P1-01): TG single-page switch across normal / page_count=0 / missing metadata / count='bad'
    for payload in (
        {"count": 1, "page_count": 1, "tasks": [{"info_hash": "ih_old", "name": "OLD_ACCT_TASK", "status": 2, "percentDone": 100}]},
        {"count": 1, "page_count": 0, "tasks": [{"info_hash": "ih_old", "name": "OLD_ACCT_TASK", "status": 2, "percentDone": 100}]},
        {"tasks": [{"info_hash": "ih_old", "name": "OLD_ACCT_TASK", "status": 2, "percentDone": 100}]},
        {"count": "bad", "page_count": 1, "tasks": [{"info_hash": "ih_old", "name": "OLD_ACCT_TASK", "status": 2, "percentDone": 100}]},
    ):
        menu_handler.reset_panel_states()
        cli = MagicMock()
        cli.token_version = 1
        cli.refresh_token = "rt_old_tg"
        cli.access_token = "at_old_tg"

        def _switch_mid_page(page=1, _p=payload):
            cli.token_version = 2
            cli.refresh_token = "rt_new_tg"
            return _p

        cli.get_offline_tasks_by_page.side_effect = _switch_mid_page
        init.openapi_115 = cli

        txt, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
        assert "OLD_ACCT_TASK" not in txt
        assert "切换" in txt
        assert len(menu_handler.get_chat_panel_state(100)["cloud_cache"]) == 0

    # Even without account switch, page_count=0 and count="bad" MUST return None!
    cli_bad = MagicMock()
    cli_bad.token_version = 1
    cli_bad.refresh_token = "rt_badp"
    cli_bad.access_token = "at_badp"
    init.openapi_115 = cli_bad
    for bad_p in (
        {"count": 1, "page_count": 0, "tasks": [{"info_hash": "ih_x", "name": "X", "status": 2, "percentDone": 100}]},
        {"count": "bad", "page_count": 1, "tasks": [{"info_hash": "ih_x", "name": "X", "status": 2, "percentDone": 100}]},
        {"tasks": [{"info_hash": "ih_x", "name": "X", "status": 2, "percentDone": 100}]},
    ):
        cli_bad.get_offline_tasks_by_page.return_value = bad_p
        t_list, _, _ = menu_views._fetch_cloud_tasks_page(page=1)
        assert t_list is None

    # Part B (R5-P2-01): 0-item path_unconfirmed group detail NEVER reports done/全部完成; failed filter includes path_unconfirmed items!
    batch_task_manager.initialize_batch_task_tables()
    gid_empty = batch_task_manager.create_batch_task_group(
        folder_name="ZeroItemUnconfirmed",
        save_path="/movies",
        total_count=1,
        chat_id=42,
        initial_status="path_unconfirmed",
    )
    # Zero batch_task_item rows inserted (simulating SQLite trigger aborting item insert!)
    web_det_empty = services.get_group_detail_payload(gid_empty, mode="all")
    assert web_det_empty is not None
    assert web_det_empty["category"] == "fail"
    assert web_det_empty["stage"] == "目标目录待确认"
    assert web_det_empty["summary"]["path_unconfirmed"] == 1

    tg_det_empty, _ = menu_views.build_batch_group_detail_view(gid_empty, mode="all")
    assert "目标目录待确认" in tg_det_empty
    assert "全部完成" not in tg_det_empty

    # Group with path_unconfirmed item -> mode="failed" MUST show the isolated item (NOT 0 items)!
    gid_with_item = batch_task_manager.create_batch_task_group(
        folder_name="OneItemUnconfirmed",
        save_path="/movies",
        total_count=1,
        chat_id=42,
        initial_status="path_unconfirmed",
    )
    batch_task_manager.save_batch_task_items(
        gid_with_item,
        [{"link": "magnet:?xt=urn:btih:7373737373737373737373737373737373737373", "name": "isolated_ep1.mkv"}],
        initial_status="path_unconfirmed",
    )
    web_det_failed = services.get_group_detail_payload(gid_with_item, mode="failed")
    assert web_det_failed["category"] == "fail"
    assert len(web_det_failed["items"]) == 1
    assert web_det_failed["items"][0]["status"] == "path_unconfirmed"

    tg_det_failed, _ = menu_views.build_batch_group_detail_view(gid_with_item, mode="failed")
    assert "仅未完成项（共 1 条）" in tg_det_failed
    assert "目标目录待确认" in tg_det_failed
    assert "7373737373" in tg_det_failed
    assert "全部完成" not in tg_det_failed


# =============================================================================
# Round 7 Astra Final Audit Regression Tests (test_74 .. test_79)
# =============================================================================

def test_74_r7_p0_01_web_batch_delete_cloud_tasks_aborts_on_mid_batch_account_switch(isolated_env):
    """R7-P0-01: batch_delete_cloud_tasks_payload & Web route lock start account snapshot; mid-batch switch to Account B immediately aborts item #2 with 0 Bearer B requests."""
    from app.core.open_115 import OpenAPI_115
    from app.web import services

    real_c = OpenAPI_115.create_empty()
    ver_a, evt_a = real_c.begin_oauth_session()
    real_c.commit_oauth_tokens(ver_a, "at_batch_A", "rt_batch_A", cancel_event=evt_a, persist=False)

    barrier_enter = threading.Barrier(2)
    barrier_switched = threading.Barrier(2)
    captured_deletes = []

    def _fake_api(method, url, params=None, data=None, headers=None, **kw):
        if "/open/offline/del_task" in url:
            auth = (headers or {}).get("Authorization", "")
            ih = (data or {}).get("info_hash")
            del_src = (data or {}).get("del_source_file")
            captured_deletes.append((auth, ih, del_src))
            if ih == "ih_r7_1":
                # Synchronize with concurrent OAuth switch thread before item #1 returns!
                barrier_enter.wait(timeout=3.0)
                barrier_switched.wait(timeout=3.0)
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    real_c._make_api_request = MagicMock(side_effect=_fake_api)
    init.openapi_115 = real_c

    def _switch_to_b():
        barrier_enter.wait(timeout=3.0)
        ver_b, evt_b = real_c.begin_oauth_session()
        real_c.commit_oauth_tokens(ver_b, "at_batch_B", "rt_batch_B", cancel_event=evt_b, persist=False)
        barrier_switched.wait(timeout=3.0)

    t = threading.Thread(target=_switch_to_b, daemon=True)
    t.start()
    res = services.batch_delete_cloud_tasks_payload(
        ["ih_r7_1", "ih_r7_2"],
        delete_source=True,
    )
    t.join(timeout=3.0)

    assert res["ok"] is False
    assert res["account_switched"] is True
    assert res["deleted"] in (0, 1)
    assert len(captured_deletes) == 1
    assert captured_deletes[0] == ("Bearer at_batch_A", "ih_r7_1", 1)
    assert all("at_batch_B" not in auth for auth, _, _ in captured_deletes)

    # 1b. Switch BETWEEN item #1 and item #2 -> item #1 counted as deleted=1, item #2 aborted=1, 0 Bearer B requests!
    real_c_between = OpenAPI_115.create_empty()
    vb1, eb1 = real_c_between.begin_oauth_session()
    real_c_between.commit_oauth_tokens(vb1, "at_bet_A", "rt_bet_A", cancel_event=eb1, persist=False)
    bet_deletes = []
    orig_del_bet = real_c_between.del_faild_offline_task

    def _del_then_switch_b(ih, delete_source_file=False, **kw):
        ok_del = orig_del_bet(ih, delete_source_file=delete_source_file, **kw)
        if ih == "ih_bet_1":
            vb2, eb2 = real_c_between.begin_oauth_session()
            real_c_between.commit_oauth_tokens(vb2, "at_bet_B", "rt_bet_B", cancel_event=eb2, persist=False)
        return ok_del

    real_c_between._make_api_request = MagicMock(
        side_effect=lambda m, u, params=None, data=None, headers=None, **kw: (
            bet_deletes.append(((headers or {}).get("Authorization", ""), (data or {}).get("info_hash"))),
            {"state": True, "code": 0},
        )[1]
    )
    real_c_between.del_faild_offline_task = _del_then_switch_b
    init.openapi_115 = real_c_between
    res_bet = services.batch_delete_cloud_tasks_payload(["ih_bet_1", "ih_bet_2"], delete_source=True)
    assert res_bet["ok"] is False
    assert res_bet["account_switched"] is True
    assert res_bet["deleted"] == 1
    assert res_bet["aborted"] == 1
    assert bet_deletes == [("Bearer at_bet_A", "ih_bet_1")]

    # 2. FastAPI route /api/v1/cloud/tasks/batch-delete (switch right before item 1 header read -> 0 deletes!)
    client, _api_key, _mcp_tok, headers = _bootstrap_web_client(isolated_env)
    real_c2 = OpenAPI_115.create_empty()
    ver_c1, evt_c1 = real_c2.begin_oauth_session()
    real_c2.commit_oauth_tokens(ver_c1, "at_route_A", "rt_route_A", cancel_event=evt_c1, persist=False)
    route_deletes = []

    def _fake_route_api(method, url, params=None, data=None, headers=None, **kw):
        if "/open/offline/del_task" in url:
            route_deletes.append(((headers or {}).get("Authorization", ""), (data or {}).get("info_hash")))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    real_c2._make_api_request = MagicMock(side_effect=_fake_route_api)
    orig_resolve = real_c2._resolve_bound_headers

    def _switch_on_first_resolve(*a, **kw):
        v2, e2 = real_c2.begin_oauth_session()
        real_c2.commit_oauth_tokens(v2, "at_route_B", "rt_route_B", cancel_event=e2, persist=False)
        return orig_resolve(*a, **kw)

    real_c2._resolve_bound_headers = _switch_on_first_resolve
    init.openapi_115 = real_c2

    resp = client.post(
        "/api/v1/cloud/tasks/batch-delete",
        json={"info_hashes": ["ih_rt_1", "ih_rt_2"], "delete_source": True},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["account_switched"] is True
    assert route_deletes == []

    # 3. R8 R7-P0-01: Empty-credential client (`OpenAPI_115.create_empty()`) MUST fail closed immediately
    #    on ALL destructive Web operations & route BEFORE any request can be claimed by newly authorized Account B!
    empty_c = OpenAPI_115.create_empty()
    empty_http_calls = []

    def _empty_api(method, url, params=None, data=None, headers=None, **kw):
        empty_http_calls.append((url, (headers or {}).get("Authorization", "")))
        return {"state": True, "code": 0, "data": {}}

    empty_c._make_api_request = MagicMock(side_effect=_empty_api)
    orig_empty_resolve = empty_c._resolve_bound_headers

    def _auth_b_if_reached(*a, **kw):
        vb_late, eb_late = empty_c.begin_oauth_session()
        empty_c.commit_oauth_tokens(vb_late, "at_late_B", "rt_late_B", cancel_event=eb_late, persist=False)
        return orig_empty_resolve(*a, **kw)

    empty_c._resolve_bound_headers = _auth_b_if_reached
    init.openapi_115 = empty_c

    resp_empty = client.post(
        "/api/v1/cloud/tasks/batch-delete",
        json={"info_hashes": ["ih_empty_1"], "delete_source": True},
        headers=headers,
    )
    assert resp_empty.status_code == 503
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.batch_delete_cloud_tasks_payload(["ih_empty_1"], delete_source=True)
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.delete_cloud_task_payload("ih_empty_1", delete_source=True)
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.clear_cloud_tasks_payload(1)
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.delete_cloud_files_payload(file_ids=["37"], dry_run=False)
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.mv_cloud_files_payload(file_ids=["37"], new_name="x.txt", dry_run=False)
    with pytest.raises(RuntimeError, match="授权|凭据"):
        services.upload_cloud_file_payload(file_name="x.txt", content_bytes=b"123", to_cid="50", overwrite=False)
    assert empty_http_calls == []

    # 4. R9 R7-P0-01: Thread-queue wait window (Empty -> B AND A -> B while queued BEFORE worker thread starts!)
    #    Route & MCP handlers capture & validate snapshot synchronously BEFORE `await asyncio.to_thread(...)`!
    import asyncio as _asyncio

    def _run_queued_route_probe(start_authed: bool, endpoint_kind: str):
        qc = OpenAPI_115.create_empty()
        if start_authed:
            vqa, eqa = qc.begin_oauth_session()
            qc.commit_oauth_tokens(vqa, "at_q_A", "rt_q_A", cancel_event=eqa, persist=False)
        q_http = []

        def _q_api(method, url, params=None, data=None, headers=None, **kw):
            q_http.append((url, (headers or {}).get("Authorization", ""), data or params))
            return {"state": True, "code": 0, "data": {}}

        qc._make_api_request = MagicMock(side_effect=_q_api)
        init.openapi_115 = qc

        orig_to_thread = _asyncio.to_thread

        async def _switch_before_worker(func, *args, **kwargs):
            # Simulate thread-pool queue delay during which Account B authorizes/switches BEFORE worker starts!
            vqb, eqb = qc.begin_oauth_session()
            qc.commit_oauth_tokens(vqb, "at_q_B", "rt_q_B", cancel_event=eqb, persist=False)
            return await orig_to_thread(func, *args, **kwargs)

        with patch("app.web.routes.asyncio.to_thread", side_effect=_switch_before_worker), \
             patch("app.web.mcp.asyncio.to_thread", side_effect=_switch_before_worker):
            if endpoint_kind == "batch_delete":
                r = client.post(
                    "/api/v1/cloud/tasks/batch-delete",
                    json={"info_hashes": ["ih_q_1"], "delete_source": True},
                    headers=headers,
                )
            elif endpoint_kind == "single_delete":
                r = client.delete(
                    "/api/v1/cloud/tasks/ih_q_1?delete_source=true",
                    headers=headers,
                )
            elif endpoint_kind == "clear":
                r = client.post(
                    "/api/v1/cloud/tasks/clear",
                    json={"flag": 1},
                    headers=headers,
                )
            else:
                raise AssertionError(endpoint_kind)
        return r, q_http

    for ep in ("batch_delete", "single_delete", "clear"):
        r_emp, http_emp = _run_queued_route_probe(False, ep)
        assert r_emp.status_code == 503, f"{ep} empty->B must return 503 before worker starts, got {r_emp.status_code}"
        assert http_emp == []

        r_sw, http_sw = _run_queued_route_probe(True, ep)
        assert r_sw.status_code == 200
        assert r_sw.json()["ok"] is False
        assert r_sw.json().get("account_switched") is True
        assert http_sw == []

    # 5. R10 R7-P0-01: REAL auth-threadpool queueing BEFORE FastAPI sync `require_auth` & MCP `verify_mcp_token`!
    #    Switch happens DURING `require_auth` / `verify_mcp_token` thread execution (simulating threadpool wait before auth completes),
    #    and outermost ASGI middleware MUST have already frozen initial_115_account_snapshot at request arrival -> 0 Bearer B requests!
    from app.web import auth as web_auth_mod, mcp as web_mcp_mod
    from app.core import config_store as cs_mod

    # Enable MCP full + allow_destructive for real MCP tool probes
    cfg_m = cs_mod.load_config_from_disk()
    cfg_m.setdefault("mcp", {}).update({"enabled": True, "mode": "full", "allow_destructive": True, "token": _mcp_tok})
    cs_mod.save_config_atomic(cfg_m)
    mcp_headers = {"Authorization": f"Bearer {_mcp_tok}"}

    def _run_auth_queue_switch_probe(start_authed: bool, mode: str):
        ac = OpenAPI_115.create_empty()
        if start_authed:
            vaa, eaa = ac.begin_oauth_session()
            ac.commit_oauth_tokens(vaa, "at_authq_A", "rt_authq_A", cancel_event=eaa, persist=False)
        captured_http = []

        def _ac_api(method, url, params=None, data=None, headers=None, **kw):
            captured_http.append((url, (headers or {}).get("Authorization", ""), data or params))
            return {"state": True, "code": 0, "data": {}}

        ac._make_api_request = MagicMock(side_effect=_ac_api)
        init.openapi_115 = ac

        orig_verify_cred = web_auth_mod._verify_credentials
        orig_verify_mcp = web_mcp_mod.verify_mcp_token

        def _switch_during_web_auth(*a, **kw):
            vab, eab = ac.begin_oauth_session()
            ac.commit_oauth_tokens(vab, "at_authq_B", "rt_authq_B", cancel_event=eab, persist=False)
            return orig_verify_cred(*a, **kw)

        def _switch_during_mcp_auth(*a, **kw):
            vab, eab = ac.begin_oauth_session()
            ac.commit_oauth_tokens(vab, "at_authq_B", "rt_authq_B", cancel_event=eab, persist=False)
            return orig_verify_mcp(*a, **kw)

        with patch.object(web_auth_mod, "_verify_credentials", side_effect=_switch_during_web_auth), \
             patch.object(web_mcp_mod, "verify_mcp_token", side_effect=_switch_during_mcp_auth):
            if mode == "web_batch":
                r = client.post("/api/v1/cloud/tasks/batch-delete", json={"info_hashes": ["ih_aq1"], "delete_source": True}, headers=headers)
            elif mode == "web_single":
                r = client.delete("/api/v1/cloud/tasks/ih_aq1?delete_source=true", headers=headers)
            elif mode == "web_clear":
                r = client.post("/api/v1/cloud/tasks/clear", json={"flag": 1}, headers=headers)
            elif mode == "mcp_del_task":
                r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tg115_delete_cloud_task", "arguments": {"info_hash": "ih_aq1", "delete_source": True}}}, headers=mcp_headers)
            elif mode == "mcp_clear":
                r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tg115_clear_cloud_tasks", "arguments": {"flag": 1}}}, headers=mcp_headers)
            elif mode == "mcp_del_files":
                r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tg115_delete_cloud_files", "arguments": {"file_ids": ["37"], "dry_run": False}}}, headers=mcp_headers)
            elif mode == "mcp_mv":
                r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "tg115_mv_cloud_file", "arguments": {"file_ids": ["37"], "new_name": "renamed.txt", "dry_run": False}}}, headers=mcp_headers)
            elif mode == "mcp_upload":
                r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "tg115_upload_cloud_file", "arguments": {"file_name": "a.txt", "content_text": "hello", "to_cid": "50", "overwrite": True, "dry_run": False}}}, headers=mcp_headers)
            else:
                raise AssertionError(mode)
        return r, captured_http

    for m_kind in ("web_batch", "web_single", "web_clear", "mcp_del_task", "mcp_clear", "mcp_del_files", "mcp_mv", "mcp_upload"):
        r_e, h_e = _run_auth_queue_switch_probe(False, m_kind)
        assert h_e == [], f"{m_kind} empty->B during auth queue leaked HTTP: {h_e}"
        if m_kind.startswith("web_"):
            assert r_e.status_code == 503
        else:
            assert r_e.json()["result"]["isError"] is True

        r_s, h_s = _run_auth_queue_switch_probe(True, m_kind)
        assert h_s == [], f"{m_kind} A->B during auth queue leaked HTTP: {h_s}"
        if m_kind.startswith("web_"):
            assert r_s.status_code == 200 and r_s.json()["ok"] is False and r_s.json().get("account_switched") is True
        else:
            sc = r_s.json()["result"]["structuredContent"]
            assert sc["ok"] is False and sc.get("account_switched") is True


def test_75_r7_p0_02_cloud_file_delete_move_overwrite_and_reconcile_account_bound(isolated_env):
    """R7-P0-02: cloud file delete, move/rename, overwrite backup cleanup, and recovery reconcile ALL bind start account snapshot & block cross-account mutations on B."""
    from app.core.open_115 import OpenAPI_115
    from app.web import services

    # 1. delete_cloud_files_payload: Account A queries file 37, switches to B before delete -> 0 delete on B!
    c_del = OpenAPI_115.create_empty()
    va, ea = c_del.begin_oauth_session()
    c_del.commit_oauth_tokens(va, "at_fdel_A", "rt_fdel_A", cancel_event=ea, persist=False)
    del_http = []

    def _api_del(method, url, params=None, data=None, headers=None, **kw):
        auth = (headers or {}).get("Authorization", "")
        if "/open/folder/get_info" in url:
            fid = str((params or {}).get("file_id") or "")
            if fid == "37":
                # Switch to Account B right after A queries file 37!
                vb, eb = c_del.begin_oauth_session()
                c_del.commit_oauth_tokens(vb, "at_fdel_B", "rt_fdel_B", cancel_event=eb, persist=False)
                return {"state": True, "code": 0, "data": {"file_id": "37", "file_name": "doc.txt", "file_category": "1", "parent_id": "50"}}
            return {"state": True, "code": 0, "data": {"file_id": fid or "1", "file_name": "safe", "file_category": "0", "parent_id": "0"}}
        if "/open/ufile/delete" in url:
            del_http.append((auth, data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_del._make_api_request = MagicMock(side_effect=_api_del)
    init.openapi_115 = c_del
    res_del = services.delete_cloud_files_payload(file_ids=["37"], dry_run=False)
    assert res_del["ok"] is False
    assert res_del.get("account_switched") is True
    assert del_http == []

    # 2. mv_cloud_files_payload (rename): Account A queries file 37, switches to B before rename -> 0 rename on B!
    c_mv = OpenAPI_115.create_empty()
    va, ea = c_mv.begin_oauth_session()
    c_mv.commit_oauth_tokens(va, "at_fmv_A", "rt_fmv_A", cancel_event=ea, persist=False)
    mv_http = []

    def _api_mv(method, url, params=None, data=None, headers=None, **kw):
        auth = (headers or {}).get("Authorization", "")
        if "/open/folder/get_info" in url:
            fid = str((params or {}).get("file_id") or "")
            if fid == "37":
                vb, eb = c_mv.begin_oauth_session()
                c_mv.commit_oauth_tokens(vb, "at_fmv_B", "rt_fmv_B", cancel_event=eb, persist=False)
                return {"state": True, "code": 0, "data": {"file_id": "37", "file_name": "doc.txt", "file_category": "1", "parent_id": "50"}}
            return {"state": True, "code": 0, "data": {"file_id": fid or "1", "file_name": "safe", "file_category": "0", "parent_id": "0"}}
        if "/open/ufile/update" in url or "/open/ufile/move" in url:
            mv_http.append((auth, url, data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_mv._make_api_request = MagicMock(side_effect=_api_mv)
    init.openapi_115 = c_mv
    res_mv = services.mv_cloud_files_payload(file_ids=["37"], new_name="renamed.txt", dry_run=False)
    assert res_mv["ok"] is False
    assert res_mv.get("account_switched") is True
    assert mv_http == []

    # 3. upload_cloud_file_payload(overwrite=True): A completes both renames, switches to B before backup cleanup -> 0 delete 37 on B!
    c_ow = OpenAPI_115.create_empty()
    va, ea = c_ow.begin_oauth_session()
    c_ow.commit_oauth_tokens(va, "at_fow_A", "rt_fow_A", cancel_event=ea, persist=False)
    ow_deletes = []
    ow_renames = []
    scan_round = {"n": 0}
    ow_temp = {"name": ""}

    def _api_ow(method, url, params=None, data=None, headers=None, **kw):
        auth = (headers or {}).get("Authorization", "")
        if "/open/folder/get_info" in url:
            return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"}}
        if "/open/ufile/files" in url:
            scan_round["n"] += 1
            if scan_round["n"] == 1:
                return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": "movie.txt", "fc": "1", "pid": "50"}]}
            if scan_round["n"] == 2:
                rows = [{"fid": "37", "fn": "movie.txt", "fc": "1", "pid": "50"}]
                if ow_temp["name"]:
                    rows.append({"fid": "38", "fn": ow_temp["name"], "fc": "1", "pid": "50"})
                return {"state": True, "code": 0, "count": len(rows), "data": rows}
            # Step 5a verify_new_in_place returns new file 38, and right then account switches to B BEFORE step 5b backup delete!
            vb, eb = c_ow.begin_oauth_session()
            c_ow.commit_oauth_tokens(vb, "at_fow_B", "rt_fow_B", cancel_event=eb, persist=False)
            return {"state": True, "code": 0, "count": 1, "data": [{"fid": "38", "fn": "movie.txt", "fc": "1", "pid": "50"}]}
        if "/open/ufile/update" in url:
            ow_renames.append((auth, data or params))
            return {"state": True, "code": 0}
        if "/open/ufile/delete" in url:
            ow_deletes.append((auth, data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    def _ow_upload(**kw):
        ow_temp["name"] = kw["file_name"]
        return {"ok": True, "file_id": "38", "instant_upload": True}

    c_ow._make_api_request = MagicMock(side_effect=_api_ow)
    c_ow.upload_file_to_cid = MagicMock(side_effect=_ow_upload)
    init.openapi_115 = c_ow
    res_ow = services.upload_cloud_file_payload(
        file_name="movie.txt",
        content_bytes=b"new-payload",
        to_cid="50",
        overwrite=True,
        dry_run=False,
    )
    assert res_ow["ok"] is False
    assert res_ow.get("account_switched") is True
    assert len(ow_renames) == 2
    assert ow_deletes == []  # ZERO delete of 37 on Account B!

    # 4a. reconcile_pending_overwrite_recoveries: record persisted under Account A MUST be skipped when active account is B!
    c_rec = OpenAPI_115.create_empty()
    va, ea = c_rec.begin_oauth_session()
    c_rec.commit_oauth_tokens(va, "at_rec_A", "rt_rec_A", cancel_event=ea, persist=False)
    ver_rec_a, fp_rec_a = c_rec._current_account_cache_scope()

    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(
        json.dumps([{
            "recovery_id": "rec-acct-a-only",
            "created_at": 1700000100,
            "account_fingerprint": fp_rec_a,
            "account_token_version": ver_rec_a,
            "target_cid": "50",
            "file_name": "movie.txt",
            "old_file_id": "37",
            "backup_file_name": ".__tg115_bak_movie.txt",
            "temp_file_id": "38",
            "temp_file_name": ".__tg115_tmp_movie.txt",
            "status": "pending",
        }]),
        encoding="utf-8",
    )

    # Switch to Account B before reconcile runs
    vb, eb = c_rec.begin_oauth_session()
    c_rec.commit_oauth_tokens(vb, "at_rec_B", "rt_rec_B", cancel_event=eb, persist=False)
    rec_renames = []

    def _api_rec_b(method, url, params=None, data=None, headers=None, **kw):
        if "/open/ufile/files" in url:
            return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": ".__tg115_bak_movie.txt", "fc": "1", "pid": "50"}]}
        if "/open/ufile/update" in url:
            rec_renames.append(((headers or {}).get("Authorization", ""), data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_rec._make_api_request = MagicMock(side_effect=_api_rec_b)
    init.openapi_115 = c_rec
    r_skip_b = services.reconcile_pending_overwrite_recoveries()
    assert r_skip_b["resolved"] == 0
    assert rec_renames == []
    assert any(it.get("outcome") == "skipped_account_mismatch" for it in r_skip_b["results"])

    # 4b. reconcile_pending_overwrite_recoveries: A verifies backup 37, switches to B RIGHT BEFORE rename -> 0 rename on B!
    c_rec2 = OpenAPI_115.create_empty()
    va2, ea2 = c_rec2.begin_oauth_session()
    c_rec2.commit_oauth_tokens(va2, "at_rec2_A", "rt_rec2_A", cancel_event=ea2, persist=False)
    ver_rec2_a, fp_rec2_a = c_rec2._current_account_cache_scope()
    rec_path.write_text(
        json.dumps([{
            "recovery_id": "rec-mid-switch",
            "created_at": 1700000200,
            "account_fingerprint": fp_rec2_a,
            "account_token_version": ver_rec2_a,
            "target_cid": "50",
            "file_name": "movie.txt",
            "old_file_id": "37",
            "backup_file_name": ".__tg115_bak_movie.txt",
            "temp_file_id": "38",
            "temp_file_name": ".__tg115_tmp_movie.txt",
            "status": "pending",
        }]),
        encoding="utf-8",
    )
    rec2_renames = []
    rec2_scans = {"n": 0}

    def _api_rec2(method, url, params=None, data=None, headers=None, **kw):
        if "/open/ufile/files" in url:
            rec2_scans["n"] += 1
            if rec2_scans["n"] == 1:
                # Single-snapshot reconcile: switch to Account B right after verifying backup exists!
                vb2, eb2 = c_rec2.begin_oauth_session()
                c_rec2.commit_oauth_tokens(vb2, "at_rec2_B", "rt_rec2_B", cancel_event=eb2, persist=False)
            return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": ".__tg115_bak_movie.txt", "fc": "1", "pid": "50"}]}
        if "/open/ufile/update" in url:
            rec2_renames.append(((headers or {}).get("Authorization", ""), data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_rec2._make_api_request = MagicMock(side_effect=_api_rec2)
    init.openapi_115 = c_rec2
    r_mid = services.reconcile_pending_overwrite_recoveries()
    assert r_mid["resolved"] == 0
    assert rec2_renames == []

    # 5. R8 R7-P0-02: Legacy recovery records MISSING account_fingerprint or account_token_version MUST NEVER
    #    rename under active Account B — mark `needs_manual_review=True`, keep pending, 0 rename calls!
    c_legacy_b = OpenAPI_115.create_empty()
    vlb, elb = c_legacy_b.begin_oauth_session()
    c_legacy_b.commit_oauth_tokens(vlb, "at_legacy_B", "rt_legacy_B", cancel_event=elb, persist=False)
    legacy_b_renames = []

    def _api_legacy_b(method, url, params=None, data=None, headers=None, **kw):
        if "/open/ufile/files" in url:
            return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": ".__tg115_bak_movie.txt", "fc": "1", "pid": "50"}]}
        if "/open/ufile/update" in url:
            legacy_b_renames.append(((headers or {}).get("Authorization", ""), data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_legacy_b._make_api_request = MagicMock(side_effect=_api_legacy_b)
    init.openapi_115 = c_legacy_b

    for rec_case in (
        {"recovery_id": "rec-no-fp", "created_at": 1700000250, "target_cid": "50", "file_name": "movie.txt", "old_file_id": "37", "backup_file_name": ".__tg115_bak_movie.txt", "temp_file_id": "38", "status": "pending"},
        {"recovery_id": "rec-empty-fp", "created_at": 1700000251, "account_fingerprint": "", "account_token_version": 1, "target_cid": "50", "file_name": "movie.txt", "old_file_id": "37", "backup_file_name": ".__tg115_bak_movie.txt", "temp_file_id": "38", "status": "pending"},
        {"recovery_id": "rec-zero-ver", "created_at": 1700000252, "account_fingerprint": "abcd1234abcd1234", "account_token_version": 0, "target_cid": "50", "file_name": "movie.txt", "old_file_id": "37", "backup_file_name": ".__tg115_bak_movie.txt", "temp_file_id": "38", "status": "pending"},
    ):
        rec_path.write_text(json.dumps([rec_case]), encoding="utf-8")
        r_leg = services.reconcile_pending_overwrite_recoveries()
        assert r_leg["resolved"] == 0
        assert legacy_b_renames == []
        assert any(it.get("outcome") == "needs_manual_review" for it in r_leg["results"])
        saved_leg = json.loads(rec_path.read_text(encoding="utf-8"))["records"]
        assert saved_leg[0]["needs_manual_review"] is True
        assert saved_leg[0]["status"] == "pending"

    # 6. R8 R7-P0-02: Recursive dir creation mid-switch A -> B MUST emit ZERO mkdir calls with Bearer B!
    c_mk = OpenAPI_115.create_empty()
    vmk_a, emk_a = c_mk.begin_oauth_session()
    c_mk.commit_oauth_tokens(vmk_a, "at_mkdir_A", "rt_mkdir_A", cancel_event=emk_a, persist=False)
    mkdir_b_calls = []

    def _api_mkdir(method, url, params=None, data=None, headers=None, **kw):
        auth = (headers or {}).get("Authorization", "")
        if "/open/folder/get_info" in url:
            p = str((params or {}).get("path") or "")
            if p == "/NewRoot":
                # Switch A -> B mid-recursive-create!
                vmk_b, emk_b = c_mk.begin_oauth_session()
                c_mk.commit_oauth_tokens(vmk_b, "at_mkdir_B", "rt_mkdir_B", cancel_event=emk_b, persist=False)
                return {"state": True, "code": 0, "data": {"file_id": "60", "file_name": "NewRoot", "file_category": "0", "parent_id": "0"}}
            return {"state": False, "code": 20003, "message": "not found"}
        if "/open/folder/add" in url:
            if "at_mkdir_B" in auth:
                mkdir_b_calls.append((auth, data or params))
            return {"state": True, "code": 0, "data": {"file_id": "61"}}
        return {"state": True, "code": 0, "data": {}}

    c_mk._make_api_request = MagicMock(side_effect=_api_mkdir)
    init.openapi_115 = c_mk
    res_mk = services.upload_cloud_file_payload(
        file_name="x.txt",
        content_bytes=b"hello",
        to_path="/NewRoot/SubDir",
        create_dir=True,
        overwrite=False,
        dry_run=False,
    )
    assert res_mk["ok"] is False
    assert res_mk.get("account_switched") is True
    assert mkdir_b_calls == []


def test_76_r7_p0_03_cloud_file_get_info_id_mismatch_blocks_delete_and_overwrite(isolated_env):
    """R8 R7-P0-03: get_info returning mismatched ID (99!=37), composite ID '37,99', negative ID '-1', '0', or non-ASCII digits hard-rejects delete, move, and overwrite upload with 0 mutations."""
    from app.core.open_115 import OpenAPI_115
    from app.web import services

    real_c = OpenAPI_115.create_empty()
    real_c.set_tokens("at_id_mis", "rt_id_mis", persist=False)
    mut_calls = []

    def _api_mismatch(method, url, params=None, data=None, headers=None, **kw):
        if "/open/folder/get_info" in url:
            # Always return wrong ID 99 regardless of requested 37 or 50!
            req_fid = str((params or {}).get("file_id") or "")
            if req_fid == "37":
                return {"state": True, "code": 0, "data": {"file_id": "99", "file_name": "wrong_victim.txt", "file_category": "1", "parent_id": "50"}}
            if req_fid == "50":
                return {"state": True, "code": 0, "data": {"file_id": "99", "file_name": "wrong_dir", "file_category": "0", "parent_id": "0"}}
            return {"state": True, "code": 0, "data": {"file_id": req_fid or "12", "file_name": "ok.txt", "file_category": "1", "parent_id": "10"}}
        if "/open/ufile/delete" in url or "/open/ufile/move" in url or "/open/ufile/update" in url:
            mut_calls.append((url, data or params))
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    real_c._make_api_request = MagicMock(side_effect=_api_mismatch)
    init.openapi_115 = real_c

    # 1. delete_cloud_files_payload(file_ids=["37"]) -> get_info returns 99 -> ValueError & 0 delete!
    with pytest.raises(ValueError, match=r"不匹配|不一致"):
        services.delete_cloud_files_payload(file_ids=["37"], dry_run=False)
    assert mut_calls == []

    # 2. upload_cloud_file_payload(to_cid="50", overwrite=True, dry_run=True) -> get_info returns 99 -> ValueError!
    with pytest.raises(ValueError, match=r"不匹配|不一致"):
        services.upload_cloud_file_payload(
            file_name="target.bin",
            content_bytes=b"abc",
            to_cid="50",
            overwrite=True,
            dry_run=True,
        )

    # 3. mv_cloud_files_payload with mismatched source 37 or target 50 -> ValueError & 0 moves!
    with pytest.raises(ValueError, match=r"不匹配|不一致"):
        services.mv_cloud_files_payload(file_ids=["37"], new_name="x.txt", dry_run=False)
    with pytest.raises(ValueError, match=r"不匹配|不一致"):
        services.mv_cloud_files_payload(file_ids=["12"], to_cid="50", dry_run=True)
    assert mut_calls == []

    # 4. R9 R7-P0-03: Composite ID "37,99", negative ID "-1", "0", non-ASCII digits ("١٢", "²"),
    #    AND whitespace-padded IDs (" 37", "37\n", "\u300037", "\t37")
    #    returned by path lookup OR passed directly by caller -> whole batch hard-rejected with 0 mutations!
    for bad_id in ("37,99", "-1", "0", "007", "١٢", "²", "37 99", " 37", "37\n", "\u300037", "\t37"):
        c_badid = OpenAPI_115.create_empty()
        c_badid.set_tokens("at_badid", "rt_badid", persist=False)
        badid_muts = []

        def _api_badid(method, url, params=None, data=None, headers=None, _bid=bad_id, _muts=badid_muts, **kw):
            if "/open/folder/get_info" in url:
                p = str((params or {}).get("path") or "")
                if p == "/tmp/victim.mkv":
                    return {"state": True, "code": 0, "data": {"file_id": _bid, "file_name": "victim.mkv", "file_category": "1", "parent_id": "50"}}
                return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "tmp", "file_category": "0", "parent_id": "0"}}
            if "/open/ufile/delete" in url or "/open/ufile/move" in url or "/open/ufile/update" in url:
                _muts.append((url, data or params))
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        c_badid._make_api_request = MagicMock(side_effect=_api_badid)
        init.openapi_115 = c_badid

        with pytest.raises(ValueError):
            services.delete_cloud_files_payload(paths=["/tmp/victim.mkv"], dry_run=False)
        with pytest.raises(ValueError):
            services.mv_cloud_files_payload(source_paths=["/tmp/victim.mkv"], to_cid="50", dry_run=False)
        with pytest.raises(ValueError):
            services.delete_cloud_files_payload(file_ids=[bad_id], dry_run=False)
        with pytest.raises(ValueError):
            services.mv_cloud_files_payload(file_ids=[bad_id], to_cid="50", dry_run=False)
        if bad_id != "0":
            with pytest.raises(ValueError):
                services.upload_cloud_file_payload(file_name="x.bin", content_bytes=b"1", to_cid=bad_id, overwrite=False)
        assert badid_muts == []

    # 5. R10 R7-P0-03: Whitespace-padded `temp_file_id` in overwrite recovery records (" 37", "37\n", "\u300037", "\t37")
    #    MUST go to `needs_manual_review` with 0 renames and NEVER mark `resolved` (both when only backup exists AND when target 37 exists)!
    rec_path_76 = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path_76.parent.mkdir(parents=True, exist_ok=True)
    for bad_tfid in (" 37", "37\n", "\u300037", "\t37"):
        for scenario_items in (
            [{"fid": "36", "fn": ".__tg115_bak_f.bin", "fc": "1", "pid": "50"}],
            [{"fid": "37", "fn": "f.bin", "fc": "1", "pid": "50"}, {"fid": "36", "fn": ".__tg115_bak_f.bin", "fc": "1", "pid": "50"}],
        ):
            c_rec = MagicMock()
            c_rec.token_version = 1
            c_rec.refresh_token = "rt_76_rec"
            c_rec.access_token = "at_76_rec"
            c_rec.get_file_list_page_checked = MagicMock(
                return_value={"ok": True, "items": scenario_items, "count": len(scenario_items), "has_more": False, "truncated": False, "error": ""}
            )
            c_rec.rename_file_by_id_with_detail = MagicMock(return_value=(True, ""))
            init.openapi_115 = c_rec
            _, fp_76r, ver_76r, _ = services._capture_active_115_account_snapshot()
            rec_path_76.write_text(
                json.dumps([{
                    "recovery_id": "rec-bad-tfid",
                    "created_at": 1700000001,
                    "account_fingerprint": fp_76r,
                    "account_token_version": ver_76r,
                    "target_cid": "50",
                    "file_name": "f.bin",
                    "old_file_id": "36",
                    "backup_file_name": ".__tg115_bak_f.bin",
                    "temp_file_id": bad_tfid,
                    "status": "pending",
                }]),
                encoding="utf-8",
            )
            rr76 = services.reconcile_pending_overwrite_recoveries()
            assert rr76["resolved"] == 0
            c_rec.rename_file_by_id_with_detail.assert_not_called()
            assert any(it.get("outcome") == "needs_manual_review" for it in rr76["results"])


def test_77_r7_p1_04_id_type_alias_conflicts_and_dir_backup_recovery_blocked(isolated_env):
    """R8 P1-04 -> P0: fid!=file_id & fc!=file_category conflicts block overwrite; dir backup fc='0' refuses recovery; Step 5a new file returning fc='0'/missing type/wrong pid/wrong fid MUST keep backup 37 (old_deleted=False, ok=False)."""
    from app.core.open_115 import OpenAPI_115
    from app.web import services

    # 1. ID alias conflict (fid=37, file_id=99) and type alias conflict (fc=1, file_category=0)
    for bad_entry in (
        {"fid": "37", "file_id": "99", "fn": "target.bin", "fc": "1", "pid": "50"},
        {"fid": "37", "fn": "target.bin", "fc": "1", "file_category": "0", "pid": "50"},
        {"fid": "37", "fn": "target.bin", "fc": "1", "is_dir": True, "pid": "50"},
    ):
        c = MagicMock()
        c.get_file_info_by_id.return_value = {"file_id": "50", "file_name": "uploads", "file_category": "0"}
        c.get_file_list_page_checked = MagicMock(
            return_value={"ok": True, "items": [bad_entry], "count": 1, "has_more": False, "truncated": False, "error": ""}
        )
        c.upload_file_to_cid = MagicMock()
        c.rename_file_by_id_with_detail = MagicMock()
        c.delete_files_by_ids = MagicMock()
        init.openapi_115 = c

        chk = services._find_same_name_in_dir_checked("50", "target.bin")
        assert chk["status"] == "unknown"
        with pytest.raises(RuntimeError, match="同名"):
            services.upload_cloud_file_payload(
                file_name="target.bin",
                content_bytes=b"hello",
                to_cid="50",
                overwrite=True,
                dry_run=False,
            )
        c.upload_file_to_cid.assert_not_called()
        c.rename_file_by_id_with_detail.assert_not_called()
        c.delete_files_by_ids.assert_not_called()

    # 2. Recovery backup entry explicitly a directory (fc="0") -> MUST refuse rename!
    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    c_dir = MagicMock()
    c_dir.token_version = 1
    c_dir.refresh_token = "rt_77_dir"
    c_dir.access_token = "at_77_dir"
    c_dir.get_file_list_page_checked = MagicMock(
        return_value={
            "ok": True,
            "items": [{"fid": "37", "fn": ".__tg115_bak_movie.mkv", "fc": "0", "pid": "50"}],
            "count": 1,
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )
    c_dir.rename_file_by_id_with_detail = MagicMock(return_value=(True, ""))
    init.openapi_115 = c_dir
    _, fp_77_dir, ver_77_dir, _ = services._capture_active_115_account_snapshot()
    rec_path.write_text(
        json.dumps([{
            "recovery_id": "rec-dir-bak",
            "created_at": 1700000300,
            "account_fingerprint": fp_77_dir,
            "account_token_version": ver_77_dir,
            "target_cid": "50",
            "file_name": "movie.mkv",
            "old_file_id": "37",
            "backup_file_name": ".__tg115_bak_movie.mkv",
            "temp_file_id": "38",
            "temp_file_name": ".__tg115_tmp_movie.mkv",
            "status": "pending",
        }]),
        encoding="utf-8",
    )

    r_dir = services.reconcile_pending_overwrite_recoveries()
    assert r_dir["resolved"] == 0
    c_dir.rename_file_by_id_with_detail.assert_not_called()
    assert any(it.get("outcome") == "backup_not_regular_file" for it in r_dir["results"])

    # 3. R8 P1-04 -> P0: Overwrite upload Step 5a final verification of new file 38!
    #    - Positive control: fc="1", fid="38", pid="50", fn="target.bin" -> deletes backup 37, ok=True, old_deleted=True
    #    - Negative controls: fc="0" (dir), missing fc/file_category, wrong pid="99", wrong fid="99" ->
    #      MUST keep backup 37 (0 delete calls, old_deleted=False, backup_cleaned=False) AND return ok=False!
    def _run_step5a_probe(step5_entry: dict, *, backup_override: dict = None, old_entry_override: dict = None):
        c5 = OpenAPI_115.create_empty()
        c5.set_tokens("at_s5", "rt_s5", persist=False)
        del_calls = []
        scan_n = {"n": 0}
        bak_holder = {"name": ""}
        temp_holder = {"name": ""}

        def _api_s5(method, url, params=None, data=None, headers=None, **kw):
            if "/open/folder/get_info" in url:
                return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"}}
            if "/open/ufile/files" in url:
                scan_n["n"] += 1
                if scan_n["n"] == 1:
                    old_e = old_entry_override if old_entry_override is not None else {"fid": "37", "fn": "target.bin", "fc": "1", "pid": "50"}
                    return {"state": True, "code": 0, "count": 1, "data": [old_e]}
                if scan_n["n"] == 2:
                    old_e = old_entry_override if old_entry_override is not None else {"fid": "37", "fn": "target.bin", "fc": "1", "pid": "50"}
                    rows = [old_e]
                    if temp_holder["name"]:
                        rows.append({"fid": "38", "fn": temp_holder["name"], "fc": "1", "pid": "50"})
                    return {"state": True, "code": 0, "count": len(rows), "data": rows}
                bak_e = backup_override if backup_override is not None else {"fid": "37", "fn": bak_holder["name"], "fc": "1", "pid": "50"}
                return {"state": True, "code": 0, "count": 2, "data": [step5_entry, bak_e]}
            if "/open/ufile/update" in url:
                if data and str(data.get("file_id")) == "37":
                    bak_holder["name"] = str(data.get("file_name") or "")
                return {"state": True, "code": 0}
            if "/open/ufile/delete" in url:
                del_calls.append(data or params)
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        def _s5_upload(**kw):
            temp_holder["name"] = kw["file_name"]
            return {"ok": True, "file_id": "38", "instant_upload": True}

        c5._make_api_request = MagicMock(side_effect=_api_s5)
        c5.upload_file_to_cid = MagicMock(side_effect=_s5_upload)
        init.openapi_115 = c5
        res5 = services.upload_cloud_file_payload(
            file_name="target.bin",
            content_bytes=b"new-content",
            to_cid="50",
            overwrite=True,
            dry_run=False,
        )
        return res5, del_calls

    # Positive control (both new 38 and backup 37 valid regular files in same final snapshot)
    res_ok5, dels_ok5 = _run_step5a_probe({"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"})
    assert res_ok5["ok"] is True and res_ok5["old_deleted"] is True and len(dels_ok5) == 1

    # Negative controls: bad new entry OR bad backup 37 (dir fc="0" / renamed to other.bin) OR old 37 missing explicit pid!
    for bad_new_entry in (
        {"fid": "38", "fn": "target.bin", "fc": "0", "pid": "50"},
        {"fid": "38", "fn": "target.bin", "pid": "50"},
        {"fid": "38", "fn": "target.bin", "fc": "1", "pid": "99"},
        {"fid": "99", "fn": "target.bin", "fc": "1", "pid": "50"},
        {"fid": "38", "fn": "target.bin", "fc": "1"},
        {"fid": "38", "fn": "target.bin", "is_dir": False, "pid": "50"},
        {"fid": "38", "fn": "target.bin", "is_dir": False},
        {"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50", "ok": False, "err_code": 1},
    ):
        res_bad5, dels_bad5 = _run_step5a_probe(bad_new_entry)
        assert res_bad5["ok"] is False
        assert res_bad5["old_deleted"] is False
        assert res_bad5["backup_cleaned"] is False
        assert dels_bad5 == []

    # R12 P1-04: Backup 37 mutated into directory (`fc="0"`) or other filename, or old file 37 missing explicit `pid` -> 0 delete!
    for bak_ov, old_ov in (
        ({"fid": "37", "fn": "mutated_bak", "fc": "0", "pid": "50"}, None),
        ({"fid": "37", "fn": "other_file.bin", "fc": "1", "pid": "50"}, None),
        (None, {"fid": "37", "fn": "target.bin", "fc": "1"}),
    ):
        res_bk_bad, dels_bk_bad = _run_step5a_probe(
            {"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"},
            backup_override=bak_ov,
            old_entry_override=old_ov,
        )
        assert res_bk_bad["ok"] is False
        assert res_bk_bad["old_deleted"] is False
        assert dels_bk_bad == []

    # R12 P1-04: REAL cross-page duplicate same-name (`offset=0` -> 38, `offset=500` -> 39) AND `truncated=True` -> 0 delete!
    c_xpg = OpenAPI_115.create_empty()
    c_xpg.set_tokens("at_xpg", "rt_xpg", persist=False)
    dels_xpg = []
    sn_xpg = {"n": 0}
    bak_xpg = {"name": ""}

    def _api_xpg(method, url, params=None, data=None, headers=None, **kw):
        if "/open/folder/get_info" in url:
            return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"}}
        if "/open/ufile/files" in url:
            sn_xpg["n"] += 1
            if sn_xpg["n"] <= 2:
                return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": "target.bin", "fc": "1", "pid": "50"}]}
            off = int((params or {}).get("offset", 0))
            if off == 0:
                filler = [{"fid": str(1000 + i), "fn": f"pad_{i}.txt", "fc": "1", "pid": "50"} for i in range(498)]
                return {
                    "state": True, "code": 0, "count": 501,
                    "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}, {"fid": "37", "fn": bak_xpg["name"], "fc": "1", "pid": "50"}] + filler,
                }
            return {"state": True, "code": 0, "count": 501, "data": [{"fid": "39", "fn": "target.bin", "fc": "1", "pid": "50"}]}
        if "/open/ufile/update" in url:
            if data and str(data.get("file_id")) == "37":
                bak_xpg["name"] = str(data.get("file_name") or "")
            return {"state": True, "code": 0}
        if "/open/ufile/delete" in url:
            dels_xpg.append(data or params)
            return {"state": True, "code": 0}
        return {"state": True, "code": 0, "data": {}}

    c_xpg._make_api_request = MagicMock(side_effect=_api_xpg)
    c_xpg.upload_file_to_cid = MagicMock(return_value={"ok": True, "file_id": "38", "instant_upload": True})
    init.openapi_115 = c_xpg
    res_xpg = services.upload_cloud_file_payload(
        file_name="target.bin", content_bytes=b"new-content", to_cid="50", overwrite=True, dry_run=False
    )
    assert res_xpg["ok"] is False and res_xpg["old_deleted"] is False and dels_xpg == []

    # R11/R12 P1-04 -> P0: Directory listing outer errors, `truncated=True`, nested rename `data.ok=False` / `data.state=False`!
    for bad_raw_list_resp in (
        {"state": True, "code": 0, "ok": False, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": False, "code": 0, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": 0.0, "code": 0, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": True, "code": 0, "error": "failed", "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": True, "code": 0, "errno": 1, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": True, "code": 0, "err_code": 1, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {"state": True, "code": 0, "truncated": True, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]},
        {
            "state": True,
            "code": 0,
            "count": 2,
            "data": [
                {"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"},
                {"fid": "39", "fn": "target.bin", "fc": "1", "pid": "50"},
            ],
        },
    ):
        c5e = OpenAPI_115.create_empty()
        c5e.set_tokens("at_s5e", "rt_s5e", persist=False)
        dels_5e = []
        sn5 = {"n": 0}

        def _api_s5e(method, url, params=None, data=None, headers=None, _br=bad_raw_list_resp, **kw):
            if "/open/folder/get_info" in url:
                return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"}}
            if "/open/ufile/files" in url:
                sn5["n"] += 1
                if sn5["n"] <= 2:
                    return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": "target.bin", "fc": "1", "pid": "50"}]}
                return _br
            if "/open/ufile/update" in url:
                return {"state": True, "code": 0}
            if "/open/ufile/delete" in url:
                dels_5e.append(data or params)
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        c5e._make_api_request = MagicMock(side_effect=_api_s5e)
        c5e.upload_file_to_cid = MagicMock(return_value={"ok": True, "file_id": "38", "instant_upload": True})
        init.openapi_115 = c5e
        res5e = services.upload_cloud_file_payload(
            file_name="target.bin", content_bytes=b"new-content", to_cid="50", overwrite=True, dry_run=False
        )
        assert res5e["ok"] is False
        assert res5e["old_deleted"] is False
        assert dels_5e == []

    # R11/R12 P1-04: Real instant-upload init errors + contradictory & nested `data` rename errors -> 0 delete 37!
    for init_bad_resp, ren_bad_resp in (
        ({"code": 0, "state": False, "data": {"status": 2, "file_id": "38"}}, {"state": True, "code": 0}),
        ({"code": 0, "ok": False, "error": "failed", "data": {"status": 2, "file_id": "38"}}, {"state": True, "code": 0}),
        ({"code": 0, "state": True, "data": {"status": 2, "file_id": "38"}}, {"state": True, "ok": False, "error": "failed", "code": 0}),
        ({"code": 0, "state": True, "data": {"status": 2, "file_id": "38"}}, {"state": True, "code": 0, "data": {"ok": False}}),
        ({"code": 0, "state": True, "data": {"status": 2, "file_id": "38"}}, {"state": True, "code": 0, "data": {"state": False, "error": "failed"}}),
    ):
        c5u = OpenAPI_115.create_empty()
        c5u.set_tokens("at_s5u", "rt_s5u", persist=False)
        dels_5u = []
        sn5u = {"n": 0}

        def _api_s5u(method, url, params=None, data=None, headers=None, _ir=init_bad_resp, _rr=ren_bad_resp, **kw):
            if "/open/folder/get_info" in url:
                return {"state": True, "code": 0, "data": {"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"}}
            if "/open/upload/init" in url:
                return _ir
            if "/open/ufile/files" in url:
                sn5u["n"] += 1
                if sn5u["n"] <= 2:
                    return {"state": True, "code": 0, "count": 1, "data": [{"fid": "37", "fn": "target.bin", "fc": "1", "pid": "50"}]}
                return {"state": True, "code": 0, "count": 1, "data": [{"fid": "38", "fn": "target.bin", "fc": "1", "pid": "50"}]}
            if "/open/ufile/update" in url:
                return _rr
            if "/open/ufile/delete" in url:
                dels_5u.append(data or params)
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        c5u._make_api_request = MagicMock(side_effect=_api_s5u)
        init.openapi_115 = c5u
        res5u = services.upload_cloud_file_payload(
            file_name="target.bin", content_bytes=b"new-content", to_cid="50", overwrite=True, dry_run=False
        )
        assert res5u["ok"] is False
        assert res5u["old_deleted"] is False
        assert dels_5u == []

    # R11/R12 R11-P0-03: Path lookup multi-field conflicts (`paths` ok + `path` wrong, `file_name` vs `fn`,
    # `parent_id=50, pid=0`, level-1 non-root `parent_id=50`, post-`create_dir_recursive` metadata mismatch) -> 0 mutations!
    for req_path, bad_path_resp in (
        ("/uploads/target.bin", {"code": 0, "state": False, "data": {"file_id": "37", "file_name": "unrelated.bin", "path": "/elsewhere/unrelated.bin", "parent_id": "50", "file_category": "1"}}),
        ("/uploads/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "unrelated.bin", "path": "/elsewhere/unrelated.bin", "parent_id": "50", "file_category": "1"}}),
        ("/uploads/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "target.bin", "path": "/elsewhere/target.bin", "parent_id": "50", "file_category": "1"}}),
        ("/uploads/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "target.bin", "paths": [{"file_id": "0", "file_name": "根目录"}, {"file_id": "50", "file_name": "uploads"}], "path": "/elsewhere/target.bin", "parent_id": "50", "file_category": "1"}}),
        ("/uploads/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "target.bin", "fn": "other.bin", "parent_id": "50", "file_category": "1"}}),
        ("/uploads/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "target.bin", "parent_id": "50", "pid": "0", "file_category": "1"}}),
        ("/target.bin", {"code": 0, "state": True, "data": {"file_id": "37", "file_name": "target.bin", "parent_id": "50", "file_category": "1"}}),
    ):
        c_pm = OpenAPI_115.create_empty()
        c_pm.set_tokens("at_pm", "rt_pm", persist=False)
        pm_muts = []

        def _api_pm(method, url, params=None, data=None, headers=None, _bpr=bad_path_resp, **kw):
            if "/open/folder/get_info" in url:
                return _bpr
            if "/open/ufile/delete" in url or "/open/ufile/update" in url or "/open/ufile/move" in url:
                pm_muts.append((url, data or params))
                return {"state": True, "code": 0}
            return {"state": True, "code": 0, "data": {}}

        c_pm._make_api_request = MagicMock(side_effect=_api_pm)
        init.openapi_115 = c_pm
        with pytest.raises(ValueError):
            services.delete_cloud_files_payload(paths=[req_path], dry_run=False)
        with pytest.raises(ValueError):
            services.mv_cloud_files_payload(source_paths=[req_path], new_name="other.bin", dry_run=False)
        assert pm_muts == []

    # Post-create_dir_recursive returning another dir's metadata MUST abort upload!
    c_mk = OpenAPI_115.create_empty()
    c_mk.set_tokens("at_mk", "rt_mk", persist=False)
    mk_calls = {"n": 0}
    c_mk.create_dir_recursive = MagicMock(return_value=True)
    c_mk.upload_file_to_cid = MagicMock(return_value={"ok": True, "file_id": "99", "instant_upload": True})

    def _api_mk(method, url, params=None, data=None, headers=None, **kw):
        if "/open/folder/get_info" in url:
            mk_calls["n"] += 1
            if mk_calls["n"] == 1:
                return {"code": 20003, "state": False, "message": "not found"}
            return {"code": 0, "state": True, "data": {"file_id": "50", "file_name": "wrong_dir", "parent_id": "0", "file_category": "0"}}
        return {"state": True, "code": 0, "data": {}}

    c_mk._make_api_request = MagicMock(side_effect=_api_mk)
    init.openapi_115 = c_mk
    with pytest.raises(ValueError):
        services.upload_cloud_file_payload(
            file_name="x.txt", content_bytes=b"abc", to_path="/expected_dir", create_dir=True, dry_run=False
        )
    c_mk.upload_file_to_cid.assert_not_called()

    # R11/R12 P1-02: Reconcile single-snapshot + post-restore item error check!
    rec_path_77 = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path_77.parent.mkdir(parents=True, exist_ok=True)
    for rec_items_case, ren_resp_case, post_items_case in (
        ([{"fid": "37", "fn": "f.bin", "fc": "0", "pid": "50"}], {"state": True, "code": 0}, None),
        ([{"fid": "37", "fn": "f.bin", "fc": "1"}], {"state": True, "code": 0}, None),
        ([{"fid": "36", "fn": ".__tg115_bak_f.bin", "fc": "1"}], {"state": True, "code": 0}, None),
        ([{"fid": "36", "fn": ".__tg115_bak_f.bin", "fc": "1", "pid": "50"}], {"state": True, "ok": False, "error": "failed", "code": 0}, None),
        ([{"fid": "36", "fn": ".__tg115_bak_f.bin", "fc": "1", "pid": "50"}], {"state": True, "code": 0}, [{"fid": "36", "fn": "f.bin", "fc": "1", "pid": "50", "ok": False, "err_code": 1}]),
    ):
        c_r11 = OpenAPI_115.create_empty()
        c_r11.set_tokens("at_r11_rec", "rt_r11_rec", persist=False)
        r11_rens = []
        r11_scans = {"n": 0}

        def _api_r11_rec(method, url, params=None, data=None, headers=None, _ric=rec_items_case, _rrc=ren_resp_case, _pic=post_items_case, **kw):
            if "/open/ufile/files" in url:
                r11_scans["n"] += 1
                items_ret = _pic if (r11_scans["n"] >= 2 and _pic is not None) else _ric
                return {"state": True, "code": 0, "count": len(items_ret), "data": items_ret}
            if "/open/ufile/update" in url:
                r11_rens.append(data or params)
                return _rrc
            return {"state": True, "code": 0, "data": {}}

        c_r11._make_api_request = MagicMock(side_effect=_api_r11_rec)
        init.openapi_115 = c_r11
        _, fp_r11, ver_r11, _ = services._capture_active_115_account_snapshot()
        rec_path_77.write_text(
            json.dumps([{
                "recovery_id": "rec-r11-strict",
                "created_at": 1700000001,
                "account_fingerprint": fp_r11,
                "account_token_version": ver_r11,
                "target_cid": "50",
                "file_name": "f.bin",
                "old_file_id": "36",
                "backup_file_name": ".__tg115_bak_f.bin",
                "temp_file_id": "37",
                "status": "pending",
            }]),
            encoding="utf-8",
        )
        rr_r11 = services.reconcile_pending_overwrite_recoveries()
        assert rr_r11["resolved"] == 0, f"Unexpected resolve for {rec_items_case}: {rr_r11}"
        if ren_resp_case.get("ok") is not False and post_items_case is None:
            assert r11_rens == []


def test_78_r7_p1_05_recovery_huge_timestamp_overflow_and_nanosecond_rate_limit_rotation(isolated_env):
    """R8 P1-05: 10**309 timestamp, superscript check_seq='²', 4500-digit check_seq never raise ValueError/OverflowError; 51 nanosecond records rotate cleanly via integer check_seq."""
    from app.core.open_115 import RateLimitAPIError
    from app.web import services

    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Huge integer timestamp 10**309 + superscript '²' + 4500-digit check_seq (exceeds Python int_max_str_digits=4300!)
    #    MUST NOT raise ValueError/OverflowError and MUST reconcile cleanly!
    c_huge = MagicMock()
    c_huge.token_version = 1
    c_huge.refresh_token = "rt_78_a"
    c_huge.access_token = "at_78_a"
    dir_78a = [
        {"fid": "7801", "fn": ".__tg115_bak_ok1.bin", "fc": "1", "pid": "50"},
        {"fid": "7802", "fn": ".__tg115_bak_ok2.bin", "fc": "1", "pid": "50"},
        {"fid": "7803", "fn": ".__tg115_bak_ok3.bin", "fc": "1", "pid": "50"},
    ]
    c_huge.get_file_list_page_checked = MagicMock(
        side_effect=lambda **kw: {
            "ok": True,
            "items": [dict(x) for x in dir_78a],
            "count": len(dir_78a),
            "has_more": False,
            "truncated": False,
            "error": "",
        }
    )

    def _ren_78a(fid, new_name, **_kw):
        for it in dir_78a:
            if it["fid"] == str(fid):
                it["fn"] = new_name
        return (True, "")

    c_huge.rename_file_by_id_with_detail.side_effect = _ren_78a
    init.openapi_115 = c_huge
    _, fp_78a, ver_78a, _ = services._capture_active_115_account_snapshot()

    rec_path.write_text(
        json.dumps([
            {
                "recovery_id": "rec-huge-ts",
                "created_at": 10**309,
                "last_checked_at": 10**309,
                "check_seq": 10**400,
                "account_fingerprint": fp_78a,
                "account_token_version": ver_78a,
                "target_cid": "50",
                "file_name": "ok1.bin",
                "old_file_id": "7801",
                "backup_file_name": ".__tg115_bak_ok1.bin",
                "temp_file_id": "7901",
                "temp_file_name": ".__tg115_tmp_ok1.bin",
                "status": "pending",
            },
            {
                "recovery_id": "rec-superscript-seq",
                "created_at": 1700000001,
                "last_checked_at": "²",
                "check_seq": "²",
                "account_fingerprint": fp_78a,
                "account_token_version": ver_78a,
                "target_cid": "50",
                "file_name": "ok2.bin",
                "old_file_id": "7802",
                "backup_file_name": ".__tg115_bak_ok2.bin",
                "temp_file_id": "7902",
                "temp_file_name": ".__tg115_tmp_ok2.bin",
                "status": "pending",
            },
            {
                "recovery_id": "rec-4500-digits-seq",
                "created_at": 1700000002,
                "check_seq": "9" * 4500,
                "account_fingerprint": fp_78a,
                "account_token_version": ver_78a,
                "target_cid": "50",
                "file_name": "ok3.bin",
                "old_file_id": "7803",
                "backup_file_name": ".__tg115_bak_ok3.bin",
                "temp_file_id": "7903",
                "temp_file_name": ".__tg115_tmp_ok3.bin",
                "status": "pending",
            },
        ]),
        encoding="utf-8",
    )

    res_huge = services.reconcile_pending_overwrite_recoveries()
    assert res_huge["ok"] is True
    assert res_huge["resolved"] == 3

    # 2. 51 records ALL carrying nanosecond last_checked_at = 1700000000000000000; item #1 always rate-limits!
    #    Round 2 MUST rotate via integer check_seq to item #2 instead of starving forever on item #1!
    c_ns = MagicMock()
    c_ns.token_version = 1
    c_ns.refresh_token = "rt_78_b"
    c_ns.access_token = "at_78_b"
    init.openapi_115 = c_ns
    _, fp_78b, ver_78b, _ = services._capture_active_115_account_snapshot()

    ns_ts = 1700000000000000000
    recs = []
    for i in range(1, 52):
        recs.append({
            "recovery_id": f"rec-ns-{i:03d}",
            "created_at": ns_ts,
            "last_checked_at": ns_ts,
            "account_fingerprint": fp_78b,
            "account_token_version": ver_78b,
            "target_cid": str(i),
            "file_name": f"ns_{i}.bin",
            "old_file_id": str(8500 + i),
            "backup_file_name": f".__tg115_bak_ns_{i}.bin",
            "temp_file_id": str(9500 + i),
            "temp_file_name": f".__tg115_tmp_ns_{i}.bin",
            "status": "pending",
        })
    rec_path.write_text(json.dumps(recs), encoding="utf-8")

    visited = []
    renamed_78b: dict = {}

    def _page_ns(cid="0", **kw):
        cid_s = str(cid)
        visited.append(cid_s)
        if cid_s == "1":
            raise RateLimitAPIError("rate limited on cid 1", code=770004)
        idx_int = int(cid_s)
        fid_s = str(8500 + idx_int)
        fn_now = renamed_78b.get(fid_s, f".__tg115_bak_ns_{cid_s}.bin")
        return {
            "ok": True,
            "items": [{"fid": fid_s, "fn": fn_now, "fc": "1", "pid": cid_s}],
            "count": 1,
            "has_more": False,
            "truncated": False,
            "error": "",
        }

    def _ren_78b(fid, new_name, **_kw):
        renamed_78b[str(fid)] = new_name
        return (True, "")

    c_ns.get_file_list_page_checked = MagicMock(side_effect=_page_ns)
    c_ns.rename_file_by_id_with_detail.side_effect = _ren_78b

    r1 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert r1["rate_limited"] is True
    assert visited == ["1"]

    # Round 2 MUST visit cid="2" and resolve!
    visited.clear()
    r2 = services.reconcile_pending_overwrite_recoveries(limit=50)
    assert "2" in visited
    assert r2["resolved"] >= 1
    assert r2["pending"] < 51

    # 3. R9 P1-05: 51 pending records ALL at legal max check_seq=999999999999999999 where EVERY visited item rate-limits ->
    #    atomic renumbering MUST rotate cleanly across 3 consecutive rounds (visiting 3 DISTINCT records, NEVER stuck on #1)!
    max_seq = 999_999_999_999_999_999
    recs_ceil = []
    for i in range(1, 52):
        recs_ceil.append({
            "recovery_id": f"rec-ceil-{i:03d}",
            "created_at": 1700000000 + i,
            "check_seq": max_seq,
            "account_fingerprint": fp_78b,
            "account_token_version": ver_78b,
            "target_cid": str(i),
            "file_name": f"ceil_{i}.bin",
            "old_file_id": str(8600 + i),
            "backup_file_name": f".__tg115_bak_ceil_{i}.bin",
            "temp_file_id": str(9600 + i),
            "temp_file_name": f".__tg115_tmp_ceil_{i}.bin",
            "status": "pending",
        })
    rec_path.write_text(json.dumps(recs_ceil), encoding="utf-8")

    ceil_visited = []

    def _always_rl(cid="0", **kw):
        ceil_visited.append(str(cid))
        raise RateLimitAPIError(f"rl on {cid}", code=770004)

    c_ns.get_file_list_page_checked = MagicMock(side_effect=_always_rl)
    for _round in range(3):
        rr = services.reconcile_pending_overwrite_recoveries(limit=50)
        assert rr["rate_limited"] is True
    assert ceil_visited == ["1", "2", "3"]
    persisted_after = json.loads(rec_path.read_text(encoding="utf-8"))
    records_after = persisted_after["records"] if isinstance(persisted_after, dict) else persisted_after
    assert len(records_after) == 51
    assert all(1 <= int(r["check_seq"]) <= 100 for r in records_after)

    # 4. R10 P1-05: Dual-thread single-flight protection + terminal `resolved` state MUST NEVER be regressed back to `pending`
    #    even when a stale ceiling-renumbering snapshot merges after another worker already resolved records on disk!
    rec_path.write_text(
        json.dumps([
            {
                "recovery_id": "rec-conc-1",
                "created_at": 1700000001,
                "check_seq": max_seq,
                "account_fingerprint": fp_78b,
                "account_token_version": ver_78b,
                "target_cid": "50",
                "file_name": "c1.bin",
                "old_file_id": "8701",
                "backup_file_name": ".__tg115_bak_c1.bin",
                "temp_file_id": "9701",
                "status": "pending",
            },
            {
                "recovery_id": "rec-conc-2",
                "created_at": 1700000002,
                "check_seq": max_seq,
                "account_fingerprint": fp_78b,
                "account_token_version": ver_78b,
                "target_cid": "51",
                "file_name": "c2.bin",
                "old_file_id": "8702",
                "backup_file_name": ".__tg115_bak_c2.bin",
                "temp_file_id": "9702",
                "status": "pending",
            },
        ]),
        encoding="utf-8",
    )

    entered_a = threading.Event()
    resume_a = threading.Event()
    a_res_box = {}
    b_res_box = {}

    def _pause_on_first(cid="0", **kw):
        entered_a.set()
        assert resume_a.wait(timeout=5.0)
        raise RateLimitAPIError("rl_a", code=770004)

    def _run_worker_a():
        a_res_box["r"] = services.reconcile_pending_overwrite_recoveries()

    c_ns.get_file_list_page_checked = MagicMock(side_effect=_pause_on_first)
    t_a = threading.Thread(target=_run_worker_a)
    t_a.start()
    assert entered_a.wait(timeout=5.0)
    # Concurrent call hits single-flight lock cleanly
    b_res_box["r"] = services.reconcile_pending_overwrite_recoveries()
    assert b_res_box["r"].get("skipped_busy") is True
    # Simulate external/concurrent writer resolving both records on disk BEFORE Thread A finishes & merges!
    with services._overwrite_recovery_lock:
        disk_recs = services._load_overwrite_recovery_records_locked(str(rec_path))
        for dr in disk_recs:
            dr["status"] = "resolved"
            dr["resolution"] = "backup_restored"
            dr["resolved_at"] = 1700000999
        services._save_overwrite_recovery_records_locked(str(rec_path), disk_recs)
    resume_a.set()
    t_a.join(timeout=5.0)
    assert not t_a.is_alive()
    assert a_res_box["r"]["recovery_persisted"] is True
    final_disk = json.loads(rec_path.read_text(encoding="utf-8"))["records"]
    assert all(r["status"] == "resolved" for r in final_disk), f"Stale ceiling renumber regressed resolved state: {final_disk}"
    assert all(1 <= int(r["check_seq"]) <= 10 for r in final_disk)

    # 5. R11 P1-05: Duplicate `recovery_id` in journal MUST fail closed with corrupt=True & 0 writes!
    dup_raw = json.dumps([
        {
            "recovery_id": "r00",
            "created_at": 1700000001,
            "check_seq": max_seq,
            "target_cid": "61",
            "file_name": "a.bin",
            "old_file_id": "8801",
            "backup_file_name": ".__tg115_bak_a.bin",
            "status": "pending",
        },
        {
            "recovery_id": "r00",
            "created_at": 1700000002,
            "check_seq": max_seq,
            "account_fingerprint": fp_78b,
            "account_token_version": ver_78b,
            "target_cid": "50",
            "file_name": "b.bin",
            "old_file_id": "8802",
            "backup_file_name": ".__tg115_bak_b.bin",
            "status": "pending",
        },
    ])
    rec_path.write_text(dup_raw, encoding="utf-8")
    r_dup = services.reconcile_pending_overwrite_recoveries()
    assert r_dup["ok"] is False and r_dup.get("corrupt") is True and r_dup["resolved"] == 0
    assert rec_path.read_text(encoding="utf-8") == dup_raw

    # 6. R12 P1-05: Duplicate JSON keys (`"records"` twice in same JSON object, normal & ceiling seq) MUST fail closed!
    for seq_val in (1, max_seq):
        dup_key_raw = (
            '{"version": 1, '
            f'"records": [{{"recovery_id": "r00", "created_at": 1700000001, "check_seq": {seq_val}, "target_cid": "61", "file_name": "a.bin", "old_file_id": "8801", "backup_file_name": ".__tg115_bak_a.bin", "status": "pending"}}], '
            f'"records": [{{"recovery_id": "r00", "created_at": 1700000002, "check_seq": {seq_val}, "account_fingerprint": "{fp_78b}", "account_token_version": {ver_78b}, "target_cid": "50", "file_name": "b.bin", "old_file_id": "8802", "backup_file_name": ".__tg115_bak_b.bin", "status": "pending"}}]'
            '}'
        )
        rec_path.write_text(dup_key_raw, encoding="utf-8")
        r_dup_k = services.reconcile_pending_overwrite_recoveries()
        assert r_dup_k["ok"] is False and r_dup_k.get("corrupt") is True and r_dup_k["resolved"] == 0
        assert rec_path.read_text(encoding="utf-8") == dup_key_raw


def test_79_r7_p1_07_r4_p1_01_single_page_bad_tasks_and_tg_end_of_render_switch(isolated_env):
    """R7 P1-07 + R4-P1-01: single-page null/task_id=0 tasks never throw AttributeError or leak to TG/Web; TG end-of-render & pre-send account switch never outputs Account A task names."""
    from app.core.open_115 import OpenAPI_115
    from app.handlers import menu_handler, menu_state, menu_views
    from app.web import services

    # 1. Single-page null & task_id=0 tasks in BOTH TG and Web (NO AttributeError, NO leaked items!)
    for bad_tasks in (
        [None],
        [{"task_id": 0, "info_hash": "ih_zero_id", "name": "LeakedBadZero", "status": 2, "percentDone": 100}],
        [{"task_id": "8", "info_hash": "-1", "name": "LeakedBadHash", "status": 2, "percentDone": 100}],
        [{"task_id": "8", "info_hash": ["bad"], "name": "LeakedListHash", "status": 2, "percentDone": 100}],
    ):
        cli_bad = MagicMock()
        cli_bad.token_version = 1
        cli_bad.refresh_token = "rt_p107"
        cli_bad.access_token = "at_p107"
        cli_bad.get_offline_tasks_by_page.return_value = {
            "count": 1,
            "page_count": 1,
            "tasks": bad_tasks,
        }
        init.openapi_115 = cli_bad
        services.invalidate_cloud_tasks_cache()
        menu_handler.reset_panel_states()

        # TG single page + view
        tg_tasks, _, _ = menu_views._fetch_cloud_tasks_page(page=1)
        assert tg_tasks is None
        tg_txt, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
        assert "LeakedBad" not in tg_txt
        assert "LeakedList" not in tg_txt

        # Web single page
        web_res = services.get_cloud_tasks_payload(page=1, force=True)
        assert web_res["ok"] is False
        assert web_res["tasks"] == []

    # 2. TG end-of-render switch RIGHT BEFORE _store_cloud_cache_entries runs -> MUST NOT output Account A task name!
    menu_handler.reset_panel_states()
    real_c = OpenAPI_115.create_empty()
    va, ea = real_c.begin_oauth_session()
    real_c.commit_oauth_tokens(va, "at_tg_rend_A", "rt_tg_rend_A", cancel_event=ea, persist=False)
    real_c.get_offline_tasks_by_page = MagicMock(return_value={
        "count": 1,
        "page_count": 1,
        "tasks": [{"info_hash": "ih_secret_A_99", "task_id": "8", "name": "SECRET_ACCT_A_ONLY.mkv", "status": 2, "percentDone": 100}],
    })
    init.openapi_115 = real_c

    orig_store = menu_state._store_cloud_cache_entries

    def _switch_right_before_store(*args, **kwargs):
        vb, eb = real_c.begin_oauth_session()
        real_c.commit_oauth_tokens(vb, "at_tg_rend_B", "rt_tg_rend_B", cancel_event=eb, persist=False)
        return orig_store(*args, **kwargs)

    with patch.object(menu_views, "_store_cloud_cache_entries", side_effect=_switch_right_before_store), \
         patch.object(menu_handler, "_store_cloud_cache_entries", side_effect=_switch_right_before_store):
        txt_end_sw, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
    assert "SECRET_ACCT_A_ONLY.mkv" not in txt_end_sw
    assert "切换" in txt_end_sw
    assert len(menu_handler.get_chat_panel_state(100)["cloud_cache"]) == 0

    # 3. TG pre-send switch RIGHT AFTER build_cloud_tasks_view returns inside panel:cloud_edit callback -> edited message MUST NOT contain Account A task name!
    menu_handler.reset_panel_states()
    init.bot_config["allowed_user"] = [42]
    real_c2 = OpenAPI_115.create_empty()
    v1, e1 = real_c2.begin_oauth_session()
    real_c2.commit_oauth_tokens(v1, "at_presend_A", "rt_presend_A", cancel_event=e1, persist=False)
    real_c2.get_offline_tasks_by_page = MagicMock(return_value={
        "count": 1,
        "page_count": 1,
        "tasks": [{"info_hash": "ih_presend_A", "task_id": "8", "name": "SECRET_PRESEND_A.mkv", "status": 2, "percentDone": 100}],
    })
    init.openapi_115 = real_c2

    orig_build = menu_views.build_cloud_tasks_view

    def _build_then_switch(chat_id, page=1):
        res = orig_build(chat_id, page)
        v2, e2 = real_c2.begin_oauth_session()
        real_c2.commit_oauth_tokens(v2, "at_presend_B", "rt_presend_B", cancel_event=e2, persist=False)
        return res

    q_edit = MagicMock()
    q_edit.data = "panel:cloud_edit:1"
    q_edit.answer = AsyncMock()
    q_edit.edit_message_text = AsyncMock()
    q_edit.message = MagicMock(chat_id=100, message_id=300)
    bot = MagicMock(set_message_reaction=AsyncMock(return_value=True))
    with patch.object(menu_handler, "build_cloud_tasks_view", side_effect=_build_then_switch):
        asyncio.run(
            menu_handler.handle_panel_callback(
                MagicMock(callback_query=q_edit, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
                MagicMock(bot=bot),
            )
        )
    sent_text = q_edit.edit_message_text.await_args.kwargs["text"]
    assert "SECRET_PRESEND_A.mkv" not in sent_text
    assert "切换" in sent_text

    # 4. R8 P1-07: Upstream get_offline_tasks_by_page returning explicit error flags (ok=False, state=False, errno!=0, error!=empty) ->
    #    Web returns ok=False & tasks=[] without caching; TG renders explicit failure prompt (NEVER empty list or leaked items or cached!)
    for err_page in (
        {"ok": False, "error": "upstream_down", "tasks": [], "count": 0, "page_count": 1},
        {"state": False, "message": "upstream_state_err", "tasks": [], "count": 0, "page_count": 1},
        {"errno": 10001, "error": "upstream_errno", "tasks": [{"info_hash": "ih_leak_err", "task_id": "8", "name": "LeakedErrItem", "status": 2, "percentDone": 100}], "count": 1, "page_count": 1},
        {"error": "gateway_timeout", "tasks": [], "count": 0, "page_count": 1},
    ):
        cli_err = MagicMock()
        cli_err.token_version = 1
        cli_err.refresh_token = "rt_err_p107"
        cli_err.access_token = "at_err_p107"
        cli_err.get_offline_tasks_by_page.return_value = err_page
        init.openapi_115 = cli_err
        services.invalidate_cloud_tasks_cache()
        menu_handler.reset_panel_states()

        web_err = services.get_cloud_tasks_payload(page=1, force=True)
        assert web_err["ok"] is False
        assert web_err["tasks"] == []
        assert web_err.get("error")
        assert len(services._cloud_page_cache) == 0

        tg_err_txt, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
        assert "LeakedErrItem" not in tg_err_txt
        assert "获取 115 云端离线任务失败" in tg_err_txt or "无法获取 115 云端离线任务" in tg_err_txt
        assert "当前页没有任何云端离线任务" not in tg_err_txt
        assert "云端总任务：" not in tg_err_txt
        assert len(menu_handler.get_chat_panel_state(100)["cloud_cache"]) == 0

    # 5. R11 P1-07 + R11-P2-02: Real OpenAPI_115.get_offline_tasks_by_page & get_offline_tasks & clear_failed_task & offline_download
    #    with `code=0` + `ok=False` / `ok=0` / `ok=0.0` / `state=0` / `state=0.0` / `err_code=1` / truthy `error` ->
    #    Web returns ok=False without caching; TG renders explicit failure (NEVER empty page); clear_failed_task issues 0 del_task!
    for raw_bad_resp in (
        {"code": 0, "ok": False, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "ok": 0, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "ok": 0.0, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "state": 0, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "state": 0.0, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "err_code": 1, "data": {"count": 0, "page_count": 1, "tasks": []}},
        {"code": 0, "error": "upstream_internal_error", "data": {"count": 0, "page_count": 1, "tasks": []}},
    ):
        real_err_c = OpenAPI_115.create_empty()
        real_err_c.set_tokens("at_p107_raw", "rt_p107_raw", persist=False)
        real_err_c._make_api_request = MagicMock(return_value=raw_bad_resp)
        init.openapi_115 = real_err_c
        services.invalidate_cloud_tasks_cache()
        menu_handler.reset_panel_states()

        w_res = services.get_cloud_tasks_payload(page=1, force=True)
        assert w_res["ok"] is False
        assert w_res["tasks"] == []
        assert len(services._cloud_page_cache) == 0

        tg_txt_raw, _ = menu_views.build_cloud_tasks_view(chat_id=100, page=1)
        assert "获取 115 云端离线任务失败" in tg_txt_raw or "无法获取 115 云端离线任务" in tg_txt_raw
        assert "当前页没有任何云端离线任务" not in tg_txt_raw
        assert "云端总任务：" not in tg_txt_raw

        # Full-list get_offline_tasks + clear_failed_task MUST ALSO fail closed with 0 del_task!
        u_cf = "magnet:?xt=urn:btih:" + "9" * 40
        bad_full_resp = copy.deepcopy(raw_bad_resp)
        bad_full_resp["data"] = {
            "count": 1,
            "page_count": 1,
            "tasks": [{"url": u_cf, "info_hash": "ih_cf_err", "task_id": "8", "status": 2, "percentDone": 100, "wp_path_id": "10"}],
        }
        del_cf_calls = []

        def _cf_api(method, url, params=None, data=None, headers=None, _bf=bad_full_resp, **kw):
            if "/open/offline/del_task" in url:
                del_cf_calls.append(data or params)
                return {"state": True, "code": 0}
            return _bf

        real_err_c._make_api_request = MagicMock(side_effect=_cf_api)
        assert real_err_c.get_offline_tasks() is None
        real_err_c.clear_failed_task(u_cf, expected_wp_path_id="10", owned_by_current_submit=True)
        assert del_cf_calls == []

    # R11/R12 P1-07 + R12-P1-03 + R11-P2-02:
    # (a) Item-level error (`ok=False, err_code=1`), `info_hash` vs `hash` conflict, and `truncated=True` fail closed!
    u_cf9 = "magnet:?xt=urn:btih:" + "9" * 40
    ih_cf9 = "9" * 40
    for poisoned_page_resp in (
        {"code": 0, "state": True, "data": {"count": 1, "page_count": 1, "tasks": [{"url": u_cf9, "info_hash": ih_cf9, "task_id": "8", "status": 2, "percentDone": 100, "wp_path_id": "10", "ok": False, "err_code": 1}]}},
        {"code": 0, "state": True, "data": {"count": 1, "page_count": 1, "tasks": [{"url": u_cf9, "info_hash": ih_cf9, "hash": "7" * 40, "task_id": "8", "status": 2, "percentDone": 100, "wp_path_id": "10"}]}},
        {"code": 0, "state": True, "data": {"count": 1, "page_count": 1, "truncated": True, "tasks": [{"url": u_cf9, "info_hash": ih_cf9, "task_id": "8", "status": 2, "percentDone": 100, "wp_path_id": "10"}]}},
    ):
        c_p12 = OpenAPI_115.create_empty()
        c_p12.set_tokens("at_p12_item", "rt_p12_item", persist=False)
        del_p12 = []

        def _api_p12(method, url, params=None, data=None, headers=None, _pr=poisoned_page_resp, **kw):
            if "/open/offline/del_task" in url:
                del_p12.append(data or params)
                return {"state": True, "code": 0}
            return _pr

        c_p12._make_api_request = MagicMock(side_effect=_api_p12)
        init.openapi_115 = c_p12
        services.invalidate_cloud_tasks_cache()
        menu_handler.reset_panel_states()
        assert services.get_cloud_tasks_payload(page=1, force=True)["ok"] is False
        assert len(services._cloud_page_cache) == 0
        assert c_p12.get_offline_tasks() is None
        c_p12.clear_failed_task(u_cf9, expected_wp_path_id="10", owned_by_current_submit=True)
        assert del_p12 == []

    # (b) R12-P1-03: 2-thread probe — `clear_failed_task` queries under Account A, pauses, main switches to Account B -> 0 Bearer B del_task!
    c_cf_sw = OpenAPI_115.create_empty()
    va_cf, ea_cf = c_cf_sw.begin_oauth_session()
    c_cf_sw.commit_oauth_tokens(va_cf, "at_cf_A", "rt_cf_A", cancel_event=ea_cf, persist=False)
    cf_queried = threading.Event()
    cf_resume = threading.Event()
    cf_del_auths = []

    def _api_cf_sw(method, url, params=None, data=None, headers=None, **kw):
        auth_h = (headers or {}).get("Authorization", "")
        if "/open/offline/get_task_list" in url:
            cf_queried.set()
            assert cf_resume.wait(timeout=5.0)
            return {"code": 0, "state": True, "data": {"count": 1, "page_count": 1, "tasks": [{"url": u_cf9, "info_hash": ih_cf9, "task_id": "8", "status": 2, "percentDone": 100, "wp_path_id": "10"}]}}
        if "/open/offline/del_task" in url:
            cf_del_auths.append(auth_h)
            return {"state": True, "code": 0}
        return {"code": 0, "state": True, "data": {}}

    c_cf_sw._make_api_request = MagicMock(side_effect=_api_cf_sw)
    t_cf = threading.Thread(
        target=lambda: c_cf_sw.clear_failed_task(u_cf9, expected_wp_path_id="10", owned_by_current_submit=True)
    )
    t_cf.start()
    assert cf_queried.wait(timeout=5.0)
    vb_cf, eb_cf = c_cf_sw.begin_oauth_session()
    c_cf_sw.commit_oauth_tokens(vb_cf, "at_cf_B", "rt_cf_B", cancel_event=eb_cf, persist=False)
    cf_resume.set()
    t_cf.join(timeout=5.0)
    assert not t_cf.is_alive()
    assert cf_del_auths == [], f"Cross-account del_task fired in clear_failed_task: {cf_del_auths}"

    # (c) R11-P2-02: Legacy offline_download() rejects outer AND child/container failures!
    leg_c = OpenAPI_115.create_empty()
    leg_c.set_tokens("at_leg", "rt_leg", persist=False)
    leg_c.get_file_info = MagicMock(return_value={"file_id": "10"})
    init.bot_config["default_save_path"] = "/dl"
    for bad_leg in (
        {"state": True, "ok": False, "code": 0},
        {"state": True, "error": True, "code": 0},
        {"state": True, "errno": 1, "code": 0},
        {"state": True, "code": 0, "data": [{"state": False}]},
        {"state": True, "code": 0, "data": {"ok": False, "tasks": [{"state": True, "code": 0, "url": u_cf9, "info_hash": ih_cf9}]}},
    ):
        leg_c._make_api_request = MagicMock(return_value=bad_leg)
        assert leg_c.offline_download(u_cf9) is None


def test_80_r8_p1_10_strict_string_credentials_rejected_on_config_put_settings_patch_and_import(isolated_env):
    """R8 P1-10: PUT /api/v1/config, PATCH /api/v1/settings, and import_config_yaml strictly require type(v) is str for all credential fields (rejecting bool/list/dict with HTTP 400 and 0 persistence!)."""
    from app.core import config_store

    client, _api_key, _mcp_tok, headers = _bootstrap_web_client(isolated_env)
    before_cfg = config_store.load_config_from_disk()
    token_file = Path(init.TOKEN_FILE)
    before_tok_exists = token_file.exists()

    # 1. Real FastAPI PUT /api/v1/config with non-string credentials MUST return HTTP 400 and NEVER persist or stringify!
    bad_payloads = [
        {"access_token": True},
        {"refresh_token": ["x"]},
        {"access_token": True, "refresh_token": ["x"]},
        {"bot_token": False},
        {"tg_api_hash": {"k": "v"}},
        {"115_app_id": True},
        {"api_key": ["emby_bad"]},
        {"web": {"api_key": ["k"]}},
        {"web": {"username": True}},
        {"web": {"password": ["p"]}},
        {"mcp": {"token": True}},
        {"mcp": {"token": ["tok"]}},
    ]
    for patch_fields in bad_payloads:
        payload = copy.deepcopy(before_cfg)
        for k, v in patch_fields.items():
            if isinstance(v, dict) and isinstance(payload.get(k), dict):
                payload[k].update(v)
            else:
                payload[k] = v
        resp = client.put("/api/v1/config", json=payload, headers=headers)
        assert resp.status_code == 400, f"Expected HTTP 400 for {patch_fields}, got {resp.status_code}: {resp.text}"

    # Verify disk config.yaml & TOKEN_FILE were NOT polluted with stringified 'True'/'False'/"['x']"
    raw_yaml_after = Path(init.CONFIG_FILE).read_text(encoding="utf-8")
    assert "'True'" not in raw_yaml_after
    assert "\"True\"" not in raw_yaml_after
    assert "['x']" not in raw_yaml_after
    after_cfg = config_store.load_config_from_disk()
    assert after_cfg.get("access_token") == before_cfg.get("access_token")
    assert after_cfg.get("refresh_token") == before_cfg.get("refresh_token")
    assert token_file.exists() == before_tok_exists

    # 2. Real FastAPI PATCH /api/v1/settings MUST reject unknown credential fields (bool/list) & wrong scalar types with HTTP 422 and ZERO persistence!
    before_save_path = config_store.load_config_from_disk().get("default_save_path")
    for bad_patch in (
        {"access_token": True, "default_save_path": "/should_never_write"},
        {"refresh_token": ["x"], "default_save_path": "/should_never_write"},
        {"api_key": ["k"], "default_save_path": "/should_never_write"},
        {"retry_max_wait_hours": True},
        {"default_save_path": True},
    ):
        p_resp = client.patch("/api/v1/settings", json=bad_patch, headers=headers)
        assert p_resp.status_code == 422, f"Expected HTTP 422 for PATCH {bad_patch}, got {p_resp.status_code}: {p_resp.text}"
    assert config_store.load_config_from_disk().get("default_save_path") == before_save_path

    # 3. Direct YAML non-string credentials in app/web/auth.py & app/web/config.py MUST NEVER stringify bool/list to 'True'/"['k']"!
    from app.web import auth as web_auth, config as web_cfg_mod
    saved_bot_cfg = copy.deepcopy(init.bot_config)
    try:
        init.bot_config["web"] = {
            **dict(init.bot_config.get("web") or {}),
            "username": True,
            "password": ["bad_pwd"],
            "api_key": True,
            "session_secret": ["bad_sec"],
        }
        init.bot_config["mcp"] = {**dict(init.bot_config.get("mcp") or {}), "token": True}
        wc = web_cfg_mod.get_web_config()
        assert wc["username"] == "admin" and wc["password"] == "" and wc["api_key"] == ""
        mc = web_cfg_mod.get_mcp_config()
        assert mc["token"] == ""
        assert web_auth._strict_str_field(True) == ""
        assert web_auth._strict_str_field(["k"]) == ""
        assert web_auth._get_or_create_session_secret() != "['bad_sec']"
        assert web_auth.get_api_key() != "True"
    finally:
        init.bot_config = saved_bot_cfg

    # 4. R10 P1-10: Legacy malformed YAML (`web.api_key: true`, `web.session_secret: ["bad"]`, `mcp.token: true`)
    #    passing through `complete_setup_payload` AND real FastAPI `POST /api/v1/config/import` MUST NEVER stringify to 'True' / "['bad']"!
    from app.web import services as web_svc
    saved_cfg_for_init = copy.deepcopy(init.bot_config)
    try:
        # 4a. Fresh setup with legacy malformed `web.api_key: true` & `mcp.token: true` in init.bot_config
        init.bot_config["web"] = {"initialized": False, "api_key": True}
        init.bot_config["mcp"] = {"token": True}
        with patch("app.core.config_store.is_system_initialized", return_value=False), \
             patch("app.core.config_store.is_config_in_active_data_dir", return_value=False):
            init_res = web_svc.complete_initial_setup_payload(username="admin", password="StrongPassword123!")
        assert init_res["api_key"] != "True" and init_res["api_key"].startswith("t115_")
        assert init.bot_config["web"]["api_key"] != "True"
        assert init.bot_config["mcp"]["token"] != "True" and init.bot_config["mcp"]["token"].startswith("t115_mcp_")
    finally:
        init.bot_config = saved_cfg_for_init

    # 4b. Real FastAPI POST /api/v1/config/import when RAW disk YAML has malformed non-string session_secret & mcp.token
    corrupted_cur = config_store.load_config_from_disk()
    corrupted_cur.setdefault("web", {})["session_secret"] = ["bad_secret_list"]
    corrupted_cur.setdefault("mcp", {})["token"] = True
    Path(init.CONFIG_FILE).write_text(yaml.safe_dump(corrupted_cur, allow_unicode=True), encoding="utf-8")
    init.bot_config = copy.deepcopy(corrupted_cur)
    minimal_yaml = b"config_version: 2\nlog_level: info\n"
    imp_resp = client.post(
        "/api/v1/config/import",
        files={"file": ("config.yaml", minimal_yaml, "application/x-yaml")},
        headers=headers,
    )
    assert imp_resp.status_code == 200, imp_resp.text
    after_imp_cfg = config_store.load_config_from_disk()
    assert after_imp_cfg.get("web", {}).get("session_secret") != "['bad_secret_list']"
    assert after_imp_cfg.get("mcp", {}).get("token") != "True"
    raw_after_imp = Path(init.CONFIG_FILE).read_text(encoding="utf-8")
    assert "['bad_secret_list']" not in raw_after_imp
    assert "token: 'True'" not in raw_after_imp and 'token: "True"' not in raw_after_imp

    # 5. Direct config_store.import_config_yaml also rejects non-string credentials with ValueError
    for bad_yaml in (
        "config_version: 2\nlog_level: info\naccess_token: true\n",
        "config_version: 2\nlog_level: info\nrefresh_token:\n  - x\n",
        "config_version: 2\nlog_level: info\nbot_token: false\n",
        "config_version: 2\nlog_level: info\nmcp:\n  token: true\n",
    ):
        with pytest.raises(ValueError):
            config_store.import_config_yaml(bad_yaml)


# 82. R13 edge-hardening regressions: offline aliases/conflicts/truncation, mkdir state/data errors,
#     overwrite Step 1 temp verification & Step 4 rollback post-scan, paths leaf/middle/ancestor/unsafe,
#     reconcile cur_target_fid & name alias, and MCP mask_sensitive zero-leak error messages
def test_82_r13_edge_hardening_offline_mkdir_overwrite_paths_and_privacy(isolated_env):
    from app.core.open_115 import OpenAPI_115
    from app.core import config_store as cs
    from app.web import services

    H = "6" * 40
    U = f"magnet:?xt=urn:btih:{H}"
    ok = {"state": True, "code": 0}
    item = {
        "url": U,
        "info_hash": H,
        "task_id": "8",
        "file_id": "37",
        "name": "junk.txt",
        "wp_path_id": "10",
        "status": 2,
        "percentDone": 100,
    }

    # 1. Offline task validation & pagination parity: cloud_task_id, fid, truncated item, bad_pc, short page, collision
    c = OpenAPI_115.create_empty()
    c.set_tokens("at_r13", "rt_r13", persist=False)
    for bad_page in (
        dict(ok, data={"page_count": 1, "count": 1, "tasks": [dict(item, cloud_task_id="9")]}),
        dict(ok, data={"page_count": 1, "count": 1, "tasks": [dict(item, fid="99")]}),
        dict(ok, data={"page_count": 1, "count": 1, "tasks": [dict(item, truncated=True)]}),
        dict(ok, data={"page_count": 0, "count": 1, "tasks": [item]}),
        dict(ok, data={"page_count": 1, "count": 2, "tasks": [item, dict(item, task_id="9", file_id="99", status=1, percentDone=25)]}),
    ):
        c._make_api_request = MagicMock(return_value=bad_page)
        assert c.get_offline_tasks_by_page(1)["ok"] is False
        assert c.get_offline_tasks() is None

    # Short page 2 with page_count=2, count=3 -> get_offline_tasks() MUST fail-closed (None)
    def _short_pages(method, url, params=None, **kw):
        pg = str((params or {}).get("page") or "1")
        if pg == "2":
            return dict(ok, data={"page_count": 2, "count": 3, "tasks": []})
        return dict(ok, data={"page_count": 2, "count": 3, "tasks": [item]})

    c._make_api_request = MagicMock(side_effect=_short_pages)
    assert c.get_offline_tasks() is None

    # Submit outcome edge cases: outer_tid, mid_tid, both_lists, wrong_wp, submit_trunc, and legacy offline_download 10008 state=False
    good = dict(ok, url=U, info_hash=H, task_id="8")
    for bad_sub in (
        dict(ok, url=U, task_id="9", data=[good]),
        dict(ok, data=dict(url=U, task_id="9", tasks=[good])),
        dict(ok, data=dict(tasks=[good], result=[dict(good, state=False)])),
        dict(ok, data=[dict(good, wp_path_id="99")]),
        dict(ok, truncated=True, data=[good]),
    ):
        def _sub_h(method, url, params=None, data=None, **kw):
            if url.endswith("/get_info"):
                return dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
            return bad_sub

        c._make_api_request = MagicMock(side_effect=_sub_h)
        det = c.offline_download_specify_path_batch_with_detail([U], "/dir")
        assert det["newly_created_urls"] == ()
        assert det["results"][0]["owned_by_current_submit"] is False

    # Legacy offline_download() rejects explicit_failed_duplicate (state=False, code=10008)
    init.bot_config["default_save_path"] = "/foo"
    c._make_api_request = MagicMock(
        side_effect=lambda m, u, **kw: (
            dict(ok, data={"file_id": "10"}) if u.endswith("/get_info") else dict(ok, data=[{"state": False, "code": 10008, "url": U}])
        )
    )
    assert c.offline_download(U) is None

    # 2. create_directory_with_status rejects code=0+state=False and code=0+data.ok=False
    for bad_mk in (
        {"code": 0, "state": False, "data": {"file_id": "10"}},
        {"code": 0, "state": True, "data": {"file_id": "10", "ok": False}},
    ):
        c._make_api_request = MagicMock(return_value=bad_mk)
        assert c.create_directory_with_status("5", "DedNew") == (False, False)

    # 3. Path validation rejects leaf, middle, ancestor_id, ancestor_name, unsafe_path, AND never echoes untrusted name under MCP mask_sensitive
    up = {"file_id": "50", "file_name": "uploads"}
    base = {"file_name": "target.bin", "file_id": "37", "parent_id": "50", "file_category": "1", "pick_code": "pc_secret"}
    for bad_info in (
        dict(base, paths=[up, {"file_id": "37", "file_name": "not_target.bin"}]),
        dict(base, paths=[up, {"file_id": "37", "file_name": "target.bin"}, {"file_id": "88", "file_name": "elsewhere"}]),
        dict(base, paths=[dict(up, cid="65")]),
        dict(base, paths=[dict(up, name="elsewhere")]),
        dict(base, path="/uploads/../target.bin"),
    ):
        with pytest.raises(ValueError):
            services._validate_path_lookup_metadata(bad_info, "/uploads/target.bin", require_full_item_meta=True)

    # Privacy error zero-leak check via MCP mask_sensitive=True
    wc, _key, tok, _headers = _bootstrap_web_client(isolated_env)
    cfg = cs.load_config_from_disk()
    cfg["mcp"].update(enabled=True, mode="full", allow_destructive=True, mask_sensitive=True, token=tok)
    cs.save_config_atomic(cfg)
    for secret_name in ("SECRET_RETURNED.bin", "SECRET_FILENAME_WITHOUT_EXT"):
        c._make_api_request = MagicMock(return_value=dict(ok, data=dict(base, file_name=secret_name)))
        init.openapi_115 = c
        r_mcp = wc.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "tg115_delete_cloud_files", "arguments": {"paths": ["/uploads/target.bin"], "dry_run": False}},
            },
            headers={"Authorization": f"Bearer {tok}"},
        ).json()
        assert "SECRET_" not in json.dumps(r_mcp, ensure_ascii=False)

    # 4. Overwrite wrongtemp (init returns unrelated file_id 38) & noop rollback (post-scan catches un-restored 37)
    def _run_ow_case(case: str):
        c_ow = OpenAPI_115.create_empty()
        c_ow.set_tokens("at_ow13", "rt_ow13", persist=False)
        tree = {"37": "target.bin", "38": "other.bin"}
        temp_n = {"v": ""}
        dels = []

        def _h(m, u, params=None, data=None, **kw):
            end = u.rsplit("/", 1)[1]
            if end == "get_info":
                return dict(ok, data={"file_id": "50", "file_name": "uploads", "file_category": "0", "parent_id": "0"})
            if end == "files":
                rows = [{"fn": v, "pid": "50", "fc": "1", "fid": k} for k, v in tree.items()]
                return dict(ok, count=len(rows), data=rows)
            if end == "init":
                temp_n["v"] = data["file_name"]
                tree["39"] = temp_n["v"]
                if case == "init_pid":
                    return dict(ok, data={"status": 2, "file_id": "39", "pid": "99", "file_name": "other.bin"})
                return dict(ok, data={"status": 2, "file_id": "38" if case == "wrongtemp" else "39"})
            if end == "update":
                fid = str(data["file_id"])
                nm = str(data["file_name"])
                is_rb = fid == "37" and nm == "target.bin"
                if case == "noop" and (fid == "39" or is_rb):
                    return dict(ok, data={"ok": False}) if fid == "39" else ok
                tree[fid] = nm
                return ok
            if end == "delete":
                dels.append(data)
                return ok
            return ok

        c_ow._make_api_request = MagicMock(side_effect=_h)
        init.openapi_115 = c_ow
        return services.upload_cloud_file_payload(
            file_name="target.bin", content_bytes=b"new", to_cid="50", overwrite=True, dry_run=False
        ), tree, dels

    r_wt, tree_wt, dels_wt = _run_ow_case("wrongtemp")
    assert r_wt["ok"] is False and r_wt["stage"] == "verify_temp_conflict" and tree_wt["37"] == "target.bin" and tree_wt["38"] == "other.bin" and dels_wt == []

    r_ip, tree_ip, dels_ip = _run_ow_case("init_pid")
    assert r_ip["ok"] is False and r_ip["stage"] == "upload_temp" and tree_ip["37"] == "target.bin" and dels_ip == []

    r_np, _tree_np, dels_np = _run_ow_case("noop")
    assert r_np["ok"] is False and r_np["rollback"]["restored"] is False and r_np["recovery_persisted"] is True and dels_np == []

    # 5. Reconcile handles dir target without NameError (needs_manual_check) and rejects name alias conflict
    c_rc = OpenAPI_115.create_empty()
    c_rc.set_tokens("at_rc13", "rt_rc13", persist=False)
    init.openapi_115 = c_rc
    _, fp_rc, ver_rc, _ = services._capture_active_115_account_snapshot()
    rec_p = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_p.parent.mkdir(parents=True, exist_ok=True)
    bk_rc = ".__tg115_bak_f.bin"
    rr_rc = {
        "recovery_id": "r13_dir",
        "created_at": 1700000000,
        "account_fingerprint": fp_rc,
        "account_token_version": ver_rc,
        "target_cid": "50",
        "file_name": "f.bin",
        "old_file_id": "36",
        "backup_file_name": bk_rc,
        "temp_file_id": "37",
        "status": "pending",
    }
    rec_p.write_text(json.dumps([rr_rc]), encoding="utf-8")
    c_rc._make_api_request = MagicMock(
        return_value=dict(
            ok,
            count=2,
            data=[
                {"fid": "37", "fn": "f.bin", "fc": "0", "pid": "50"},
                {"fid": "36", "fn": bk_rc, "fc": "1", "pid": "50"},
            ],
        )
    )
    res_rc_dir = services.reconcile_pending_overwrite_recoveries()
    assert res_rc_dir["resolved"] == 0
    assert res_rc_dir["results"][0]["outcome"] == "needs_manual_check"

    rec_p.write_text(json.dumps([rr_rc]), encoding="utf-8")
    c_rc._make_api_request = MagicMock(
        return_value=dict(ok, count=1, data=[{"fid": "36", "fn": bk_rc, "name": "ordinary.bin", "fc": "1", "pid": "50"}])
    )
    res_rc_wn = services.reconcile_pending_overwrite_recoveries()
    assert res_rc_wn["resolved"] == 0
    assert res_rc_wn["results"][0]["outcome"] == "scan_incomplete"

    # 6. create_dir_recursive + _resolve_target_dir_cid rejects id mismatch & ancestor name spoofing
    for mk_case in ("id", "ancestor"):
        c_mk = OpenAPI_115.create_empty()
        c_mk.set_tokens("at_mk13", "rt_mk13", persist=False)
        created_flag = {"v": False}
        up_calls = []

        def _mk_h(m, u, params=None, data=None, **kw):
            end = u.rsplit("/", 1)[1]
            if end == "get_info":
                p = (params or {}).get("path", "")
                if p == "/uploads":
                    return dict(
                        ok,
                        data={
                            "file_id": "51" if mk_case == "ancestor" else "50",
                            "file_name": "elsewhere" if mk_case == "ancestor" else "uploads",
                            "file_category": "0",
                            "parent_id": "0",
                        },
                    )
                if not created_flag["v"]:
                    return {"code": 20003, "state": False, "message": "not found"}
                return dict(
                    ok,
                    data={
                        "file_id": "62" if mk_case == "id" else "61",
                        "file_name": "dst",
                        "file_category": "0",
                        "parent_id": "51" if mk_case == "ancestor" else "50",
                    },
                )
            if end == "add":
                created_flag["v"] = True
                return dict(ok, data={"file_id": "61"})
            if end == "init":
                up_calls.append(data)
                return dict(ok, data={"status": 2, "file_id": "80"})
            return ok

        c_mk._make_api_request = MagicMock(side_effect=_mk_h)
        init.openapi_115 = c_mk
        with patch("time.sleep", return_value=None):
            with pytest.raises(ValueError):
                services.upload_cloud_file_payload(
                    file_name="x.txt", content_bytes=b"abc", to_path="/uploads/dst", create_dir=True, dry_run=False
                )
        assert up_calls == []


# 83. R13 Astra audit full 19-item regression suite (10 P0 + 9 P1)
def test_83_r13_full_10_p0_and_9_p1_regressions(isolated_env):
    import socket as _sock
    import conftest as _cf
    from app.core import batch_task_manager as btm, config_store as cs
    from app.core.open_115 import OpenAPI_115
    from app.core.open_115_auth import NonRetryableAPIError, _parse_api_code
    from app.core.open_115_offline import parse_offline_task_percent_strict, parse_offline_task_status
    from app.handlers import av_download_handler as av, download_batch as batch, menu_views
    from app.web import services

    btm.initialize_batch_task_tables()
    ok = {"state": True, "code": 0}
    H = "6" * 40
    H2 = "7" * 40
    U = f"magnet:?xt=urn:btih:{H}"
    U2 = f"magnet:?xt=urn:btih:{H2}"
    item = {
        "url": U,
        "info_hash": H,
        "task_id": "8",
        "file_id": "37",
        "name": "junk.txt",
        "wp_path_id": "10",
        "status": 2,
        "percentDone": 100,
    }

    # P0-01: Account switch A -> B during pre-submit snapshot MUST emit 0 `add_task_urls` on BOTH batch and AV!
    for mode in ("batch", "av"):
        c1 = OpenAPI_115.create_empty()
        va, ea = c1.begin_oauth_session()
        c1.commit_oauth_tokens(va, "at_p01_A", "rt_p01_A", cancel_event=ea, persist=False)
        init.openapi_115 = c1
        sub_calls = []

        def _h_p01(m, u, params=None, data=None, headers=None, _c=c1, _sc=sub_calls, **kw):
            if u.endswith("/get_quota_info"):
                return dict(ok, data={"count": 100, "used": 0})
            if u.endswith("/get_info"):
                p = str((params or {}).get("path") or "/shared")
                segs = [s for s in p.split("/") if s]
                return dict(ok, data={"file_id": "10", "file_name": segs[-1], "file_category": "0", "parent_id": "0" if len(segs) <= 1 else "5"})
            if u.endswith("/files"):
                return dict(ok, count=0, data=[])
            if u.endswith("/get_task_list"):
                vb, eb = _c.begin_oauth_session()
                _c.commit_oauth_tokens(vb, "at_p01_B", "rt_p01_B", cancel_event=eb, persist=False)
                return dict(ok, data={"page_count": 0, "count": 0, "tasks": []})
            if u.endswith("/add_task_urls"):
                _sc.append((headers or {}).get("Authorization", ""))
                return dict(ok, data=[dict(ok, url=U, info_hash=H, task_id="8")])
            return ok

        c1._make_api_request = MagicMock(side_effect=_h_p01)
        with patch("time.sleep", return_value=None), patch("app.utils.message_queue.add_task_to_queue", return_value=None):
            if mode == "batch":
                batch.download_tasks_batch([{"link": U, "name": "junk.txt"}], "/shared", 42, notify_tg=False, folder_strategy="none")
            else:
                av.download_task([{"magnet": U, "name": "RAW-1"}], "AV-1", "/av_dir", 42)
        assert sub_calls == [], f"{mode} leaked add_task_urls after A->B switch: {sub_calls}"

    # P0-02: Mid-layer wp_path_id=99, child data.ok=False, dual-list unidentifiable 10008 -> ZERO ownership!
    c2 = OpenAPI_115.create_empty()
    c2.set_tokens("at_p02", "rt_p02", persist=False)
    good = dict(ok, url=U, info_hash=H, task_id="8")
    for bad_sub in (
        dict(ok, data={"wp_path_id": "99", "tasks": [good]}),
        dict(ok, data=[dict(good, data={"ok": False})]),
        dict(ok, data={"tasks": [good], "result": [{"code": 10008}]}),
    ):
        c2._make_api_request = MagicMock(
            side_effect=lambda m, u, _bs=bad_sub, **kw: (
                dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
                if u.endswith("/get_info") else _bs
            )
        )
        det = c2.offline_download_specify_path_batch_with_detail([U], "/dir")
        assert det["newly_created_urls"] == () and det["results"][0]["owned_by_current_submit"] is False

    # P0-03: 10008 foreign-URL / foreign-hash fallback MUST NOT delete foreign task even when owned_info_hashes matches!
    c3 = OpenAPI_115.create_empty()
    c3.set_tokens("at_p03", "rt_p03", persist=False)
    del_p03 = []
    foreign_failed = {"url": U2, "info_hash": H2, "task_id": "9", "wp_path_id": "10", "status": -1, "percentDone": 0}

    def _h_p03(m, u, **kw):
        if u.endswith("/get_info"):
            return dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
        if u.endswith("/add_task_urls"):
            return {"state": False, "code": 10008, "message": "任务已存在", "data": [{"info_hash": H2, "url": U2}]}
        if u.endswith("/get_task_list"):
            return dict(ok, data={"page_count": 1, "count": 1, "tasks": [foreign_failed]})
        if u.endswith("/del_task"):
            del_p03.append(kw)
            return ok
        return ok

    c3._make_api_request = MagicMock(side_effect=_h_p03)
    with pytest.raises(NonRetryableAPIError):
        c3.offline_download_specify_path_batch_with_detail([U], "/dir", owned_info_hashes={H2})
    assert del_p03 == []

    # P0-04 + P1-03 + P1-04: Contradictory percentDone (100 vs 15), item data.ok=False, composite fid "37,99", fid->file_id, del/clear error flags
    c4 = OpenAPI_115.create_empty()
    c4.set_tokens("at_p04", "rt_p04", persist=False)
    for bad_list in (
        dict(ok, data={"page_count": 1, "count": 2, "tasks": [item, dict(item, percentDone=15)]}),
        dict(ok, data={"page_count": 1, "count": 1, "tasks": [dict(item, data={"ok": False})]}),
        dict(ok, data={"page_count": 1, "count": 1, "tasks": [dict(item, file_id="37,99")]}),
    ):
        c4._make_api_request = MagicMock(return_value=bad_list)
        assert c4.get_offline_tasks_by_page(1)["ok"] is False
        assert c4.get_offline_tasks() is None

    # P1-03: fid-only task preserves normalized file_id
    fid_only = {k: v for k, v in item.items() if k != "file_id"}
    fid_only["fid"] = "37"
    c4._make_api_request = MagicMock(return_value=dict(ok, data={"page_count": 1, "count": 1, "tasks": [fid_only]}))
    full_t = c4.get_offline_tasks()
    assert full_t is not None and full_t[0]["file_id"] == "37"

    # P1-04: del_faild_offline_task & clear_cloud_task reject state=True with code/data.ok=False/truncated
    for bad_mut in (
        {"state": True, "code": 500},
        {"state": True, "code": 0, "data": {"ok": False}},
        {"state": True, "code": 0, "truncated": True},
    ):
        c4._make_api_request = MagicMock(return_value=bad_mut)
        assert c4.del_faild_offline_task(H) is None
        assert c4.clear_cloud_task(0) is None

    # P0-05 + P0-06 + P1-07: Truncated get_info & spoofed protected dir MUST block delete AND zero pick_code/filename leak!
    wc, _k, tok, _hdr = _bootstrap_web_client(isolated_env)
    cfg = cs.load_config_from_disk()
    cfg["mcp"].update(enabled=True, mode="full", allow_destructive=True, mask_sensitive=True, token=tok)
    cfg.update(default_save_path="/ProtectedVault", offline_path="", category_folder=[])
    cs.save_config_atomic(cfg)
    c5 = OpenAPI_115.create_empty()
    c5.set_tokens("at_p05", "rt_p05", persist=False)
    init.openapi_115 = c5

    # P0-05: outer partial=True / inner complete=False on target lookup -> 0 delete
    for trunc_resp in (
        dict(ok, partial=True, data={"file_id": "37", "file_name": "t.bin", "parent_id": "50", "file_category": "1"}),
        dict(ok, data={"file_id": "37", "file_name": "t.bin", "parent_id": "50", "file_category": "1", "complete": False}),
    ):
        dels_5 = []
        def _h_p05(m, u, params=None, _tr=trunc_resp, _d=dels_5, **kw):
            if u.endswith("/get_info"):
                if (params or {}).get("path") == "/ProtectedVault":
                    return dict(ok, data={"file_id": "900", "file_name": "ProtectedVault", "parent_id": "0", "file_category": "0"})
                return _tr
            if u.endswith("/delete"):
                _d.append(kw); return ok
            return ok
        c5._make_api_request = MagicMock(side_effect=_h_p05)
        r5 = wc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tg115_delete_cloud_files", "arguments": {"paths": ["/uploads/t.bin"], "dry_run": False}}}, headers={"Authorization": f"Bearer {tok}"}).json()
        assert r5["result"]["isError"] is True and dels_5 == []

    # P0-06 + P1-07: Spoofed protected dir lookup (wrong name/id OR ID conflict with secret pick_code) -> 0 delete + ZERO secret leak!
    for prot_resp in (
        dict(ok, data={"file_id": "999", "file_name": "FakeOther", "parent_id": "0", "file_category": "0"}),
        dict(ok, data={"file_id": "900", "fid": "999", "file_name": "SECRET_VAULT", "pick_code": "SECRET_PC_999", "parent_id": "0", "file_category": "0"}),
    ):
        dels_6 = []
        def _h_p06(m, u, params=None, _pr=prot_resp, _d=dels_6, **kw):
            if u.endswith("/get_info"):
                if (params or {}).get("path") == "/ProtectedVault":
                    return _pr
                return dict(ok, data={"file_id": "900", "file_name": "ProtectedVault", "parent_id": "0", "file_category": "0"})
            if u.endswith("/delete"):
                _d.append(kw); return ok
            return ok
        c5._make_api_request = MagicMock(side_effect=_h_p06)
        r6 = wc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tg115_delete_cloud_files", "arguments": {"file_ids": ["900"], "dry_run": False}}}, headers={"Authorization": f"Bearer {tok}"}).json()
        assert r6["result"]["isError"] is True and dels_6 == []
        assert "SECRET_VAULT" not in json.dumps(r6, ensure_ascii=False) and "SECRET_PC_999" not in json.dumps(r6, ensure_ascii=False)

    # P0-07: create_dir_recursive HTTP 500 does NOT trigger mkdir; parent_id drift (10->99) aborts; offline submit rejects file target!
    c7 = OpenAPI_115.create_empty()
    c7.set_tokens("at_p07", "rt_p07", persist=False)
    mk_calls = []
    c7._make_api_request = MagicMock(side_effect=lambda m, u, **kw: (mk_calls.append(u), ok)[1] if u.endswith("/add") else {"state": False, "code": 500, "message": "server err"})
    with pytest.raises(NonRetryableAPIError):
        c7.create_dir_recursive("/a/b")
    assert mk_calls == []

    # parent_id drift on re-query of /a/b (parent_id changes 10 -> 99)
    b_queries = {"n": 0}
    def _h_drift(m, u, params=None, **kw):
        if u.endswith("/get_info"):
            p = (params or {}).get("path", "")
            if p == "/a":
                return dict(ok, data={"file_id": "10", "file_name": "a", "parent_id": "0", "file_category": "0"})
            if p == "/a/b":
                b_queries["n"] += 1
                return dict(ok, data={"file_id": "20", "file_name": "b", "parent_id": "10" if b_queries["n"] == 1 else "99", "file_category": "0"})
            return {"code": 20003, "state": False, "message": "not found"}
        if u.endswith("/add"):
            mk_calls.append(u); return dict(ok, data={"file_id": "30"})
        return ok
    c7._make_api_request = MagicMock(side_effect=_h_drift)
    with pytest.raises(NonRetryableAPIError):
        c7.create_dir_recursive("/a/b/c")
    assert mk_calls == []

    # Offline submit rejects file target (file_category="1") and wrong-name dir
    for bad_dir in (
        {"file_id": "10", "file_name": "dl", "file_category": "1", "parent_id": "0"},
        {"file_id": "10", "file_name": "wrong", "file_category": "0", "parent_id": "0"},
    ):
        c7._make_api_request = MagicMock(return_value=dict(ok, data=bad_dir))
        with pytest.raises(NonRetryableAPIError):
            c7.offline_download_specify_path_batch_with_detail([U], "/dl")

    # P0-08: Concurrent create_dir_recursive_with_proof isolates request-local CID 61 even when shared attr is overwritten!
    c8 = OpenAPI_115.create_empty()
    c8.set_tokens("at_p08", "rt_p08", persist=False)
    init.openapi_115 = c8
    c8.create_dir_recursive_with_proof = MagicMock(
        side_effect=lambda p, **kw: (setattr(c8, "_last_created_recursive_dir_info", {"path": "/other", "cid": "999", "parent_cid": "0"}), {"path": p, "cid": "61", "parent_cid": "50", "existed": False})[1]
    )
    get_n8 = {"n": 0}
    def _g8(p, **kw):
        get_n8["n"] += 1
        if get_n8["n"] == 1:
            return None
        return {"file_id": "62", "file_name": "dst", "parent_id": "50", "file_category": "0"}
    c8.get_file_info = MagicMock(side_effect=_g8)
    with pytest.raises(ValueError):
        services._resolve_target_dir_cid(to_path="/uploads/dst", create_dir=True, dry_run=False)

    # P0-09 + P1-06 + P1-07: Rollback pre-check blocks rename when target slot occupied; Step 5a no-op persists recovery & leaks 0 pick_code!
    c9 = OpenAPI_115.create_empty()
    c9.set_tokens("at_p09", "rt_p09", persist=False)
    init.openapi_115 = c9
    tree9 = {"37": "target.bin"}
    ren9 = []
    def _h_p09(m, u, params=None, data=None, **kw):
        end = u.rsplit("/", 1)[1]
        if end == "get_info":
            return dict(ok, data={"file_id": "50", "file_name": "uploads", "parent_id": "0", "file_category": "0"})
        if end == "init":
            tree9["38"] = data["file_name"]
            return dict(ok, data={"status": 2, "file_id": "38"})
        if end == "files":
            rows = [{"fid": k, "fn": v, "fc": "1", "pid": "50", "pc": "SECRET_PC_5A"} for k, v in tree9.items()]
            return dict(ok, count=len(rows), data=rows)
        if end == "update":
            fid, nm = str(data["file_id"]), str(data["file_name"])
            ren9.append((fid, nm))
            if fid == "37" and nm.startswith(".__tg115_bak_"):
                tree9["37"] = nm
                return ok
            if fid == "38" and nm == "target.bin":
                tree9["91"] = "target.bin"  # Another file occupied target slot!
                return dict(ok, data={"ok": False})
            return ok
        return ok
    c9._make_api_request = MagicMock(side_effect=_h_p09)
    r9 = services.upload_cloud_file_payload(file_name="target.bin", content_bytes=b"abc", to_cid="50", overwrite=True, dry_run=False)
    assert r9["ok"] is False and r9["rollback"]["attempted"] is False and r9["recovery_persisted"] is True
    assert not any(f == "37" and n == "target.bin" for f, n in ren9)

    # P1-06 + P1-07 Step 5a no-op rename_temp persists recovery record AND zero SECRET_PC_5A in MCP output
    tree5a = {"37": "target.bin"}
    def _h_5a(m, u, params=None, data=None, **kw):
        end = u.rsplit("/", 1)[1]
        if end == "get_info":
            return dict(ok, data={"file_id": "50", "file_name": "uploads", "parent_id": "0", "file_category": "0"})
        if end == "init":
            tree5a["38"] = data["file_name"]
            return dict(ok, data={"status": 2, "file_id": "38"})
        if end == "files":
            rows = [{"fid": k, "fn": v, "fc": "1", "pid": "50", "pc": "SECRET_PC_5A"} for k, v in tree5a.items()]
            return dict(ok, count=len(rows), data=rows)
        if end == "update":
            if str(data["file_id"]) == "37":
                tree5a["37"] = str(data["file_name"])
            return ok  # Step 3 rename 38->target.bin returns ok but is a remote no-op!
        return ok
    c9._make_api_request = MagicMock(side_effect=_h_5a)
    r5a_mcp = wc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tg115_upload_cloud_file", "arguments": {"file_name": "target.bin", "content_text": "abc", "to_cid": "50", "overwrite": True, "dry_run": False}}}, headers={"Authorization": f"Bearer {tok}"}).json()
    sc5a = r5a_mcp["result"]["structuredContent"]
    assert sc5a["ok"] is False and sc5a["recovery_persisted"] is True
    assert "SECRET_PC_5A" not in json.dumps(r5a_mcp, ensure_ascii=False)

    # P0-10 + P1-08 (non-UTF-8): Reconcile blocks ordinary backup name, dict file_name, needs_manual_review=True, and non-UTF-8 file!
    rec_path = Path(services.get_cloud_overwrite_recovery_file_path())
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_bytes(b"\xff\xfe\x00\x80invalid_utf8")
    r_utf8 = services.reconcile_pending_overwrite_recoveries()
    assert r_utf8["ok"] is False and r_utf8.get("corrupt") is True

    _, fp9, ver9, _ = services._capture_active_115_account_snapshot()
    ren_rec = []
    c9._make_api_request = MagicMock(side_effect=lambda m, u, **kw: (ren_rec.append(u), ok)[1] if u.endswith("/update") else dict(ok, count=1, data=[{"fid": "36", "fn": "important.mkv", "fc": "1", "pid": "50"}]))
    bad_recs = [
        {"recovery_id": "bad1", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": "important.mkv", "status": "pending"},
        {"recovery_id": "bad2", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": {"k": "v"}, "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending"},
        {"recovery_id": "bad3", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": True},
    ]
    rec_path.write_text(json.dumps(bad_recs), encoding="utf-8")
    r_bad_rec = services.reconcile_pending_overwrite_recoveries()
    assert r_bad_rec["resolved"] == 0 and ren_rec == []
    assert all(x["outcome"] == "needs_manual_review" for x in r_bad_rec["results"])

    # P1-01 + P1-02: Empty list (page_count=0, count=0, tasks=[]) works across Core, Web & TG; empty p1 with count>0 rejected; foreign URL doesn't early-stop!
    c10 = OpenAPI_115.create_empty()
    c10.set_tokens("at_p10", "rt_p10", persist=False)
    init.openapi_115 = c10
    c10._make_api_request = MagicMock(return_value=dict(ok, data={"page_count": 0, "count": 0, "tasks": []}))
    assert c10.get_offline_tasks() == []
    services.invalidate_cloud_tasks_cache()
    w_empty = services.get_cloud_tasks_payload(page=1, force=True)
    assert w_empty["ok"] is True and w_empty["tasks"] == []
    tg_tasks, tg_tot, tg_pc = menu_views._fetch_cloud_tasks_page(page=1)
    assert tg_tasks == [] and tg_tot == 0 and tg_pc == 1

    # Foreign URL with same info_hash MUST NOT early-stop get_offline_tasks_for_links_checked
    pg_calls = []
    def _h_foreign_pg(m, u, params=None, **kw):
        pg = str((params or {}).get("page") or "1")
        pg_calls.append(pg)
        if pg == "1":
            return dict(ok, data={"page_count": 2, "count": 2, "tasks": [dict(item, url="https://example.com/foreign")]})
        return dict(ok, data={"page_count": 2, "count": 2, "tasks": [dict(item, task_id="99", info_hash=H2, url=U2)]})
    c10._make_api_request = MagicMock(side_effect=_h_foreign_pg)
    q_for = c10.get_offline_tasks_for_links_checked([U], use_cache=False)
    assert pg_calls == ["1", "2"] and q_for["complete"] is True

    # P1-05 + P2-02: _is_openapi_state_ok rejects nested partial & list-item truncation & depth>8;
    # instant upload uses real non-empty temp file & ACTUALLY invokes /open/upload/init before rejecting fc=" 0 " and deep errors!
    assert c10._is_openapi_state_ok({"state": True, "code": 0, "data": [{"fid": "1", "truncated": True}]}) is False
    assert c10._is_openapi_state_ok({"state": True, "code": 0, "data": {"data": {"partial": True}}}) is False
    assert c10._is_openapi_state_ok({"state": True, "code": 0, "incomplete": True}) is False
    assert c10._is_openapi_state_ok({"state": True, "code": 0, "data": {"result": [{"ok": False}]}}) is False
    real_tmp_up = isolated_env["tmp_dir"] / "instant_probe_real.txt"
    real_tmp_up.write_bytes(b"hello_r14")
    c10._make_api_request = MagicMock(return_value=dict(ok, data={"status": 2, "file_id": "88", "fc": " 0 "}))
    up_sp = c10.upload_file_to_cid(file_path=str(real_tmp_up), file_name="x.txt", to_cid="50", file_size=9, fileid="a" * 40)
    assert up_sp["ok"] is False and c10._make_api_request.call_count == 1
    deep_err = {"ok": False}
    for _ in range(9):
        deep_err = {"data": deep_err}
    c10._make_api_request = MagicMock(return_value=dict(ok, data=dict({"status": 2, "file_id": "88", "fc": "1"}, **deep_err)))
    up_deep = c10.upload_file_to_cid(file_path=str(real_tmp_up), file_name="x.txt", to_cid="50", file_size=9, fileid="a" * 40)
    assert up_deep["ok"] is False and c10._make_api_request.call_count == 1

    # P1-08: 5000-digit numeric strings do NOT raise ValueError (including get_file_info_strict!)
    big_num = "9" * 5000
    assert _parse_api_code(big_num) is None
    assert parse_offline_task_status(big_num) is None
    assert parse_offline_task_percent_strict(big_num) == (None, False)
    from app.core.open_115_files import FileInfoFetchError
    c10._make_api_request = MagicMock(return_value={"state": False, "code": big_num})
    with pytest.raises(FileInfoFetchError):
        c10.get_file_info_strict("/dir")

    # P1-09: conftest blocks DNS for "testserver" and UDP sendto to external IP
    before_v = len(_cf._NETWORK_VIOLATIONS)
    with pytest.raises(OSError):
        _sock.getaddrinfo("testserver", 80)
    udp = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
    try:
        with pytest.raises(OSError):
            udp.sendto(b"hi", ("203.0.113.1", 53))
    finally:
        udp.close()
    assert len(_cf._NETWORK_VIOLATIONS) == before_v + 2
    del _cf._NETWORK_VIOLATIONS[before_v:]

    # R14 variants locked in permanent regression:
    # - P0-02: child data={"ok": False, "tasks": []} and dual-list 2-URL ambiguous 10008 -> 0 ownership
    for u_list, pay in (
        ([U], [dict(good, data={"ok": False, "tasks": []})]),
        ([U, U2], {"tasks": [good], "result": [{"code": 10008}]}),
    ):
        c2._make_api_request = MagicMock(
            side_effect=lambda m, u, _p=pay, **kw: (
                dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
                if u.endswith("/get_info") else dict(ok, data=_p)
            )
        )
        d_r14 = c2.offline_download_specify_path_batch_with_detail(u_list, "/dir")
        assert d_r14["newly_created_urls"] == ()

    # - P0-03: 10008 foreign `link` alias + alias conflict on HTTP target -> 0 delete, 0 resubmit
    http_u = "https://example.com/r14target"
    no_url_failed = {k: v for k, v in foreign_failed.items() if k != "url"}
    for dup_item in ({"link": U2, "info_hash": H2}, {"url": http_u, "link": U2, "info_hash": H2}):
        del_r14_3 = []
        c3._make_api_request = MagicMock(
            side_effect=lambda m, u, _di=dup_item, _d=del_r14_3, **kw: (
                dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"}) if u.endswith("/get_info")
                else {"state": False, "code": 10008, "message": "dup", "data": [_di]} if u.endswith("/add_task_urls")
                else dict(ok, data={"page_count": 1, "count": 1, "tasks": [no_url_failed]}) if u.endswith("/get_task_list")
                else (_d.append(kw), ok)[1] if u.endswith("/del_task")
                else ok
            )
        )
        with pytest.raises(NonRetryableAPIError):
            c3.offline_download_specify_path_batch_with_detail([http_u], "/dir", owned_info_hashes={H2})
        assert del_r14_3 == []

    # - P0-04 + P1-01 + P1-03: Cross-page progress conflict (100 vs 15), links short final-page count, file_id="0"
    item_b = dict(item, url=U2, info_hash=H2, task_id="9", file_id="38")
    c4._make_api_request = MagicMock(
        side_effect=lambda m, u, params=None, **kw: (
            dict(ok, data={"page_count": 2, "count": 2, "tasks": [item]}) if str((params or {}).get("page") or "1") == "1"
            else dict(ok, data={"page_count": 2, "count": 2, "tasks": [dict(item, percentDone=15), item_b]})
        )
    )
    assert c4.get_offline_tasks() is None
    assert c4.get_offline_tasks_for_links_checked([U, U2], use_cache=False)["complete"] is False

    c4._make_api_request = MagicMock(
        side_effect=lambda m, u, params=None, **kw: (
            dict(ok, data={"page_count": 2, "count": 3, "tasks": [item]}) if str((params or {}).get("page") or "1") == "1"
            else dict(ok, data={"page_count": 2, "count": 3, "tasks": [item_b]})
        )
    )
    assert c4.get_offline_tasks_for_links_checked([U, U2], use_cache=False)["complete"] is False

    for bad_zero_fid in ({"file_id": "0"}, {"file_id": 0, "fid": "37"}):
        t_z = {k: v for k, v in item.items() if k != "file_id"}
        t_z.update(bad_zero_fid)
        c4._make_api_request = MagicMock(return_value=dict(ok, data={"page_count": 1, "count": 1, "tasks": [t_z]}))
        assert c4.get_offline_tasks() is None

    # - P0-09: Rollback timeout MUST NOT auto-retry blindly (<= 1 rollback attempt per pre-check)
    tree_rb_to = {"37": "target.bin"}
    rb_to_updates = []
    def _h_rb_to(m, u, params=None, data=None, **kw):
        end = u.rsplit("/", 1)[1]
        if end == "get_info":
            return dict(ok, data={"file_id": "50", "file_name": "uploads", "parent_id": "0", "file_category": "0"})
        if end == "init":
            tree_rb_to["38"] = data["file_name"]
            return dict(ok, data={"status": 2, "file_id": "38"})
        if end == "files":
            rows = [{"fid": k, "fn": v, "fc": "1", "pid": "50"} for k, v in tree_rb_to.items()]
            return dict(ok, count=len(rows), data=rows)
        if end == "update":
            f, n = str(data["file_id"]), str(data["file_name"])
            rb_to_updates.append((f, n))
            if f == "38":
                return dict(ok, data={"ok": False})
            if n == "target.bin":
                tree_rb_to["91"] = "target.bin"
                raise TimeoutError("simulated timeout")
            tree_rb_to[f] = n
            return ok
        return ok
    c9._make_api_request = MagicMock(side_effect=_h_rb_to)
    init.openapi_115 = c9
    r_rb_to = services.upload_cloud_file_payload(file_name="target.bin", content_bytes=b"abc", to_cid="50", overwrite=True, dry_run=False)
    assert r_rb_to["ok"] is False and r_rb_to["rollback"]["restored"] is False
    assert rb_to_updates.count(("37", "target.bin")) == 1
    assert list(tree_rb_to.values()).count("target.bin") == 1

    # - P0-10: needs_manual_review="true"/1 and status="cancelled"/{obj} -> 0 renames
    ren_rec2 = []
    c9._make_api_request = MagicMock(
        side_effect=lambda m, u, **kw: (ren_rec2.append(u), ok)[1] if u.endswith("/update") else dict(ok, count=1, data=[{"fid": "36", "fn": ".__tg115_bak_x", "fc": "1", "pid": "50"}])
    )
    rec_path.write_text(
        json.dumps([
            {"recovery_id": "r14_s1", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": "true"},
            {"recovery_id": "r14_s2", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": 1},
            {"recovery_id": "r14_s3", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "cancelled"},
            {"recovery_id": "r14_s4", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": {"a": "b"}},
        ]),
        encoding="utf-8",
    )
    r_r14_rec = services.reconcile_pending_overwrite_recoveries()
    assert r_r14_rec["resolved"] == 0 and ren_rec2 == []
    assert all(x["outcome"] == "needs_manual_review" for x in r_r14_rec["results"])

    # R15 variants locked in permanent regression:
    # - P0-02: nested-list, child-result-list, and mid-nested sibling container -> 0 ownership
    for pay_r15 in (
        [dict(good, data=[[{"ok": False}]])],
        [dict(good, result=[{"ok": False}])],
        {"tasks": [good], "data": {"ok": False}},
    ):
        c2._make_api_request = MagicMock(
            side_effect=lambda m, u, _p=pay_r15, **kw: (
                dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
                if u.endswith("/get_info") else dict(ok, data=_p)
            )
        )
        det_r15 = c2.offline_download_specify_path_batch_with_detail([U], "/dir")
        assert det_r15["results"][0]["owned_by_current_submit"] is False

    # - P0-03: top-hash-other-link, repeated-hash, conflict-split -> 0 deletes, 1 add
    for r15_dup in (
        {"state": False, "code": 10008, "info_hash": H2, "data": {"info_hash": H2, "link": U2}},
        {"state": False, "code": 10008, "data": [{"info_hash": H2}, {"info_hash": H2, "source": U2}]},
        {"state": False, "code": 10008, "link": U2, "data": {"info_hash": H2, "url": "https://example.com/target"}},
    ):
        assert c2._extract_duplicate_info_hashes(r15_dup) in ([], [(H2, U2)])

    # - P0-04 + P1-01: duplicate-single scans all pages & count-only single-dup fails closed
    c10._make_api_request = MagicMock(return_value=dict(ok, data={"count": 2, "tasks": [item, item]}))
    q_dup_cnt = c10.get_offline_tasks_for_links_checked([U], use_cache=False)
    assert q_dup_cnt["complete"] is False and q_dup_cnt["tasks"] == []

    # - P0-06 + P1-07: invalid-code, alias-12345, nf-with-alias-500, nf-with-id & 500-msg-truncated zero-leak
    for bad_info_resp in (
        {"state": False, "code": 20003, "not_found": True, "data": {"file_id": "900", "file_name": "Vault"}},
        {"state": False, "code": 20003, "errno": 500, "message": "file not found"},
        {"state": False, "errcode": 12345, "message": "file not found"},
        {"state": False, "code": "!", "message": "file not found"},
        {"state": False, "code": 500, "incomplete": True, "message": "failed SECRET_FN_R15 (SECRET_PC_R15)"},
    ):
        c10._make_api_request = MagicMock(return_value=bad_info_resp)
        with pytest.raises(FileInfoFetchError) as exc_i:
            c10.get_file_info_strict("/root/Vault")
        assert "SECRET_FN_R15" not in str(exc_i.value) and "SECRET_PC_R15" not in str(exc_i.value)

    # - P0-07 + P0-08: ancestor-pid/leaf-pid rejected; split/category/no-ancestor-cid blocked
    from app.core.open_115_files import _validate_explicit_path_and_paths_match
    assert _validate_explicit_path_and_paths_match(
        {"file_id": "20", "file_name": "b", "parent_id": "10", "paths": [{"file_id": "10", "file_name": "a", "parent_id": "99"}]},
        "/a/b",
    ) is not None
    assert _validate_explicit_path_and_paths_match(
        {"file_id": "20", "file_name": "b", "parent_id": "10", "paths": [{"file_id": "10", "file_name": "a"}, {"file_id": "20", "file_name": "b", "parent_id": "99"}]},
        "/a/b",
    ) is not None
    assert c10._extract_created_dir_cid_checked({"state": True, "code": 0, "cid": "63", "data": {"file_id": "61"}}) == ("", True)
    assert c10._extract_created_dir_cid_checked({"state": True, "code": 0, "data": {"file_id": "61", "category_id": "63"}}) == ("", True)

    # - P0-09 + P0-10 + P1-06: background reconcile single-attempt no-retry; needs_manual_review=0/0.0/None blocked; WAL write-failed aborts pre-Step-2
    ren_r15_nmr = []
    c9._make_api_request = MagicMock(
        side_effect=lambda m, u, **kw: (ren_r15_nmr.append(u), ok)[1] if u.endswith("/update") else dict(ok, count=1, data=[{"fid": "36", "fn": ".__tg115_bak_x", "fc": "1", "pid": "50"}])
    )
    rec_path.write_text(
        json.dumps([
            {"recovery_id": "r15_z1", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": 0},
            {"recovery_id": "r15_z2", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": 0.0},
            {"recovery_id": "r15_z3", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "dst.mkv", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending", "needs_manual_review": None},
        ]),
        encoding="utf-8",
    )
    r_r15_nmr = services.reconcile_pending_overwrite_recoveries()
    assert r_r15_nmr["resolved"] == 0 and ren_r15_nmr == []
    assert all(x["outcome"] == "needs_manual_review" for x in r_r15_nmr["results"])

    rec_path.write_text(
        json.dumps([
            {"recovery_id": "r15_to", "account_fingerprint": fp9, "account_token_version": ver9, "target_cid": "50", "file_name": "target.bin", "old_file_id": "36", "backup_file_name": ".__tg115_bak_x", "status": "pending"},
        ]),
        encoding="utf-8",
    )
    tree_r15_rec = {"36": ".__tg115_bak_x"}
    rec_upd_cnt = {"n": 0}
    def _h_r15_rec(m, u, data=None, **kw):
        if u.endswith("/update"):
            rec_upd_cnt["n"] += 1
            if rec_upd_cnt["n"] == 1:
                tree_r15_rec["91"] = "target.bin"
                raise TimeoutError("bg timeout")
            tree_r15_rec[str(data["file_id"])] = str(data["file_name"])
            return ok
        rows = [{"fid": k, "fn": v, "fc": "1", "pid": "50"} for k, v in tree_r15_rec.items()]
        return dict(ok, count=len(rows), data=rows)
    c9._make_api_request = MagicMock(side_effect=_h_r15_rec)
    init.openapi_115 = c9
    r_r15_to = services.reconcile_pending_overwrite_recoveries()
    assert rec_upd_cnt["n"] == 1 and list(tree_r15_rec.values()).count("target.bin") == 1 and r_r15_to["resolved"] == 0

    # R16 variants locked in permanent regression:
    # - P0-02: mixed list + non-list dict (`tasks=[G], result={ok:False}` and `result=[G], tasks={ok:False}`) -> 0 ownership
    for pay_r16 in (
        {"tasks": [good], "result": {"ok": False}},
        {"result": [good], "tasks": {"ok": False}},
    ):
        c2._make_api_request = MagicMock(
            side_effect=lambda m, u, _p=pay_r16, **kw: (
                dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
                if u.endswith("/get_info") else dict(ok, data=_p)
            )
        )
        assert c2.offline_download_specify_path_batch_with_detail([U], "/dir")["results"][0]["owned_by_current_submit"] is False

    # - P0-03: hashless descendant URL & order-independent success-before-duplicate
    for r16_dup in (
        {"state": False, "code": 10008, "info_hash": H2, "data": {"link": U2}},
        {"state": False, "code": 10008, "info_hash": H2, "data": {"tasks": [{"link": U2}]}},
        {"state": False, "code": 10008, "data": {"tasks": [{"info_hash": H2, "link": U2, "state": True}], "result": [{"info_hash": H2, "code": 10008}]}},
    ):
        assert c2._extract_duplicate_info_hashes(r16_dup) == [(H2, U2)]

    # - P0-06: nested list/dict resource ID, nested 500, nested exists=True, not_found=False all reject not_found
    for bad_nf_r16 in (
        {"state": False, "code": 20003, "message": "file not found", "data": [{"file_id": "81"}]},
        {"state": False, "code": 20003, "message": "file not found", "data": {"data": {"file_id": "81"}}},
        {"state": False, "code": 20003, "message": "file not found", "data": {"errno": 500}},
        {"state": False, "code": 20003, "message": "file not found", "data": {"exists": True}},
        {"state": False, "code": 20003, "message": "file not found", "not_found": False},
    ):
        c10._make_api_request = MagicMock(return_value=bad_nf_r16)
        with pytest.raises(FileInfoFetchError):
            c10.get_file_info_strict("/root/Vault")

    # - P0-07: missing ancestor ID + mismatched leaf pid rejected; matching leaf pid allowed
    assert _validate_explicit_path_and_paths_match(
        {"file_id": "81", "file_name": "q", "parent_id": "15", "paths": [{"file_name": "p"}, {"file_id": "81", "file_name": "q", "pid": "98"}]},
        "/p/q",
    ) is not None
    assert _validate_explicit_path_and_paths_match(
        {"file_id": "81", "file_name": "q", "parent_id": "15", "paths": [{"file_name": "p"}, {"file_id": "81", "file_name": "q", "pid": "15"}]},
        "/p/q",
    ) is None

    # R17 variant locked in permanent regression:
    # - P0-03: same `task_id` hashless sibling with conflicting URL (any order / tasks+result / ancestor) -> rejected!
    for r17_bad in (
        {"state": False, "code": 10008, "data": [{"task_id": "51", "info_hash": H2, "url": "https://example.com/a"}, {"task_id": "51", "url": "https://example.com/b"}]},
        {"state": False, "code": 10008, "data": [{"task_id": "51", "url": "https://example.com/b"}, {"task_id": "51", "info_hash": H2, "url": "https://example.com/a"}]},
        {"state": False, "code": 10008, "data": {"tasks": [{"task_id": "51", "info_hash": H2, "url": "https://example.com/a"}], "result": [{"task_id": "51", "link": U2}]}},
        {"state": False, "code": 10008, "url": "https://example.com/a", "data": [{"task_id": "51", "info_hash": H2}, {"task_id": "51", "link": U2}]},
    ):
        assert c2._extract_duplicate_info_hashes(r17_bad) == []
    assert c2._extract_duplicate_info_hashes(
        {"state": False, "code": 10008, "data": [{"task_id": "51", "info_hash": H2, "url": "https://example.com/a"}, {"task_id": "51", "url": "https://example.com/a"}]}
    ) == [(H2, "https://example.com/a")]

    # R18 variant: even when cloud row matches target directly by URL or magnet BTIH, a conflicted 10008 response MUST block deletion!
    for tgt_r18, cloud_r18 in (
        ("https://example.com/a", {"task_id": "51", "info_hash": H2, "url": "https://example.com/a", "wp_path_id": "10", "status": -1, "percentDone": 0}),
        (U2, {"task_id": "51", "info_hash": H2, "wp_path_id": "10", "status": -1, "percentDone": 0}),
    ):
        r18_calls = []
        dup_r18 = {"state": False, "code": 10008, "data": [{"task_id": "51", "url": tgt_r18, "info_hash": H2}, {"task_id": "51", "url": "https://example.com/b"}]}
        def _h_r18(m, u, _dup=dup_r18, _cl=cloud_r18, **kw):
            op = u.rsplit("/", 1)[-1]
            r18_calls.append(op)
            if op == "get_info":
                return dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
            if op == "add_task_urls":
                return _dup
            if op == "get_task_list":
                return dict(ok, data={"page_count": 1, "count": 1, "tasks": [_cl]})
            return ok
        c2._make_api_request = MagicMock(side_effect=_h_r18)
        with pytest.raises(NonRetryableAPIError):
            c2.offline_download_specify_path_batch_with_detail([tgt_r18], "/dir", owned_info_hashes={H2})
        assert r18_calls.count("del_task") == 0 and r18_calls.count("add_task_urls") == 1

    # R19 variants: same URL -> conflicting task_id/cloud_task_id/id aliases AND mixed-batch isolation (no resubmit of conflicted URL!)
    r19_active = {"url": U, "info_hash": H, "task_id": "95", "wp_path_id": "10", "status": 1, "percentDone": 15}
    r19_failed = {"url": "https://example.com/a", "info_hash": H2, "task_id": "73", "wp_path_id": "10", "status": -1, "percentDone": 0}
    for r19_items, r19_batch in (
        ([{"url": "https://example.com/a", "info_hash": H2, "task_id": 73}, {"url": "https://example.com/a", "cloud_task_id": 74}], False),
        ([{"url": "https://example.com/a", "cloud_task_id": 74}, {"url": "https://example.com/a", "info_hash": H2, "task_id": 73}], False),
        ([{"url": "https://example.com/a", "info_hash": H2, "task_id": 73, "id": 74}, {"url": U, "info_hash": H, "id": 95}], True),
    ):
        r19_calls = []
        def _h_r19(m, u, _its=r19_items, _b=r19_batch, **kw):
            op = u.rsplit("/", 1)[-1]
            r19_calls.append(op)
            if op == "get_info":
                return dict(ok, data={"file_id": "10", "file_name": "dir", "file_category": "0", "parent_id": "0"})
            if op == "add_task_urls":
                return {"state": False, "code": 10008, "data": _its}
            if op == "get_task_list":
                rows = [r19_failed, r19_active] if _b else [r19_failed]
                return dict(ok, data={"page_count": 1, "count": len(rows), "tasks": rows})
            return ok
        c2._make_api_request = MagicMock(side_effect=_h_r19)
        u_req = ["https://example.com/a", U] if r19_batch else ["https://example.com/a"]
        with pytest.raises(NonRetryableAPIError):
            c2.offline_download_specify_path_batch_with_detail(u_req, "/dir", owned_info_hashes={H2})
        assert r19_calls.count("del_task") == 0 and r19_calls.count("add_task_urls") == 1
        if r19_batch:
            assert c2.last_offline_submit_detail["by_url"][U]["status"] == "existing_active"
            assert c2.last_offline_submit_detail["by_url"]["https://example.com/a"]["status"] == "unknown"















