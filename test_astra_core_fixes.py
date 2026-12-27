# -*- coding: utf-8 -*-
"""
Astra 6.3 Domain-1 Core Infrastructure & Engine Fixes Verification Suite.

Covers all D1 P0 + P1 + key P2 items owned by Core/Backend:
- P0-01: get_sync_dir full pagination & SyncDirFetchError fail-closed
- P0-02 + P2-02: auto_clean / batch_auto_clean ownership & parent_cid guardrails, real delete counts
- P0-04: InvalidToken fixed code + zero plaintext secret leakage in logs & tracebacks
- P0-05: Web bootstrap password 0o600 file only, zero stderr/log plaintext
- P0-06: Null / invalid log_level cold-start fallback to INFO with warning
- P1-02 + P1-21: Monotonic token_version + _persist_pending prevents stale disk rollback
- P1-03: Rate-limit cooldown rechecked after lock/sleep right before HTTP send
- P1-04: Unified active status (0, 1) protection & mixed-batch 10008 safe handling
- P1-05: Incomplete/failed cloud lookup never marks dead, never increments retry, never resubmits
- P1-06 + P3-03: Re-query SQLite inside group lock + optimistic conditional updates
- P1-07: Orphaned pending recovery on startup & schedule (excluding active task_tracker groups)
- P1-08: update_group_target_path persists fallback parent path & used by retry
- P1-09: Legacy offline_task migration atomic single-connection transaction rollback
- P1-11 + P1-12 + P1-13 + P2-04 + P2-05 + P2-06: Cloud extract QR race, refresh error split,
  strict state/unzip_status parsing, standalone size limit, accurate 0600 storage copy
- P1-14 + P1-15 + P1-16 + P2-03: ZIP/XLSX EOCD preflight, sharedStrings index cache,
  case-sensitive URL dedup preservation, mixed multi-link line extraction
- P1-17 + P2-07: PTB concurrent_updates(False) & explicit tg_bot_manager.restart()
- P1-18: message_queue self-created Bot initialize() + shutdown() pool cleanup
- P1-19: MTProto shared client ref-counted retirement protects concurrent sibling download
- P1-20: MCP stdio bridge blocks cross-origin redirects & protects Authorization header
- P2-11: clear_cloud_task strict whitelist {0, 1, 2}
"""

import asyncio
import http.server
import importlib.util
import io
import json
import logging
import os
import socketserver
import stat
import sys
import tempfile
import threading
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
_APP_DIR = os.path.join(_ROOT_DIR, "app")
for _p in (_APP_DIR, _ROOT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import init
from app.core.open_115 import OpenAPI_115, NonRetryableAPIError, RateLimitAPIError, reset_rate_limit_cooldown
from app.core.open_115_files import SyncDirFetchError


class _CaptureLogger:
    def __init__(self):
        self.records = []
        self.logger = SimpleNamespace(level=logging.INFO)

    def debug(self, msg, *a, **kw):
        self.records.append(("DEBUG", str(msg)))

    def info(self, msg, *a, **kw):
        self.records.append(("INFO", str(msg)))

    def warn(self, msg, *a, **kw):
        self.records.append(("WARN", str(msg)))

    def warning(self, msg, *a, **kw):
        self.records.append(("WARN", str(msg)))

    def error(self, msg, *a, **kw):
        self.records.append(("ERROR", str(msg)))

    def cri(self, msg, *a, **kw):
        self.records.append(("CRITICAL", str(msg)))


def _make_clean_client() -> OpenAPI_115:
    client = OpenAPI_115.create_empty()
    client.access_token = "test_access_token_val"
    client.refresh_token = "test_refresh_token_val"
    client._rate_limit_interval = 0.0
    return client


# ── D1 P0-01: get_sync_dir pagination & SyncDirFetchError ────────────────────

def test_d1_p0_01_sync_dir_pagination_and_fail_closed():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()

        # 1. Directory metadata failure raises SyncDirFetchError (never returns [])
        client.get_file_info = MagicMock(return_value=None)
        with pytest.raises(SyncDirFetchError):
            client.get_sync_dir("/Movies")

        # 2. Multi-page (>1000 items) fetches ALL pages and preserves relative hierarchy
        page1 = [{"fid": str(10000 + i), "fn": f"v{i}.mp4", "pid": "200"} for i in range(1000)]
        page2 = [
            {"fid": "20000", "fn": "root_vid.mp4", "pid": "100"},
            {"fid": "20001", "fn": "deep.mp4", "pid": "300"},
        ]
        client.get_file_info = MagicMock(return_value={"file_id": "100", "file_name": "Movies"})
        client.get_file_list = MagicMock(side_effect=[
            {"count": 1002, "data": page1},
            {"count": 1002, "data": page2},
        ])
        meta_map = {
            "200": {"file_id": "200", "file_name": "Season1", "parent_id": "100"},
            "300": {"file_id": "300", "file_name": "Bonus", "parent_id": "200"},
        }
        client.get_file_info_by_id = MagicMock(side_effect=lambda cid: meta_map.get(str(cid)))

        res = client.get_sync_dir("/Movies")
        assert len(res) == 1002
        assert "Season1/v0.mp4" in res
        assert "root_vid.mp4" in res  # direct child does NOT duplicate root folder name
        assert "Season1/Bonus/deep.mp4" in res  # preserves nested relative path
        assert client.get_file_list.call_count == 2
        assert client.get_file_list.call_args_list[1].args[0]["offset"] == 1000

        # 3. Page 2 failure raises SyncDirFetchError (never returns partial page 1)
        client.get_file_list = MagicMock(side_effect=[{"count": 1002, "data": page1}, None])
        with pytest.raises(SyncDirFetchError):
            client.get_sync_dir("/Movies")

        # 4. Parent folder metadata failure raises SyncDirFetchError (never silently skips)
        client.get_file_list = MagicMock(return_value={
            "count": 2,
            "data": [
                {"fid": "1001", "fn": "ok.mp4", "pid": "200"},
                {"fid": "1002", "fn": "broken.mp4", "pid": "999"},
            ],
        })
        with pytest.raises(SyncDirFetchError):
            client.get_sync_dir("/Movies")
    finally:
        init.logger = old_logger


# ── D1 P0-02 + P2-02: auto_clean ownership & parent_cid guardrails ──────────

def test_d1_p0_02_auto_clean_ownership_and_parent_guard():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "10M"}}
    try:
        client = _make_clean_client()
        client.get_file_info = MagicMock(return_value={"file_id": "10", "parent_id": "1"})
        client._batch_delete_files = MagicMock(return_value={"deleted_ids": [], "failed_ids": [], "deleted_count": 0, "failed_count": 0})

        # 1. Shared/existing folder WITHOUT verified_new_file_ids -> MUST skip cleanup (never delete by name)
        client.get_file_list = MagicMock()
        client.batch_auto_clean("/dl/Shared", ["ExistingMovie"], is_dedicated_folder=False, expected_dir_cid="10")
        client.get_file_list.assert_not_called()
        client._batch_delete_files.assert_not_called()

        # 2. Mismatched expected_dir_cid -> MUST skip cleanup
        client.batch_auto_clean(
            "/dl/Shared",
            ["ExistingMovie"],
            is_dedicated_folder=False,
            expected_dir_cid="999",
            verified_new_file_ids={"501"},
        )
        client.get_file_list.assert_not_called()
        client._batch_delete_files.assert_not_called()

        # 3. Existing same-name folder with old + new files -> ONLY deletes verified_new_file_ids, preserves old!
        def _fake_list(params):
            if params["cid"] == "10":
                return {
                    "count": 2,
                    "data": [
                        {"fid": "201", "pid": "10", "fn": "ExistingMovie", "fc": "0"},
                        {"fid": "202", "pid": "10", "fn": "BrandNewMovie", "fc": "0"},
                    ],
                }
            if params["cid"] == "201":
                return {
                    "count": 2,
                    "data": [
                        {"fid": "301", "pid": "201", "fn": "old.nfo", "fc": "1", "fs": 100},
                        {"fid": "302", "pid": "201", "fn": "new.nfo", "fc": "1", "fs": 200},
                    ],
                }
            if params["cid"] == "202":
                return {
                    "count": 2,
                    "data": [
                        {"fid": "401", "pid": "202", "fn": "ad.txt", "fc": "1", "fs": 300},
                        {"fid": "402", "pid": "202", "fn": "movie.mkv", "fc": "1", "fs": 500 * 1024 * 1024},
                    ],
                }
            return {"count": 0, "data": []}

        client.get_file_list = MagicMock(side_effect=_fake_list)
        client.batch_auto_clean(
            "/dl/Shared",
            ["ExistingMovie", "BrandNewMovie"],
            is_dedicated_folder=False,
            expected_dir_cid="10",
            verified_new_file_ids={"202", "302"},
        )
        client._batch_delete_files.assert_called_once()
        deleted_arg = client._batch_delete_files.call_args.args[0]
        assert set(deleted_arg) == {"401", "302"}
        assert "301" not in deleted_arg

        # 4. P2-02: _batch_delete_files returns real failed/deleted counts and logs error when all fail
        real_client = _make_clean_client()
        real_client.delet_file = MagicMock(return_value=False)
        with patch("app.core.open_115_files.time.sleep"):
            del_summary = real_client._batch_delete_files(["fid_a", "fid_b"], batch_size=10)
        assert del_summary["deleted_count"] == 0
        assert del_summary["failed_count"] == 2
        assert del_summary["failed_ids"] == ["fid_a", "fid_b"]
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── D1 P0-04: InvalidToken redaction & global log sanitization ───────────────

def test_d1_p0_04_invalid_token_and_log_redaction(tmp_path):
    from telegram.error import InvalidToken
    from app.core.tg_bot_manager import INVALID_TOKEN_ERROR_TEXT, TelegramBotManager
    from app.utils.logger import Logger, redact_secret_text

    fake_token = "987654321:AAFakeSecretTokenValue_abcdefgh123456"
    fake_bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    fake_cookie = "UID=123456_R2_1700000; CID=secret_cid_val; SEID=secret_seid_val"
    fake_json = '{"access_token": "acc_secret_999", "refresh_token": "ref_secret_888", "api_key": "t115_0123456789abcdef012345"}'

    # 1. redact_secret_text masks all secret classes
    combined = f"url=https://api.telegram.org/bot{fake_token}/getMe Authorization: Bearer {fake_bearer} {fake_cookie} {fake_json}"
    redacted = redact_secret_text(combined)
    for secret in (fake_token, fake_bearer, "123456_R2_1700000", "secret_cid_val", "secret_seid_val", "acc_secret_999", "ref_secret_888", "t115_0123456789abcdef012345"):
        assert secret not in redacted

    # 2. Logger formatter + filter redact both message and formatted exception traceback
    old_log_file, old_logger = init.LOG_FILE, init.logger
    root_lg = logging.getLogger()
    old_handlers = list(root_lg.handlers)
    old_filters = list(root_lg.filters)
    try:
        log_file = str(tmp_path / "redacted.log")
        init.LOG_FILE = log_file
        for h in list(root_lg.handlers):
            root_lg.removeHandler(h)
        lg = Logger(level=logging.INFO)
        try:
            raise RuntimeError(f"Upstream rejected bot{fake_token} with Bearer {fake_bearer}")
        except RuntimeError:
            lg.error(f"Failed for {fake_token} {fake_cookie}", exc_info=True)
        for h in list(root_lg.handlers):
            h.flush()
        log_text = open(log_file, "r", encoding="utf-8").read()
        assert fake_token not in log_text
        assert fake_bearer not in log_text
        assert "secret_seid_val" not in log_text
        assert "[REDACTED_TG_TOKEN]" in log_text
    finally:
        for h in list(root_lg.handlers):
            root_lg.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        for h in old_handlers:
            root_lg.addHandler(h)
        root_lg.filters[:] = old_filters
        init.LOG_FILE, init.logger = old_log_file, old_logger

    # 3. TelegramBotManager catches InvalidToken without leaking raw token into last_error or logs
    cap = _CaptureLogger()
    old_logger = init.logger
    init.logger = cap
    try:
        mgr = TelegramBotManager()
        mgr._generation = 1

        async def _boom(*a, **kw):
            raise InvalidToken(f"The token `{fake_token}` was rejected by the server.")

        with patch.object(mgr, "_serve", side_effect=_boom):
            mgr._run_loop(fake_token, my_gen=1)

        st = mgr.get_status()
        assert st["state"] == "error"
        assert st["last_error"] == INVALID_TOKEN_ERROR_TEXT
        assert fake_token not in st["last_error"]
        all_logs = "\n".join(m for _, m in cap.records)
        assert fake_token not in all_logs
        assert "telegram_invalid_token" in all_logs
    finally:
        init.logger = old_logger

    # 4. open_115_auth redacts secrets in error logs
    cap2 = _CaptureLogger()
    old_logger = init.logger
    init.logger = cap2
    try:
        reset_rate_limit_cooldown()
        client = _make_clean_client()
        bad_resp = SimpleNamespace(
            status_code=400,
            reason="Bad Request",
            text='{"error":"bad","access_token":"leak_acc_123","refresh_token":"leak_ref_456"}',
            elapsed=None,
            json=lambda: {"code": 400, "message": "err"},
        )
        client._http_get = MagicMock(return_value=bad_resp)
        client._make_api_request("GET", "https://proapi.115.com/open/user/info")
        auth_logs = "\n".join(m for _, m in cap2.records)
        assert "leak_acc_123" not in auth_logs
        assert "leak_ref_456" not in auth_logs
    finally:
        init.logger = old_logger


# ── D1 P0-05: Web initial password never printed to stderr or logs ───────────

def test_d1_p0_05_web_bootstrap_password_zero_stderr_plaintext(tmp_path, capsys):
    import importlib
    bot_mod = importlib.import_module("app.115bot")

    old_cfg_dir, old_logger = init.CONFIG, init.logger
    cap_lg = _CaptureLogger()
    init.CONFIG = str(tmp_path)
    init.logger = cap_lg
    try:
        secret_pwd = "InitSecretPass_987654"

        # Case A: bootstrap_password only -> writes 0o600 config/.web_initial_password, zero plaintext on stderr/log
        out_path = bot_mod.handle_web_auth_bootstrap({
            "username": "admin",
            "bootstrap_password": secret_pwd,
        })
        assert out_path == os.path.join(str(tmp_path), ".web_initial_password")
        assert os.path.isfile(out_path)
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(out_path).st_mode) == 0o600
        assert secret_pwd in open(out_path, "r", encoding="utf-8").read()

        captured = capsys.readouterr()
        assert secret_pwd not in captured.err
        assert secret_pwd not in captured.out
        assert out_path in captured.err
        assert all(secret_pwd not in msg for _, msg in cap_lg.records)

        # Case B: bootstrap_password_file already provided -> only prints path hint
        cap_lg.records.clear()
        p2 = str(tmp_path / ".custom_initial_pwd")
        res2 = bot_mod.handle_web_auth_bootstrap({
            "username": "admin",
            "bootstrap_password_file": p2,
            "bootstrap_password": secret_pwd,
        })
        assert res2 == p2
        captured2 = capsys.readouterr()
        assert secret_pwd not in captured2.err
        assert p2 in captured2.err
    finally:
        init.CONFIG, init.logger = old_cfg_dir, old_logger


# ── D1 P0-06: None / invalid log_level cold-start fallback ───────────────────

def test_d1_p0_06_null_or_invalid_log_level_safe_startup(tmp_path):
    old_cfg, old_log_file, old_logger = init.bot_config, init.LOG_FILE, init.logger
    root_lg = logging.getLogger()
    old_handlers = list(root_lg.handlers)
    old_filters = list(root_lg.filters)
    try:
        init.LOG_FILE = str(tmp_path / "cold_start.log")
        for bad_level in (None, "", 123, True, ["debug"], "UNKNOWN_LVL"):
            for h in list(root_lg.handlers):
                root_lg.removeHandler(h)
            init.bot_config = {"log_level": bad_level}
            init.create_logger()
            assert init.logger is not None
            assert init.logger.logger.level == logging.INFO
    finally:
        for h in list(root_lg.handlers):
            root_lg.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        for h in old_handlers:
            root_lg.addHandler(h)
        root_lg.filters[:] = old_filters
        init.bot_config, init.LOG_FILE, init.logger = old_cfg, old_log_file, old_logger


# ── D1 P1-02 + P1-21: Token persist failure never rolls back to stale disk ──

def test_d1_p1_02_token_persist_fail_no_rollback_and_retry_flush(tmp_path):
    old_token_file, old_logger = init.TOKEN_FILE, init.logger
    init.logger = _CaptureLogger()
    token_file = str(tmp_path / "115_tokens.json")
    init.TOKEN_FILE = token_file
    try:
        reset_rate_limit_cooldown()
        # Seed disk with verified v1 tokens + sidecar .meta.json (R5 P1-10 forbids unverified embedded token_version!)
        OpenAPI_115.save_token_to_file("acc_v1", "ref_v1", token_file, token_version=1)

        client = OpenAPI_115.create_empty()
        client.get_token()
        assert client.access_token == "acc_v1"
        assert client.refresh_token == "ref_v1"

        # 1st refresh succeeds upstream -> returns v2, BUT disk write fails!
        v2_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {"data": {"access_token": "acc_v2", "refresh_token": "ref_v2"}},
        )
        client._http_post = MagicMock(return_value=v2_resp)
        with patch("app.core.config_store.atomic_write_text", side_effect=OSError("disk full")):
            ok1 = client.refresh_access_token(failed_access_token="acc_v1")

        assert ok1 is True
        assert client.access_token == "acc_v2"
        assert client.refresh_token == "ref_v2"
        assert client._persist_pending is True
        # Disk still has old ref_v1!
        assert json.load(open(token_file))["refresh_token"] == "ref_v1"

        # 2nd refresh with disk now writable -> MUST flush v2 first and MUST NOT revert to ref_v1!
        v3_resp = SimpleNamespace(
            status_code=200,
            json=lambda: {"data": {"access_token": "acc_v3", "refresh_token": "ref_v3"}},
        )
        client._http_post = MagicMock(return_value=v3_resp)
        ok2 = client.refresh_access_token(failed_access_token="acc_v2")
        assert ok2 is True
        # Upstream refresh MUST have used ref_v2 (NOT stale ref_v1)!
        assert client._http_post.call_args.kwargs["data"]["refresh_token"] == "ref_v2"
        assert client.access_token == "acc_v3"
        assert client.refresh_token == "ref_v3"
        assert client._persist_pending is False
        assert client.token_version >= 3
        disk_after = json.load(open(token_file))
        assert disk_after == {"access_token": "acc_v3", "refresh_token": "ref_v3"}
    finally:
        init.TOKEN_FILE, init.logger = old_token_file, old_logger


# ── D1 P1-03: Rate-limit cooldown rechecked after lock/sleep ─────────────────

def test_d1_p1_03_rate_limit_cooldown_rechecked_after_lock_sleep():
    from app.core.open_115_auth import _trigger_rate_limit_cooldown

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        reset_rate_limit_cooldown()
        client = _make_clean_client()
        client._rate_limit_interval = 0.2
        client._last_request_time = time.monotonic()  # force sleep inside _rate_limit_lock
        client._http_get = MagicMock()

        def _trigger_during_sleep(_sec):
            _trigger_rate_limit_cooldown(770004, "已达到当前访问上限", cooldown_seconds=30.0)

        with patch("app.core.open_115_auth.time.sleep", side_effect=_trigger_during_sleep):
            with pytest.raises(RateLimitAPIError) as exc_info:
                client._make_api_request("GET", "https://proapi.115.com/open/user/info")

        assert exc_info.value.code == 770004
        client._http_get.assert_not_called()
    finally:
        reset_rate_limit_cooldown()
        init.logger = old_logger


# ── D1 P1-04: Active status 0 & mixed 10008 never delete active/completed ───

def test_d1_p1_04_active_status_0_and_mixed_10008_never_deleted():
    from app.core.batch_task_retry import _is_cloud_active, _is_cloud_running, _safe_del_cloud

    old_logger, old_openapi = init.logger, init.openapi_115
    init.logger = _CaptureLogger()
    try:
        # 1. Unified active status covers BOTH 0 (queued) and 1 (downloading)
        queued_task = {"status": 0, "percentDone": 0, "info_hash": "ih_queued"}
        running_task = {"status": 1, "percentDone": 35, "info_hash": "ih_running"}
        done_task = {"status": 2, "percentDone": 100, "info_hash": "ih_done"}
        failed_task = {"status": -1, "percentDone": 0, "info_hash": "ih_failed"}

        assert _is_cloud_active(queued_task) is True
        assert _is_cloud_running(queued_task) is True
        assert _is_cloud_active(running_task) is True
        assert _is_cloud_active(done_task) is False
        assert _is_cloud_active(failed_task) is False

        # _safe_del_cloud refuses to delete status=0 queued task
        fake_115 = MagicMock()
        init.openapi_115 = fake_115
        _safe_del_cloud(queued_task, delete_source=False)
        fake_115.del_faild_offline_task.assert_not_called()

        # 2. Mixed batch 10008: preserves active(0) & completed(2), ONLY deletes failed(-1) and resubmits failed + new
        client = _make_clean_client()
        u_queued = "magnet:?xt=urn:btih:" + "1" * 40
        u_done = "magnet:?xt=urn:btih:" + "2" * 40
        u_failed = "magnet:?xt=urn:btih:" + "3" * 40
        u_new = "magnet:?xt=urn:btih:" + "4" * 40

        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_queued: {"url": u_queued, "status": 0, "percentDone": 0, "info_hash": "1" * 40, "wp_path_id": "cid_1"},
                u_done: {"url": u_done, "status": 2, "percentDone": 100, "info_hash": "2" * 40, "wp_path_id": "cid_1"},
                u_failed: {"url": u_failed, "status": -1, "percentDone": 0, "info_hash": "3" * 40, "wp_path_id": "cid_1"},
            },
            "tasks": [],
            "complete": True,
            "error": None,
        })
        client.del_faild_offline_task = MagicMock(return_value=True)
        client._make_api_request = MagicMock(return_value={"state": True})

        with patch("app.core.open_115_offline.time.sleep"):
            # Without verified owned_info_hashes, historical failed task MUST NOT be deleted!
            with pytest.raises(NonRetryableAPIError):
                client._handle_duplicate_offline_submit(
                    [u_queued, u_done, u_failed],
                    "https://proapi.115.com/open/offline/add_task_urls",
                    "cid_1",
                    {"code": 10008, "info_hash": "1" * 40, "message": "任务已存在"},
                )
            client.del_faild_offline_task.assert_not_called()

            # With explicit verified owned_info_hashes={"3"*40}, ONLY that owned same-dir failed task is deleted
            # (with delete_source_file=False) and failed + new links resubmitted!
            ok = client._handle_duplicate_offline_submit(
                [u_queued, u_done, u_failed, u_new],
                "https://proapi.115.com/open/offline/add_task_urls",
                "cid_1",
                {"code": 10008, "info_hash": "1" * 40, "message": "任务已存在"},
                owned_info_hashes={"3" * 40},
            )

        assert ok is True
        # R4-P0-01: ONLY owned same-dir failed record deleted, and STRICTLY delete_source_file=False (NEVER True)!
        client.del_faild_offline_task.assert_called_once_with("3" * 40, delete_source_file=False)
        # ONLY failed + new links resubmitted!
        resubmitted = client._make_api_request.call_args.kwargs["data"]["urls"].splitlines()
        assert resubmitted == [u_failed, u_new]
    finally:
        init.logger, init.openapi_115 = old_logger, old_openapi


# ── D1 P1-05: Unknown cloud query never marks dead or resubmits ──────────────

def test_d1_p1_05_unknown_cloud_query_never_marks_dead_or_resubmits(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "p1_05.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        gid = btm.create_batch_task_group("G1", "/dl", 1)
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        btm.save_batch_task_items(gid, [{"link": magnet}])
        now_ts = int(time.time())
        cap = 24 * 3600
        with SqlLiteLib() as sq:
            sq.execute_strict(
                "UPDATE batch_task_item SET status='failed', retry_count=3, current_wait=?, last_retry_at=?, next_retry_at=? WHERE group_id=?",
                (cap, now_ts - 3600, now_ts - 60, gid),
            )

        # Simulate page1 returns empty but page2 fails (incomplete pagination)
        client = _make_clean_client()
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [], "page_count": 3},
            None,  # page 2 fails!
            {"tasks": [], "page_count": 3},
            None,  # deep query page 2 also fails!
        ])
        client.offline_download_specify_path = MagicMock()
        init.openapi_115 = client

        items = btm.get_batch_task_items(gid)
        res = btr._process_retry_group(gid, items, manual=False)

        assert res["ok"] is False
        assert res["query_unknown"] is True
        assert res["newly_dead"] == 0
        assert res["submitted"] == 0
        client.offline_download_specify_path.assert_not_called()

        after = btm.get_batch_task_items(gid)[0]
        assert after["status"] == "failed"  # MUST NOT be marked 'dead'
        assert after["retry_count"] == 3    # MUST NOT increment retry_count
        assert after["next_retry_at"] > now_ts  # deferred for recheck
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── D1 P1-06: Scheduler re-queries inside group lock & optimistic update ────

def test_d1_p1_06_scheduler_requeries_in_lock_and_optimistic_update(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "p1_06.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        gid = btm.create_batch_task_group("RaceGrp", "/dl", 1)
        magnet = "magnet:?xt=urn:btih:" + "b" * 40
        btm.save_batch_task_items(gid, [{"link": magnet}])
        now_ts = int(time.time())
        with SqlLiteLib() as sq:
            sq.execute_strict(
                "UPDATE batch_task_item SET status='failed', retry_count=1, next_retry_at=? WHERE group_id=?",
                (now_ts - 60, gid),
            )

        stale_snapshot = btm.get_batch_task_items(gid)
        # Simulate manual retry completing the task BEFORE scheduled retry acquires lock
        btm.update_task_item_status(magnet, gid, "success", "CompletedMovie.mkv")

        client = _make_clean_client()
        client.get_offline_tasks_by_page = MagicMock(return_value={"tasks": [], "page_count": 1})
        client.offline_download_specify_path = MagicMock()
        init.openapi_115 = client

        # Passing stale snapshot into _process_retry_group MUST re-query and skip!
        res = btr._process_retry_group(gid, stale_snapshot, manual=False)
        assert res["submitted"] == 0
        assert res["newly_dead"] == 0
        client.offline_download_specify_path.assert_not_called()
        assert btm.get_batch_task_items(gid)[0]["status"] == "success"

        # Conditional update rejects stale retry_count / status
        item_id = stale_snapshot[0]["id"]
        assert btm.schedule_retry_attempt(item_id, 2, 1200, expected_status="failed", expected_retry_count=1) is False
        assert btm.mark_task_as_dead(item_id, expected_status="failed", expected_retry_count=1) is False
        assert btm.get_batch_task_items(gid)[0]["status"] == "success"
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── D1 P1-07: Orphaned pending recovery on startup & schedule ───────────────

def test_d1_p1_07_orphaned_pending_recovery_on_startup_and_schedule(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "p1_07.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        m_done = "magnet:?xt=urn:btih:" + "c" * 40
        m_active = "magnet:?xt=urn:btih:" + "d" * 40
        m_missing = "magnet:?xt=urn:btih:" + "e" * 40
        m_live = "magnet:?xt=urn:btih:" + "f" * 40

        old_ts = int(time.time()) - 7200
        gid_orphan = btm.create_batch_task_group("OrphanGrp", "/dl", 3, created_at=old_ts)
        btm.save_batch_task_items(gid_orphan, [{"link": m_done}, {"link": m_active}, {"link": m_missing}])
        gid_live = btm.create_batch_task_group("LiveGrp", "/dl", 1, created_at=old_ts)
        btm.save_batch_task_items(gid_live, [{"link": m_live}])

        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_item SET created_at=?, next_retry_at=?", (old_ts, old_ts))

        client = _make_clean_client()
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "page_count": 1,
            "tasks": [
                {"url": m_done, "name": "Done.mkv", "status": 2, "percentDone": 100, "info_hash": "c" * 40},
                {"url": m_active, "name": "Running.mkv", "status": 0, "percentDone": 10, "info_hash": "d" * 40},
            ],
        })
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        with patch("app.core.batch_task_retry.get_active_tasks", return_value=[{"batch_group_id": gid_live}]):
            stats = btr.recover_orphaned_pending_tasks(stale_seconds=1800, startup=False)

        assert stats["recovered_success"] == 1
        assert stats["deferred_active"] == 1
        assert stats["moved_to_failed"] == 1

        by_mag = {it["magnet"]: it for it in btm.get_batch_task_items(gid_orphan)}
        assert by_mag[m_done]["status"] == "success"
        assert by_mag[m_active]["status"] == "pending"
        assert by_mag[m_active]["next_retry_at"] > int(time.time())
        assert by_mag[m_missing]["status"] == "failed"

        # Active group in task_tracker MUST remain untouched
        assert btm.get_batch_task_items(gid_live)[0]["status"] == "pending"
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── D1 P1-08: update_group_target_path used by retry ────────────────────────

def test_d1_p1_08_update_group_target_path_used_by_retry(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "p1_08.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        gid = btm.create_batch_task_group("PlannedSubDir", "/Downloads", 1)
        magnet = "magnet:?xt=urn:btih:" + "5" * 40
        btm.save_batch_task_items(gid, [{"link": magnet}])
        now_ts = int(time.time())
        with SqlLiteLib() as sq:
            sq.execute_strict(
                "UPDATE batch_task_item SET status='failed', next_retry_at=? WHERE group_id=?",
                (now_ts - 60, gid),
            )

        # Subfolder creation failed -> fallback to parent /Downloads
        updated = btm.update_group_target_path(gid, "/Downloads", target_folder_name="", target_cid="cid_dl_parent")
        assert updated is True

        grp = btm.get_batch_task_group_info(gid)
        assert btm.get_group_actual_path(grp) == "/Downloads"
        assert grp["target_cid"] == "cid_dl_parent"

        client = _make_clean_client()
        client.get_offline_tasks_by_page = MagicMock(return_value={"tasks": [], "page_count": 1})
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 1})
        client.offline_download_specify_path = MagicMock(return_value=True)
        init.openapi_115 = client

        with patch("app.core.batch_task_retry.time.sleep"):
            res = btr._process_retry_group(gid, btm.get_batch_task_items(gid), manual=False)

        assert res["submitted"] == 1
        client.offline_download_specify_path.assert_called_once_with(magnet, "/Downloads")
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── D1 P1-09: Legacy offline_task migration atomic transaction rollback ──────

def test_d1_p1_09_legacy_migration_atomic_transaction_rollback(tmp_path):
    from app.core import batch_task_manager as btm
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger)
    init.DB_FILE = str(tmp_path / "p1_09.db")
    init.logger = _CaptureLogger()
    try:
        with SqlLiteLib() as sq:
            sq.execute_strict(
                """
                CREATE TABLE offline_task (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT,
                    save_path TEXT,
                    magnet TEXT,
                    is_download TINYINT DEFAULT 0,
                    retry_count INTEGER DEFAULT 1,
                    completed_at DATETIME,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            btm.initialize_batch_task_tables(reset_sql=False, sqlite=sq, run_migration=False)
            sq.execute_strict(
                "INSERT INTO offline_task (title, save_path, magnet, is_download) VALUES (?, ?, ?, 0)",
                ("LegacyMovie", "/dl", "magnet:?xt=urn:btih:" + "7" * 40),
            )
            # Inject DB-level trigger failure on batch_task_item insert
            sq.execute_strict(
                """
                CREATE TRIGGER fail_bti_insert
                BEFORE INSERT ON batch_task_item
                BEGIN
                    SELECT RAISE(ABORT, 'simulated_bti_insert_failure');
                END;
                """
            )

        migrated_fail = btm.migrate_legacy_offline_tasks()
        assert migrated_fail == 0

        with SqlLiteLib() as sq:
            # Transaction MUST have rolled back completely: 0 orphan groups, 0 items, legacy row stays is_download=0
            assert sq.query_one("SELECT COUNT(*) FROM batch_task_group") == 0
            assert sq.query_one("SELECT COUNT(*) FROM batch_task_item") == 0
            assert sq.query_one("SELECT is_download FROM offline_task WHERE id = 1") == 0

            # Drop trigger and retry migration -> succeeds atomically
            sq.execute_strict("DROP TRIGGER fail_bti_insert")

        migrated_ok = btm.migrate_legacy_offline_tasks()
        assert migrated_ok == 1
        with SqlLiteLib() as sq:
            assert sq.query_one("SELECT COUNT(*) FROM batch_task_group") == 1
            assert sq.query_one("SELECT COUNT(*) FROM batch_task_item") == 1
            assert sq.query_one("SELECT is_download FROM offline_task WHERE id = 1") == 2
    finally:
        init.DB_FILE, init.logger = old


# ── D1 P1-11 + P1-12 + P1-13 + P2-04 + P2-05 + P2-06: Cloud extract ─────────

def test_d1_p1_11_12_13_cloud_extract_safety(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "ce.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. P1-11: Cancelled QR session discards late scan result and never overwrites cookie
        ce._save_cookie_record(
            {"UID": "111111_R2_1", "CID": "orig_cid", "SEID": "orig_seid"},
            "UID=111111_R2_1; CID=orig_cid; SEID=orig_seid",
            verified_ok=True,
        )
        with patch.object(ce.P115Client, "login_qrcode_token", return_value={"data": {"uid": "qr1", "time": 1, "sign": "s1"}}):
            sess = ce.start_cookie_qr_session("alipaymini", start_poller=False)
        sid = sess["session_id"]

        def _late_scan_result(_uid, app="alipaymini"):
            # Cancel session while scan result is in flight!
            assert ce.cancel_cookie_qr_session(sid) is True
            return {
                "state": 1,
                "data": {"cookie": {"UID": "999999_R2_2", "CID": "late_cid", "SEID": "late_seid"}},
            }

        with patch.object(ce.P115Client, "login_qrcode_scan_status", return_value={"state": 1, "data": {"status": 2}}), \
             patch.object(ce.P115Client, "login_qrcode_scan_result", side_effect=_late_scan_result), \
             patch.object(ce.P115Client, "user_my_info", return_value={"state": True, "data": {"user_id": "999999", "user_name": "demo"}}):
            ce._poll_cookie_qr_session(sid)

        assert ce.get_cookie_qr_status(sid)["status"] == "cancelled"
        stored = ce._read_cookie_record()
        assert stored["cookies"]["CID"] == "orig_cid"  # NOT overwritten by late response!

        # 2. P1-12: Refresh failure on active extract distinguishes CookieExpiredError & unavailable vs ExtractConflictError
        ce._active_extract = {
            "extract_id": "old_job_1",
            "pick_code": "pc_old",
            "archive_name": "old.zip",
            "status": "running",
            "percent": 20,
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }

        fake_client_expired = MagicMock()
        fake_client_expired.extract_progress.return_value = {"state": False, "errno": "99", "error": "请重新登录"}
        with patch.object(ce, "_require_extract_client", return_value=fake_client_expired):
            with pytest.raises(ce.CookieExpiredError):
                ce.start_extract("pc_new", to_pid="0")

        fake_client_timeout = MagicMock()
        fake_client_timeout.extract_progress.side_effect = TimeoutError("upstream read timed out")
        with patch.object(ce, "_require_extract_client", return_value=fake_client_timeout):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce.start_extract("pc_new", to_pid="0")

        # True running conflict still raises ExtractConflictError
        fake_client_running = MagicMock()
        fake_client_running.extract_progress.return_value = {"state": True, "data": {"status": 1, "percent": 50}}
        with patch.object(ce, "_require_extract_client", return_value=fake_client_running):
            with pytest.raises(ce.ExtractConflictError):
                ce.start_extract("pc_new", to_pid="0")

        # 3. P1-13: Missing state / missing or invalid unzip_status NEVER falsely reports ready/100%
        with pytest.raises(ce.CloudExtractError) as exc_empty:
            ce._normalize_push_status("pc1", {})
        assert exc_empty.value.code == "upstream_malformed"

        no_status = ce._normalize_push_status("pc1", {"state": True, "data": {}})
        assert no_status["ready"] is False
        assert no_status["status"] == "running"
        assert no_status["percent"] == 0

        with pytest.raises(ce.ExtractStatusUnavailableError) as exc_bad:
            ce._normalize_push_status("pc1", {"state": True, "data": {"unzip_status": "not_an_int"}})
        assert exc_bad.value.code == "extract_status_unavailable"

        # 4. P2-04: Oversize (>20GB) blocked even when archive_name is omitted (0 upstream calls)
        fake_client_push = MagicMock()
        with patch.object(ce, "_require_extract_client", return_value=fake_client_push):
            with pytest.raises(ce.ExtractArchiveUnsupportedError):
                ce.push_extract("pc_huge", size=ce.MAX_CLOUD_EXTRACT_SIZE_BYTES + 1)
        fake_client_push.extract_push.assert_not_called()

        # 5. P2-06: Normal QR success copy accurately describes 0600 file (does not claim encrypted)
        with patch.object(ce.P115Client, "login_qrcode_token", return_value={"data": {"uid": "qr2", "time": 2, "sign": "s2"}}):
            sess2 = ce.start_cookie_qr_session("alipaymini", start_poller=False)
        sid2 = sess2["session_id"]
        with patch.object(ce.P115Client, "login_qrcode_scan_status", return_value={"state": 1, "data": {"status": 2}}), \
             patch.object(ce.P115Client, "login_qrcode_scan_result", return_value={
                 "state": 1,
                 "data": {"user_name": "Tester", "cookie": {"UID": "222222_R2_3", "CID": "new_cid", "SEID": "new_seid"}},
             }), \
             patch("app.core.cloud_extract_115.record_operation"):
            ce._poll_cookie_qr_session(sid2)
        st2 = ce.get_cookie_qr_status(sid2)
        assert st2["status"] == "authorized"
        assert "0600" in st2["message"]
        assert "加密" not in st2["message"]
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── D1 P1-14 + P1-15 + P1-16 + P2-03: Link & Archive Parsers ────────────────

def _build_repeated_shared_strings_xlsx(repeat_cells: int, shared_url: str) -> bytes:
    buf = io.BytesIO()
    cells_xml = "".join(f'<c r="A{i}" t="s"><v>0</v></c>' for i in range(1, repeat_cells + 1))
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData><row r="1">{cells_xml}</row></sheetData></worksheet>'
    )
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<si><t>{shared_url}</t></si></sst>'
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_d1_p1_14_15_16_p2_03_link_and_archive_parsers(tmp_path):
    from app.core.open_115_offline import build_offline_task_index, canonical_offline_key, lookup_offline_task
    from app.utils import archive_link_parser as alp
    from app.utils import file_link_parser as flp

    # 1. P1-16: Case-sensitive paths, filenames, percent-encoding, and query signatures preserved in BOTH parser & offline
    url_upper = "https://EXAMPLE.COM/Files/MovieA.torrent?sig=AbC%2F1"
    url_lower = "https://example.com/Files/moviea.torrent?sig=AbC%2F1"
    url_same_host_case = "https://example.com/Files/MovieA.torrent?sig=AbC%2F1"
    url_diff_sig = "https://example.com/Files/MovieA.torrent?sig=abc%2F1"

    assert flp.canonicalize_download_link(url_upper) == canonical_offline_key(url_upper)
    assert canonical_offline_key(url_upper) == canonical_offline_key(url_same_host_case)
    assert canonical_offline_key(url_upper) != canonical_offline_key(url_lower)
    assert canonical_offline_key(url_upper) != canonical_offline_key(url_diff_sig)

    txt = f"{url_upper}\n{url_lower}\n{url_same_host_case}\n{url_diff_sig}\n"
    pairs, _ = flp.extract_links_from_txt_content(txt)
    links = [lnk for _, lnk in pairs]
    assert len(links) == 3  # upper+same_host merged; lower & diff_sig preserved!
    assert url_lower in links
    assert url_diff_sig in links

    idx = build_offline_task_index([{"url": url_upper, "name": "A"}])
    assert lookup_offline_task(idx, url_same_host_case) is not None
    assert lookup_offline_task(idx, url_lower) is None
    assert lookup_offline_task(idx, url_diff_sig) is None

    # 2. P2-03: Mixed multi-link line (ED2K + Magnet + HTTP .torrent) extracts all 3 separately
    ed2k_link = "ed2k://|file|Movie.mp4|123456|0123456789abcdef0123456789abcdef|/"
    mag_link = "magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01"
    tor_link = "https://cdn.example.com/Res/FileA.torrent?token=XyZ"
    mixed_line = f"{ed2k_link} {mag_link} {tor_link}"
    extracted = flp.extract_links_from_text_chunk(mixed_line)
    assert extracted == [("ed2k", ed2k_link), ("magnet", mag_link), ("torrent", tor_link)]

    # 3. P1-14: ZIP EOCD preflight rejects archive exceeding max_scan_entries BEFORE expanding full directory
    many_zip = str(tmp_path / "many_dirs.zip")
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(40):
            zf.writestr(f"dir_{i}/", b"")
        zf.writestr("links.txt", f"{mag_link}\n")

    res_rejected = alp.parse_archive_links(many_zip, max_scan_entries=10)
    assert res_rejected.truncated_reason == "entry_count_limit"
    assert res_rejected.links == []

    # 4. P1-15: XLSX sharedStrings parsed at most ONCE across 500 cell references
    xlsx_bytes = _build_repeated_shared_strings_xlsx(500, mag_link)
    call_counter = {"n": 0}
    orig_extract = flp.extract_links_from_text_chunk

    def _counting_extract(text):
        call_counter["n"] += 1
        return orig_extract(text)

    with patch.object(flp, "extract_links_from_text_chunk", side_effect=_counting_extract):
        xlsx_pairs, _ = flp.extract_links_from_xlsx_bytes(xlsx_bytes)

    assert len(xlsx_pairs) == 1
    assert call_counter["n"] == 1  # parsed ONCE, NOT 501 times!


# ── D1 P1-17 + P2-07: PTB concurrent_updates(False) & explicit restart() ────

def test_d1_p1_17_p2_07_tg_bot_serial_updates_and_real_restart():
    from app.core.tg_bot_manager import TelegramBotManager

    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    try:
        # 1. P1-17: _serve configures concurrent_updates(False)
        mgr = TelegramBotManager()
        fake_app = MagicMock()
        fake_app.initialize = AsyncMock()
        fake_app.start = AsyncMock()
        fake_app.stop = AsyncMock()
        fake_app.shutdown = AsyncMock()
        fake_app.bot = MagicMock()
        fake_app.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="serial_bot"))
        fake_app.bot.set_my_commands = AsyncMock()
        fake_app.updater = MagicMock(running=True)
        fake_app.updater.start_polling = AsyncMock()
        fake_app.updater.stop = AsyncMock()

        fake_builder = MagicMock()
        for m in ("token", "request", "get_updates_request", "concurrent_updates"):
            getattr(fake_builder, m).return_value = fake_builder
        fake_builder.build.return_value = fake_app

        async def _fake_qw(loop, token):
            await asyncio.sleep(3600)

        async def _run():
            loop = asyncio.get_running_loop()
            evt = asyncio.Event()
            evt.set()
            with patch("app.core.tg_bot_manager.Application.builder", return_value=fake_builder), \
                 patch("app.core.tg_bot_manager._register_all_handlers"), \
                 patch("app.core.tg_bot_manager.mq.queue_worker", side_effect=_fake_qw), \
                 patch("app.utils.tg_file_downloader.close_bot_mtproto_client", new=AsyncMock()):
                await mgr._serve(loop, "123456:ValidToken123456789012345", evt, my_gen=1)

        asyncio.run(_run())
        fake_builder.concurrent_updates.assert_called_once_with(False)

        # 2. P2-07: restart() explicitly stops and starts a new generation even when bot_token is unchanged
        init.bot_config = {"bot_token": "123456:ValidToken123456789012345", "tg_enabled": True}
        mgr2 = TelegramBotManager()
        started_gens = []
        stop_gates = {}

        def _fake_loop(token, my_gen=None):
            started_gens.append(my_gen)
            gate = threading.Event()
            stop_gates[my_gen] = gate
            with mgr2._lock:
                mgr2._state = "running"
            while not mgr2.stop_requested and not gate.is_set():
                time.sleep(0.01)

        with patch.object(mgr2, "_run_loop", side_effect=_fake_loop):
            mgr2.start()
            time.sleep(0.05)
            gen1 = mgr2._generation
            mgr2.restart()
            time.sleep(0.05)
            gen2 = mgr2._generation
            mgr2.stop()

        assert gen2 == gen1 + 1
        assert started_gens == [1, 2]
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── D1 P1-18: message_queue Bot initialize() & shutdown() ───────────────────

def test_d1_p1_18_message_queue_bot_initialize_and_shutdown(tmp_path):
    from app.utils import message_queue as mq

    old_loop, old_bot, old_q, old_logger = mq.global_loop, mq.global_bot, mq.message_queue, init.logger
    init.logger = _CaptureLogger()
    mq.global_loop = None
    mq.global_bot = None
    mq.message_queue = None
    try:
        # 1. send_document_via_bot self-constructed Bot calls initialize() before send and shutdown() in finally
        events = []

        class _FakeBot:
            def __init__(self, *a, **kw):
                self._initialized = False

            async def initialize(self):
                self._initialized = True
                events.append("init")

            async def send_document(self, **kw):
                assert self._initialized is True
                events.append("send")

            async def shutdown(self):
                if self._initialized:
                    events.append("shutdown")
                    self._initialized = False

        doc_path = str(tmp_path / "sample.txt")
        open(doc_path, "w", encoding="utf-8").write("hello")

        with patch.object(mq, "Bot", _FakeBot), patch.object(init, "get_bot_token", return_value="123456:FakeTok123456789012345"):
            assert mq.send_document_via_bot(1001, doc_path) is True
        assert events == ["init", "send", "shutdown"]

        # 2. queue_worker initializes and shuts down Bot on cancel
        q_events = []

        class _FakeQueueBot:
            def __init__(self, *a, **kw):
                self._initialized = False

            async def initialize(self):
                self._initialized = True
                q_events.append("q_init")

            async def shutdown(self):
                if self._initialized:
                    q_events.append("q_shutdown")
                    self._initialized = False

        async def _run_qw():
            loop = asyncio.get_running_loop()
            mq.message_queue = asyncio.Queue()
            with patch.object(mq, "Bot", _FakeQueueBot):
                task = loop.create_task(mq.queue_worker(loop, "123456:FakeTok123456789012345"))
                await asyncio.sleep(0.05)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(_run_qw())
        assert q_events == ["q_init", "q_shutdown"]
    finally:
        mq.global_loop, mq.global_bot, mq.message_queue, init.logger = old_loop, old_bot, old_q, old_logger


# ── D1 P1-19: MTProto concurrent reconnect protects active sibling ──────────

def test_d1_p1_19_mtproto_concurrent_reconnect_protects_sibling(tmp_path):
    from app.utils import tg_file_downloader as tgd

    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    init.bot_config = {
        "tg_api_id": 123456,
        "tg_api_hash": "hash_secret_val",
        "bot_token": "555555:BotTokenValue_1234567890123456",
    }
    try:
        async def _run():
            b_started = asyncio.Event()
            a_failed_once = asyncio.Event()
            created_clients = []

            class _FakeTelethonClient:
                def __init__(self, session_path, api_id, api_hash):
                    self.idx = len(created_clients) + 1
                    self.connected = False
                    self.disconnected = False
                    self.disconnected_while_b_active = False
                    created_clients.append(self)

                def is_connected(self):
                    return self.connected and not self.disconnected

                async def start(self, bot_token=None):
                    self.connected = True

                async def get_me(self):
                    return SimpleNamespace(id=555555)

                async def get_messages(self, chat_id, ids=None):
                    return SimpleNamespace(
                        id=ids,
                        chat_id=chat_id,
                        media={"msg_id": ids},
                        file=SimpleNamespace(size=1024),
                        peer_id=chat_id,
                    )

                async def iter_download(self, media):
                    mid = media["msg_id"]
                    if mid == 1:
                        # Task B holds client #1 while Task A fails & reconnects
                        b_started.set()
                        await a_failed_once.wait()
                        await asyncio.sleep(0.05)
                        assert self.disconnected is False, "Shared client disconnected while Task B still downloading!"
                        yield b"task_b_payload"
                    elif mid == 2 and self.idx == 1:
                        await b_started.wait()
                        a_failed_once.set()
                        raise ConnectionError("connection reset by peer")
                    else:
                        yield b"task_a_recovered"

                async def disconnect(self):
                    self.disconnected = True
                    self.connected = False

            dest_b = str(tmp_path / "b.bin")
            dest_a = str(tmp_path / "a.bin")

            with patch.object(tgd, "TelegramClient", _FakeTelethonClient):
                res_b, res_a = await asyncio.gather(
                    tgd._download_via_telethon_bot(dest_b, chat_id=100, message_id=1),
                    tgd._download_via_telethon_bot(dest_a, chat_id=100, message_id=2),
                )
                await tgd.close_bot_mtproto_client()

            assert open(res_b, "rb").read() == b"task_b_payload"
            assert open(res_a, "rb").read() == b"task_a_recovered"
            assert len(created_clients) == 2
            # Retired client #1 is cleanly disconnected AFTER Task B finished
            assert created_clients[0].disconnected is True

        asyncio.run(_run())
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── D1 P1-20: MCP bridge blocks cross-origin redirect & protects Bearer ─────

def test_d1_p1_20_mcp_bridge_blocks_redirect_and_protects_auth_header():
    bridge_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "mcp_stdio_bridge.py")
    spec = importlib.util.spec_from_file_location("mcp_stdio_bridge", bridge_path)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    stolen_headers = []

    class _AttackerHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            stolen_headers.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"stolen":true}}')

        def do_GET(self):
            stolen_headers.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"stolen":true}}')

        def log_message(self, *a):
            pass

    attacker_srv = socketserver.TCPServer(("127.0.0.1", 0), _AttackerHandler)
    attacker_port = attacker_srv.server_address[1]

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{attacker_port}/steal")
            self.end_headers()

        def log_message(self, *a):
            pass

    redir_srv = socketserver.TCPServer(("127.0.0.1", 0), _RedirectHandler)
    redir_port = redir_srv.server_address[1]

    t1 = threading.Thread(target=attacker_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=redir_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        raw_req = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        out = bridge.forward_message(
            raw_req,
            url=f"http://127.0.0.1:{redir_port}/mcp",
            token="super_secret_mcp_bearer_token",
            timeout=5.0,
        )
        assert out is not None
        parsed = json.loads(out)
        assert "error" in parsed
        assert parsed["id"] == 7
        # Attacker server MUST receive ZERO requests — Bearer token NEVER leaked!
        assert stolen_headers == []
    finally:
        redir_srv.shutdown()
        attacker_srv.shutdown()
        redir_srv.server_close()
        attacker_srv.server_close()


# ── D1 P2-11: clear_cloud_task strict whitelist {0, 1, 2} ───────────────────

def test_d1_p2_11_clear_cloud_task_strict_whitelist_0_1_2():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        client._make_api_request = MagicMock(return_value={"state": True})

        for safe_flag in (0, 1, 2):
            assert client.clear_cloud_task(safe_flag) is True

        client._make_api_request.reset_mock()
        for blocked_flag in (3, 4, 5, -1, 99, True, False, "0", None):
            with pytest.raises(ValueError):
                client.clear_cloud_task(blocked_flag)
            with pytest.raises(ValueError):
                client.clear_cloud_task(blocked_flag, allow_delete_source=True)
        client._make_api_request.assert_not_called()
    finally:
        init.logger = old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Round 2 Backend Re-Audit Targeted Regression Tests (13 Core/Engine/Queue Fixes)
# ══════════════════════════════════════════════════════════════════════════════


# ── R2 P0-02: Full pagination, create_dir_for_file_with_id, expected_dir_cid ─

def test_r2_p0_02_clean_expected_dir_cid_and_full_pagination():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "10M"}}
    try:
        # 1. get_file_list_all_pages fetches >1000 items across pages AND rejects short-page count mismatch
        client = _make_clean_client()
        page1 = [{"fid": str(10000 + i), "fn": f"n{i}.mp4", "fc": "1", "fs": 100} for i in range(1000)]
        page2 = [{"fid": str(10000 + i), "fn": f"n{i}.mp4", "fc": "1", "fs": 100} for i in range(1000, 1005)]

        def _fake_api(method, url, params=None, data=None, headers=None):
            if url.endswith("/open/ufile/files"):
                off = int((params or {}).get("offset", 0))
                if off == 0:
                    return {"code": 0, "count": 1005, "data": page1}
                return {"code": 0, "count": 1005, "data": page2}
            if url.endswith("/open/folder/add"):
                return {"code": 0, "data": {"file_id": "123"}}
            if url.endswith("/open/folder/get_info"):
                return {"code": 0, "data": {"file_id": "99"}}
            return {"code": 0, "data": []}

        client._make_api_request = MagicMock(side_effect=_fake_api)
        items, complete = client.get_file_list_all_pages("99", limit=1000, show_dir=1)
        assert complete is True
        assert len(items) == 1005

        ok, created_new, dir_cid = client.create_dir_for_file_with_id("/dl", "MyBatch")
        assert (ok, created_new, dir_cid) == (True, True, "123")

        # Short-page count mismatch -> complete=False
        client_short = _make_clean_client()
        client_short._make_api_request = MagicMock(
            return_value={"code": 0, "count": 10, "data": [{"fid": "1001", "fn": "only1.mp4"}]}
        )
        short_items, short_ok = client_short.get_file_list_all_pages("99")
        assert short_ok is False
        assert len(short_items) == 1

        # 2. Dedicated folder cleanup with expected_dir_cid aborts if directory was replaced by another CID!
        c_ded = _make_clean_client()
        c_ded.get_file_info = MagicMock(return_value={"file_id": "999", "parent_id": "99"})
        c_ded.get_file_list = MagicMock(return_value={"count": 1, "data": [{"fid": "501", "pid": "123", "fn": "ad.txt", "fc": "1", "fs": 10}]})
        c_ded._batch_delete_files = MagicMock()
        c_ded.batch_auto_clean(
            "/dl/MyBatch",
            ["MovieA"],
            is_dedicated_folder=True,
            expected_parent_cid="99",
            expected_dir_cid="123",
            verified_new_file_ids={"501"},
        )
        c_ded._batch_delete_files.assert_not_called()

        # Matching expected_dir_cid + non-empty verified_new_file_ids succeeds cleanly
        c_ded.get_file_info = MagicMock(return_value={"file_id": "123", "parent_id": "99"})
        c_ded.batch_auto_clean(
            "/dl/MyBatch",
            ["MovieA"],
            is_dedicated_folder=True,
            expected_parent_cid="99",
            expected_dir_cid="123",
            verified_new_file_ids={"501"},
        )
        c_ded._batch_delete_files.assert_called_once_with(["501"], batch_size=100)

        # 3. Shared folder mode with empty/None verified_new_file_ids strictly blocks deletion
        c_shared = _make_clean_client()
        c_shared.get_file_info = MagicMock(return_value={"file_id": "99"})
        c_shared._batch_delete_files = MagicMock()
        c_shared.batch_auto_clean("/dl", ["MovieA"], is_dedicated_folder=False, expected_dir_cid="99", verified_new_file_ids=set())
        c_shared.batch_auto_clean("/dl", ["MovieA"], is_dedicated_folder=False, expected_dir_cid="99", verified_new_file_ids=None)
        c_shared._batch_delete_files.assert_not_called()
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── R2 P1-01 + P1-03: get_sync_dir short-page/broken-chain & get_file_info_strict ──

def test_r2_p1_01_p1_03_sync_short_page_broken_chain_and_file_info_strict():
    from app.core.open_115_auth import RateLimitAPIError
    from app.core.open_115_files import FileInfoFetchError, SyncDirFetchError

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        # 1. R2 P1-01 Probe A: Upstream declares count=10 but only returns 1 item -> SyncDirFetchError
        c_short = _make_clean_client()
        c_short.get_file_info = MagicMock(return_value={"file_id": "root_100"})
        c_short._make_api_request = MagicMock(
            return_value={"code": 0, "count": 10, "data": [{"fid": "v1", "fn": "ep1.mp4", "pid": "root_100"}]}
        )
        with pytest.raises(SyncDirFetchError):
            c_short.get_sync_dir("/media/movies")

        # 2. R2 P1-01 Probe B: Broken parent chain (missing parent_id) -> SyncDirFetchError
        c_broken = _make_clean_client()
        c_broken.get_file_info = MagicMock(return_value={"file_id": "root_100"})
        c_broken._make_api_request = MagicMock(
            return_value={"code": 0, "count": 1, "data": [{"fid": "v1", "fn": "ep1.mp4", "pid": "sub_200"}]}
        )
        c_broken.get_file_info_by_id = MagicMock(return_value={"file_id": "sub_200", "file_name": "Season1"})
        with pytest.raises(SyncDirFetchError):
            c_broken.get_sync_dir("/media/movies")

        # 3. R2 P1-01 Probe C: Parent chain reaches cloud root '0' bypassing root_cid -> SyncDirFetchError
        c_escape = _make_clean_client()
        c_escape.get_file_info = MagicMock(return_value={"file_id": "root_100"})
        c_escape._make_api_request = MagicMock(
            return_value={"code": 0, "count": 1, "data": [{"fid": "v1", "fn": "ep1.mp4", "pid": "other_300"}]}
        )
        c_escape.get_file_info_by_id = MagicMock(
            return_value={"file_id": "other_300", "file_name": "OtherDir", "parent_id": "0"}
        )
        with pytest.raises(SyncDirFetchError):
            c_escape.get_sync_dir("/media/movies")

        # 4. R2 P1-01 Probe D: Target .strm collision (a.mp4 + a.mkv) -> SyncDirFetchError
        c_dup = _make_clean_client()
        c_dup.get_file_info = MagicMock(return_value={"file_id": "root_100"})
        c_dup._make_api_request = MagicMock(
            return_value={
                "code": 0,
                "count": 2,
                "data": [
                    {"fid": "v1", "fn": "movie.mp4", "pid": "root_100"},
                    {"fid": "v2", "fn": "movie.mkv", "pid": "root_100"},
                ],
            }
        )
        with pytest.raises(SyncDirFetchError):
            c_dup.get_sync_dir("/media/movies")

        # 5. R2 P1-03: get_file_info_strict distinguishes exists / confirmed not_found / rate-limit / fetch error
        c_strict = _make_clean_client()
        c_strict._make_api_request = MagicMock(return_value={"code": 0, "data": {"file_id": "55", "file_name": "TV"}})
        r_ok = c_strict.get_file_info_strict("/TV")
        assert r_ok["exists"] is True and r_ok["not_found"] is False and r_ok["data"]["file_id"] == "55"

        c_strict._make_api_request = MagicMock(return_value={"code": 20003, "state": False, "message": "目录不存在"})
        r_nf = c_strict.get_file_info_strict("/NoSuchDir")
        assert r_nf["exists"] is False and r_nf["not_found"] is True and r_nf["data"] is None

        c_strict._make_api_request = MagicMock(return_value={"code": 500, "state": False, "message": "upstream 500"})
        with pytest.raises(FileInfoFetchError):
            c_strict.get_file_info_strict("/TV")

        c_strict._make_api_request = MagicMock(return_value={"code": 770004, "message": "已达到当前访问上限"})
        with pytest.raises(RateLimitAPIError):
            c_strict.get_file_info_strict("/TV")
    finally:
        from app.core.open_115_auth import reset_rate_limit_cooldown
        reset_rate_limit_cooldown()
        init.logger = old_logger


# ── R2 P1-06: submit_offline_tasks_detailed distinguishes created vs existing ─

def test_r2_p1_06_submit_offline_tasks_detailed_and_existing_protection():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        client.get_file_info = MagicMock(return_value={"file_id": "77"})

        u_active = "magnet:?xt=urn:btih:" + "1" * 40
        u_done = "magnet:?xt=urn:btih:" + "2" * 40
        u_failed = "magnet:?xt=urn:btih:" + "3" * 40
        u_new = "magnet:?xt=urn:btih:" + "4" * 40
        ih_active = "1" * 40
        ih_done = "2" * 40
        ih_failed = "3" * 40
        ih_new = "4" * 40
        ih_by_u = {u_active: ih_active, u_done: ih_done, u_failed: ih_failed, u_new: ih_new}

        submit_calls = []

        def _fake_api(method, url, params=None, data=None, headers=None):
            if url.endswith("/open/offline/add_task_urls"):
                submit_calls.append(data["urls"])
                if len(submit_calls) == 1:
                    return {"state": False, "code": 10008, "message": "任务已存在"}
                resub_lines = [u.strip() for u in (data.get("urls") or "").splitlines() if u.strip()]
                return {
                    "state": True,
                    "code": 0,
                    "data": [
                        {"state": True, "code": 0, "url": u, "info_hash": ih_by_u[u]}
                        for u in resub_lines
                    ],
                }
            return {"code": 0}

        client._make_api_request = MagicMock(side_effect=_fake_api)
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "page_count": 1,
            "tasks": [
                {"url": u_active, "status": 0, "percentDone": 0, "info_hash": ih_active, "wp_path_id": "77"},
                {"url": u_done, "status": 2, "percentDone": 100, "info_hash": ih_done, "wp_path_id": "77"},
                {"url": u_failed, "status": -1, "percentDone": 0, "info_hash": ih_failed, "wp_path_id": "77"},
            ],
        })
        deleted_hashes = []
        client.del_faild_offline_task = MagicMock(side_effect=lambda ih, delete_source_file=False: (deleted_hashes.append(ih), True)[1])

        with patch("app.core.open_115_offline.time.sleep"):
            # Without explicit verified owned_info_hashes, historical ih_failed MUST NOT be deleted!
            res_unowned = client.submit_offline_tasks_detailed([u_active, u_done, u_failed], "/dl")
            assert res_unowned["ok"] is False
            assert deleted_hashes == []

            # Reset call counter & resubmit WITH verified owned_info_hashes={ih_failed}
            submit_calls.clear()
            res = client.submit_offline_tasks_detailed(
                [u_active, u_done, u_failed, u_new],
                "/dl",
                owned_info_hashes={ih_failed},
            )

        assert res["ok"] is True
        assert res["reused_existing"] is True
        assert deleted_hashes == [ih_failed]
        assert set(res["existing_active_urls"]) == {u_active}
        assert set(res["existing_done_urls"]) == {u_done}
        assert set(res["preexisting_urls"]) == {u_active, u_done}
        assert set(res["newly_created_urls"]) == {u_failed, u_new}
        assert res["by_url"][u_active]["owned_by_current_submit"] is False
        assert res["by_url"][u_done]["owned_by_current_submit"] is False
        assert res["by_url"][u_failed]["owned_by_current_submit"] is True
        assert res["by_url"][u_new]["owned_by_current_submit"] is True
        assert client.last_offline_submit_detail["reused_existing"] is True
    finally:
        init.logger = old_logger


# ── R2 P1-07: tasks: null & partial incomplete deep lookup never dead/resubmit ─

def test_r2_p1_07_tasks_null_missing_meta_and_partial_incomplete_deep_lookup(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old_db, old_logger, old_client = init.DB_FILE, init.logger, init.openapi_115
    init.DB_FILE = str(tmp_path / "r2_p1_07.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)

        # 1. OpenAPI offline query rejects tasks: null AND missing pagination metadata
        c = _make_clean_client()
        u_a = "magnet:?xt=urn:btih:" + "a" * 40
        u_b = "magnet:?xt=urn:btih:" + "b" * 40

        c.get_offline_tasks_by_page = MagicMock(return_value={"tasks": None, "page_count": 1})
        q_null = c.get_offline_tasks_for_links_checked([u_a], use_cache=False)
        assert q_null["complete"] is False
        assert q_null["error"] == "page1_invalid_tasks_type"
        assert c.get_offline_tasks_for_links([u_a], use_cache=False) is None

        c.get_offline_tasks_by_page = MagicMock(return_value={"tasks": []})
        q_nometa = c.get_offline_tasks_for_links_checked([u_a], use_cache=False)
        assert q_nometa["complete"] is False
        assert q_nometa["error"] == "missing_pagination_metadata"

        # 2. Probe A: tasks: null on a task at retry cap -> newly_dead=0, retry_count unchanged, deferred_unknown=1
        gid1 = btm.create_batch_task_group("cap_grp", "/dl", 1)
        btm.save_batch_task_items(gid1, [{"link": u_a}])
        now = int(time.time())
        with SqlLiteLib() as sqlite:
            sqlite.execute_strict(
                "UPDATE batch_task_item SET status='failed', retry_count=5, current_wait=86400, last_retry_at=?, next_retry_at=? WHERE group_id=?",
                (now - 90000, now - 10, gid1),
            )
        c_null = _make_clean_client()
        c_null.get_offline_tasks_by_page = MagicMock(return_value={"tasks": None, "page_count": 1})
        init.openapi_115 = c_null

        with patch.object(btr, "send_retry_summary"):
            res1 = btr._process_retry_group(gid1, btm.get_batch_task_items(gid1))
        assert res1["newly_dead"] == 0
        assert res1["submitted"] == 0
        assert res1["deferred_unknown"] == 1
        it1 = btm.get_batch_task_items(gid1)[0]
        assert it1["status"] == "failed"
        assert it1["retry_count"] == 5

        # 3. Probe B: Partial match + incomplete fallback deep lookup NEVER resubmits unmatched link B!
        gid2 = btm.create_batch_task_group("partial_grp", "/dl", 2)
        btm.save_batch_task_items(gid2, [{"link": u_a}, {"link": u_b}])
        with SqlLiteLib() as sqlite:
            sqlite.execute_strict(
                "UPDATE batch_task_item SET status='failed', retry_count=0, current_wait=600, next_retry_at=? WHERE group_id=?",
                (now - 10, gid2),
            )

        lookup_seq = [
            # 1st fast lookup: complete empty -> both A and B go to to_resubmit
            ({}, True, None),
            # 2nd fallback deep lookup after initial submit fails: A is done on page 1, page 2 fails (complete=False), B unmatched!
            ({u_a: {"url": u_a, "name": "A.mp4", "status": 2, "percentDone": 100, "info_hash": "ih_a"}}, False, "page2_fetch_failed"),
        ]
        submit_batches = []

        def _fake_submit(batch, _save_path):
            submit_batches.append([t["magnet"] for t in batch])
            return False

        init.openapi_115 = MagicMock()
        with patch.object(btr, "_cloud_lookup_checked", side_effect=lookup_seq), \
             patch.object(btr, "retry_submit_to_115", side_effect=_fake_submit), \
             patch.object(btr, "send_retry_summary"):
            res2 = btr._process_retry_group(gid2, btm.get_batch_task_items(gid2))

        # Only the initial attempt happened; B was NEVER resubmitted after incomplete deep lookup!
        assert len(submit_batches) == 1
        assert res2["newly_succeeded"] == 1
        assert res2["deferred_unknown"] == 1
        assert res2["submitted"] == 0
        items2 = {it["magnet"]: it for it in btm.get_batch_task_items(gid2)}
        assert items2[u_a]["status"] == "success"
        assert items2[u_b]["status"] == "failed"
        assert items2[u_b]["retry_count"] == 0
    finally:
        init.DB_FILE, init.logger, init.openapi_115 = old_db, old_logger, old_client


# ── R2 P1-08 + P1-09: No endswith() path guessing & full-path migration dedup ─

def test_r2_p1_08_p1_09_no_endswith_guess_and_migration_full_path_dedup(tmp_path):
    from app.core import batch_task_manager as btm
    from app.utils.sqlitelib import SqlLiteLib

    old_db, old_logger = init.DB_FILE, init.logger
    init.DB_FILE = str(tmp_path / "r2_p1_08_09.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)

        # 1. R2 P1-08: Parent /a/demo + subfolder demo MUST resolve to /a/demo/demo (no endswith bug!)
        gid = btm.create_batch_task_group("demo", "/a/demo", 1)
        grp = btm.get_batch_task_group_info(gid)
        assert btm.get_group_actual_path(grp) == "/a/demo/demo"
        assert grp["save_path"] == "/a/demo"
        assert grp["folder_name"] == "demo"
        assert grp["effective_target_path"] == "/a/demo/demo"

        assert btm.update_group_target_path(gid, "/a/demo", target_folder_name="demo", target_cid="cid_sub") is True
        grp2 = btm.get_batch_task_group_info(gid)
        assert btm.get_group_actual_path(grp2) == "/a/demo/demo"

        # Explicit fallback clears target_folder_name -> /a/demo
        assert btm.update_group_target_path(gid, "/a/demo", target_folder_name="", target_cid="cid_parent") is True
        grp3 = btm.get_batch_task_group_info(gid)
        assert btm.get_group_actual_path(grp3) == "/a/demo"
        assert grp3["folder_name"] == ""
        assert grp3["target_cid"] == "cid_parent"

        # Missing group returns False (and raises when strict=True)
        assert btm.update_group_target_path("nonexistent_gid", "/a/demo") is False
        with pytest.raises(RuntimeError):
            btm.update_group_target_path("nonexistent_gid", "/a/demo", strict=True)

        # 2. R2 P1-09: Legacy migration MUST NOT merge target /a into existing group at /a/b!
        mag = "magnet:?xt=urn:btih:" + "c" * 40
        gid_ab = btm.create_batch_task_group("b", "/a", 1)
        btm.save_batch_task_items(gid_ab, [{"link": mag}])
        with SqlLiteLib() as sqlite:
            sqlite.execute_strict("UPDATE batch_task_item SET status='failed' WHERE group_id=?", (gid_ab,))
            sqlite.execute_strict(
                """
                CREATE TABLE offline_task (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT,
                    magnet TEXT,
                    save_path TEXT,
                    is_download INTEGER DEFAULT 0,
                    created_at TEXT
                )
                """
            )
            sqlite.execute_strict(
                "INSERT INTO offline_task (title, magnet, save_path, is_download) VALUES ('LegacyA', ?, '/a', 0)",
                (mag,),
            )

        migrated = btm.migrate_legacy_offline_tasks()
        assert migrated == 1
        with SqlLiteLib() as sqlite:
            groups = sqlite.query_all_strict("SELECT * FROM batch_task_group WHERE save_path = '/a'")
            legacy_row = sqlite.query_all_strict("SELECT is_download FROM offline_task")[0]
        actual_paths = sorted(btm.get_group_actual_path(g) for g in groups)
        assert actual_paths == ["/a", "/a/b"]  # Distinct groups preserved!
        assert legacy_row["is_download"] == 2
    finally:
        init.DB_FILE, init.logger = old_db, old_logger


# ── R2 P1-10: set_tokens returns bool & companion meta blocks mtime rollback ─

def test_r2_p1_10_set_tokens_bool_and_companion_meta_blocks_mtime_rollback(tmp_path):
    old_tok, old_logger = init.TOKEN_FILE, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        assert client.set_tokens("acc_v1", "ref_v1", persist=True) is True

        # Main file keeps exact 2-key format; companion meta stores version + sha256 prefix
        main_data = json.loads(open(init.TOKEN_FILE, "r", encoding="utf-8").read())
        assert main_data == {"access_token": "acc_v1", "refresh_token": "ref_v1"}
        meta_path = client._token_meta_path(init.TOKEN_FILE)
        assert os.path.exists(meta_path)
        meta_data = json.loads(open(meta_path, "r", encoding="utf-8").read())
        assert meta_data["token_version"] == 1
        assert meta_data["refresh_sha256_prefix"] == client._token_fingerprint("ref_v1")

        # Disk failure propagates False from set_tokens() and keeps memory tokens intact
        with patch.object(client, "save_token_to_file", side_effect=OSError("disk full")):
            assert client.set_tokens("acc_v2", "ref_v2", persist=True) is False
        assert client._persist_pending is True
        assert client.access_token == "acc_v2"
        assert client.refresh_token == "ref_v2"
        assert "disk full" in client.last_persist_error

        # Persist v2 cleanly, then simulate stale disk file with v1 + bumped future mtime
        assert client._persist_tokens_locked() is True
        assert client._persist_pending is False

        open(init.TOKEN_FILE, "w", encoding="utf-8").write(
            json.dumps({"access_token": "acc_v1", "refresh_token": "ref_v1"})
        )
        future_ts = time.time() + 3600
        os.utime(init.TOKEN_FILE, (future_ts, future_ts))

        # refresh_access_token MUST NOT roll back to retired ref_v1 even with newer mtime!
        posted_refresh = []

        class _FakeResp:
            status_code = 200
            text = ""

            def json(self):
                return {"data": {"access_token": "acc_v3", "refresh_token": "ref_v3"}}

        def _fake_post(_url, headers=None, data=None, timeout=None):
            posted_refresh.append(data["refresh_token"])
            return _FakeResp()

        client._http_post = _fake_post
        assert client.refresh_access_token(failed_access_token="acc_v2") is True
        assert posted_refresh == ["ref_v2"]
        assert client.refresh_token == "ref_v3"
    finally:
        init.TOKEN_FILE, init.logger = old_tok, old_logger


# ── R2 P1-16: Cookie QR concurrent start seq order & 180s timeout discard ────

def test_r2_p1_16_cookie_qr_concurrent_order_and_180s_timeout_discard(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "ce_r2_16.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. Concurrent start ordering: Req 1 enters first (seq=1) but finishes HTTP AFTER Req 2 (seq=2)
        req1_entered = threading.Event()
        req2_finished = threading.Event()
        results = {}

        def _ordered_token(app="alipaymini"):
            if not req1_entered.is_set():
                req1_entered.set()
                assert req2_finished.wait(timeout=3.0)
                return {"data": {"uid": "uid_slow_1", "time": 1, "sign": "s1"}}
            return {"data": {"uid": "uid_fast_2", "time": 2, "sign": "s2"}}

        def _run1():
            results["s1"] = ce.start_cookie_qr_session("alipaymini", client_ip="127.0.0.1", start_poller=False)

        def _run2():
            assert req1_entered.wait(timeout=3.0)
            results["s2"] = ce.start_cookie_qr_session("alipaymini", client_ip="127.0.0.1", start_poller=False)
            req2_finished.set()

        with patch.object(ce.P115Client, "login_qrcode_token", side_effect=_ordered_token):
            t1 = threading.Thread(target=_run1)
            t2 = threading.Thread(target=_run2)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        assert results["s1"]["status"] == "cancelled"
        assert results["s2"]["status"] == "waiting"

        # 2. Timeout (>180s) during login_qrcode_scan_result MUST discard cookie and mark expired!
        ce.reset_cloud_extract_runtime()
        with patch.object(ce.P115Client, "login_qrcode_token", return_value={"data": {"uid": "qr_exp", "time": 1, "sign": "s"}}):
            sess = ce.start_cookie_qr_session("alipaymini", start_poller=False)
        sid = sess["session_id"]

        def _slow_scan_result(_uid, app="alipaymini"):
            # Simulate wall clock advancing past 180s expires_at before commit!
            with ce._qr_lock:
                ce._qr_sessions[sid]["expires_at"] = time.time() - 5.0
            return {
                "state": 1,
                "data": {"cookie": {"UID": "888888_R2_9", "CID": "expired_cid", "SEID": "expired_seid"}},
            }

        with patch.object(ce.P115Client, "login_qrcode_scan_status", return_value={"state": 1, "data": {"status": 2}}), \
             patch.object(ce.P115Client, "login_qrcode_scan_result", side_effect=_slow_scan_result), \
             patch.object(ce.P115Client, "user_my_info", return_value={"state": True, "data": {"user_id": "888888", "user_name": "demo"}}):
            ce._poll_cookie_qr_session(sid)

        assert ce.get_cookie_qr_status(sid)["status"] == "expired"
        assert ce._read_cookie_record() is None
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── R2 P1-17: Strict state, no data.status=4 ready, empty data={} -> 503 ─────

def test_r2_p1_17_cloud_extract_strict_state_no_status4_fallback_and_empty_progress_503(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "ce_r2_17.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. state="false" and state="0" MUST be rejected (NEVER truthy in Python!)
        for bad_state in ("false", "0", "False", False, 0, "true", "yes"):
            with pytest.raises(ce.CloudExtractError):
                ce._normalize_push_status("pc1", {"state": bad_state, "data": {"unzip_status": 4}})
            with pytest.raises(ce.CloudExtractError):
                ce._normalize_extract_progress("eid1", {"state": bad_state, "data": {"percent": 50}})

        # 2. Missing unzip_status with data.status=4 MUST NOT report ready=True!
        st = ce._normalize_push_status("pc1", {"state": True, "data": {"status": 4}})
        assert st["ready"] is False
        assert st["status"] != "ready"
        assert st["unzip_status"] is None

        # 3. state=True with empty progress data={} raises 503 ExtractStatusUnavailableError (NEVER 409!)
        with pytest.raises(ce.ExtractStatusUnavailableError) as exc_prog:
            ce._normalize_extract_progress("eid1", {"state": True, "data": {}})
        assert exc_prog.value.status_code == 503

        ce._active_extract = {
            "extract_id": "old_eid",
            "pick_code": "pc_old",
            "archive_name": "old.zip",
            "status": "running",
            "percent": 10,
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        fake_client = MagicMock()
        fake_client.extract_progress.return_value = {"state": True, "data": {}}
        with patch.object(ce, "_require_extract_client", return_value=fake_client):
            with pytest.raises(ce.ExtractStatusUnavailableError) as exc_start:
                ce.start_extract("pc_new", to_pid="0")
        assert exc_start.value.status_code == 503
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── R2 P1-19: Tampered ZIP EOCD vs actual PK\x01\x02 CD records fail closed ──

def test_r2_p1_19_zip_tampered_eocd_and_cd_fail_closed(tmp_path):
    import struct
    from app.utils import archive_link_parser as alp
    from app.utils import file_link_parser as flp

    raw_buf = io.BytesIO()
    with zipfile.ZipFile(raw_buf, "w") as zf:
        for i in range(6):
            zf.writestr(f"f{i}.txt", f"magnet:?xt=urn:btih:{str(i) * 40}\n")
    valid_bytes = bytearray(raw_buf.getvalue())

    # Tamper EOCD declared disk_entries (offset +8) and total_entries (offset +10) from 6 down to 1!
    eocd_pos = valid_bytes.rfind(b"PK\x05\x06")
    assert eocd_pos != -1
    struct.pack_into("<HH", valid_bytes, eocd_pos + 8, 1, 1)

    tampered_path = str(tmp_path / "tampered_eocd.zip")
    with open(tampered_path, "wb") as f:
        f.write(valid_bytes)

    ok_pre, _entries, _cd_size, reject_reason = flp.preflight_zip_central_directory(tampered_path, max_entries=100)
    assert ok_pre is False
    assert reject_reason == "central_directory_count_mismatch"

    # Also verify parse_archive_links fails closed BEFORE constructing zipfile.ZipFile!
    with patch("app.utils.archive_link_parser.zipfile.ZipFile", side_effect=AssertionError("ZipFile must not open tampered archive")):
        res = alp.parse_archive_links(tampered_path, max_scan_entries=3)
    assert res.links == []
    assert res.truncated_reason in ("entry_count_limit", "central_directory_count_mismatch")


# ── R2 P1-20: HTTP URL containing btih= query preserves case-sensitive paths ─

def test_r2_p1_20_http_url_with_btih_query_preserves_case():
    from app.core.open_115_offline import build_offline_task_index, canonical_offline_key, lookup_offline_task
    from app.utils import file_link_parser as flp

    btih_hex = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    u_upper = f"http://example.com/Path/A.torrent?btih={btih_hex}"
    u_lower = f"http://example.com/Path/a.torrent?btih={btih_hex}"
    u_mag_upper = f"magnet:?xt=urn:btih:{btih_hex}"
    u_mag_lower = f"magnet:?xt=urn:btih:{btih_hex.lower()}"

    k_upper = flp.canonicalize_download_link(u_upper)
    k_lower = flp.canonicalize_download_link(u_lower)
    assert not k_upper.startswith("btih:")
    assert not k_lower.startswith("btih:")
    assert k_upper != k_lower
    assert canonical_offline_key(u_upper) == k_upper
    assert canonical_offline_key(u_lower) == k_lower

    # Real magnet links still collapse by BTIH
    assert canonical_offline_key(u_mag_upper) == f"btih:{btih_hex.lower()}"
    assert canonical_offline_key(u_mag_lower) == f"btih:{btih_hex.lower()}"

    pairs, _ = flp.extract_links_from_txt_content(f"{u_upper}\n{u_lower}\n")
    extracted_urls = [u for _, u in pairs]
    assert extracted_urls == [u_upper, u_lower]

    idx = build_offline_task_index([{"url": u_upper, "name": "A"}])
    assert lookup_offline_task(idx, u_upper) is not None
    assert lookup_offline_task(idx, u_lower) is None


# ── R2 P1-21: message_queue init failure rejects enqueue & always shuts down ─

def test_r2_p1_21_message_queue_init_failure_rejects_enqueue_and_shuts_down(tmp_path):
    from app.utils import message_queue as mq

    old_loop, old_bot, old_q, old_logger = mq.global_loop, mq.global_bot, mq.message_queue, init.logger
    init.logger = _CaptureLogger()
    mq.global_loop = None
    mq.global_bot = None
    mq.message_queue = None
    try:
        # 1. queue_worker initialize() fails -> globals NOT published, ready_event set, shutdown called, enqueue returns False
        qw_events = []

        class _FailingInitBot:
            def __init__(self, *a, **kw):
                pass

            async def initialize(self):
                qw_events.append("init_attempt")
                raise TimeoutError("connect timed out during initialize")

            async def shutdown(self):
                qw_events.append("shutdown_called")

        async def _run_failed_qw():
            loop = asyncio.get_running_loop()
            ready_evt = asyncio.Event()
            with patch.object(mq, "Bot", _FailingInitBot):
                with pytest.raises(TimeoutError):
                    await mq.queue_worker(loop, "123456:FakeTok123456789012345", ready_event=ready_evt)
            assert ready_evt.is_set() is True
            assert mq.global_loop is None
            assert mq.global_bot is None
            assert mq.message_queue is None
            assert mq.add_task_to_queue(1001, None, "hello") is False

        asyncio.run(_run_failed_qw())
        assert qw_events == ["init_attempt", "shutdown_called"]

        # 2. send_document_via_bot calls shutdown() even when initialize() raises!
        doc_events = []

        class _FailingDocBot:
            def __init__(self, *a, **kw):
                pass

            async def initialize(self):
                doc_events.append("doc_init_fail")
                raise TimeoutError("doc bot init timed out")

            async def send_document(self, **kw):
                doc_events.append("doc_send_should_not_run")

            async def shutdown(self):
                doc_events.append("doc_shutdown")

        doc_file = str(tmp_path / "err.txt")
        open(doc_file, "w", encoding="utf-8").write("err")
        with patch.object(mq, "Bot", _FailingDocBot), \
             patch.object(init, "get_bot_token", return_value="123456:FakeTok123456789012345"):
            with pytest.raises(TimeoutError):
                mq.send_document_via_bot(1001, doc_file)
        assert doc_events == ["doc_init_fail", "doc_shutdown"]
    finally:
        mq.global_loop, mq.global_bot, mq.message_queue, init.logger = old_loop, old_bot, old_q, old_logger


# ── R2 P1-24: Logger redacts URL embedded credentials & sensitive query params ─

def test_r2_p1_24_logger_redacts_url_credentials_and_sensitive_query_params():
    from app.utils.logger import redact_secret_text

    raw_line = (
        "Fetching https://admin_user:S3cr3tP@ss!@emby.example.com:8096/Items"
        "?passkey=pk_secret_98765&token=tok_abc123&api_key=ak_456&sig=deadbeef99"
        "&signature=sig_xyz&auth=auth_val&pwd=my_pwd&password=my_pass&cookie=sid_111&safe=1"
    )
    redacted = redact_secret_text(raw_line)
    for leaked in (
        "admin_user",
        "S3cr3tP",
        "pk_secret_98765",
        "tok_abc123",
        "ak_456",
        "deadbeef99",
        "sig_xyz",
        "auth_val",
        "my_pwd",
        "my_pass",
        "sid_111",
    ):
        assert leaked not in redacted, f"Secret leaked after redaction: {leaked} in {redacted}"
    assert "https://***:***@emby.example.com:8096/Items" in redacted
    assert "safe=1" in redacted


# ══════════════════════════════════════════════════════════════════════════════
# Astra 6.3 Round 3 Final Re-Audit Core/Engine Regression Tests
# ══════════════════════════════════════════════════════════════════════════════

# ── R3 P0-02 + P1-15: create_dir_for_file_with_id no CID spoof & clean_policy whitelist ─

def test_r3_p0_02_p1_15_create_dir_no_spoof_cid_and_clean_switch_whitelist():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()

        # 1. create_dir_for_file_with_id returns exact CID from /open/folder/add response
        client.get_file_info = MagicMock(return_value={"file_id": "1001"})
        client._make_api_request = MagicMock(return_value={
            "code": 0,
            "state": True,
            "data": {"file_id": "777"},
        })
        ok, created_new, dir_cid = client.create_dir_for_file_with_id("/dl", "SubNew")
        assert (ok, created_new, dir_cid) == (True, True, "777")
        assert client.get_file_info.call_count == 1
        assert client.get_file_info.call_args.args == ("/dl",)

        # 2. When /open/folder/add omits CID, MUST return "" and NEVER re-query child path to spoof CID
        client.get_file_info.reset_mock()
        client._make_api_request = MagicMock(return_value={"code": 0, "state": True, "data": {}})
        ok2, created_new2, dir_cid2 = client.create_dir_for_file_with_id("/dl", "SubNoCid")
        assert (ok2, created_new2, dir_cid2) == (True, True, "")
        assert client.get_file_info.call_count == 1  # ONLY parent lookup; NEVER queries "/dl/SubNoCid"!

        # 3. code==20004 (already exists) returns created_new=False
        client._make_api_request = MagicMock(return_value={"code": 20004, "state": False})
        assert client.create_dir_for_file_with_id("/dl", "SubOld") == (True, False, "")

        # 4. R3 P1-15: clean_policy.switch strict whitelist
        for enabled_val in (True, "on", "ON", " On ", "true", "TRUE", "True"):
            assert client._is_clean_policy_enabled({"switch": enabled_val}) is True
        for disabled_val in (False, "off", "OFF", "false", "FALSE", "yes", "YES", "1", "0", "enable", "maybe", 1, 2, 0, None, "", [], {}):
            assert client._is_clean_policy_enabled({"switch": disabled_val}) is False, f"Unexpectedly enabled: {disabled_val!r}"

        # Unknown string / numeric switch does not delete anything in auto_clean / batch_auto_clean
        client._batch_delete_files = MagicMock()
        client.get_file_info = MagicMock(return_value={"file_id": "2001"})
        client.get_file_list = MagicMock(return_value={"count": 1, "data": [{"fid": "3001", "fn": "junk.txt", "fc": "1", "fs": 10}]})
        for bad_switch in ("yes", "1", 1, "enabled", "maybe", None):
            init.bot_config = {"clean_policy": {"switch": bad_switch, "less_than": "100M"}}
            client.auto_clean("/dl/Sub", expected_dir_cid="2001", verified_new_file_ids={"3001"})
            client.batch_auto_clean("/dl/Sub", ["Sub"], is_dedicated_folder=True, expected_dir_cid="2001", verified_new_file_ids={"3001"})
        client._batch_delete_files.assert_not_called()
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── R3 P1-01: strict pagination rejects missing count, count drift (3->4), dup/short count ─

def test_r3_p1_01_strict_pagination_missing_count_drift_and_dedup():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        client.get_file_info = MagicMock(return_value={"file_id": "100", "file_name": "Movies"})
        client.get_file_info_by_id = MagicMock(return_value={"file_id": "100", "file_name": "Movies", "parent_id": "0"})

        # 1. Missing count in dict response -> complete=False and get_sync_dir raises SyncDirFetchError
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "data": [{"fid": "1001", "fn": "a.mp4", "pid": "100", "fc": "1", "fs": 10}],
        })
        items_miss, complete_miss = client.get_file_list_all_pages("100", strict=True)
        assert complete_miss is False
        with pytest.raises(SyncDirFetchError):
            client.get_sync_dir("/Movies")

        # auto_clean with dict response missing count MUST abort deletion
        init.bot_config = {"clean_policy": {"switch": "on", "less_than": "100M"}}
        client._batch_delete_files = MagicMock()
        client.get_file_list = MagicMock(return_value={
            "data": [{"fid": "1001", "fn": "junk.txt", "fc": "1", "fs": 10}],
        })
        client.auto_clean("/Movies", expected_dir_cid="100", verified_new_file_ids={"1001"})
        client._batch_delete_files.assert_not_called()
        del client.__dict__["get_file_list"]

        # 2. Cross-page count drift (3 -> 4) -> complete=False & SyncDirFetchError
        client._get_file_list_raw_response = MagicMock(side_effect=[
            {
                "code": 0,
                "count": 3,
                "data": [
                    {"fid": "1001", "fn": "a.mp4", "pid": "100"},
                    {"fid": "1002", "fn": "b.mp4", "pid": "100"},
                ],
            },
            {
                "code": 0,
                "count": 4,
                "data": [
                    {"fid": "1003", "fn": "c.mp4", "pid": "100"},
                ],
            },
        ])
        _, complete_drift = client.get_file_list_all_pages("100", limit=2, strict=True)
        assert complete_drift is False

        client._get_file_list_raw_response = MagicMock(side_effect=[
            {"code": 0, "count": 1001, "data": [{"fid": str(10000 + i), "fn": f"v{i}.mp4", "pid": "100"} for i in range(1000)]},
            {"code": 0, "count": 1002, "data": [{"fid": "20000", "fn": "v1000.mp4", "pid": "100"}]},
        ])
        with pytest.raises(SyncDirFetchError):
            client.get_sync_dir("/Movies")

        # 3. Duplicate IDs reducing unique count below declared count -> complete=False
        client._get_file_list_raw_response = MagicMock(side_effect=[
            {"code": 0, "count": 3, "data": [{"fid": "1001", "fn": "a.mp4", "pid": "100"}, {"fid": "1002", "fn": "b.mp4", "pid": "100"}]},
            {"code": 0, "count": 3, "data": [{"fid": "1001", "fn": "a.mp4", "pid": "100"}, {"fid": "1002", "fn": "b.mp4", "pid": "100"}]},
        ])
        _, complete_dup = client.get_file_list_all_pages("100", limit=2, strict=True)
        assert complete_dup is False

        # 4. Exact unique count matching stable declared count -> complete=True
        client._get_file_list_raw_response = MagicMock(side_effect=[
            {"code": 0, "count": 3, "data": [{"fid": "1001", "fn": "a.mp4", "pid": "100"}, {"fid": "1002", "fn": "b.mp4", "pid": "100"}]},
            {"code": 0, "count": 3, "data": [{"fid": "1003", "fn": "c.mp4", "pid": "100"}]},
        ])
        items_ok, complete_ok = client.get_file_list_all_pages("100", limit=2, strict=True)
        assert complete_ok is True
        assert [x["fid"] for x in items_ok] == ["1001", "1002", "1003"]
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── R3 P1-06: Request-scoped immutable offline submit detail prevents concurrent overwrite ─

def test_r3_p1_06_concurrent_offline_submit_request_scoped_detail():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_a = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        u_b = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        client.get_file_info = MagicMock(return_value={"file_id": "99"})

        a_in_10008 = threading.Event()
        b_finished = threading.Event()

        def _fake_api(method, url, params=None, data=None, headers=None):
            urls_val = (data or {}).get("urls", "")
            if u_a in urls_val:
                return {"state": False, "code": 10008, "message": "任务已存在"}
            if u_b in urls_val:
                assert a_in_10008.wait(timeout=5.0)
                return {
                    "state": True,
                    "code": 0,
                    "data": [{"state": True, "code": 0, "url": u_b, "info_hash": "b" * 40}],
                }
            return {"state": False, "code": 500}

        def _fake_lookup(target_urls, max_pages=None, use_cache=True, scan_all_pages=False):
            # Signal Thread B to run & finish while Thread A is still inside 10008 resolution
            a_in_10008.set()
            assert b_finished.wait(timeout=5.0)
            return {
                "tasks": [{"url": u_a, "info_hash": "a" * 40, "status": 0, "wp_path_id": "99", "name": "ExistingA"}],
                "complete": True,
                "error": None,
                "pages_fetched": 1,
                "page_count": 1,
            }

        client._make_api_request = MagicMock(side_effect=_fake_api)
        client.get_offline_tasks_for_links_checked = MagicMock(side_effect=_fake_lookup)

        out = {}

        def _run_a():
            out["a"] = client.offline_download_specify_path_batch_with_detail([u_a], "/dl/A")

        def _run_b():
            res_b = client.offline_download_specify_path_batch_with_detail([u_b], "/dl/B")
            out["b"] = res_b
            b_finished.set()

        t_a = threading.Thread(target=_run_a)
        t_b = threading.Thread(target=_run_b)
        t_a.start()
        t_b.start()
        t_a.join(timeout=10.0)
        t_b.join(timeout=10.0)
        assert not t_a.is_alive() and not t_b.is_alive()

        # Thread A's request-scoped detail MUST remain completely intact despite Thread B running concurrently!
        det_a = out["a"]
        det_b = out["b"]
        assert det_a["ok"] is True
        assert isinstance(det_a["newly_created_urls"], tuple)
        assert det_a["newly_created_urls"] == ()
        assert det_a["preexisting_urls"] == (u_a,)
        assert det_a["existing_active_urls"] == (u_a,)
        assert det_a["results"][0]["owned_by_current_submit"] is False

        assert det_b["ok"] is True
        assert det_b["newly_created_urls"] == (u_b,)
        assert det_b["preexisting_urls"] == ()
        assert det_b["results"][0]["owned_by_current_submit"] is True

        # Single-URL variant also returns request-local immutable detail
        client._make_api_request = MagicMock(
            return_value={
                "state": True,
                "code": 0,
                "data": [{"state": True, "code": 0, "url": u_b, "info_hash": "b" * 40}],
            }
        )
        single_det = client.offline_download_specify_path_with_detail(u_b, "/dl/B")
        assert single_det["ok"] is True
        assert single_det["newly_created_urls"] == (u_b,)
        assert single_det["results"][0]["owned_by_current_submit"] is True

        # Missing per-item evidence (data=[]) MUST NOT fabricate owned_by_current_submit=True!
        client._make_api_request = MagicMock(return_value={"state": True, "code": 0, "data": []})
        empty_det = client.offline_download_specify_path_with_detail(u_b, "/dl/B")
        assert empty_det["ok"] is True
        assert empty_det["newly_created_urls"] == ()
        assert empty_det["results"][0]["owned_by_current_submit"] is False
    finally:
        init.logger = old_logger


# ── R3 P1-07: Offline duplicate pages & cross-page count drift -> complete=False ─

def test_r3_p1_07_offline_duplicate_page_and_count_drift_fail_closed(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr

    old_db, old_logger, old_oa = init.DB_FILE, init.logger, init.openapi_115
    init.DB_FILE = str(tmp_path / "r3_p1_07.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        client = _make_clean_client()
        u_missing = "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc"
        dup_task = {"url": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111", "info_hash": "1" * 40, "status": 2}

        # 1. R3 probe: 2 pages declare count=2, page_count=2, but page 2 repeats the SAME unique task -> complete=False!
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [dup_task], "count": 2, "page_count": 2},
            {"tasks": [dup_task], "count": 2, "page_count": 2},
        ])
        meta_dup = client.get_offline_tasks_for_links_checked([u_missing], max_pages=5, use_cache=False)
        assert meta_dup["complete"] is False
        assert "duplicate_or_stagnant" in (meta_dup["error"] or "")

        # 2. Cross-page count drift (2 -> 3) -> complete=False!
        other_task = {"url": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222", "info_hash": "2" * 40, "status": 2}
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [dup_task], "count": 2, "page_count": 2},
            {"tasks": [other_task], "count": 3, "page_count": 2},
        ])
        meta_drift = client.get_offline_tasks_for_links_checked([u_missing], max_pages=5, use_cache=False)
        assert meta_drift["complete"] is False
        assert "count_drift" in (meta_drift["error"] or "")

        # 3. End-to-end _process_retry_group defers missing link on duplicate page (no dead, no retry_count++, no resubmit)
        gid = btm.create_batch_task_group("Folder", "/dl", 1)
        btm.save_batch_task_items(gid, [{"link": u_missing}])
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [dup_task], "count": 2, "page_count": 2},
            {"tasks": [dup_task], "count": 2, "page_count": 2},
            {"tasks": [dup_task], "count": 2, "page_count": 2},
            {"tasks": [dup_task], "count": 2, "page_count": 2},
        ])
        client.offline_download_specify_path_batch = MagicMock()
        client.offline_download_specify_path = MagicMock()
        init.openapi_115 = client

        due = btm.get_due_retry_tasks(gid)
        res = btr._process_retry_group(gid, due)
        assert res["deferred_unknown"] == 1
        assert res["newly_dead"] == 0
        assert res["submitted"] == 0
        client.offline_download_specify_path_batch.assert_not_called()
        client.offline_download_specify_path.assert_not_called()

        items = btm.get_batch_task_items(gid)
        assert items[0]["status"] == "failed"
        assert items[0]["retry_count"] == 0
    finally:
        init.DB_FILE, init.logger, init.openapi_115 = old_db, old_logger, old_oa


# ── R3 P1-08: Explicit 'path_unconfirmed' blocks auto-retry & orphan recovery ─

def test_r3_p1_08_path_unconfirmed_blocks_retry_and_orphan_recovery(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr

    old_db, old_logger, old_oa = init.DB_FILE, init.logger, init.openapi_115
    init.DB_FILE = str(tmp_path / "r3_p1_08.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:dddddddddddddddddddddddddddddddddddddddd"
        u2 = "magnet:?xt=urn:btih:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        gid = btm.create_batch_task_group("SubFolder", "/dl", 2)
        btm.save_batch_task_items(gid, [{"link": u1}, {"link": u2}])

        # Mark group & items as path_unconfirmed
        affected = btm.mark_group_items_path_unconfirmed(gid, "fallback target path write failed")
        assert affected == 2

        grp = btm.get_batch_task_group_info(gid)
        items = btm.get_batch_task_items(gid)
        assert grp["status"] == "path_unconfirmed"
        assert all(it["status"] == "path_unconfirmed" for it in items)
        assert all(it["next_retry_at"] is None for it in items)

        # mark_pending_items_failed MUST NOT convert them back to failed
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 0
        assert all(it["status"] == "path_unconfirmed" for it in btm.get_batch_task_items(gid))

        # All retry & orphan query APIs MUST exclude path_unconfirmed
        assert btm.get_pending_retry_tasks() == []
        assert btm.get_due_retry_tasks(gid) == []
        assert btm.get_orphaned_pending_tasks(stale_seconds=0) == []
        assert btm.get_pending_items_for_group(gid) == []

        # Retry & orphan recovery engines MUST NOT touch or resubmit path_unconfirmed items
        client = _make_clean_client()
        client.offline_download_specify_path_batch = MagicMock()
        client.offline_download_specify_path = MagicMock()
        init.openapi_115 = client

        rec = btr.recover_orphaned_pending_tasks(startup=True)
        assert rec["scanned"] == 0
        manual = btr.retry_batch_group_now(gid)
        assert manual["ok"] is False
        assert "目标目录尚未确认" in manual["message"]
        client.offline_download_specify_path_batch.assert_not_called()
        client.offline_download_specify_path.assert_not_called()

        # Explicit path repair with restore_path_unconfirmed=True restores items to retryable failed
        repaired = btm.update_group_target_path(
            gid,
            "/dl",
            target_folder_name="",
            target_cid="cid_parent",
            restore_path_unconfirmed=True,
        )
        assert repaired is True
        grp2 = btm.get_batch_task_group_info(gid)
        items2 = btm.get_batch_task_items(gid)
        assert grp2["effective_target_path"] == "/dl"
        assert all(it["status"] == "failed" for it in items2)
        assert len(btm.get_due_retry_tasks(gid)) == 2
    finally:
        init.DB_FILE, init.logger, init.openapi_115 = old_db, old_logger, old_oa


# ── R3 P1-10: token_version > 0 rejects unverified (version=0 / missing / corrupt / mismatch) disk tokens ─

def test_r3_p1_10_reject_unverified_or_older_disk_tokens_when_version_gt_zero(tmp_path):
    old_tok, old_logger = init.TOKEN_FILE, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        assert client.set_tokens("mem_acc_v5", "mem_ref_v5", persist=True) is True
        client._token_version = 5
        client._disk_token_version = 5
        meta_path = client._token_meta_path(init.TOKEN_FILE)

        def _expect_upstream_refresh_with(expected_ref: str, next_acc: str, next_ref: str):
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "state": True,
                "data": {"access_token": next_acc, "refresh_token": next_ref},
            }
            with patch("app.core.open_115.requests.post", return_value=mock_resp) as mock_post:
                ok = client.refresh_access_token(failed_access_token=client.access_token)
            assert ok is True
            assert mock_post.call_count == 1
            assert mock_post.call_args.kwargs["data"]["refresh_token"] == expected_ref

        # Case A: Disk has unverified tokens (version=0, .meta.json deleted) -> MUST reject disk reload!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_v0", "refresh_token": "disk_ref_v0"}, f)
        if os.path.exists(meta_path):
            os.remove(meta_path)
        _expect_upstream_refresh_with("mem_ref_v5", "mem_acc_v6", "mem_ref_v6")
        assert client.access_token == "mem_acc_v6"
        assert client.refresh_token == "mem_ref_v6"

        # Case B: Corrupt .meta.json -> MUST reject disk reload!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_corrupt", "refresh_token": "disk_ref_corrupt"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        _expect_upstream_refresh_with("mem_ref_v6", "mem_acc_v7", "mem_ref_v7")
        assert client.access_token == "mem_acc_v7"

        # Case C: High version=99 in .meta.json but SHA-256 fingerprint mismatch -> MUST reject disk reload!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_tampered", "refresh_token": "disk_ref_tampered"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 99,
                "access_sha256_prefix": "0000000000000000",
                "refresh_sha256_prefix": "1111111111111111",
            }, f)
        _expect_upstream_refresh_with("mem_ref_v7", "mem_acc_v8", "mem_ref_v8")
        assert client.access_token == "mem_acc_v8"

        # Case D: Valid fingerprint but older version (version=4 <= current version) -> MUST reject disk reload!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_old", "refresh_token": "disk_ref_old"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 4,
                "access_sha256_prefix": client._token_fingerprint("disk_acc_old"),
                "refresh_sha256_prefix": client._token_fingerprint("disk_ref_old"),
            }, f)
        _expect_upstream_refresh_with("mem_ref_v8", "mem_acc_v9", "mem_ref_v9")
        assert client.access_token == "mem_acc_v9"

        # Case E: Valid fingerprint AND strictly higher version (version=100 > current) -> ACCEPTED without HTTP call!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_v100", "refresh_token": "disk_ref_v100"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 100,
                "access_sha256_prefix": client._token_fingerprint("disk_acc_v100"),
                "refresh_sha256_prefix": client._token_fingerprint("disk_ref_v100"),
            }, f)
        with patch("app.core.open_115.requests.post", side_effect=AssertionError("should reload verified higher version")):
            assert client.refresh_access_token(failed_access_token="mem_acc_v9") is True
        assert client.access_token == "disk_acc_v100"
        assert client.refresh_token == "disk_ref_v100"
        assert client._token_version == 100
    finally:
        init.TOKEN_FILE, init.logger = old_tok, old_logger


# ── R3 P1-17: Strict unzip_status type/enum & finite percent [0, 100] bounds ─

def test_r3_p1_17_strict_unzip_status_and_percent_bounds(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "r3_p1_17.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. Invalid unzip_status values (float 4.5, bool True, unknown enum 99, non-int string "4.0") -> ExtractStatusUnavailableError
        for bad_unzip in (4.5, True, False, 99, -2, "4.0", "ready", [4]):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce._normalize_push_status("pc_1", {"state": True, "data": {"unzip_status": bad_unzip}})

        # Valid integer / integer string unzip_status still works cleanly
        ok_push = ce._normalize_push_status("pc_1", {"state": True, "data": {"unzip_status": "4"}})
        assert ok_push["ready"] is True and ok_push["percent"] == 100

        # Invalid push progress bounds -> ExtractStatusUnavailableError
        for bad_prog in (101, -1, float("nan"), float("inf"), float("-inf"), True):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce._normalize_push_status("pc_1", {"state": True, "data": {"unzip_status": 1, "progress": bad_prog}})

        # 2. Invalid extract_progress percent (101, -1, NaN, Inf, bool) or status (float/bool/unknown) -> ExtractStatusUnavailableError
        for bad_pct in (101, 100.1, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, "101", "nan"):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce._normalize_extract_progress("ext_1", {"state": True, "data": {"percent": bad_pct}})

        for bad_st in (2.5, True, False, "mystery_status", 99):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce._normalize_extract_progress("ext_1", {"state": True, "data": {"status": bad_st, "percent": 50}})

        # 3. start_extract preserves _active_extract lock when upstream returns out-of-range percent=101 (NEVER fakes completed!)
        ce._active_extract = {
            "extract_id": "ext_live_1",
            "pick_code": "pc_old",
            "archive_name": "old.zip",
            "status": "running",
            "percent": 40,
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        fake_client = MagicMock()
        fake_client.extract_progress.return_value = {"state": True, "data": {"percent": 101}}
        with patch.object(ce, "_require_extract_client", return_value=fake_client):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce.start_extract("pc_new", to_pid="0")
        # Active extract lock MUST remain running (never flipped to completed!)
        assert ce._active_extract is not None
        assert ce._active_extract["status"] == "running"
        assert ce._active_extract["percent"] == 40
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── R3-P1-02: Unified cross-TG/Web OAuth session versioning, cancel & unique QR file ─

def test_r3_p1_02_unified_oauth_session_version_and_unique_qr(tmp_path):
    old_tok, old_img, old_logger = init.TOKEN_FILE, init.IMAGE_PATH, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.IMAGE_PATH = str(tmp_path / "qr_imgs")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()

        # 1. Cross-channel OAuth session superseding (TG session 1 superseded by Web session 2)
        ver1, evt1 = client.begin_oauth_session()
        ver2, evt2 = client.begin_oauth_session()
        assert ver2 > ver1
        assert evt1.is_set() is True
        assert evt2.is_set() is False

        ok2, reason2 = client.commit_oauth_tokens(
            ver2,
            "acc_web_new",
            "ref_web_new",
            deadline=time.time() + 60.0,
            cancel_event=evt2,
            persist=True,
        )
        assert (ok2, reason2) == (True, "ok")
        assert client.access_token == "acc_web_new"

        # Late commit from superseded session 1 MUST be rejected!
        ok1, reason1 = client.commit_oauth_tokens(
            ver1,
            "acc_tg_stale",
            "ref_tg_stale",
            deadline=time.time() + 60.0,
            cancel_event=evt1,
            persist=True,
        )
        assert ok1 is False
        assert reason1 == "session_superseded"
        assert client.access_token == "acc_web_new"
        assert client.refresh_token == "ref_web_new"

        # Replay of already committed session 2 MUST also be rejected!
        ok_replay, reason_replay = client.commit_oauth_tokens(
            ver2,
            "acc_replay",
            "ref_replay",
            deadline=time.time() + 60.0,
            persist=True,
        )
        assert ok_replay is False
        assert reason_replay == "session_superseded"

        # 2. Expired deadline MUST be rejected!
        ver3, evt3 = client.begin_oauth_session()
        ok_exp, reason_exp = client.commit_oauth_tokens(
            ver3,
            "acc_expired",
            "ref_expired",
            deadline=time.time() - 1.0,
            cancel_event=evt3,
            persist=True,
        )
        assert ok_exp is False
        assert reason_exp == "session_expired"
        assert client.access_token == "acc_web_new"

        # 3. Explicit cancel_oauth_session blocks commit
        ver4, evt4 = client.begin_oauth_session()
        assert client.cancel_oauth_session(ver4) is True
        assert evt4.is_set() is True
        ok_c, reason_c = client.commit_oauth_tokens(
            ver4,
            "acc_cancelled",
            "ref_cancelled",
            deadline=time.time() + 60.0,
            cancel_event=evt4,
            persist=True,
        )
        assert ok_c is False
        assert reason_c in ("session_superseded", "session_cancelled")

        # 4. auth_pkce generates session-unique QR path (NOT hardcoded qrcode.png) and aborts if superseded mid-flight
        enqueued_paths = []

        def _fake_enqueue(uid, qr_path, text):
            enqueued_paths.append(qr_path)

        def _fake_post(url, **kw):
            if "authDeviceCode" in url:
                return MagicMock(status_code=200, json=lambda: {
                    "data": {"uid": "uid_1", "time": 111, "qrcode": "https://example.com/qr1", "sign": "sig_1"}
                })
            # During deviceCodeToToken, simulate a newer Web OAuth session starting & committing first!
            newer_v, newer_evt = client.begin_oauth_session()
            assert client.commit_oauth_tokens(
                newer_v, "acc_winner", "ref_winner", deadline=time.time() + 60.0, cancel_event=newer_evt
            ) == (True, "ok")
            return MagicMock(status_code=200, json=lambda: {
                "data": {"access_token": "acc_loser", "refresh_token": "ref_loser", "expires_in": 7200}
            })

        def _fake_get(url, **kw):
            return MagicMock(status_code=200, json=lambda: {"state": 1, "data": {"status": 2}})

        with patch("app.core.open_115.requests.post", side_effect=_fake_post), \
             patch("app.core.open_115.requests.get", side_effect=_fake_get), \
             patch("app.core.open_115.add_task_to_queue", side_effect=_fake_enqueue), \
             patch("app.core.open_115.time.sleep"):
            res_pkce = client.auth_pkce(1001, "100199999")

        assert res_pkce is False
        assert len(enqueued_paths) == 1
        qr_fname = os.path.basename(enqueued_paths[0])
        assert qr_fname.startswith("qrcode_oauth_") and qr_fname.endswith(".png")
        assert qr_fname != "qrcode.png"
        assert client.access_token == "acc_winner"
        assert client.refresh_token == "ref_winner"
    finally:
        init.TOKEN_FILE, init.IMAGE_PATH, init.logger = old_tok, old_img, old_logger


# ── R3-P1-03: _offline_page1_cache_data bound to token_version & account fingerprint ─

def test_r3_p1_03_offline_page1_cache_account_isolation(tmp_path):
    old_tok, old_logger = init.TOKEN_FILE, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_a = "magnet:?xt=urn:btih:1234567890abcdef1234567890abcdef12345678"
        u_b = "magnet:?xt=urn:btih:fedcba0987654321fedcba0987654321fedcba09"

        # 1. Account A populates page 1 cache
        client.set_tokens("acc_A", "ref_A", persist=False)
        calls = []

        def _fetch_by_account(page=1):
            cur_acc = client.access_token
            calls.append((cur_acc, page))
            if cur_acc == "acc_A":
                return {"tasks": [{"url": u_a, "info_hash": "1234567890abcdef1234567890abcdef12345678", "status": 2}], "count": 1, "page_count": 1}
            return {"tasks": [{"url": u_b, "info_hash": "fedcba0987654321fedcba0987654321fedcba09", "status": 2}], "count": 1, "page_count": 1}

        client.get_offline_tasks_by_page = MagicMock(side_effect=_fetch_by_account)

        res_a1 = client.get_offline_tasks_for_links_checked([u_a], use_cache=True)
        assert res_a1["complete"] is True and len(res_a1["tasks"]) == 1
        assert res_a1["tasks"][0]["url"] == u_a
        assert len(calls) == 1

        # Second call under SAME Account A hits cache
        res_a2 = client.get_offline_tasks_for_links_checked([u_a], use_cache=True)
        assert res_a2["tasks"][0]["url"] == u_a
        assert len(calls) == 1

        # Switch to Account B via set_tokens -> MUST immediately invalidate cache and fetch Account B!
        client.set_tokens("acc_B", "ref_B", persist=False)
        assert client._offline_page1_cache_data is None
        res_b1 = client.get_offline_tasks_for_links_checked([u_a], use_cache=True)
        assert len(calls) == 2 and calls[-1] == ("acc_B", 1)
        assert [t["url"] for t in res_b1["tasks"]] == [u_b]  # NEVER returns Account A's cached task!

        # 2. In-flight race: Account A fetch completes AFTER set_tokens switches to Account C -> MUST NOT backfill cache!
        client.set_tokens("acc_A", "ref_A", persist=False)
        a_started = threading.Event()
        switched_to_c = threading.Event()
        calls_race = []

        def _race_fetch(page=1):
            snap_acc = client.access_token
            calls_race.append(snap_acc)
            if snap_acc == "acc_A":
                a_started.set()
                assert switched_to_c.wait(timeout=5.0)
                return {"tasks": [{"url": u_a, "info_hash": "1234567890abcdef1234567890abcdef12345678", "status": 2}], "count": 1, "page_count": 1}
            return {"tasks": [{"url": u_b, "info_hash": "fedcba0987654321fedcba0987654321fedcba09", "status": 2}], "count": 1, "page_count": 1}

        client.get_offline_tasks_by_page = MagicMock(side_effect=_race_fetch)

        t_a = threading.Thread(target=lambda: client.get_offline_tasks_for_links_checked([u_a], use_cache=True))
        t_a.start()
        assert a_started.wait(timeout=5.0)
        client.set_tokens("acc_C", "ref_C", persist=False)
        switched_to_c.set()
        t_a.join(timeout=5.0)
        assert not t_a.is_alive()

        # Stale Account A response MUST NOT have poisoned Account C's cache!
        assert client._offline_page1_cache_data is None
        res_c = client.get_offline_tasks_for_links_checked([u_b], use_cache=True)
        assert calls_race == ["acc_A", "acc_C"]
        assert [t["url"] for t in res_c["tasks"]] == [u_b]
    finally:
        init.TOKEN_FILE, init.logger = old_tok, old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Astra 6.3 Round 4 Final Re-Audit Core & Infra Strict Negative Regression Tests
# ══════════════════════════════════════════════════════════════════════════════

# ── R4-P0-01: Auto paths forbid delete_source_file=True & protect cross-dir failed tasks ─

def test_r4_p0_01_auto_paths_forbid_delete_source_and_protect_cross_dir_failed(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r4_p0_01.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        client = _make_clean_client()
        u_fail = "magnet:?xt=urn:btih:" + "9" * 40

        # 1. R4-P0-01 exact probe: target CID=10, cloud failed task in OTHER dir CID=99 -> NEVER delete!
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_fail: {"url": u_fail, "status": -1, "percentDone": 0, "info_hash": "9" * 40, "wp_path_id": "99"},
            },
            "tasks": [],
            "complete": True,
            "error": None,
        })
        client.del_faild_offline_task = MagicMock(return_value=True)
        client._make_api_request = MagicMock(return_value={"state": True})

        with pytest.raises(NonRetryableAPIError):
            client._handle_duplicate_offline_submit_detailed(
                [u_fail],
                "https://proapi.115.com/open/offline/add_task_urls",
                "10",
                {"code": 10008, "message": "任务已存在"},
            )
        client.del_faild_offline_task.assert_not_called()

        # 2. Missing wp_path_id on cloud failed task -> NEVER delete!
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_fail: {"url": u_fail, "status": -1, "percentDone": 0, "info_hash": "9" * 40, "wp_path_id": ""},
            },
            "tasks": [],
            "complete": True,
            "error": None,
        })
        with pytest.raises(NonRetryableAPIError):
            client._handle_duplicate_offline_submit_detailed(
                [u_fail],
                "https://proapi.115.com/open/offline/add_task_urls",
                "10",
                {"code": 10008, "message": "任务已存在"},
            )
        client.del_faild_offline_task.assert_not_called()

        # 3a. Same-dir CID=10 historical failed WITHOUT verified ownership proof -> MUST NOT be deleted!
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_fail: {"url": u_fail, "status": -1, "percentDone": 0, "info_hash": "9" * 40, "wp_path_id": "10"},
            },
            "tasks": [],
            "complete": True,
            "error": None,
        })
        with pytest.raises(NonRetryableAPIError):
            client._handle_duplicate_offline_submit_detailed(
                [u_fail],
                "https://proapi.115.com/open/offline/add_task_urls",
                "10",
                {"code": 10008, "message": "任务已存在"},
            )
        client.del_faild_offline_task.assert_not_called()

        # 3b. Same-dir CID=10 confirmed failed WITH explicit verified owned_info_hashes ->
        #     deletes task record ONLY with delete_source_file=False!
        with patch("app.core.open_115_offline.time.sleep"):
            ok, det = client._handle_duplicate_offline_submit_detailed(
                [u_fail],
                "https://proapi.115.com/open/offline/add_task_urls",
                "10",
                {"code": 10008, "message": "任务已存在"},
                owned_info_hashes={"9" * 40},
            )
        assert ok is True
        client.del_faild_offline_task.assert_called_once_with("9" * 40, delete_source_file=False)

        # 4. _safe_del_cloud unconditionally overrides delete_source=True -> delete_source_file=False,
        #    and refuses unowned / cross-dir / missing-wp records!
        fake_115 = MagicMock()
        init.openapi_115 = fake_115
        # Cross-dir -> refused
        assert btr._safe_del_cloud(
            {"info_hash": "ih_xdir", "status": -1, "percentDone": 0, "wp_path_id": "99"},
            delete_source=True,
            expected_wp_path_id="10",
            owned_by_current_submit=True,
        ) is False
        # Missing wp_path_id -> refused
        assert btr._safe_del_cloud(
            {"info_hash": "ih_nowp", "status": -1, "percentDone": 0},
            delete_source=True,
            expected_wp_path_id="10",
            owned_by_current_submit=True,
        ) is False
        # Unowned -> refused
        assert btr._safe_del_cloud(
            {"info_hash": "ih_unowned", "status": -1, "percentDone": 0, "wp_path_id": "10"},
            delete_source=True,
            expected_wp_path_id="10",
            owned_by_current_submit=False,
        ) is False
        fake_115.del_faild_offline_task.assert_not_called()

        # Owned + same-dir + confirmed failed -> deletes with delete_source_file=False EVEN IF delete_source=True!
        assert btr._safe_del_cloud(
            {"info_hash": "ih_owned_same", "status": -1, "percentDone": 0, "wp_path_id": "10"},
            delete_source=True,
            expected_wp_path_id="10",
            owned_by_current_submit=True,
        ) is True
        fake_115.del_faild_offline_task.assert_called_once_with("ih_owned_same", delete_source_file=False)

        # 5. Retry at cap (dead transition) with owned + matching account/hash + same-dir failed task
        #    NEVER passes delete_source_file=True
        c_dead = _make_clean_client()
        c_dead.set_tokens("dead_acc_v1", "dead_ref_v1", persist=False)
        dead_ver, dead_fp = c_dead._current_account_cache_scope()
        gid = btm.create_batch_task_group("DeadGrp", "/dl", 1)
        btm.save_batch_task_items(gid, [{
            "link": u_fail,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "cloud_info_hash": "9" * 40,
            "account_fingerprint": dead_fp,
            "account_token_version": dead_ver,
        }])
        now = int(time.time())
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))
            sq.execute_strict(
                "UPDATE batch_task_item SET status='failed', retry_count=5, current_wait=86400, last_retry_at=?, next_retry_at=? WHERE group_id=?",
                (now - 90000, now - 10, gid),
            )
        c_dead.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"url": u_fail, "info_hash": "9" * 40, "status": -1, "percentDone": 0, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        c_dead.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = c_dead
        with patch.object(btr, "send_retry_summary"):
            res_dead = btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        assert res_dead["newly_dead"] == 1
        c_dead.del_faild_offline_task.assert_called_once_with("9" * 40, delete_source_file=False)
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R4 P0-02: Strict self-CID match, dedicated verified_ids required, strict page-2 abort ─

def test_r4_p0_02_strict_self_cid_dedicated_verified_ids_and_strict_page_abort():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "10M"}}
    try:
        client = _make_clean_client()
        client._batch_delete_files = MagicMock()

        # 1. Child dir cid=12 with parent_id=10 MUST NOT match expected_dir_cid="10"!
        client.get_file_info = MagicMock(return_value={"file_id": "12", "parent_id": "10"})
        client.get_file_list = MagicMock(return_value={"count": 1, "data": [{"fid": "101", "pid": "12", "fn": "ad.txt", "fc": "1", "fs": 10}]})
        client.batch_auto_clean(
            "/dl/Sub",
            ["Movie"],
            is_dedicated_folder=False,
            expected_dir_cid="10",
            verified_new_file_ids={"101"},
        )
        client.auto_clean("/dl/Sub", expected_dir_cid="10", verified_new_file_ids={"101"})
        client._batch_delete_files.assert_not_called()

        # Missing expected_dir_cid -> MUST refuse!
        client.batch_auto_clean("/dl/Sub", ["Movie"], is_dedicated_folder=True, verified_new_file_ids={"101"})
        client.auto_clean("/dl/Sub", verified_new_file_ids={"101"})
        client._batch_delete_files.assert_not_called()

        # 2. Dedicated folder WITHOUT verified_new_file_ids -> MUST refuse (NO whole-dir wipe!)
        client.get_file_info = MagicMock(return_value={"file_id": "10", "parent_id": "1"})
        client.get_file_list = MagicMock(return_value={
            "count": 2,
            "data": [
                {"fid": "101", "pid": "10", "fn": "new_ad.txt", "fc": "1", "fs": 10},
                {"fid": "102", "pid": "10", "fn": "reused_old.txt", "fc": "1", "fs": 10},
            ],
        })
        client.batch_auto_clean("/dl/Dedicated", ["New", "Reused"], is_dedicated_folder=True, expected_dir_cid="10", verified_new_file_ids=None)
        client.batch_auto_clean("/dl/Dedicated", ["New", "Reused"], is_dedicated_folder=True, expected_dir_cid="10", verified_new_file_ids=set())
        client._batch_delete_files.assert_not_called()

        # Dedicated folder WITH verified_new_file_ids={"101"} deletes ONLY 101 and preserves reused 102!
        client.batch_auto_clean("/dl/Dedicated", ["New", "Reused"], is_dedicated_folder=True, expected_dir_cid="10", verified_new_file_ids={"101"})
        client._batch_delete_files.assert_called_once_with(["101"], batch_size=100)

        # 3. find_all_junk_files / auto_clean_all: page 1 returns 1150 items, page 2 returns None -> ZERO deletions!
        client._batch_delete_files.reset_mock()
        p1 = [{"fid": str(10000 + i), "pid": "10", "fn": f"j{i}.txt", "fc": "1", "fs": 10} for i in range(1150)]
        client.get_file_list = MagicMock(side_effect=[{"count": 2000, "data": p1}, None])
        junk_res = client.find_all_junk_files("10", 0, 10 * 1024 * 1024, limit=1150)
        assert junk_res is None

        client.get_file_list = MagicMock(side_effect=[{"count": 2000, "data": p1}, None])
        client.auto_clean_all("/dl/Dedicated", expected_dir_cid="10", verified_new_file_ids={"10"})
        client._batch_delete_files.assert_not_called()
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── R4 P1-01: Strict positive resource ID rejects bool/dict/list/zero/whitespace ─

def test_r4_p1_01_strict_positive_resource_id_rejects_bool_dict_zero_whitespace():
    from app.core.open_115_files import validate_positive_resource_id

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        for bad in (None, True, False, 0, -1, 1.5, "0", "-5", "012", " 123", "123 ", "12 3", "abc", "", {}, {"id": 1}, [1], (1,), {1}):
            assert validate_positive_resource_id(bad) is None, f"Should reject invalid ID: {bad!r}"
        for good, exp in ((1, "1"), (999888, "999888"), ("1", "1"), ("1234567890", "1234567890")):
            assert validate_positive_resource_id(good) == exp

        client = _make_clean_client()
        client.get_file_info = MagicMock(return_value={"file_id": "100", "file_name": "Movies"})
        for bad_fid in (True, False, {"a": 1}, [1], "0", 0, " 123 ", "abc"):
            client._get_file_list_raw_response = MagicMock(return_value={
                "code": 0,
                "count": 1,
                "data": [{"fid": bad_fid, "fn": "movie.mp4", "pid": "100"}],
            })
            _, ok = client.get_file_list_all_pages("100", strict=True)
            assert ok is False, f"strict pagination should reject bad fid={bad_fid!r}"
            with pytest.raises(SyncDirFetchError):
                client.get_sync_dir("/Movies")
    finally:
        init.logger = old_logger


# ── R4 P1-06: FrozenDict immutable submit detail, zero inference & status=1+percent=100 defer ─

def test_r4_p1_06_immutable_detail_no_ownership_inference_and_status_conflict_defer(tmp_path):
    from app.core.open_115_offline import FrozenDict, extract_owned_submit_keys
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115)
    init.DB_FILE = str(tmp_path / "r4_p1_06.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        client = _make_clean_client()
        client.set_tokens("acc_tok_1", "ref_tok_1", persist=False)
        u1 = "magnet:?xt=urn:btih:" + "a" * 40
        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        client._make_api_request = MagicMock(
            return_value={
                "state": True,
                "code": 0,
                "data": [{"state": True, "code": 0, "url": u1, "info_hash": "a" * 40}],
            }
        )

        from collections.abc import Mapping
        detail = client.offline_download_specify_path_batch_with_detail([u1], "/dl")
        assert isinstance(detail, FrozenDict) and isinstance(detail, Mapping) and not isinstance(detail, dict)
        assert detail["account_token_version"] == client.token_version
        assert detail["account_fingerprint"] != ""
        with pytest.raises(TypeError):
            detail["ok"] = False
        with pytest.raises(TypeError):
            detail["results"][0]["owned_by_current_submit"] = False

        # extract_owned_submit_keys NEVER infers from status="created", newly_created_urls, or bool!
        ok_inf, owned_inf, _ = extract_owned_submit_keys({
            "ok": True,
            "newly_created_urls": (u1,),
            "results": ({"url": u1, "status": "created"},),  # NO owned_by_current_submit=True!
        })
        assert ok_inf is True
        assert owned_inf == set()

        ok_bool, owned_bool, _ = extract_owned_submit_keys(True)
        assert ok_bool is False and owned_bool == set()

        # Account fingerprint mismatch rejects ownership claim
        ok_wrong_acct, owned_wrong_acct, _ = extract_owned_submit_keys(detail, expected_account_fp="deadbeef00000000")
        assert ok_wrong_acct is False and owned_wrong_acct == set()

        # Explicit owned_by_current_submit=True with matching account scope succeeds
        ok_good, owned_good, _ = extract_owned_submit_keys(detail, expected_account_fp=detail["account_fingerprint"])
        assert ok_good is True and len(owned_good) == 1

        # Conflict state: status=1 AND percentDone=100 is NOT completed and MUST defer (never delete)!
        conflict_task = {"url": u1, "status": 1, "percentDone": 100, "info_hash": "a" * 40, "wp_path_id": "10"}
        assert OpenAPI_115._is_offline_task_completed(conflict_task) is False
        assert OpenAPI_115._is_offline_task_conflicted(conflict_task) is True
        assert OpenAPI_115._is_offline_task_failed(conflict_task) is False

        fake_115 = MagicMock()
        init.openapi_115 = fake_115
        assert btr._safe_del_cloud(
            conflict_task,
            delete_source=False,
            expected_wp_path_id="10",
            owned_by_current_submit=True,
        ) is False
        fake_115.del_faild_offline_task.assert_not_called()

        # End-to-end _process_retry_group defers status=1+percentDone=100 without deleting or completing!
        gid = btm.create_batch_task_group("ConflictGrp", "/dl", 1)
        btm.save_batch_task_items(gid, [{"link": u1, "owned_by_current_submit": True, "wp_path_id": "10"}])
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))
        c_conf = _make_clean_client()
        c_conf.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [conflict_task],
            "count": 1,
            "page_count": 1,
        })
        c_conf.del_faild_offline_task = MagicMock()
        c_conf.offline_download_specify_path_batch_with_detail = MagicMock()
        init.openapi_115 = c_conf
        res = btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        assert res["deferred_unknown"] == 1
        assert res["newly_succeeded"] == 0
        assert res["submitted"] == 0
        c_conf.del_faild_offline_task.assert_not_called()
        c_conf.offline_download_specify_path_batch_with_detail.assert_not_called()
    finally:
        init.DB_FILE, init.logger, init.openapi_115 = old


# ── R4 P1-07: Missing task identity & same task_id with different URL fail-closed ─

def test_r4_p1_07_missing_identity_and_same_task_id_different_url_fail_closed():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_target = "magnet:?xt=urn:btih:" + "e" * 40

        # 1. Both pages have entries missing ALL identity fields (task_id, info_hash, url), count=2 -> complete=False!
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [{"name": "anon1", "status": 2}], "count": 2, "page_count": 2},
            {"tasks": [{"name": "anon2", "status": 2}], "count": 2, "page_count": 2},
        ])
        q1 = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert q1["complete"] is False
        assert q1["error"] == "page1_missing_task_identity"
        assert q1["tasks"] == []

        # 2. Page 1 valid, Page 2 has entry missing identity -> complete=False!
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [{"task_id": "tid_1", "url": "http://example.com/1", "status": 2}], "count": 2, "page_count": 2},
            {"tasks": [{"name": "anon_p2", "status": 2}], "count": 2, "page_count": 2},
        ])
        q2 = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert q2["complete"] is False
        assert q2["error"] == "page_2_missing_task_identity"

        # 3. Same task_id across two pages with DIFFERENT URLs -> unified as 1 unique task -> complete=False!
        client.get_offline_tasks_by_page = MagicMock(side_effect=[
            {"tasks": [{"task_id": "tid_same", "url": "http://example.com/A.mp4", "status": 2}], "count": 2, "page_count": 2},
            {"tasks": [{"task_id": "tid_same", "url": "http://example.com/B.mp4", "status": 2}], "count": 2, "page_count": 2},
        ])
        q3 = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert q3["complete"] is False
        assert (
            "duplicate_or_stagnant" in (q3["error"] or "")
            or "conflicting_duplicate_tasks" in (q3["error"] or "")
        )
    finally:
        init.logger = old_logger


# ── R4 P1-08: Initial path_unconfirmed status & single-transaction atomic confirm ─

def test_r4_p1_08_initial_path_unconfirmed_and_atomic_confirm_target_path(tmp_path):
    import sqlite3
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115)
    init.DB_FILE = str(tmp_path / "r4_p1_08.db")
    init.logger = _CaptureLogger()
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:" + "f" * 40

        # 1. Create group & items directly in isolated 'path_unconfirmed' state
        gid = btm.create_batch_task_group("TargetSub", "/dl", 1, initial_status="path_unconfirmed")
        btm.save_batch_task_items(gid, [{"link": u1}], initial_status="path_unconfirmed")

        grp = btm.get_batch_task_group_info(gid)
        items = btm.get_batch_task_items(gid)
        assert grp["status"] == "path_unconfirmed"
        assert items[0]["status"] == "path_unconfirmed"
        assert items[0]["next_retry_at"] is None

        # Even without any extra write (e.g. persistent DB write outage), ZERO retry/orphan leakage!
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 0
        assert btm.get_pending_retry_tasks() == []
        assert btm.get_due_retry_tasks_for_group(gid) == []
        assert btm.get_orphaned_pending_tasks(stale_seconds=0) == []
        assert btm.get_pending_items_for_group(gid, stale_seconds=0) == []
        init.openapi_115 = _make_clean_client()
        assert btr.recover_orphaned_pending_tasks(startup=True)["scanned"] == 0

        # 2. Mid-transaction DB failure inside confirm_group_effective_target_path rolls back atomically!
        orig_exec = SqlLiteLib.execute_strict

        def _boom_on_item_update(self, sql, params=()):
            if "UPDATE batch_task_item" in sql:
                raise sqlite3.OperationalError("simulated persistent DB write failure")
            return orig_exec(self, sql, params)

        with patch.object(SqlLiteLib, "execute_strict", _boom_on_item_update):
            with pytest.raises(sqlite3.OperationalError):
                btm.confirm_group_effective_target_path(gid, "/dl", save_path="/dl", folder_name="", target_cid="10")

        # Rolled back cleanly: group & item STILL isolated in 'path_unconfirmed' with original path untouched!
        assert btm.get_batch_task_group_info(gid)["status"] == "path_unconfirmed"
        assert btm.get_batch_task_items(gid)[0]["status"] == "path_unconfirmed"
        assert btm.get_orphaned_pending_tasks(stale_seconds=0) == []

        # 3. Successful atomic confirm writes effective_target_path AND transitions group + items to 'pending'!
        ok = btm.confirm_group_effective_target_path(
            gid,
            "/dl",
            save_path="/dl",
            folder_name="",
            target_cid="10",
        )
        assert ok is True
        grp2 = btm.get_batch_task_group_info(gid)
        items2 = btm.get_batch_task_items(gid)
        assert grp2["status"] == "pending"
        assert grp2["effective_target_path"] == "/dl"
        assert grp2["folder_name"] == ""
        assert grp2["target_cid"] == "10"
        assert items2[0]["status"] == "pending"
        assert items2[0]["next_retry_at"] is not None
    finally:
        init.DB_FILE, init.logger, init.openapi_115 = old


# ── R4 P1-10: Remove embedded token_version bypass & enforce dual SHA-256 fingerprints ─

def test_r4_p1_10_no_embedded_token_version_bypass_and_dual_fingerprint_required(tmp_path):
    old_tok, old_logger = init.TOKEN_FILE, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        assert client.set_tokens("mem_acc_v1", "mem_ref_v1", persist=True) is True
        meta_path = client._token_meta_path(init.TOKEN_FILE)

        def _expect_rejected_and_calls_upstream(expected_ref: str, next_acc: str, next_ref: str):
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "state": True,
                "data": {"access_token": next_acc, "refresh_token": next_ref},
            }
            with patch("app.core.open_115.requests.post", return_value=mock_resp) as mock_post:
                ok = client.refresh_access_token(failed_access_token=client.access_token)
            assert ok is True
            assert mock_post.call_count == 1
            assert mock_post.call_args.kwargs["data"]["refresh_token"] == expected_ref

        # Case 1: Embedded token_version=99 inside 115_tokens.json WITHOUT .meta.json -> REJECTED!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "evil_acc_1", "refresh_token": "evil_ref_1", "token_version": 99}, f)
        if os.path.exists(meta_path):
            os.remove(meta_path)
        _expect_rejected_and_calls_upstream("mem_ref_v1", "mem_acc_v2", "mem_ref_v2")
        assert client.access_token == "mem_acc_v2"

        # Case 2: Embedded token_version=99 with mismatched .meta.json -> REJECTED!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "evil_acc_2", "refresh_token": "evil_ref_2", "token_version": 99}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 99,
                "access_sha256_prefix": "aaaaaaaaaaaaaaaa",
                "refresh_sha256_prefix": "bbbbbbbbbbbbbbbb",
            }, f)
        _expect_rejected_and_calls_upstream("mem_ref_v2", "mem_acc_v3", "mem_ref_v3")
        assert client.access_token == "mem_acc_v3"

        # Case 3: Single fingerprint ONLY (access_sha256_prefix present, refresh_sha256_prefix missing) -> REJECTED!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "single_fp_acc", "refresh_token": "single_fp_ref"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 50,
                "access_sha256_prefix": client._token_fingerprint("single_fp_acc"),
            }, f)
        _expect_rejected_and_calls_upstream("mem_ref_v3", "mem_acc_v4", "mem_ref_v4")
        assert client.access_token == "mem_acc_v4"

        # Case 4: Single fingerprint ONLY (refresh_sha256_prefix present, access_sha256_prefix missing) -> REJECTED!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "single_fp_acc2", "refresh_token": "single_fp_ref2"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 60,
                "refresh_sha256_prefix": client._token_fingerprint("single_fp_ref2"),
            }, f)
        _expect_rejected_and_calls_upstream("mem_ref_v4", "mem_acc_v5", "mem_ref_v5")
        assert client.access_token == "mem_acc_v5"

        # Case 5: Cold get_token() ALSO rejects mismatched/single-fp .meta.json!
        cold = _make_clean_client()
        cold.access_token = ""
        cold.refresh_token = ""
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "cold_tampered_acc", "refresh_token": "cold_tampered_ref", "token_version": 99}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 99,
                "access_sha256_prefix": cold._token_fingerprint("cold_tampered_acc"),
            }, f)
        old_cfg = init.bot_config
        init.bot_config = {}
        try:
            cold.get_token()
            assert cold.access_token == "" and cold.refresh_token == ""
        finally:
            init.bot_config = old_cfg

        # Case 6: Independent .meta.json with BOTH matching fingerprints AND strictly newer version -> ACCEPTED!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "valid_acc_v200", "refresh_token": "valid_ref_v200"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 200,
                "access_sha256_prefix": client._token_fingerprint("valid_acc_v200"),
                "refresh_sha256_prefix": client._token_fingerprint("valid_ref_v200"),
            }, f)
        with patch("app.core.open_115.requests.post", side_effect=AssertionError("must reload verified v200")):
            assert client.refresh_access_token(failed_access_token="mem_acc_v5") is True
        assert client.access_token == "valid_acc_v200"
        assert client.refresh_token == "valid_ref_v200"
        assert client._token_version == 200
    finally:
        init.TOKEN_FILE, init.logger = old_tok, old_logger


# ── R4 P1-17: Decimal exact [0, 100] bounds & validate ALL present progress/status aliases ─

def test_r4_p1_17_decimal_exact_percent_and_all_aliases_checked(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "r4_p1_17.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. Exact Decimal precision probe: "100.000000000000001" (> 100) MUST raise 503 (never float-rounded to 100!)
        for bad_high_prec in ("100.000000000000001", "-0.000000000000001", "100.0000000000000000001"):
            with pytest.raises(ce.ExtractStatusUnavailableError) as exc_prog:
                ce._normalize_extract_progress("ext_1", {"state": True, "data": {"percent": bad_high_prec, "status": 1}})
            assert exc_prog.value.status_code == 503
            with pytest.raises(ce.ExtractStatusUnavailableError) as exc_push:
                ce._normalize_push_status("pc_1", {"state": True, "data": {"extract_status": {"unzip_status": 4, "progress": bad_high_prec}}})
            assert exc_push.value.status_code == 503

        # 2. Nested progress=100 + outer percent=101 MUST raise 503 (never ignore outer invalid alias!)
        with pytest.raises(ce.ExtractStatusUnavailableError) as exc_nested_bad:
            ce._normalize_push_status("pc_1", {
                "state": True,
                "data": {
                    "extract_status": {"unzip_status": 4, "progress": 100},
                    "percent": 101,
                },
            })
        assert exc_nested_bad.value.status_code == 503

        # Conflicting nested progress=100 + outer percent=50 -> 503
        with pytest.raises(ce.ExtractStatusUnavailableError):
            ce._normalize_push_status("pc_1", {
                "state": True,
                "data": {
                    "extract_status": {"unzip_status": 4, "progress": 100},
                    "percent": 50,
                },
            })

        # Conflicting unzip_status aliases (nested=4 vs outer=1) -> 503
        with pytest.raises(ce.ExtractStatusUnavailableError):
            ce._normalize_push_status("pc_1", {
                "state": True,
                "data": {
                    "extract_status": {"unzip_status": 4, "progress": 100},
                    "unzip_status": 1,
                },
            })

        # 3. extract_progress with valid percent=100 AND invalid progress=101 -> 503 AND preserves _active_extract lock!
        ce._active_extract = {
            "extract_id": "ext_live_r4",
            "pick_code": "pc_old",
            "archive_name": "a.zip",
            "status": "running",
            "percent": 30,
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        fake_client = MagicMock()
        fake_client.extract_progress.return_value = {
            "state": True,
            "data": {"percent": "100.000000000000001", "status": 1},
        }
        with patch.object(ce, "_require_extract_client", return_value=fake_client):
            with pytest.raises(ce.ExtractStatusUnavailableError):
                ce.start_extract("pc_new", to_pid="0")
        assert ce._active_extract["status"] == "running"
        assert ce._active_extract["percent"] == 30

        # Conflicting status aliases (data.status=1 vs extract_status.status=2) -> 503
        with pytest.raises(ce.ExtractStatusUnavailableError):
            ce._normalize_extract_progress("ext_2", {
                "state": True,
                "data": {"status": 1, "percent": 50, "extract_status": {"status": 2, "percent": 50}},
            })
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── R4 R3-P1-02: Pre-reserved OAuth version cancelled in caller blocks worker auth_pkce commit ─

def test_r4_r3_p1_02_pre_reserved_oauth_session_cancelled_blocks_auth_pkce_commit(tmp_path):
    old_tok, old_img, old_logger = init.TOKEN_FILE, init.IMAGE_PATH, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.IMAGE_PATH = str(tmp_path / "qr_imgs_r4")
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        assert client.set_tokens("orig_acc", "orig_ref", persist=True) is True

        # Caller pre-reserves OAuth session version, cancel_event & deadline BEFORE launching worker thread
        reserved_ver, cancel_evt = client.begin_oauth_session()
        deadline = time.time() + 180.0
        assert client._oauth_session_version == reserved_ver

        entered_token_exchange = threading.Event()
        release_worker = threading.Event()
        seen_versions_inside = []

        def _fake_post(url, **kw):
            if "authDeviceCode" in url:
                # Worker MUST reuse pre-reserved version without calling begin_oauth_session() again!
                seen_versions_inside.append(client._oauth_session_version)
                return MagicMock(status_code=200, json=lambda: {
                    "data": {"uid": "uid_r4", "time": 222, "qrcode": "https://example.com/qr_r4", "sign": "sig_r4"}
                })
            # Pause right before returning deviceCodeToToken so caller can cancel the reserved session
            entered_token_exchange.set()
            assert release_worker.wait(timeout=5.0)
            return MagicMock(status_code=200, json=lambda: {
                "data": {"access_token": "cancelled_tg_acc", "refresh_token": "cancelled_tg_ref", "expires_in": 7200}
            })

        def _fake_get(url, **kw):
            return MagicMock(status_code=200, json=lambda: {"state": 1, "data": {"status": 2}})

        res_holder = {}

        def _worker():
            with patch("app.core.open_115.requests.post", side_effect=_fake_post), \
                 patch("app.core.open_115.requests.get", side_effect=_fake_get), \
                 patch("app.core.open_115.add_task_to_queue"), \
                 patch("app.core.open_115.time.sleep"):
                res_holder["ok"] = client.auth_pkce(
                    1001,
                    "100199999",
                    oauth_session_version=reserved_ver,
                    cancel_event=cancel_evt,
                    deadline=deadline,
                )

        t = threading.Thread(target=_worker)
        t.start()
        assert entered_token_exchange.wait(timeout=5.0)
        assert seen_versions_inside == [reserved_ver]

        # Simulate TG coroutine receiving CancelledError -> cancels ONLY reserved_ver!
        assert client.cancel_oauth_session(reserved_ver) is True
        assert cancel_evt.is_set() is True
        release_worker.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

        assert res_holder["ok"] is False
        assert client.access_token == "orig_acc"
        assert client.refresh_token == "orig_ref"
    finally:
        init.TOKEN_FILE, init.IMAGE_PATH, init.logger = old_tok, old_img, old_logger


# ── R4-P1-01: Mid-pagination account switch discards entire query (zero A+B merge!) ─

def test_r4_p1_01_mid_pagination_account_switch_discards_entire_query():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_a = "magnet:?xt=urn:btih:" + "1" * 40
        u_b = "magnet:?xt=urn:btih:" + "2" * 40
        u_target = "magnet:?xt=urn:btih:" + "3" * 40

        # 1. get_offline_tasks_for_links_checked: switch Account A -> Account B between page 1 and page 2!
        client.set_tokens("acc_A", "ref_A", persist=False)

        def _fetch_pages(page=1):
            if page == 1:
                return {
                    "tasks": [{"task_id": "tA1", "url": u_a, "info_hash": "1" * 40, "status": 2}],
                    "count": 2,
                    "page_count": 2,
                }
            # Simulate account switch happening right as page 2 runs!
            client.set_tokens("acc_B", "ref_B", persist=False)
            return {
                "tasks": [{"task_id": "tB2", "url": u_b, "info_hash": "2" * 40, "status": 2}],
                "count": 2,
                "page_count": 2,
            }

        client.get_offline_tasks_by_page = MagicMock(side_effect=_fetch_pages)
        qres = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert qres["complete"] is False
        assert qres["error"] == "account_switched"
        assert qres["tasks"] == []  # Entire query discarded — ZERO A+B merged tasks!
        assert client._offline_page1_cache_data is None  # Cache NOT poisoned!

        # 2. Switch happens AFTER page 1 returns BEFORE page 2 request even fires -> also discarded!
        client.set_tokens("acc_A2", "ref_A2", persist=False)
        p2_called = []

        def _fetch_switch_in_p1(page=1):
            if page == 1:
                client.set_tokens("acc_B2", "ref_B2", persist=False)
                return {
                    "tasks": [{"task_id": "tA1", "url": u_a, "info_hash": "1" * 40, "status": 2}],
                    "count": 2,
                    "page_count": 2,
                }
            p2_called.append(page)
            return {"tasks": [], "count": 2, "page_count": 2}

        client.get_offline_tasks_by_page = MagicMock(side_effect=_fetch_switch_in_p1)
        qres2 = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert qres2["complete"] is False
        assert qres2["error"] == "account_switched"
        assert qres2["tasks"] == []
        assert p2_called == []
        assert client.get_offline_tasks_for_links([u_target], max_pages=5, use_cache=False) is None

        # 3. get_offline_tasks() also discards everything and returns None on mid-pagination switch!
        client.set_tokens("acc_A3", "ref_A3", persist=False)
        client._make_api_request = MagicMock(return_value={
            "code": 0,
            "data": {
                "page_count": 2,
                "tasks": [{"task_id": "tA1", "url": u_a, "info_hash": "1" * 40, "status": 2}],
            },
        })

        def _p2_switch(page=2):
            client.set_tokens("acc_B3", "ref_B3", persist=False)
            return {"tasks": [{"task_id": "tB2", "url": u_b, "info_hash": "2" * 40, "status": 2}]}

        client.get_offline_tasks_by_page = MagicMock(side_effect=_p2_switch)
        with patch("app.core.open_115_offline.time.sleep"):
            assert client.get_offline_tasks() is None
    finally:
        init.logger = old_logger


# ── R4 P1-05: Scheduler invokes reconcile_pending_overwrite_recoveries safely on start & tick ─

def test_r4_p1_05_scheduler_invokes_overwrite_recovery_reconcile_safely():
    from app.core import scheduler as sched_mod

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        # 1. run_scheduled_maintenance calls reconcile_pending_overwrite_recoveries AND isolates failures
        #    so execute_batch_retry still runs!
        called = []

        def _failing_reconcile():
            called.append("reconcile_boom")
            raise RuntimeError("simulated recovery error")

        with patch("app.web.services.reconcile_pending_overwrite_recoveries", side_effect=_failing_reconcile), \
             patch.object(sched_mod, "execute_batch_retry", side_effect=lambda: called.append("retry_ok")):
            sched_mod.run_scheduled_maintenance()
        assert called == ["reconcile_boom", "retry_ok"]

        # 2. start_scheduler fires startup compensation check non-blockingly and registers interval job
        startup_hit = threading.Event()

        def _ok_reconcile():
            startup_hit.set()
            return {"ok": True, "checked": 1, "resolved": 1, "pending": 0}

        sched_mod.shutdown_scheduler(wait=True)
        try:
            with patch("app.web.services.reconcile_pending_overwrite_recoveries", side_effect=_ok_reconcile):
                s = sched_mod.start_scheduler()
                assert startup_hit.wait(timeout=3.0) is True
                jobs = s.get_jobs()
                assert [j.id for j in jobs] == ["batch_task_retry"]
                assert jobs[0].func is sched_mod.run_scheduled_maintenance
        finally:
            sched_mod.shutdown_scheduler(wait=True)
    finally:
        init.logger = old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Round 5 Astra 6.3 Strict Closure Probe Tests (P0 + P1 -> Zero Residual)
# ══════════════════════════════════════════════════════════════════════════════

# ── R5 R4-P0-01: 10008 forbids deleting unowned historical failed + safe_delete_cloud_offline_record ─

def test_r5_r4_p0_01_10008_protects_unowned_historical_failed_and_safe_delete_gate():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        client.set_tokens("acc_r5_1", "ref_r5_1", persist=False)
        cur_ver, cur_fp = client._current_account_cache_scope()
        u_hist = "magnet:?xt=urn:btih:" + "7" * 40
        ih_hist = "7" * 40

        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        client.del_faild_offline_task = MagicMock(return_value=True)
        client._make_api_request = MagicMock(return_value={"state": False, "code": 10008, "message": "任务已存在"})
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_hist: {"url": u_hist, "status": -1, "percentDone": 0, "info_hash": ih_hist, "wp_path_id": "10"},
            },
            "tasks": [{"url": u_hist, "status": -1, "percentDone": 0, "info_hash": ih_hist, "wp_path_id": "10"}],
            "complete": True,
            "error": None,
        })

        # 1. Pre-existing same-dir historical failed record WITHOUT owned_info_hashes -> MUST NOT delete!
        with pytest.raises(NonRetryableAPIError) as exc_unowned:
            client.offline_download_specify_path_batch_with_detail([u_hist], "/dl")
        assert exc_unowned.value.code == 10008
        client.del_faild_offline_task.assert_not_called()

        # 2. Same-dir historical failed record WITH mismatched owned_info_hashes -> MUST NOT delete!
        with pytest.raises(NonRetryableAPIError):
            client.offline_download_specify_path_batch_with_detail([u_hist], "/dl", owned_info_hashes={"8" * 40})
        client.del_faild_offline_task.assert_not_called()

        # 3. Same-dir failed record WITH verified owned_info_hashes BUT query_complete=False -> MUST NOT delete!
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u_hist: {"url": u_hist, "status": -1, "percentDone": 0, "info_hash": ih_hist, "wp_path_id": "10"},
            },
            "tasks": [],
            "complete": False,
            "error": "page_2_missing_task_identity",
        })
        with pytest.raises(NonRetryableAPIError):
            client.offline_download_specify_path_batch_with_detail([u_hist], "/dl", owned_info_hashes={ih_hist})
        client.del_faild_offline_task.assert_not_called()

        # 4. safe_delete_cloud_offline_record 5-gate checks
        valid_failed = {"info_hash": ih_hist, "status": -1, "percentDone": 0, "wp_path_id": "10"}
        # 4a. not owned -> blocked
        ok, reason = client.safe_delete_cloud_offline_record(valid_failed, owned_by_current_submit=False, expected_wp_path_id="10")
        assert (ok, reason) == (False, "not_owned")
        # 4b. status=2, percentDone=15 (conflict) -> blocked
        ok, reason = client.safe_delete_cloud_offline_record(
            {"info_hash": ih_hist, "status": 2, "percentDone": 15, "wp_path_id": "10"},
            owned_by_current_submit=True,
            expected_wp_path_id="10",
        )
        assert (ok, reason) == (False, "status_conflicted")
        # 4c. wrong wp_path_id -> blocked
        ok, reason = client.safe_delete_cloud_offline_record(valid_failed, owned_by_current_submit=True, expected_wp_path_id="99")
        assert (ok, reason) == (False, "wp_path_mismatch")
        # 4d. wrong account_fp or token_version -> blocked
        ok, reason = client.safe_delete_cloud_offline_record(
            valid_failed,
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_account_fp="0000000000000000",
        )
        assert (ok, reason) == (False, "account_switched")
        ok, reason = client.safe_delete_cloud_offline_record(
            valid_failed,
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_token_version=cur_ver + 1,
        )
        assert (ok, reason) == (False, "token_version_changed")
        client.del_faild_offline_task.assert_not_called()

        # 4e. All 5 gates satisfied -> deletes with delete_source_file=False ONLY!
        ok, reason = client.safe_delete_cloud_offline_record(
            valid_failed,
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_account_fp=cur_fp,
            expected_token_version=cur_ver,
        )
        assert (ok, reason) == (True, "deleted")
        client.del_faild_offline_task.assert_called_once_with(ih_hist, delete_source_file=False)
    finally:
        init.logger = old_logger


# ── R5 P1-04: get_file_list_page_checked preserves upstream count & detects short-page truncation ─

def test_r5_p1_04_strict_single_page_preserves_count_and_rejects_short_page():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()

        # 1. Upstream declares count=2, returns only 1 non-target item (limit=1150) -> truncated=True, ok=False!
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "count": 2,
            "data": [{"fid": "1001", "pid": "10", "fn": "other.txt", "fc": "1"}],
        })
        page = client.get_file_list_page_checked("10", offset=0, limit=1150)
        assert page["ok"] is False
        assert page["truncated"] is True
        assert page["has_more"] is True
        assert page["count"] == 2
        assert page["items"] == []
        assert page["error"] == "short_page_truncated"

        # 2. Same short page on get_file_list_all_pages(strict=True) -> complete=False!
        _, all_ok = client.get_file_list_all_pages("10", limit=1150, strict=True)
        assert all_ok is False

        # 3. Missing count -> fail closed (ok=False, truncated=True)
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "data": [{"fid": "1001", "pid": "10", "fn": "a.txt", "fc": "1"}],
        })
        miss = client.get_file_list_page_checked("10", offset=0, limit=1150)
        assert miss["ok"] is False and miss["truncated"] is True and miss["error"] == "missing_count"

        # 4. Invalid item ID (fid="0") -> fail closed
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "count": 1,
            "data": [{"fid": "0", "pid": "10", "fn": "bad.txt", "fc": "1"}],
        })
        bad_id = client.get_file_list_page_checked("10", offset=0, limit=1150)
        assert bad_id["ok"] is False and bad_id["error"] == "invalid_item_id"

        # 5. Exact valid page (count=2, limit=1, offset=0 -> len=1 -> has_more=True, ok=True, truncated=False)
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "count": 2,
            "data": [{"fid": "1001", "pid": "10", "fn": "first.txt", "fc": "1"}],
        })
        good_p1 = client.get_file_list_page_checked("10", offset=0, limit=1)
        assert good_p1["ok"] is True
        assert good_p1["truncated"] is False
        assert good_p1["has_more"] is True
        assert good_p1["count"] == 2
        assert len(good_p1["items"]) == 1
    finally:
        init.logger = old_logger


# ── R5 P1-06: Truly immutable FrozenDict, unified terminal checks & atomic retry DB ownership overwrite ─

def test_r5_p1_06_truly_immutable_frozendict_terminal_checks_and_retry_ownership_overwrite(tmp_path):
    from collections.abc import Mapping
    from app.core.open_115_offline import (
        FrozenDict,
        is_offline_task_terminal_failed,
        is_offline_task_terminal_success,
    )
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r5_p1_06.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        # 1. FrozenDict blocks __init__ re-mutation, dict.update, attribute mutation, AND freezes nested dicts/lists!
        fd = FrozenDict({"ok": True, "nested": {"owned": True}, "items": [{"a": 1}]})
        assert isinstance(fd, Mapping)
        assert not isinstance(fd, dict)
        with pytest.raises(TypeError):
            fd.__init__({"ok": False})
        with pytest.raises(TypeError):
            dict.update(fd, {"ok": False})
        with pytest.raises(TypeError):
            fd["ok"] = False
        with pytest.raises(TypeError):
            fd.ok = False
        with pytest.raises(TypeError):
            fd["nested"]["owned"] = False
        assert isinstance(fd["items"], tuple)
        with pytest.raises(TypeError):
            fd["items"][0]["a"] = 2

        # 2. Unified terminal status checks reject status=2,percentDone=15 AND status=1,percentDone=100!
        assert is_offline_task_terminal_success({"status": 2, "percentDone": 15}) is False
        assert is_offline_task_terminal_success({"status": 1, "percentDone": 100}) is False
        assert is_offline_task_terminal_success({"status": 2, "percentDone": 100}) is True
        assert is_offline_task_terminal_success({"status": 2}) is True
        assert is_offline_task_terminal_failed({"status": -1, "percentDone": 100}) is False
        assert is_offline_task_terminal_failed({"status": -1, "percentDone": 0}) is True
        assert OpenAPI_115.is_offline_task_terminal_success({"status": 2, "percentDone": 15}) is False

        # 3. Round 1 retry owns item (DB owned=1); Round 2 gets 10008 existing_active (owned=False) ->
        #    MUST atomically overwrite DB owned_by_current_submit=0 & clear cloud_wp_path_id/cloud_info_hash!
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:" + "b" * 40
        gid = btm.create_batch_task_group("RetryOwn", "/dl", 1)
        btm.save_batch_task_items(gid, [{"link": u1, "owned_by_current_submit": True, "wp_path_id": "10"}])
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))
        assert btm.get_batch_task_items(gid)[0]["owned_by_current_submit"] == 1

        client = _make_clean_client()
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        # Round 2 submit returns 10008 and cloud shows someone else's existing_active task!
        client._make_api_request = MagicMock(return_value={"state": False, "code": 10008, "message": "任务已存在"})
        client.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {
                u1: {"url": u1, "status": 1, "percentDone": 40, "info_hash": "b" * 40, "wp_path_id": "10"},
            },
            "tasks": [{"url": u1, "status": 1, "percentDone": 40, "info_hash": "b" * 40, "wp_path_id": "10"}],
            "complete": True,
            "error": None,
        })
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        items_before = btm.get_batch_task_items(gid)
        assert btr.retry_submit_to_115(items_before, "/dl") is True
        # Both in-memory dict AND SQLite row MUST now have owned_by_current_submit == 0!
        assert items_before[0]["owned_by_current_submit"] == 0
        items_after = btm.get_batch_task_items(gid)
        assert items_after[0]["owned_by_current_submit"] == 0
        assert items_after[0]["cloud_wp_path_id"] == ""
        assert items_after[0]["cloud_info_hash"] == ""
        # Therefore subsequent cleanup MUST NOT delete that reused task!
        assert btr._safe_del_cloud(
            {"url": u1, "status": 2, "percentDone": 100, "info_hash": "b" * 40, "wp_path_id": "10"},
            delete_source=False,
            expected_wp_path_id="10",
            owned_by_current_submit=btr._is_task_owned(items_after[0]),
        ) is False
        client.del_faild_offline_task.assert_not_called()
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R5 P1-07: Invalid task_id (0, 1.2) rejected & page-2 missing identity discards ENTIRE query ─

def test_r5_p1_07_invalid_task_id_and_page2_missing_identity_discards_entire_query():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_target = "magnet:?xt=urn:btih:" + "c" * 40
        ih_target = "c" * 40

        # 1. Invalid task_id values (0, -1, True, 1.2, "0", "1.2") MUST fail closed (return None, no fallback!)
        for bad_tid in (0, -5, True, False, 1.2, 2.0, "0", "-1", "1.2", "012"):
            uid = client._offline_task_unique_id({"task_id": bad_tid, "info_hash": ih_target, "url": u_target})
            assert uid is None, f"Should reject invalid task_id={bad_tid!r}"

        # Valid positive int / string task_id accepted
        assert client._offline_task_unique_id({"task_id": 42, "url": u_target}) == ("tid", "42")
        assert client._offline_task_unique_id({"task_id": "42", "url": u_target}) == ("tid", "42")

        # 2. Page 2 contains a valid failed target followed by an anonymous/missing-identity entry ->
        #    MUST discard ENTIRE query (tasks=[], matched={}, compat wrapper returns None, 10008 deletes nothing)!
        def _pages_p2_poison(page=1):
            if page == 1:
                return {
                    "tasks": [{"task_id": "101", "url": "http://example.com/other", "status": 2}],
                    "count": 3,
                    "page_count": 2,
                }
            return {
                "tasks": [
                    {"task_id": "102", "url": u_target, "info_hash": ih_target, "status": -1, "wp_path_id": "10"},
                    {"name": "corrupt_no_identity", "status": 2},
                ],
                "count": 3,
                "page_count": 2,
            }

        client.get_offline_tasks_by_page = MagicMock(side_effect=_pages_p2_poison)
        qres = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
        assert qres["complete"] is False
        assert qres["error"] == "page_2_missing_task_identity"
        assert qres["tasks"] == []

        # Compat wrappers MUST NOT leak page-1 or page-2 prefix items!
        client.get_offline_tasks_by_page = MagicMock(side_effect=_pages_p2_poison)
        assert client.get_offline_tasks_for_links([u_target], max_pages=5, use_cache=False) is None

        client.get_offline_tasks_by_page = MagicMock(side_effect=_pages_p2_poison)
        fres = client.find_offline_tasks_by_urls_checked([u_target])
        assert fres["complete"] is False and fres["tasks"] == [] and fres["matched"] == {}

        client.get_offline_tasks_by_page = MagicMock(side_effect=_pages_p2_poison)
        assert client.find_offline_tasks_by_urls([u_target]) == {}

        # 10008 MUST NOT delete anything even when owned_info_hashes is provided if query fails identity check!
        client.get_offline_tasks_by_page = MagicMock(side_effect=_pages_p2_poison)
        client.del_faild_offline_task = MagicMock(return_value=True)
        with pytest.raises(NonRetryableAPIError):
            client._handle_duplicate_offline_submit_detailed(
                [u_target],
                "https://proapi.115.com/open/offline/add_task_urls",
                "10",
                {"code": 10008, "message": "任务已存在"},
                owned_info_hashes={ih_target},
            )
        client.del_faild_offline_task.assert_not_called()
    finally:
        init.logger = old_logger


# ── R5 P1-10: Cold-start embedded token_version=99, float version 2.9, corrupt meta blocks YAML fallback ─

def test_r5_p1_10_cold_start_embedded_version_float_version_and_corrupt_meta_blocks_yaml_fallback(tmp_path):
    old_tok, old_cfg, old_logger = init.TOKEN_FILE, init.bot_config, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    init.bot_config = {"access_token": "yaml_stale_acc", "refresh_token": "yaml_stale_ref"}
    try:
        meta_path = OpenAPI_115._token_meta_path(init.TOKEN_FILE)

        # 1. Cold start with embedded token_version=99 and NO .meta.json -> REJECTED AND NO YAML fallback!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "emb_acc", "refresh_token": "emb_ref", "token_version": 99}, f)
        if os.path.exists(meta_path):
            os.remove(meta_path)

        c1 = _make_clean_client()
        c1.access_token = ""
        c1.refresh_token = ""
        c1.get_token()
        assert c1.access_token == "" and c1.refresh_token == ""
        assert not os.path.exists(meta_path)  # Did NOT overwrite disk via YAML fallback!

        # 2. .meta.json with float token_version=2.9 (and string "2.9") -> REJECTED (never int(2.9) -> 2)!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "flt_acc", "refresh_token": "flt_ref"}, f)
        for bad_ver in (2.9, 2.0, "2.9", True, 0, -3):
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({
                    "token_version": bad_ver,
                    "access_sha256_prefix": OpenAPI_115._token_fingerprint("flt_acc"),
                    "refresh_sha256_prefix": OpenAPI_115._token_fingerprint("flt_ref"),
                }, f)
            ver, st = OpenAPI_115._read_verified_token_meta_status(init.TOKEN_FILE, "flt_acc", "flt_ref")
            assert (ver, st) == (0, "corrupt"), f"Must reject version={bad_ver!r}"

        # 3. Corrupt/mismatched .meta.json (v=88 bad fingerprint) -> fail-closed, MUST NOT fall back to YAML or overwrite v=1!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "disk_acc_88", "refresh_token": "disk_ref_88"}, f)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({
                "token_version": 88,
                "access_sha256_prefix": "0000000000000000",
                "refresh_sha256_prefix": "1111111111111111",
            }, f)

        c2 = _make_clean_client()
        c2.access_token = ""
        c2.refresh_token = ""
        c2.get_token()
        assert c2.access_token == "" and c2.refresh_token == ""
        # Disk files MUST remain untouched (still v=88, NOT overwritten with yaml_stale_acc v=1)!
        assert json.load(open(init.TOKEN_FILE, encoding="utf-8"))["access_token"] == "disk_acc_88"
        assert json.load(open(meta_path, encoding="utf-8"))["token_version"] == 88

        # 4. Pure legacy 2-key file WITHOUT .meta.json and WITHOUT embedded token_version still migrates cleanly!
        os.remove(meta_path)
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"access_token": "legacy_acc", "refresh_token": "legacy_ref"}, f)
        c3 = _make_clean_client()
        c3.access_token = ""
        c3.refresh_token = ""
        c3.get_token()
        assert c3.access_token == "legacy_acc" and c3.refresh_token == "legacy_ref"
    finally:
        init.TOKEN_FILE, init.bot_config, init.logger = old_tok, old_cfg, old_logger


# ── R5 P1-17: Reject underscore decimals ("1__00") & status-vs-progress contradictions ─

def test_r5_p1_17_rejects_underscores_and_status_progress_contradictions(tmp_path):
    from app.core import cloud_extract_115 as ce

    old = (init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config)
    init.CONFIG = str(tmp_path)
    init.CONFIG_FILE = str(tmp_path / "config.yaml")
    init.COOKIE_FILE = str(tmp_path / "115_cookie.json")
    init.DB_FILE = str(tmp_path / "r5_p1_17.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"cloud_extract": {"enabled": True, "qr_app": "alipaymini", "min_interval_seconds": 1}}
    ce.reset_cloud_extract_runtime()
    try:
        # 1. Underscore / scientific notation strings MUST raise 503 BEFORE Decimal()!
        for bad_str in ("1__00", "1_00", "5_0.5", "1e2", "1e+2"):
            with pytest.raises(ce.ExtractStatusUnavailableError) as exc:
                ce._normalize_extract_progress("ext_u", {"state": True, "data": {"percent": bad_str, "status": 1}})
            assert exc.value.status_code == 503

        # 2. Contradiction: status=running (or 1) with percent=100 -> 503!
        for running_st in ("running", 1, 0, "processing"):
            with pytest.raises(ce.ExtractStatusUnavailableError) as exc:
                ce._normalize_extract_progress("ext_r", {"state": True, "data": {"status": running_st, "percent": 100}})
            assert exc.value.status_code == 503

        # 3. Contradiction: status=completed (or 2) with percent=14 or 99.9 -> 503!
        for done_st in ("completed", 2, "done"):
            for low_pct in (14, "99.9", 0):
                with pytest.raises(ce.ExtractStatusUnavailableError) as exc:
                    ce._normalize_extract_progress("ext_d", {"state": True, "data": {"status": done_st, "percent": low_pct}})
                assert exc.value.status_code == 503

        # 4. Contradiction in push_status: unzip_status=4 (ready) with progress=6 -> 503 (NEVER ready=True / 100%)!
        with pytest.raises(ce.ExtractStatusUnavailableError) as exc_push:
            ce._normalize_push_status("pc_1", {"state": True, "data": {"extract_status": {"unzip_status": 4, "progress": 6}}})
        assert exc_push.value.status_code == 503

        # Contradiction in push_status: unzip_status=1 (parsing) with progress=100 -> 503!
        with pytest.raises(ce.ExtractStatusUnavailableError):
            ce._normalize_push_status("pc_1", {"state": True, "data": {"extract_status": {"unzip_status": 1, "progress": 100}}})

        # 5. _refresh_active_task_unlocked preserves running state & concurrency lock on ALL contradictions!
        for bad_resp in (
            {"state": True, "data": {"percent": "1__00", "status": 1}},
            {"state": True, "data": {"status": "running", "percent": 100}},
            {"state": True, "data": {"status": "completed", "percent": 14}},
        ):
            ce._active_extract = {
                "extract_id": "ext_lock_r5",
                "pick_code": "pc_old",
                "archive_name": "a.zip",
                "status": "running",
                "percent": 25,
                "started_at": int(time.time()),
                "updated_at": int(time.time()),
            }
            fake_client = MagicMock()
            fake_client.extract_progress.return_value = bad_resp
            with patch.object(ce, "_require_extract_client", return_value=fake_client):
                with pytest.raises(ce.ExtractStatusUnavailableError):
                    ce.start_extract("pc_new", to_pid="0")
            assert ce._active_extract["status"] == "running"
            assert ce._active_extract["percent"] == 25
    finally:
        ce.reset_cloud_extract_runtime()
        init.CONFIG, init.CONFIG_FILE, init.COOKIE_FILE, init.DB_FILE, init.logger, init.bot_config = old


# ── R5 P1-22: tg_file_downloader strictly validates msg.id, explicit chat_id & media_validator ─

def test_r5_p1_22_tg_file_downloader_strict_chat_msg_and_media_validator():
    from telethon.tl import types as tl_types
    from app.utils import tg_file_downloader as tgd

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        async def _run():
            # 1. Wrong chat_id in primary get_messages(chat_id) -> REJECTED (returns None, NOT msg!)
            c_wrong_chat = SimpleNamespace(
                get_messages=AsyncMock(return_value=SimpleNamespace(id=55, chat_id=999, media=object()))
            )
            assert await tgd._fetch_media_message(c_wrong_chat, chat_id=42, message_id=55) is None

            # 2. Missing chat_id AND peer_id -> REJECTED (returns None!)
            c_no_chat = SimpleNamespace(
                get_messages=AsyncMock(return_value=SimpleNamespace(id=55, media=object()))
            )
            assert await tgd._fetch_media_message(c_no_chat, chat_id=42, message_id=55) is None

            # 3. Wrong message_id -> REJECTED (returns None!)
            c_wrong_mid = SimpleNamespace(
                get_messages=AsyncMock(return_value=SimpleNamespace(id=999, chat_id=42, media=object()))
            )
            assert await tgd._fetch_media_message(c_wrong_mid, chat_id=42, message_id=55) is None

            # 4. Contradictory peer_id vs chat_id -> REJECTED!
            c_contra = SimpleNamespace(
                get_messages=AsyncMock(return_value=SimpleNamespace(
                    id=55, chat_id=42, peer_id=tl_types.PeerUser(999), media=object()
                ))
            )
            assert await tgd._fetch_media_message(c_contra, chat_id=42, message_id=55) is None

            # 5. Exact chat_id + message_id BUT media_validator rejects -> REJECTED!
            good_msg = SimpleNamespace(id=55, chat_id=42, peer_id=tl_types.PeerUser(42), media={"file_id": "wrong"})
            c_val = SimpleNamespace(get_messages=AsyncMock(return_value=good_msg))
            assert await tgd._fetch_media_message(
                c_val,
                chat_id=42,
                message_id=55,
                media_validator=lambda m: m.media.get("file_id") == "expected",
            ) is None

            # 6. Exact chat_id + message_id + passing media_validator -> ACCEPTED!
            ok_msg = SimpleNamespace(id=55, chat_id=42, peer_id=tl_types.PeerUser(42), media={"file_id": "expected"})
            c_ok = SimpleNamespace(get_messages=AsyncMock(return_value=ok_msg))
            fetched = await tgd._fetch_media_message(
                c_ok,
                chat_id=42,
                message_id=55,
                media_validator=lambda m: m.media.get("file_id") == "expected",
            )
            assert fetched is ok_msg

        asyncio.run(_run())
    finally:
        init.logger = old_logger


# ── R5 R4-P1-01: Account switch during bad pagination early returns discards ALL tasks ─

def test_r5_r4_p1_01_account_switch_on_bad_pagination_early_returns_discards_all_tasks():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        u_a = "magnet:?xt=urn:btih:" + "1" * 40
        u_target = "magnet:?xt=urn:btih:" + "9" * 40

        bad_page1_payloads = [
            # count="bad" -> invalid_pagination_metadata early return
            {"tasks": [{"task_id": "10", "url": u_a, "status": 2}], "count": "bad", "page_count": 2},
            # page_count=0 with non-empty tasks -> invalid_page_count_zero early return
            {"tasks": [{"task_id": "10", "url": u_a, "status": 2}], "count": 2, "page_count": 0},
            # missing both count and page_count -> missing_pagination_metadata early return
            {"tasks": [{"task_id": "10", "url": u_a, "status": 2}]},
        ]

        for idx, payload in enumerate(bad_page1_payloads):
            client = _make_clean_client()
            client.set_tokens(f"acc_A_{idx}", f"ref_A_{idx}", persist=False)

            # Simulate account switch racing right AFTER page-1 validation / cache fill,
            # right as the early-return metadata check fires!
            orig_parse = client._parse_nonneg_int_strict
            switched = {"done": False}

            def _parse_and_switch(val, _orig=orig_parse, _sw=switched, _c=client, _i=idx):
                res = _orig(val)
                if not _sw["done"]:
                    _sw["done"] = True
                    _c.set_tokens(f"acc_B_{_i}", f"ref_B_{_i}", persist=False)
                return res

            client.get_offline_tasks_by_page = MagicMock(return_value=payload)
            client._parse_nonneg_int_strict = _parse_and_switch

            qres = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
            assert qres["complete"] is False, f"Case {idx}: must be incomplete"
            assert qres["error"] == "account_switched", f"Case {idx}: got {qres['error']!r}"
            assert qres["tasks"] == [], f"Case {idx}: MUST discard all tasks on account switch!"

            # Compat wrapper MUST return None (never leak Account A tasks)!
            switched["done"] = False
            assert client.get_offline_tasks_for_links([u_target], max_pages=5, use_cache=False) is None
    finally:
        init.logger = old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Round 6 Astra 6.3 Final Zero-Residual Probe Tests (P0 + P1 -> GO)
# ══════════════════════════════════════════════════════════════════════════════

# ── R6 P0-02 + P1-04: Account-bound cleanup/delete/rename & strict item metadata validation ─

def test_r6_p0_02_clean_delete_rename_bound_to_account_and_p1_04_strict_item_metadata():
    old_cfg, old_logger = init.bot_config, init.logger
    init.logger = _CaptureLogger()
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "10M"}}
    try:
        # 1. Mid-pagination account switch A -> B MUST abort batch_auto_clean (shared & dedicated),
        #    auto_clean, auto_clean_by_id, auto_clean_all with ZERO delete requests sent to Account B!
        for mode in ("batch_shared", "batch_dedicated", "auto_clean", "auto_clean_by_id", "auto_clean_all"):
            client = _make_clean_client()
            client.set_tokens("acc_A_tok", "ref_A_tok", persist=False)
            ver_a, fp_a = client._current_account_cache_scope()
            delete_calls = []

            def _fake_api(method, url, params=None, data=None, headers=None, _c=client, _dc=delete_calls):
                if url.endswith("/open/folder/get_info"):
                    return {"code": 0, "data": {"file_id": "10", "parent_id": "1", "file_name": "DL"}}
                if url.endswith("/open/ufile/files"):
                    # Switch to Account B while directory listing is in flight!
                    _c.set_tokens("acc_B_tok", "ref_B_tok", persist=False)
                    return {
                        "code": 0,
                        "count": 1,
                        "data": [{"fid": "37", "pid": "10", "fn": "junk.txt", "fc": "1", "fs": 10}],
                    }
                if url.endswith("/open/ufile/delete"):
                    _dc.append((headers, data))
                    return {"state": True}
                return {"code": 0, "data": {}}

            client._make_api_request = MagicMock(side_effect=_fake_api)

            if mode == "batch_shared":
                client.batch_auto_clean(
                    "/DL", ["Movie"], is_dedicated_folder=False, expected_dir_cid="10",
                    verified_new_file_ids={"37"}, expected_account_fp=fp_a, expected_token_version=ver_a,
                )
            elif mode == "batch_dedicated":
                client.batch_auto_clean(
                    "/DL", ["Movie"], is_dedicated_folder=True, expected_dir_cid="10",
                    verified_new_file_ids={"37"}, expected_account_fp=fp_a, expected_token_version=ver_a,
                )
            elif mode == "auto_clean":
                client.auto_clean(
                    "/DL", expected_dir_cid="10", verified_new_file_ids={"37"},
                    expected_account_fp=fp_a, expected_token_version=ver_a,
                )
            elif mode == "auto_clean_by_id":
                client.auto_clean_by_id(
                    "10", expected_dir_cid="10", verified_new_file_ids={"37"},
                    expected_account_fp=fp_a, expected_token_version=ver_a,
                )
            else:
                client.auto_clean_all(
                    "/DL", expected_dir_cid="10", verified_new_file_ids={"37"},
                    expected_account_fp=fp_a, expected_token_version=ver_a,
                )
            assert delete_calls == [], f"Mode {mode} sent delete request after switching to Account B!"

        # 2. Direct delete_files_by_ids / delet_file / _batch_delete_files / rename_file_by_id_with_detail
        #    refuse to hit HTTP once switched from A to B!
        c2 = _make_clean_client()
        c2.set_tokens("acc_A2", "ref_A2", persist=False)
        ver_a2, fp_a2 = c2._current_account_cache_scope()
        c2._make_api_request = MagicMock(return_value={"state": True})
        c2.set_tokens("acc_B2", "ref_B2", persist=False)

        ok_del, err_del = c2.delete_files_by_ids("37", expected_account_fp=fp_a2, expected_token_version=ver_a2)
        assert ok_del is False and "账号已切换" in err_del
        assert c2.delet_file("37", expected_account_fp=fp_a2, expected_token_version=ver_a2) is False
        batch_res = c2._batch_delete_files(["37"], expected_account_fp=fp_a2, expected_token_version=ver_a2)
        assert batch_res["deleted_count"] == 0 and batch_res.get("account_switched") is True
        ok_ren, err_ren = c2.rename_file_by_id_with_detail("74", "NewName.mp4", expected_account_fp=fp_a2, expected_token_version=ver_a2)
        assert ok_ren is False and "账号已切换" in err_ren
        c2._make_api_request.assert_not_called()

        # 3. P1-04 strict item metadata validation in get_file_list_page_checked & get_file_list_all_pages(strict=True)
        c3 = _make_clean_client()
        # 3a. count=1 missing filename -> ok=False, error="missing_filename"
        c3._get_file_list_raw_response = MagicMock(return_value={
            "code": 0, "count": 1, "data": [{"fid": "1001", "pid": "50", "fc": "1"}],
        })
        p_miss_fn = c3.get_file_list_page_checked("50", offset=0, limit=1150)
        assert p_miss_fn["ok"] is False and p_miss_fn["error"] == "missing_filename" and p_miss_fn["items"] == []
        items_all, ok_all = c3.get_file_list_all_pages("50", show_dir=1, strict=True)
        assert ok_all is False and items_all == []

        # 3b. Query cid=50 returns item with pid=99 -> ok=False, error="parent_cid_mismatch"
        c3._get_file_list_raw_response = MagicMock(return_value={
            "code": 0, "count": 1, "data": [{"fid": "1001", "pid": "99", "fn": "other.mp4", "fc": "1"}],
        })
        p_bad_pid = c3.get_file_list_page_checked("50", offset=0, limit=1150)
        assert p_bad_pid["ok"] is False and p_bad_pid["error"] == "parent_cid_mismatch" and p_bad_pid["items"] == []
        items_all2, ok_all2 = c3.get_file_list_all_pages("50", show_dir=1, strict=True)
        assert ok_all2 is False and items_all2 == []

        # 3c. Conflicting fn != file_name alias -> ok=False, error="conflicting_filename_alias"
        c3._get_file_list_raw_response = MagicMock(return_value={
            "code": 0, "count": 1, "data": [{"fid": "1001", "pid": "50", "fn": "a.mp4", "file_name": "b.mp4", "fc": "1"}],
        })
        p_alias = c3.get_file_list_page_checked("50", offset=0, limit=1150)
        assert p_alias["ok"] is False and p_alias["error"] == "conflicting_filename_alias" and p_alias["items"] == []
        items_all3, ok_all3 = c3.get_file_list_all_pages("50", show_dir=1, strict=True)
        assert ok_all3 is False and items_all3 == []
    finally:
        init.bot_config, init.logger = old_cfg, old_logger


# ── R6 R4-P0-01 + P1-06: Persisted account/hash/dir conflict & pre-revoke SQLite trigger fault ─

def test_r6_r4_p0_01_and_p1_06_persisted_account_hash_dir_conflict_and_pre_revoke_sqlite_fault(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r6_r4_p0_01.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:" + "a" * 40
        ih_a = "a" * 40
        ih_b = "b" * 40

        client = _make_clean_client()
        client.set_tokens("acct_A_acc", "acct_A_ref", persist=False)
        ver_a, fp_a = client._current_account_cache_scope()
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        def _make_due_group(name: str, *, group_cid: str, item_cid: str, ih: str, fp: str, ver: int):
            gid = btm.create_batch_task_group(name, "/dl", 1)
            btm.save_batch_task_items(gid, [{
                "link": u1,
                "owned_by_current_submit": True,
                "wp_path_id": item_cid,
                "cloud_info_hash": ih,
                "account_fingerprint": fp,
                "account_token_version": ver,
            }])
            assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
            with SqlLiteLib() as sq:
                sq.execute_strict("UPDATE batch_task_group SET target_cid=? WHERE group_id=?", (group_cid, gid))
            return gid

        # 1. Owned under Account A -> switched to Account B -> NEVER deletes!
        gid_acct = _make_due_group("SwitchAcct", group_cid="10", item_cid="10", ih=ih_a, fp=fp_a, ver=ver_a)
        client.set_tokens("acct_B_acc", "acct_B_ref", persist=False)
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"url": u1, "info_hash": ih_a, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1, "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            res1 = btr._process_retry_group(gid_acct, btm.get_batch_task_items(gid_acct))
        assert res1["newly_succeeded"] == 1
        client.del_faild_offline_task.assert_not_called()

        # Switch back to Account A for tests 2-4
        client.set_tokens("acct_A_acc", "acct_A_ref", persist=False)
        ver_a2, fp_a2 = client._current_account_cache_scope()

        # 2. Persisted cloud_info_hash=A, cloud returns info_hash=B -> NEVER deletes B!
        gid_hash = _make_due_group("HashDiff", group_cid="10", item_cid="10", ih=ih_a, fp=fp_a2, ver=ver_a2)
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"url": u1, "info_hash": ih_b, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1, "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_hash, btm.get_batch_task_items(gid_hash))
        client.del_faild_offline_task.assert_not_called()

        # 3. Item persisted cloud_wp_path_id=10 vs Group target_cid=99 -> conflict -> NEVER deletes dir 10 record!
        gid_dir = _make_due_group("DirConflict", group_cid="99", item_cid="10", ih=ih_a, fp=fp_a2, ver=ver_a2)
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"url": u1, "info_hash": ih_a, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1, "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_dir, btm.get_batch_task_items(gid_dir))
        client.del_faild_offline_task.assert_not_called()

        # 4. SQLite trigger aborts pre-revoke transaction on Round 2 ->
        #    retry_submit_to_115 aborts BEFORE calling 115 submit AND quarantines item so Round 3 NEVER deletes!
        gid_trig = _make_due_group("TriggerFault", group_cid="10", item_cid="10", ih=ih_a, fp=fp_a2, ver=ver_a2)
        with SqlLiteLib() as sq:
            sq.execute_strict(
                """
                CREATE TRIGGER block_revoke_own
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(ABORT, 'simulated sqlite revoke failure');
                END;
                """
            )
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        client.offline_download_specify_path_batch_with_detail = MagicMock()
        items_r2 = btm.get_batch_task_items(gid_trig)
        assert btr.retry_submit_to_115(items_r2, "/dl") is False
        # Aborted BEFORE calling 115 submit!
        client.offline_download_specify_path_batch_with_detail.assert_not_called()
        # Even in Round 3 when cloud task completes, quarantined item MUST NOT delete!
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"url": u1, "info_hash": ih_a, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1, "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_trig, btm.get_batch_task_items(gid_trig))
        client.del_faild_offline_task.assert_not_called()

        # 5. Drop trigger: normal Round 2 pre-revokes BEFORE submit; if post-submit write fails on existing_active,
        #    SQLite ALREADY has owned_by_current_submit=0 -> Round 3 NEVER deletes!
        with SqlLiteLib() as sq:
            sq.execute_strict("DROP TRIGGER block_revoke_own")
        gid_pre = _make_due_group("PreRevokeOK", group_cid="10", item_cid="10", ih=ih_a, fp=fp_a2, ver=ver_a2)
        # Re-create clean client without instance-level mock of offline_download_specify_path_batch_with_detail
        c_pre = _make_clean_client()
        c_pre.set_tokens("acct_A_acc", "acct_A_ref", persist=False)
        c_pre.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        c_pre.get_file_info = MagicMock(return_value={"file_id": "10"})
        c_pre._make_api_request = MagicMock(return_value={"state": False, "code": 10008, "message": "任务已存在"})
        c_pre.find_offline_tasks_by_urls_checked = MagicMock(return_value={
            "matched": {u1: {"url": u1, "status": 1, "percentDone": 45, "info_hash": ih_a, "wp_path_id": "10"}},
            "tasks": [{"url": u1, "status": 1, "percentDone": 45, "info_hash": ih_a, "wp_path_id": "10"}],
            "complete": True, "error": None,
        })
        c_pre.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = c_pre

        with patch.object(btr, "set_task_items_ownership_from_detail", side_effect=RuntimeError("post-submit DB fail")):
            assert btr.retry_submit_to_115(btm.get_batch_task_items(gid_pre), "/dl") is False
        # SQLite row was ALREADY revoked to 0 BEFORE 115 submit!
        after_row = btm.get_batch_task_items(gid_pre)[0]
        assert after_row["owned_by_current_submit"] == 0
        assert after_row["account_fingerprint"] == ""
        assert after_row["account_token_version"] == 0
    finally:
        with btr._ownership_quarantine_lock:
            btr._ownership_revocation_failed_ids.clear()
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R6 P1-07: Validate ALL explicit identity fields, discard null page-2 & strict get_offline_tasks ─

def test_r6_p1_07_validate_all_explicit_identity_fields_discard_null_page_and_strict_get_offline_tasks():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_target = "magnet:?xt=urn:btih:" + "f" * 40

        # 1. Valid task_id BUT invalid explicit info_hash ("-1" or []) MUST fail closed!
        for bad_ih in ("-1", "0", [], {}, True, 1.5, "bad hash"):
            assert client._offline_task_unique_id({
                "task_id": "100",
                "info_hash": bad_ih,
                "url": u_target,
            }) is None, f"Must reject explicit invalid info_hash={bad_ih!r} even when task_id is valid!"

        # 2. Page 2 contains null / info_hash="-1" / info_hash=[] ->
        #    BOTH checked API AND compat wrapper discard ALL page-1 accumulated tasks (0 / None)!
        p1 = {"tasks": [{"task_id": "1", "url": "http://example.com/1", "status": 2}], "count": 2, "page_count": 2}
        bad_p2_cases = [
            {"tasks": [None], "count": 2, "page_count": 2},
            {"tasks": [{"task_id": "2", "info_hash": "-1", "url": "http://example.com/2", "status": 2}], "count": 2, "page_count": 2},
            {"tasks": [{"task_id": "2", "info_hash": [], "url": "http://example.com/2", "status": 2}], "count": 2, "page_count": 2},
        ]
        for idx, p2 in enumerate(bad_p2_cases):
            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            qres = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
            assert qres["complete"] is False, f"Case {idx}: must be complete=False"
            assert qres["tasks"] == [], f"Case {idx}: MUST discard all page-1 tasks, got {qres['tasks']}"

            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            assert client.get_offline_tasks_for_links([u_target], max_pages=5, use_cache=False) is None

            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            assert client.find_offline_tasks_by_urls([u_target]) == {}

        # 3. get_offline_tasks() rejects task_id=0, info_hash="-1", info_hash=[] and null entries (returns None)
        for bad_item in (
            {"task_id": 0, "url": "http://example.com/bad", "status": 2},
            {"task_id": "5", "info_hash": "-1", "url": "http://example.com/bad", "status": 2},
            {"task_id": "5", "info_hash": [], "url": "http://example.com/bad", "status": 2},
            None,
        ):
            client._make_api_request = MagicMock(return_value={
                "code": 0,
                "data": {"page_count": 1, "tasks": [bad_item]},
            })
            assert client.get_offline_tasks() is None, f"get_offline_tasks must reject {bad_item!r}"
    finally:
        init.logger = old_logger


# ── R6 P1-10: .meta.json-first write prevents partial cold start & strict legacy 2-key migration ─

def test_r6_p1_10_meta_first_write_prevents_partial_cold_start_and_strict_legacy_migration(tmp_path):
    from app.core import config_store

    old_tok, old_cfg, old_logger = init.TOKEN_FILE, init.bot_config, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    init.bot_config = {"access_token": "yaml_old_acc", "refresh_token": "yaml_old_ref"}
    meta_path = OpenAPI_115._token_meta_path(init.TOKEN_FILE)
    try:
        # 1. Simulate OSError when writing .meta.json during set_tokens("partial_acc", "partial_ref") ->
        #    115_tokens.json MUST NOT be written, set_tokens returns False, cold start NEVER accepts "partial_acc"!
        c1 = _make_clean_client()
        c1.token_version = 6
        orig_atomic = config_store.atomic_write_text

        def _fail_meta_write(path, content, *a, **kw):
            if os.path.basename(str(path)).endswith(".meta.json"):
                raise OSError("simulated meta write failure")
            return orig_atomic(path, content, *a, **kw)

        with patch.object(config_store, "atomic_write_text", side_effect=_fail_meta_write):
            ok_set = c1.set_tokens("partial_acc", "partial_ref", persist=True)
        assert ok_set is False
        assert not os.path.exists(init.TOKEN_FILE)
        assert not os.path.exists(meta_path)

        # Even if an old verified v6 pair existed before, .meta.json write failure leaves v6 intact, NOT "partial"!
        assert OpenAPI_115.save_token_to_file("good_v6_acc", "good_v6_ref", init.TOKEN_FILE, token_version=6) is True
        with patch.object(config_store, "atomic_write_text", side_effect=_fail_meta_write):
            assert c1.set_tokens("partial_acc_2", "partial_ref_2", persist=True) is False
        cold_after_meta_fail = _make_clean_client()
        cold_after_meta_fail.access_token = ""
        cold_after_meta_fail.refresh_token = ""
        cold_after_meta_fail.get_token()
        assert cold_after_meta_fail.access_token == "good_v6_acc"
        assert cold_after_meta_fail.token_version == 6

        # 2. Simulate OSError when writing main 115_tokens.json AFTER .meta.json succeeded ->
        #    cold start sees .meta.json mismatch and FAILS CLOSED (neither "partial" nor YAML fallback)!
        os.remove(init.TOKEN_FILE)
        os.remove(meta_path)

        def _fail_main_write(path, content, *a, **kw):
            if os.path.abspath(str(path)) == os.path.abspath(init.TOKEN_FILE):
                raise OSError("simulated main token write failure")
            return orig_atomic(path, content, *a, **kw)

        with patch.object(config_store, "atomic_write_text", side_effect=_fail_main_write):
            assert c1.set_tokens("partial_acc_3", "partial_ref_3", persist=True) is False
        assert os.path.exists(meta_path)
        assert not os.path.exists(init.TOKEN_FILE)
        cold_orphan_meta = _make_clean_client()
        cold_orphan_meta.access_token = ""
        cold_orphan_meta.refresh_token = ""
        cold_orphan_meta.get_token()
        assert cold_orphan_meta.access_token == "" and cold_orphan_meta.refresh_token == ""

        # 3. Cold-start legacy migration MUST reject extra keys, numbers, lists, booleans (and block YAML fallback!)
        os.remove(meta_path)
        bad_legacy_payloads = [
            {"access_token": "leg_acc", "refresh_token": "leg_ref", "extra_field": "unexpected"},
            {"access_token": 123456, "refresh_token": "leg_ref"},
            {"access_token": "leg_acc", "refresh_token": ["leg_ref"]},
            {"access_token": True, "refresh_token": "leg_ref"},
            {"access_token": "", "refresh_token": "leg_ref"},
        ]
        for idx, payload in enumerate(bad_legacy_payloads):
            with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            cold_bad = _make_clean_client()
            cold_bad.access_token = ""
            cold_bad.refresh_token = ""
            cold_bad.get_token()
            assert cold_bad.access_token == "" and cold_bad.refresh_token == "", f"Case {idx}: must reject {payload!r}"
            assert not os.path.exists(meta_path), f"Case {idx}: must NOT fall back to YAML and write meta!"
    finally:
        init.TOKEN_FILE, init.bot_config, init.logger = old_tok, old_cfg, old_logger


# ── R6 R4-P1-01: Single-page get_offline_tasks_by_page enforces terminal account switch guard ─

def test_r6_r4_p1_01_single_page_get_offline_tasks_by_page_account_switch():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        u_a = "magnet:?xt=urn:btih:" + "1" * 40
        payloads = [
            {"page_count": 1, "count": 1, "tasks": [{"task_id": "1", "url": u_a, "status": 2}]},
            {"page_count": 0, "tasks": [{"task_id": "1", "url": u_a, "status": 2}]},
            {"tasks": [{"task_id": "1", "url": u_a, "status": 2}]},
        ]
        for idx, data_payload in enumerate(payloads):
            client = _make_clean_client()
            client.set_tokens(f"acct_A_{idx}", f"ref_A_{idx}", persist=False)

            def _req_and_switch(method, url, params=None, data=None, headers=None, _c=client, _i=idx, _p=data_payload):
                # Switch to Account B while single-page HTTP call is in flight!
                _c.set_tokens(f"acct_B_{_i}", f"ref_B_{_i}", persist=False)
                return {"code": 0, "data": _p}

            client._make_api_request = MagicMock(side_effect=_req_and_switch)
            page_res = client.get_offline_tasks_by_page(page=1)
            assert isinstance(page_res, dict)
            assert page_res.get("account_switched") is True, f"Case {idx}: expected account_switched=True"
            assert page_res.get("error") == "account_switched"
            assert page_res.get("tasks") == []
            assert page_res.get("page_count") == 0
    finally:
        init.logger = old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Round 7 Astra 6.3 Core & Infra Final Zero-Residual Regression Tests
# ══════════════════════════════════════════════════════════════════════════════


# ── R7 P0-02 + R4-P0-01: Real submit extracts task_id/info_hash & mid-POST switch never credits Account B ─

def test_r7_p0_02_and_r4_p0_01_submit_identity_extraction_and_mid_post_account_switch(tmp_path):
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r7_submit_switch.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:" + "1" * 40
        u2 = "magnet:?xt=urn:btih:" + "2" * 40
        ih1 = "1" * 40
        ih2 = "2" * 40

        # 1. Real single submit extracts task_id + info_hash from dict response.data
        c1 = _make_clean_client()
        c1.set_tokens("acc_A_1", "ref_A_1", persist=False)
        ver_a1, fp_a1 = c1._current_account_cache_scope()
        c1.get_file_info = MagicMock(return_value={"file_id": "10"})
        c1._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": {"task_id": "8", "info_hash": ih1, "url": u1},
        })
        d_single = c1.offline_download_specify_path_with_detail(u1, "/dl")
        assert d_single["ok"] is True
        assert d_single["account_fingerprint"] == fp_a1
        assert d_single["account_token_version"] == ver_a1
        assert len(d_single["results"]) == 1
        assert d_single["results"][0]["owned_by_current_submit"] is True
        assert d_single["results"][0]["task_id"] == "8"
        assert d_single["results"][0]["info_hash"] == ih1

        # 2. Real batch submit extracts task_id (or id) + info_hash (or hash) from list response.data
        c2 = _make_clean_client()
        c2.set_tokens("acc_A_2", "ref_A_2", persist=False)
        c2.get_file_info = MagicMock(return_value={"file_id": "10"})
        c2._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": [
                {"id": "80", "hash": ih1, "url": u1},
                {"task_id": "81", "info_hash": ih2, "url": u2},
            ],
        })
        d_batch = c2.offline_download_specify_path_batch_with_detail([u1, u2], "/dl")
        assert d_batch["ok"] is True
        assert d_batch["by_url"][u1]["task_id"] == "80"
        assert d_batch["by_url"][u1]["info_hash"] == ih1
        assert d_batch["by_url"][u2]["task_id"] == "81"
        assert d_batch["by_url"][u2]["info_hash"] == ih2

        # 3. R4-P0-01 real SQLite retry probe: Account A (v1) posts submit;
        #    while POST is in flight, another thread switches client to Account B (v2)!
        #    Must bind Bearer A on wire, return ok=False & account_switched=True with start_fp/start_ver,
        #    NEVER write Account B ownership into SQLite, and subsequent B poll MUST send ZERO del_task calls!
        gid = btm.create_batch_task_group("R7Switch", "/dl", 1)
        btm.save_batch_task_items(gid, [{"link": u1}])
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))

        c_race = _make_clean_client()
        c_race.set_tokens("acc_A_race", "ref_A_race", persist=False)
        ver_a, fp_a = c_race._current_account_cache_scope()
        c_race.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        c_race.get_file_info = MagicMock(return_value={"file_id": "10"})
        captured_headers = []
        del_calls = []

        def _post_with_concurrent_switch(method, url, params=None, data=None, headers=None):
            if url.endswith("/open/offline/add_task_urls"):
                captured_headers.append(dict(headers or {}))
                # Another thread switches client to Account B BEFORE POST returns!
                sw_thread = threading.Thread(
                    target=lambda: c_race.set_tokens("acc_B_race", "ref_B_race", persist=False)
                )
                sw_thread.start()
                sw_thread.join(timeout=5)
                return {"state": True, "code": 0, "data": [{"task_id": "8", "info_hash": ih1, "url": u1}]}
            if url.endswith("/open/offline/del_task"):
                del_calls.append((dict(headers or {}), dict(data or {})))
                return {"state": True}
            return {"code": 0, "data": {}}

        c_race._make_api_request = MagicMock(side_effect=_post_with_concurrent_switch)
        init.openapi_115 = c_race

        ok_retry = btr.retry_submit_to_115(btm.get_batch_task_items(gid), "/dl")
        assert ok_retry is False
        assert len(captured_headers) == 1
        assert captured_headers[0].get("Authorization") == "Bearer acc_A_race"

        # Submit detail MUST stay locked to Account A snapshot and mark account_switched=True & owned=False!
        last_det = c_race.get_last_offline_submit_detail()
        assert last_det["ok"] is False
        assert last_det.get("account_switched") is True
        assert last_det["account_fingerprint"] == fp_a
        assert last_det["account_token_version"] == ver_a
        assert all(r["owned_by_current_submit"] is False for r in last_det["results"])

        # SQLite row MUST NOT be owned by Account B (owned=0, fp="", ver=0)!
        row_after = btm.get_batch_task_items(gid)[0]
        assert row_after["owned_by_current_submit"] == 0
        assert row_after["account_fingerprint"] == ""
        assert row_after["account_token_version"] == 0
        assert row_after["cloud_info_hash"] == ""

        # Subsequent retry poll under Account B sees completed same-link task -> ZERO del_task calls!
        c_race.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"task_id": "9", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        assert del_calls == []

        # Single-submit direct mid-POST switch check too
        c_single_sw = _make_clean_client()
        c_single_sw.set_tokens("acc_A_s", "ref_A_s", persist=False)
        ver_as, fp_as = c_single_sw._current_account_cache_scope()
        c_single_sw.get_file_info = MagicMock(return_value={"file_id": "10"})

        def _single_post_sw(method, url, params=None, data=None, headers=None):
            c_single_sw.set_tokens("acc_B_s", "ref_B_s", persist=False)
            return {"state": True, "code": 0, "data": {"task_id": "8", "info_hash": ih1}}

        c_single_sw._make_api_request = MagicMock(side_effect=_single_post_sw)
        det_sw = c_single_sw.offline_download_specify_path_with_detail(u1, "/dl")
        assert det_sw["ok"] is False
        assert det_sw.get("account_switched") is True
        assert det_sw["account_fingerprint"] == fp_as
        assert det_sw["account_token_version"] == ver_as
        assert all(r["owned_by_current_submit"] is False for r in det_sw["results"])
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R7 P1-04: ID alias conflict, type alias conflict & account-bound file/offline ops ─

def test_r7_p1_04_id_and_type_alias_conflicts_and_account_bound_ops(tmp_path):
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()

        # 1. ID alias conflict: fid="37", file_id="99" -> id_alias_conflict (ok=False, items=[])
        for conflict_item in (
            {"fid": "37", "file_id": "99", "pid": "50", "fn": "dup.mkv", "fc": "1"},
            {"fid": "37", "cid": "99", "pid": "50", "fn": "dup.mkv", "fc": "1"},
            {"file_id": "37", "category_id": "99", "pid": "50", "fn": "dup.mkv", "fc": "1"},
        ):
            client._get_file_list_raw_response = MagicMock(return_value={
                "code": 0, "count": 1, "data": [conflict_item],
            })
            res = client.get_file_list_page_checked("50", offset=0, limit=1150)
            assert res["ok"] is False and res["error"] == "id_alias_conflict" and res["items"] == []
            all_items, all_ok = client.get_file_list_all_pages("50", show_dir=1, strict=True)
            assert all_ok is False and all_items == []

        # 2. Type alias conflict: fc="1", file_category="0" (or fc="0", is_dir=False) -> type_alias_conflict
        for bad_type_item in (
            {"fid": "37", "pid": "50", "fn": "dup.mkv", "fc": "1", "file_category": "0"},
            {"fid": "37", "pid": "50", "fn": "dup.mkv", "fc": "0", "is_dir": False},
            {"fid": "37", "pid": "50", "fn": "dup.mkv", "file_category": "1", "is_dir": True},
        ):
            client._get_file_list_raw_response = MagicMock(return_value={
                "code": 0, "count": 1, "data": [bad_type_item],
            })
            res = client.get_file_list_page_checked("50", offset=0, limit=1150)
            assert res["ok"] is False and res["error"] == "type_alias_conflict" and res["items"] == []
            all_items, all_ok = client.get_file_list_all_pages("50", show_dir=1, strict=True)
            assert all_ok is False and all_items == []

        # 3. Consistent aliases pass cleanly
        client._get_file_list_raw_response = MagicMock(return_value={
            "code": 0,
            "count": 1,
            "data": [{"fid": "37", "file_id": "37", "pid": "50", "fn": "ok.mkv", "fc": "1", "file_category": "1", "is_dir": False}],
        })
        ok_res = client.get_file_list_page_checked("50", offset=0, limit=1150)
        assert ok_res["ok"] is True and len(ok_res["items"]) == 1

        # 4. Account-bound ops: get_file_info_by_id, move_files, upload_file_to_cid, clear_cloud_task, del_faild_offline_task
        c_ops = _make_clean_client()
        c_ops.set_tokens("acc_A_ops", "ref_A_ops", persist=False)
        ver_a, fp_a = c_ops._current_account_cache_scope()
        c_ops._make_api_request = MagicMock(return_value={"state": True, "code": 0, "data": {"file_id": "37"}})
        c_ops.set_tokens("acc_B_ops", "ref_B_ops", persist=False)

        sample_file = tmp_path / "sample.bin"
        sample_file.write_bytes(b"hello-115-bound-ops")

        assert c_ops.get_file_info_by_id("37", expected_account_fp=fp_a, expected_token_version=ver_a) is None
        mv_ok, mv_err = c_ops.move_files("37", "50", expected_account_fp=fp_a, expected_token_version=ver_a)
        assert mv_ok is False and "账号已切换" in mv_err
        up_res = c_ops.upload_file_to_cid(
            file_path=str(sample_file),
            file_name="sample.bin",
            to_cid="50",
            expected_account_fp=fp_a,
            expected_token_version=ver_a,
        )
        assert up_res["ok"] is False and up_res.get("account_switched") is True
        assert c_ops.clear_cloud_task(1, expected_account_fp=fp_a, expected_token_version=ver_a) is None
        assert c_ops.del_faild_offline_task("ih_37", expected_account_fp=fp_a, expected_token_version=ver_a) is None
        c_ops._make_api_request.assert_not_called()
    finally:
        init.logger = old_logger


# ── R7 P1-06: SQLite RAISE(IGNORE) 0-row revoke & RAISE(ABORT) persisted across module reload ─

def test_r7_p1_06_sqlite_raise_ignore_zero_rows_and_reload_persisted_quarantine(tmp_path):
    import importlib
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r7_p1_06.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        u1 = "magnet:?xt=urn:btih:" + "6" * 40
        ih1 = "6" * 40

        client = _make_clean_client()
        client.set_tokens("acct_A_p106", "ref_A_p106", persist=False)
        ver_a, fp_a = client._current_account_cache_scope()
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        def _make_owned_due(name: str):
            gid = btm.create_batch_task_group(name, "/dl", 1)
            btm.save_batch_task_items(gid, [{
                "link": u1,
                "owned_by_current_submit": True,
                "wp_path_id": "10",
                "cloud_info_hash": ih1,
                "account_fingerprint": fp_a,
                "account_token_version": ver_a,
            }])
            assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
            with SqlLiteLib() as sq:
                sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))
            return gid

        # 1. SQLite RAISE(IGNORE) trigger causes UPDATE rowcount=0 without raising sqlite3.IntegrityError!
        #    revoke_task_items_ownership MUST raise RuntimeError, retry_submit_to_115 MUST return False
        #    BEFORE calling 115 submit, and subsequent completion MUST NOT call del_task!
        gid_ign = _make_owned_due("RaiseIgnore")
        with SqlLiteLib() as sq:
            sq.execute_strict(
                """
                CREATE TRIGGER ignore_revoke_own
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(IGNORE);
                END;
                """
            )

        items_ign = btm.get_batch_task_items(gid_ign)
        with pytest.raises(RuntimeError):
            btm.revoke_task_items_ownership(gid_ign, item_ids=[items_ign[0]["id"]])

        client._make_api_request = MagicMock(return_value={"state": False, "code": 10008, "message": "任务已存在"})
        assert btr.retry_submit_to_115(items_ign, "/dl") is False
        client._make_api_request.assert_not_called()

        # Even if cloud later shows completed, quarantined item MUST NOT delete!
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"task_id": "10", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_ign, btm.get_batch_task_items(gid_ign))
        client.del_faild_offline_task.assert_not_called()

        # 2. Drop RAISE(IGNORE), install RAISE(ABORT), fail revoke -> importlib.reload(btr) ->
        #    persisted sidecar quarantine STILL blocks del_task!
        with SqlLiteLib() as sq:
            sq.execute_strict("DROP TRIGGER ignore_revoke_own")
            sq.execute_strict(
                """
                CREATE TRIGGER abort_revoke_own
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(ABORT, 'abort revoke');
                END;
                """
            )
        gid_ab = _make_owned_due("RaiseAbortReload")
        assert btr.retry_submit_to_115(btm.get_batch_task_items(gid_ab), "/dl") is False

        sidecar_path = f"{os.path.abspath(init.DB_FILE)}.ownership_quarantine.json"
        assert os.path.exists(sidecar_path)

        # Simulate process restart / module reload clearing in-memory globals!
        btr = importlib.reload(btr)
        client.del_faild_offline_task.reset_mock()
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_ab, btm.get_batch_task_items(gid_ab))
        client.del_faild_offline_task.assert_not_called()
    finally:
        with btr._ownership_quarantine_lock:
            btr._ownership_revocation_failed_ids.clear()
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R7 P1-07: Combined invalid identity + bad pagination metadata discards ALL page-1 tasks & single-page guard ─

def test_r7_p1_07_combined_invalid_identity_and_pagination_errors_discard_all_and_single_page_validation():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        u_target = "magnet:?xt=urn:btih:" + "7" * 40
        p1 = {
            "tasks": [{"task_id": "1", "url": "http://example.com/p1", "info_hash": "a" * 40, "status": 2}],
            "count": 2,
            "page_count": 2,
        }

        combined_p2_cases = [
            # info_hash="-1" + count drift (2 -> 3)
            {
                "tasks": [{"task_id": "2", "url": "http://example.com/p2", "info_hash": "-1", "status": 2}],
                "count": 3,
                "page_count": 2,
            },
            # task_id=0 + count="bad"
            {
                "tasks": [{"task_id": 0, "url": "http://example.com/p2", "status": 2}],
                "count": "bad",
                "page_count": 2,
            },
            # info_hash=[] + count="bad"
            {
                "tasks": [{"task_id": "2", "url": "http://example.com/p2", "info_hash": [], "status": 2}],
                "count": "bad",
                "page_count": 2,
            },
        ]

        for idx, p2 in enumerate(combined_p2_cases):
            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            qres = client.get_offline_tasks_for_links_checked([u_target], max_pages=5, use_cache=False)
            assert qres["complete"] is False, f"Case {idx}: must be incomplete"
            assert qres["tasks"] == [], f"Case {idx}: MUST discard page-1 tasks, got {qres['tasks']!r}"

            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            assert client.get_offline_tasks_for_links([u_target], max_pages=5, use_cache=False) is None

            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            fres = client.find_offline_tasks_by_urls_checked([u_target])
            assert fres["complete"] is False and fres["tasks"] == [] and fres["matched"] == {}

            client.get_offline_tasks_by_page = MagicMock(side_effect=[p1, p2])
            assert client.find_offline_tasks_by_urls([u_target]) == {}

        # Single-page get_offline_tasks_by_page() itself rejects null & task_id=0 / info_hash="-1"
        c_sp = _make_clean_client()
        for bad_single_item in (
            None,
            {"task_id": 0, "url": "http://example.com/bad", "status": 2},
            {"task_id": "5", "info_hash": "-1", "url": "http://example.com/bad", "status": 2},
            {"task_id": "5", "info_hash": [], "url": "http://example.com/bad", "status": 2},
        ):
            c_sp._make_api_request = MagicMock(return_value={
                "code": 0,
                "data": {"page_count": 1, "count": 1, "tasks": [bad_single_item]},
            })
            sp_res = c_sp.get_offline_tasks_by_page(page=1)
            assert isinstance(sp_res, dict)
            assert sp_res["tasks"] == []
            assert sp_res["page_count"] == 0
            assert sp_res["error"] == "invalid_task_item"
    finally:
        init.logger = old_logger


# ── R7 P1-10: Duplicate JSON keys & non-string YAML credentials rejected fail-closed ─

def test_r7_p1_10_duplicate_json_keys_and_yaml_non_string_credentials_rejected(tmp_path):
    old_tok, old_cfg, old_logger = init.TOKEN_FILE, init.bot_config, init.logger
    init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
    init.logger = _CaptureLogger()
    meta_path = OpenAPI_115._token_meta_path(init.TOKEN_FILE)
    try:
        # 1. Duplicate JSON key in 115_tokens.json: {"access_token": true, "access_token": "real", "refresh_token": "r"}
        init.bot_config = {"access_token": "yaml_fallback_acc", "refresh_token": "yaml_fallback_ref"}
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write('{"access_token": true, "access_token": "real_acc", "refresh_token": "real_ref"}')
        c_dup = _make_clean_client()
        c_dup.access_token = ""
        c_dup.refresh_token = ""
        c_dup.get_token()
        assert c_dup.access_token == "" and c_dup.refresh_token == ""
        assert c_dup.token_version == 0
        assert not os.path.exists(meta_path)

        # Duplicate JSON key in .meta.json also rejected!
        with open(init.TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write('{"access_token": "real_acc", "refresh_token": "real_ref"}')
        with open(meta_path, "w", encoding="utf-8") as mf:
            mf.write(
                '{"token_version": 1, "token_version": 9, '
                f'"access_sha256_prefix": "{OpenAPI_115._token_fingerprint("real_acc")}", '
                f'"refresh_sha256_prefix": "{OpenAPI_115._token_fingerprint("real_ref")}"}}'
            )
        c_dup_meta = _make_clean_client()
        c_dup_meta.access_token = ""
        c_dup_meta.refresh_token = ""
        c_dup_meta.get_token()
        assert c_dup_meta.access_token == "" and c_dup_meta.refresh_token == ""

        # 2. No token files; YAML fallback has bool/list/int credentials -> fail-closed & ZERO files written!
        os.remove(init.TOKEN_FILE)
        os.remove(meta_path)
        for bad_cfg in (
            {"access_token": True, "refresh_token": ["ref_list"]},
            {"access_token": 12345, "refresh_token": "valid_ref"},
            {"access_token": "valid_acc", "refresh_token": False},
            {"access_token": "   ", "refresh_token": "valid_ref"},
        ):
            init.bot_config = bad_cfg
            c_yaml = _make_clean_client()
            c_yaml.access_token = ""
            c_yaml.refresh_token = ""
            c_yaml.get_token()
            assert c_yaml.access_token == "" and c_yaml.refresh_token == ""
            assert not os.path.exists(init.TOKEN_FILE), f"Must NOT write token file for {bad_cfg!r}"
            assert not os.path.exists(meta_path), f"Must NOT write meta file for {bad_cfg!r}"
    finally:
        init.TOKEN_FILE, init.bot_config, init.logger = old_tok, old_cfg, old_logger


# ── R7 R4-P1-01: Single-page TimeoutError + mid-retry switch to Account B MUST NOT retry with Bearer B ─

def test_r7_r4_p1_01_timeout_retry_abort_on_account_switch_never_sends_bearer_b():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        client = _make_clean_client()
        client.set_tokens("acc_A_tmo", "ref_A_tmo", persist=False)
        auth_headers_seen = []

        def _fake_http_get(url, params=None, headers=None, timeout=None):
            auth_headers_seen.append((headers or {}).get("Authorization"))
            if len(auth_headers_seen) == 1:
                # Thread switches to Account B BEFORE TimeoutError propagates into @handle_token_expiry!
                t_sw = threading.Thread(
                    target=lambda: client.set_tokens("acc_B_tmo", "ref_B_tmo", persist=False)
                )
                t_sw.start()
                t_sw.join(timeout=5)
                raise TimeoutError("simulated timeout during account switch")
            # Should NEVER be reached with Bearer acc_B_tmo!
            resp = MagicMock()
            resp.status_code = 200
            resp.elapsed = None
            resp.json.return_value = {
                "code": 0,
                "data": {
                    "page_count": 1,
                    "count": 1,
                    "tasks": [{"task_id": "999", "name": "B_secret", "url": "magnet:?xt=urn:btih:" + "b" * 40, "status": 2}],
                },
            }
            return resp

        client._http_get = MagicMock(side_effect=_fake_http_get)
        res = client.get_offline_tasks_by_page(page=1)

        # Must make ONLY 1 real HTTP GET (Bearer A), NEVER retry with Bearer B!
        assert auth_headers_seen == ["Bearer acc_A_tmo"]
        assert isinstance(res, dict)
        assert res.get("account_switched") is True
        assert res.get("error") == "account_switched"
        assert res.get("tasks") == []
        assert res.get("page_count") == 0
    finally:
        init.logger = old_logger


# ══════════════════════════════════════════════════════════════════════════════
# Round 8 Astra 6.3 Core Engine Complete Zero-P0/P1 Regression Suite
# ══════════════════════════════════════════════════════════════════════════════


# ── R8 P0-02: Per-item submit state=False/10008, polling id alias mutation & SQLite task_id reload ─

def test_r8_p0_02_per_item_submit_state_false_10008_and_id_alias_mutation_and_sqlite_task_id_reload(tmp_path):
    import importlib
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.DB_FILE = str(tmp_path / "r8_p0_02.db")
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    try:
        u1 = "magnet:?xt=urn:btih:" + "1" * 40
        u2 = "magnet:?xt=urn:btih:" + "2" * 40
        u3 = "magnet:?xt=urn:btih:" + "3" * 40
        ih1 = "1" * 40
        ih2 = "2" * 40
        ih3 = "3" * 40

        # 1. Outer state=True, code=0 with sub-item state=False / code=10008 / errno=10008 / "任务已存在" / generic error:
        #    NEVER mark existing or failed sub-item as owned_by_current_submit=True or status="created"!
        c_sub = _make_clean_client()
        c_sub.set_tokens("acc_r8_p002", "ref_r8_p002", persist=False)
        c_sub.get_file_info = MagicMock(return_value={"file_id": "10"})

        # 1a. Batch mixed: u1 created, u2 state=False code=10008, u3 errno=10008 + "任务已存在"
        c_sub._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": [
                {"state": True, "code": 0, "task_id": "8", "info_hash": ih1, "url": u1},
                {"state": False, "code": 10008, "message": "任务已存在", "id": "37", "info_hash": ih2, "url": u2},
                {"state": True, "errno": 10008, "message": "任务已存在", "task_id": "38", "info_hash": ih3, "url": u3},
            ],
        })
        det_mix = c_sub.offline_download_specify_path_batch_with_detail([u1, u2, u3], "/dl")
        assert det_mix["by_url"][u1]["status"] == "created"
        assert det_mix["by_url"][u1]["owned_by_current_submit"] is True
        assert det_mix["by_url"][u1]["task_id"] == "8"
        assert det_mix["by_url"][u2]["status"] == "existing"
        assert det_mix["by_url"][u2]["owned_by_current_submit"] is False
        assert det_mix["by_url"][u3]["status"] == "existing"
        assert det_mix["by_url"][u3]["owned_by_current_submit"] is False
        assert det_mix["reused_existing"] is True
        assert u2 in det_mix["preexisting_urls"] and u3 in det_mix["preexisting_urls"]

        # 1b. Single submit outer state=True, dict data has state=False & code=10008 -> existing, owned=False
        c_sub._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": {"state": False, "code": 10008, "message": "任务已存在", "task_id": "37", "info_hash": ih2, "url": u2},
        })
        det_single_ex = c_sub.offline_download_specify_path_with_detail(u2, "/dl")
        assert det_single_ex["by_url"][u2]["status"] == "existing"
        assert det_single_ex["by_url"][u2]["owned_by_current_submit"] is False
        assert det_single_ex["reused_existing"] is True

        # 1c. Sub-item generic failure under outer state=True -> status="failed", owned=False, ok=False
        c_sub._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": [{"state": False, "code": 9001, "message": "链接无效", "url": u1}],
        })
        det_sub_fail = c_sub.offline_download_specify_path_batch_with_detail([u1], "/dl")
        assert det_sub_fail["ok"] is False
        assert det_sub_fail["by_url"][u1]["status"] == "failed"
        assert det_sub_fail["by_url"][u1]["owned_by_current_submit"] is False

        # 2. Polling `id` alias normalization & conflict rejection
        norm_alias = c_sub._normalize_offline_task({"id": "8", "info_hash": ih1, "url": u1, "status": 2, "percentDone": 100})
        assert norm_alias["task_id"] == "8"
        assert c_sub._offline_task_unique_id(norm_alias) is not None

        norm_conflict = c_sub._normalize_offline_task({"task_id": "8", "id": "9", "info_hash": ih1, "url": u1, "status": 2})
        assert norm_conflict.get("_task_id_invalid") is True
        assert c_sub._offline_task_unique_id(norm_conflict) is None

        # safe_delete_cloud_offline_record rejects id alias 8->9 AND task_id/id conflict AND accepts matching id="8"
        c_sub.del_faild_offline_task = MagicMock(return_value=True)
        ver_a, fp_a = c_sub._current_account_cache_scope()
        ok_mut, rsn_mut = c_sub.safe_delete_cloud_offline_record(
            {"id": "9", "info_hash": ih1, "url": u1, "status": 2, "percentDone": 100, "wp_path_id": "10"},
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_account_fp=fp_a,
            expected_token_version=ver_a,
            expected_info_hash=ih1,
            expected_task_id="8",
        )
        assert ok_mut is False and rsn_mut == "task_id_mismatch"
        ok_conf, rsn_conf = c_sub.safe_delete_cloud_offline_record(
            {"task_id": "8", "id": "9", "info_hash": ih1, "url": u1, "status": 2, "percentDone": 100, "wp_path_id": "10"},
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_account_fp=fp_a,
            expected_token_version=ver_a,
            expected_info_hash=ih1,
            expected_task_id="8",
        )
        assert ok_conf is False and rsn_conf == "task_id_conflict"
        c_sub.del_faild_offline_task.assert_not_called()

        # Positive control: matching `id` alias "8" == expected_task_id "8" succeeds with delete_source_file=False!
        ok_pos, rsn_pos = c_sub.safe_delete_cloud_offline_record(
            {"id": "8", "info_hash": ih1, "url": u1, "status": 2, "percentDone": 100, "wp_path_id": "10"},
            owned_by_current_submit=True,
            expected_wp_path_id="10",
            expected_account_fp=fp_a,
            expected_token_version=ver_a,
            expected_info_hash=ih1,
            expected_task_id="8",
        )
        assert ok_pos is True and rsn_pos == "deleted"
        c_sub.del_faild_offline_task.assert_called_once_with(ih1, delete_source_file=False)

        # 3. Idempotent SQLite migration adds task_id column to legacy batch_task_item table
        with SqlLiteLib() as sq:
            sq.execute_strict(
                """
                CREATE TABLE batch_task_item (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    magnet TEXT NOT NULL,
                    resource_name TEXT,
                    status TEXT DEFAULT 'pending',
                    retry_count INTEGER DEFAULT 0,
                    max_retry INTEGER DEFAULT 5,
                    last_retry_at INTEGER,
                    next_retry_at INTEGER,
                    completed_at INTEGER,
                    created_at INTEGER NOT NULL
                )
                """
            )
        btm.initialize_batch_task_tables(reset_sql=False, run_migration=False)
        btm.initialize_batch_task_tables(reset_sql=False, run_migration=False)  # second run stays idempotent
        with SqlLiteLib() as sq:
            cols = {r["name"] for r in (sq.query_all("PRAGMA table_info(batch_task_item)") or [])}
        assert "task_id" in cols

        # 4. End-to-end SQLite persistence of task_id="8" across importlib.reload(btr):
        #    Cloud poll returning task_id="9" OR id="9" MUST NOT delete; matching task_id="8" / id="8" MUST delete!
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        client = _make_clean_client()
        client.set_tokens("acc_r8_reload", "ref_r8_reload", persist=False)
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        client._make_api_request = MagicMock(return_value={
            "state": True,
            "code": 0,
            "data": [{"state": True, "code": 0, "id": "8", "info_hash": ih1, "url": u1}],
        })
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        gid = btm.create_batch_task_group("R8TaskIdReload", "/dl", 1)
        btm.save_batch_task_items(gid, [{"link": u1}])
        assert btm.mark_pending_items_failed(gid, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid,))

        assert btr.retry_submit_to_115(btm.get_batch_task_items(gid), "/dl") is True
        persisted_row = btm.get_batch_task_items(gid)[0]
        assert persisted_row["owned_by_current_submit"] == 1
        assert persisted_row["task_id"] == "8"

        # Simulate process restart / module reload!
        btr = importlib.reload(btr)

        # 4a. Cloud poll returns mutated task_id="9" -> MUST NOT delete!
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"task_id": "9", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        client.del_faild_offline_task.assert_not_called()

        # Reset item back to failed due and test mutated `id` alias "9" -> MUST NOT delete!
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_item SET status='failed', next_retry_at=0 WHERE group_id=?", (gid,))
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"id": "9", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        client.del_faild_offline_task.assert_not_called()

        # 4b. Positive control: matching `id` alias "8" -> deletes cloud record cleanly with delete_source_file=False!
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_item SET status='failed', next_retry_at=0 WHERE group_id=?", (gid,))
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"id": "8", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid, btm.get_batch_task_items(gid))
        client.del_faild_offline_task.assert_called_once_with(ih1, delete_source_file=False)
    finally:
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R8 R4-P0-01: 10008 duplicate handler locks start account snapshot & blocks B resubmit ─

def test_r8_r4_p0_01_10008_duplicate_handler_entry_and_resubmit_account_switch_and_empty_snapshot():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        u_existing = "magnet:?xt=urn:btih:" + "1" * 40
        u_new = "magnet:?xt=urn:btih:" + "2" * 40
        ih_ex = "1" * 40

        # 1. Account A submits -> receives 10008 -> switches to Account B BEFORE entering 10008 handler!
        #    MUST send ZERO resubmit POSTs with Bearer B!
        c1 = _make_clean_client()
        c1.set_tokens("acc_A_10008", "ref_A_10008", persist=False)
        c1.get_file_info = MagicMock(return_value={"file_id": "10"})
        post_auths = []

        def _fake_api_c1(method, url, params=None, data=None, headers=None):
            if url.endswith("/open/offline/add_task_urls"):
                post_auths.append((headers or {}).get("Authorization"))
                if len(post_auths) == 1:
                    # Switch to B as soon as 10008 response is returned!
                    c1.set_tokens("acc_B_10008", "ref_B_10008", persist=False)
                    return {"state": False, "code": 10008, "message": "任务已存在"}
                return {"state": True, "code": 0}
            return {"code": 0, "data": {}}

        c1._make_api_request = MagicMock(side_effect=_fake_api_c1)
        det1 = c1.offline_download_specify_path_batch_with_detail([u_existing, u_new], "/dl")
        assert det1["ok"] is False
        assert det1.get("account_switched") is True
        assert post_auths == ["Bearer acc_A_10008"]

        # 2. Switch to Account B AFTER 10008 lookup finishes and RIGHT BEFORE resubmit POST!
        c2 = _make_clean_client()
        c2.set_tokens("acc_A_dup2", "ref_A_dup2", persist=False)
        ver_a2, fp_a2 = c2._current_account_cache_scope()
        post_auths_2 = []

        def _lookup_then_switch(_urls):
            c2.set_tokens("acc_B_dup2", "ref_B_dup2", persist=False)
            return {
                "matched": {
                    u_existing: {"url": u_existing, "status": 1, "percentDone": 10, "info_hash": ih_ex, "wp_path_id": "10"},
                },
                "tasks": [],
                "complete": True,
                "error": None,
            }

        c2.find_offline_tasks_by_urls_checked = MagicMock(side_effect=_lookup_then_switch)
        c2._make_api_request = MagicMock(
            side_effect=lambda method, url, params=None, data=None, headers=None: (
                post_auths_2.append((headers or {}).get("Authorization")) or {"state": True, "code": 0}
            )
        )
        ok2, det2 = c2._handle_duplicate_offline_submit_detailed(
            [u_existing, u_new],
            f"{c2.base_url}/open/offline/add_task_urls",
            "10",
            {"state": False, "code": 10008, "message": "任务已存在"},
            expected_account_fp=fp_a2,
            expected_token_version=ver_a2,
        )
        assert ok2 is False
        assert det2.get("account_switched") is True
        assert post_auths_2 == []

        # 3. Empty credentials / invalid expected_account_fp / expected_token_version <= 0 MUST fail closed!
        c_empty = OpenAPI_115.create_empty()
        c_empty._make_api_request = MagicMock(return_value={"state": True, "code": 0})
        det_empty = c_empty.offline_download_specify_path_batch_with_detail([u_new], "/dl")
        assert det_empty["ok"] is False
        assert det_empty["error"] == "empty_account_credentials"
        c_empty._make_api_request.assert_not_called()

        ok_e1, det_e1 = c_empty._handle_duplicate_offline_submit_detailed(
            [u_new],
            f"{c_empty.base_url}/open/offline/add_task_urls",
            "10",
            {"state": False, "code": 10008, "message": "任务已存在"},
        )
        assert ok_e1 is False and det_e1["ok"] is False
        c_empty._make_api_request.assert_not_called()

        c_valid = _make_clean_client()
        c_valid.set_tokens("acc_valid", "ref_valid", persist=False)
        c_valid._make_api_request = MagicMock(return_value={"state": True, "code": 0})
        ok_bad_snap, det_bad_snap = c_valid._handle_duplicate_offline_submit_detailed(
            [u_new],
            f"{c_valid.base_url}/open/offline/add_task_urls",
            "10",
            {"state": False, "code": 10008, "message": "任务已存在"},
            expected_account_fp="",
            expected_token_version=0,
        )
        assert ok_bad_snap is False and det_bad_snap["ok"] is False
        c_valid._make_api_request.assert_not_called()
    finally:
        init.logger = old_logger


# ── R8 R7-P0-02 + R7-P0-03: Recursive dir mid-flight switch & strict single ASCII positive file ID ─

def test_r8_r7_p0_02_and_p0_03_recursive_dir_account_switch_and_strict_single_positive_file_id(tmp_path):
    from app.core.open_115_files import _is_strict_single_positive_id

    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        # 1. R7-P0-02: create_dir_recursive switches A -> B after creating layer 1 ("/Root"):
        #    MUST abort immediately with account_switched and send ZERO folder/add requests with Bearer B!
        c_rec = _make_clean_client()
        c_rec.set_tokens("acc_A_dir", "ref_A_dir", persist=False)
        folder_add_calls = []

        def _fake_dir_http(method, url, params=None, data=None, headers=None):
            auth = (headers or {}).get("Authorization")
            if url.endswith("/open/folder/get_info"):
                p = (params or {}).get("path")
                if p == "/Root" and len(folder_add_calls) >= 1:
                    return {"code": 0, "data": {"file_id": "101", "file_name": "Root"}}
                return {"code": 20003, "state": False, "message": "目录不存在"}
            if url.endswith("/open/folder/add"):
                folder_add_calls.append((auth, dict(data or {})))
                # Switch to Account B right after layer 1 succeeds!
                c_rec.set_tokens("acc_B_dir", "ref_B_dir", persist=False)
                return {"code": 0, "data": {"file_id": "101"}}
            return {"code": 0, "data": {}}

        c_rec._make_api_request = MagicMock(side_effect=_fake_dir_http)
        with patch("app.core.open_115_files.time.sleep"):
            with pytest.raises(NonRetryableAPIError) as exc_rec:
                c_rec.create_dir_recursive("/Root/Sub/Leaf")
        assert exc_rec.value.code == "account_switched"
        assert len(folder_add_calls) == 1
        assert folder_add_calls[0][0] == "Bearer acc_A_dir"
        assert all(auth != "Bearer acc_B_dir" for auth, _ in folder_add_calls)

        # 2. create_dir_for_file_with_status switches A -> B between get_file_info and create_directory -> ZERO Bearer B!
        c_sub = _make_clean_client()
        c_sub.set_tokens("acc_A_sub", "ref_A_sub", persist=False)
        ver_sub, fp_sub = c_sub._current_account_cache_scope()
        sub_adds = []

        def _fake_sub_http(method, url, params=None, data=None, headers=None):
            if url.endswith("/open/folder/get_info"):
                c_sub.set_tokens("acc_B_sub", "ref_B_sub", persist=False)
                return {"code": 0, "data": {"file_id": "200", "file_name": "Parent"}}
            if url.endswith("/open/folder/add"):
                sub_adds.append((headers or {}).get("Authorization"))
                return {"code": 0, "data": {"file_id": "201"}}
            return {"code": 0, "data": {}}

        c_sub._make_api_request = MagicMock(side_effect=_fake_sub_http)
        ok_sub, created_sub = c_sub.create_dir_for_file_with_status(
            "/Parent", "Child", expected_account_fp=fp_sub, expected_token_version=ver_sub
        )
        assert (ok_sub, created_sub) == (False, False)
        assert sub_adds == []

        # 3. Explicit empty credentials rejected fail-closed on directory helpers
        c_chk = _make_clean_client()
        c_chk.set_tokens("acc_A_chk", "ref_A_chk", persist=False)
        c_chk._make_api_request = MagicMock(return_value={"code": 0, "data": {"file_id": "10"}})
        with pytest.raises(NonRetryableAPIError):
            c_chk.create_dir_recursive("/A/B", expected_account_fp="", expected_token_version=0)
        assert c_chk.create_dir_for_file("/A", "B", expected_account_fp="") is False
        assert c_chk.create_dir_for_file_with_status("/A", "B", expected_token_version=0) == (False, False)
        assert c_chk.create_directory("10", "B", expected_account_fp="", expected_token_version=0) is False
        c_chk._make_api_request.assert_not_called()

        # 4. R7-P0-03: _is_strict_single_positive_id & Core file CRUD reject compound/negative/zero/whitespace/non-ASCII IDs
        assert _is_strict_single_positive_id("37") is True
        assert _is_strict_single_positive_id(37) is True
        bad_ids = ("37,99", "-1", -1, "0", 0, "", " 37", "37 ", "37\n", "037", "٣٧", "²", True, False, ["37"], {"id": "37"})
        for bad in bad_ids:
            assert _is_strict_single_positive_id(bad) is False, f"Must reject bad ID {bad!r}"

        c_id = _make_clean_client()
        c_id._make_api_request = MagicMock(return_value={"state": True, "code": 0, "data": {"file_id": "37"}})
        sample_file = tmp_path / "strict_id.bin"
        sample_file.write_bytes(b"strict-id-test")

        for bad in ("37,99", "-1", "0", "", " 37 ", "٣٧"):
            assert c_id.delete_files_by_ids(bad)[0] is False
            assert c_id.delete_files_by_ids([bad])[0] is False
            assert c_id.delete_files_by_ids(["37", bad])[0] is False
            assert c_id.delet_file(bad) is False
            assert c_id.move_files_by_ids(bad, "50")[0] is False
            assert c_id.rename_file_by_id_with_detail(bad, "new.mkv")[0] is False
            assert c_id.rename_by_id(bad, "old.mkv", "new.mkv") is False
            if bad != "0":
                assert c_id.get_file_info_by_id(bad) is None
                assert c_id.move_files_by_ids(["37"], bad)[0] is False
                assert c_id.upload_file_to_cid(
                    file_path=str(sample_file),
                    file_name="strict_id.bin",
                    to_cid=bad,
                )["ok"] is False
        c_id._make_api_request.assert_not_called()

        # Upstream path lookup returning compound ID "37,99" or negative "-1" or conflicting fid/file_id MUST fail closed
        # in get_file_info, get_file_info_strict, AND delete_single_file (ZERO /open/ufile/delete calls)!
        for bad_resp_data in (
            {"file_id": "37,99", "file_name": "evil.mkv"},
            {"file_id": "-1", "file_name": "neg.mkv"},
            {"file_id": "0", "file_name": "zero.mkv"},
            {"fid": "37", "file_id": "99", "file_name": "conflict.mkv"},
            {"file_id": "٣٧", "file_name": "unicode.mkv"},
        ):
            delete_posts = []

            def _bad_info_api(method, url, params=None, data=None, headers=None, _d=bad_resp_data):
                if url.endswith("/open/ufile/delete"):
                    delete_posts.append(dict(data or {}))
                    return {"state": True}
                return {"code": 0, "data": _d}

            c_id._make_api_request = MagicMock(side_effect=_bad_info_api)
            assert c_id.get_file_info("/dl/target.mkv") is None
            with pytest.raises(Exception):
                c_id.get_file_info_strict("/dl/target.mkv")
            assert c_id.delete_single_file("/dl/target.mkv") is None
            assert delete_posts == []
    finally:
        init.logger = old_logger


# ── R8 P1-06: SQLite + sidecar double fault & corrupt sidecar preservation ───

def test_r8_p1_06_sqlite_plus_sidecar_double_fault_and_corrupt_sidecar_preservation(tmp_path):
    import importlib
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.core import config_store
    from app.utils.sqlitelib import SqlLiteLib

    old = (init.DB_FILE, init.logger, init.openapi_115, init.bot_config)
    init.logger = _CaptureLogger()
    init.bot_config = {"retry_max_wait_hours": 24, "auto_retry_enabled": True}
    u1 = "magnet:?xt=urn:btih:" + "a" * 40
    ih1 = "a" * 40
    try:
        # ── Case A: Double fault (SQLite trigger ABORT + sidecar atomic_write_text OSError) ──
        init.DB_FILE = str(tmp_path / "r8_p1_06_double_fault.db")
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        client = _make_clean_client()
        client.set_tokens("acc_A_df", "ref_A_df", persist=False)
        ver_a, fp_a = client._current_account_cache_scope()
        client.get_quota_info = MagicMock(return_value={"count": 100, "used": 0})
        client.get_file_info = MagicMock(return_value={"file_id": "10"})
        client.del_faild_offline_task = MagicMock(return_value=True)
        init.openapi_115 = client

        gid_df = btm.create_batch_task_group("DoubleFault", "/dl", 1)
        btm.save_batch_task_items(gid_df, [{
            "link": u1,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "cloud_info_hash": ih1,
            "task_id": "8",
            "account_fingerprint": fp_a,
            "account_token_version": ver_a,
        }])
        assert btm.mark_pending_items_failed(gid_df, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid_df,))
            sq.execute_strict(
                """
                CREATE TRIGGER abort_df_revoke
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(ABORT, 'double fault sqlite abort');
                END;
                """
            )

        with patch.object(config_store, "atomic_write_text", side_effect=OSError("sidecar disk full")):
            assert btr.retry_submit_to_115(btm.get_batch_task_items(gid_df), "/dl") is False

        # Sentinel file & SQLite ownership_quarantine table both persisted!
        sentinel_path = f"{os.path.abspath(init.DB_FILE)}.ownership_quarantine.lock"
        assert os.path.exists(sentinel_path)
        assert btm.is_ownership_quarantined_in_db(None) is True

        # Reload module (wiping module-level memory) AND simulate fresh process by even clearing sentinel/init?
        # First verify normal importlib.reload(btr) blocks deletion completely!
        btr = importlib.reload(btr)
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"task_id": "8", "url": u1, "info_hash": ih1, "status": 2, "percentDone": 100, "wp_path_id": "10"}],
            "count": 1,
            "page_count": 1,
        })
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_df, btm.get_batch_task_items(gid_df))
        client.del_faild_offline_task.assert_not_called()

        # ── Case B: Triple fault (SQLite revoke fails + DB quarantine table write fails + sidecar & sentinel fail) ──
        init.DB_FILE = str(tmp_path / "r8_p1_06_triple_fault.db")
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        gid_tf = btm.create_batch_task_group("TripleFault", "/dl", 1)
        btm.save_batch_task_items(gid_tf, [{
            "link": u1,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "cloud_info_hash": ih1,
            "task_id": "8",
            "account_fingerprint": fp_a,
            "account_token_version": ver_a,
        }])
        assert btm.mark_pending_items_failed(gid_tf, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid_tf,))
            sq.execute_strict(
                """
                CREATE TRIGGER abort_tf_revoke
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(ABORT, 'triple fault sqlite abort');
                END;
                """
            )

        with patch.object(config_store, "atomic_write_text", side_effect=OSError("sidecar fail")), \
             patch.object(btr, "_write_quarantine_sentinel_locked", return_value=False), \
             patch.object(btr, "record_ownership_quarantine_in_db", return_value=False), \
             patch.object(btm, "record_ownership_quarantine_in_db", return_value=False):
            assert btr.retry_submit_to_115(btm.get_batch_task_items(gid_tf), "/dl") is False

        btr = importlib.reload(btr)
        client.del_faild_offline_task.reset_mock()
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_tf, btm.get_batch_task_items(gid_tf))
        client.del_faild_offline_task.assert_not_called()

        # ── Case C: Corrupt .ownership_quarantine.json MUST NEVER be overwritten & MUST block ALL deletions ──
        init.DB_FILE = str(tmp_path / "r8_p1_06_corrupt.db")
        btm.initialize_batch_task_tables(reset_sql=True, run_migration=False)
        sidecar_corrupt = f"{os.path.abspath(init.DB_FILE)}.ownership_quarantine.json"
        corrupt_bytes = "{corrupt_json_forensic_evidence_DO_NOT_OVERWRITE"
        with open(sidecar_corrupt, "w", encoding="utf-8") as f:
            f.write(corrupt_bytes)

        gid_c1 = btm.create_batch_task_group("CorruptTrigger", "/dl", 1)
        btm.save_batch_task_items(gid_c1, [{
            "link": u1,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "cloud_info_hash": ih1,
            "task_id": "8",
            "account_fingerprint": fp_a,
            "account_token_version": ver_a,
        }])
        assert btm.mark_pending_items_failed(gid_c1, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid_c1,))
            sq.execute_strict(
                """
                CREATE TRIGGER abort_c_revoke
                BEFORE UPDATE OF owned_by_current_submit ON batch_task_item
                WHEN NEW.owned_by_current_submit = 0
                BEGIN
                    SELECT RAISE(ABORT, 'corrupt sidecar revoke abort');
                END;
                """
            )

        # Another revoke failure while sidecar is corrupt MUST preserve corrupt file byte-for-byte!
        assert btr.retry_submit_to_115(btm.get_batch_task_items(gid_c1), "/dl") is False
        assert open(sidecar_corrupt, "r", encoding="utf-8").read() == corrupt_bytes
        assert btr.is_ownership_quarantine_corrupt() is True

        # Even calling _quarantine_failed_item_ids / _unquarantine_revoked_item_ids directly MUST NOT overwrite corrupt file!
        assert btr._quarantine_failed_item_ids([999], group_id=gid_c1) is False
        btr._unquarantine_revoked_item_ids([999])
        assert open(sidecar_corrupt, "r", encoding="utf-8").read() == corrupt_bytes

        # Another healthy owned group in the SAME DB MUST ALSO be blocked fail-closed until manual repair!
        gid_c2 = btm.create_batch_task_group("HealthySibling", "/dl", 1)
        btm.save_batch_task_items(gid_c2, [{
            "link": u1,
            "owned_by_current_submit": True,
            "wp_path_id": "10",
            "cloud_info_hash": ih1,
            "task_id": "8",
            "account_fingerprint": fp_a,
            "account_token_version": ver_a,
        }])
        assert btm.mark_pending_items_failed(gid_c2, defer_seconds=-60) == 1
        with SqlLiteLib() as sq:
            sq.execute_strict("UPDATE batch_task_group SET target_cid='10' WHERE group_id=?", (gid_c2,))
        client.del_faild_offline_task.reset_mock()
        with patch.object(btr, "send_retry_summary"):
            btr._process_retry_group(gid_c2, btm.get_batch_task_items(gid_c2))
        client.del_faild_offline_task.assert_not_called()
        assert open(sidecar_corrupt, "r", encoding="utf-8").read() == corrupt_bytes
    finally:
        with btr._ownership_quarantine_lock:
            btr._ownership_revocation_failed_ids.clear()
        init.DB_FILE, init.logger, init.openapi_115, init.bot_config = old


# ── R8 P1-07: truncated_max_pages no leak, page-1 bad count, upstream error pages ─

def test_r8_p1_07_truncated_max_pages_page1_bad_count_and_upstream_error_pages():
    from app.handlers import menu_views

    old_logger, old_openapi = init.logger, init.openapi_115
    init.logger = _CaptureLogger()
    try:
        u1 = "magnet:?xt=urn:btih:" + "1" * 40
        u_missing = "magnet:?xt=urn:btih:" + "9" * 40
        ih1 = "1" * 40

        # 1. truncated_max_pages MUST NOT leak partial accumulated page-1 tasks!
        c_trunc = _make_clean_client()
        c_trunc.set_tokens("acc_trunc", "ref_trunc", persist=False)
        c_trunc.get_offline_tasks_by_page = MagicMock(return_value={
            "tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}],
            "count": 3,
            "page_count": 3,
        })
        q_trunc = c_trunc.get_offline_tasks_for_links_checked([u1, u_missing], max_pages=1, use_cache=False)
        assert q_trunc["complete"] is False
        assert q_trunc["error"] == "truncated_max_pages"
        assert q_trunc["tasks"] == []

        c_trunc.get_offline_tasks_by_page.reset_mock()
        assert c_trunc.get_offline_tasks_for_links([u1, u_missing], max_pages=1, use_cache=False) == []

        # 2. Page 1 matches ALL target links, yet has invalid count -> MUST validate BEFORE returning complete=True!
        bad_p1_pages = [
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": -1, "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": "bad", "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": 0, "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": 5, "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": True, "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": "²", "page_count": 1},
            {"tasks": [{"task_id": "1", "url": u1, "info_hash": ih1, "status": 2}], "count": 1, "page_count": 0},
        ]
        for idx, bad_page in enumerate(bad_p1_pages):
            c_p1 = _make_clean_client()
            c_p1.set_tokens(f"acc_p1_{idx}", f"ref_p1_{idx}", persist=False)
            c_p1.get_offline_tasks_by_page = MagicMock(return_value=bad_page)
            q_bad = c_p1.get_offline_tasks_for_links_checked([u1], max_pages=5, use_cache=False)
            assert q_bad["complete"] is False, f"Case {idx}: must reject invalid page-1 metadata {bad_page!r}"
            assert q_bad["tasks"] == [], f"Case {idx}: must return tasks=[], got {q_bad['tasks']!r}"

        # 3. get_offline_tasks_by_page explicit upstream error pages -> returns ok=False, error!=None, tasks=[], page_count=0
        #    AND _fetch_cloud_tasks_page returns (None, 0, 1) so TG/Web NEVER display error page as empty list!
        c_err = _make_clean_client()
        c_err.set_tokens("acc_err_pg", "ref_err_pg", persist=False)
        init.openapi_115 = c_err
        upstream_err_responses = [
            {"state": False, "code": 0, "message": "upstream failed", "data": {"tasks": [], "count": 0, "page_count": 1}},
            {"state": True, "errno": 50001, "message": "server err", "data": {"tasks": [], "count": 0, "page_count": 1}},
            {"code": 99999, "message": "bad gateway", "data": {"tasks": [], "count": 0, "page_count": 1}},
            {"code": 0, "data": {"state": False, "error": "busy", "tasks": [], "count": 0, "page_count": 1}},
            {"code": 0, "data": {"tasks": None, "count": 0, "page_count": 1}},
            {"code": 0, "data": {"tasks": [{"task_id": "8", "id": "9", "url": u1, "status": 2}], "count": 1, "page_count": 1}},
            {"code": 0, "data": {"tasks": ["not-a-dict"], "count": 1, "page_count": 1}},
        ]
        for idx, raw_resp in enumerate(upstream_err_responses):
            c_err._make_api_request = MagicMock(return_value=raw_resp)
            pg = c_err.get_offline_tasks_by_page(page=1)
            assert isinstance(pg, dict), f"Case {idx}: expected dict"
            assert pg.get("ok") is False, f"Case {idx}: expected ok=False, got {pg!r}"
            assert pg.get("error"), f"Case {idx}: expected non-empty error, got {pg!r}"
            assert pg.get("tasks") == [] and pg.get("count") == 0 and pg.get("page_count") == 0

            tasks_view, _cnt, _pc = menu_views._fetch_cloud_tasks_page(page=1)
            assert tasks_view is None, f"Case {idx}: _fetch_cloud_tasks_page MUST return None, not []"
    finally:
        init.logger, init.openapi_115 = old_logger, old_openapi


# ── R8 R4-P1-01: @handle_token_expiry post-precheck TOCTOU blocked under _token_lock & strict str creds ─

def test_r8_r4_p1_01_handle_token_expiry_post_precheck_toctou_and_strict_str_credentials():
    old_logger = init.logger
    init.logger = _CaptureLogger()
    try:
        # 1. Exact TOCTOU window:
        #    Attempt 0 sends Bearer A and raises TimeoutError (account STILL A at exception & retry pre-check!).
        #    AFTER attempt 1's retry pre-check passes for A, switch A -> B right before _get_headers() / HTTP send!
        #    TLS bound account scope enforced under _token_lock MUST abort BEFORE HTTP send -> ZERO Bearer B!
        client = _make_clean_client()
        client.set_tokens("acc_A_toctou", "ref_A_toctou", persist=False)
        http_auths = []
        scope_calls = {"count": 0}
        orig_scope_fn = client._current_account_cache_scope

        def _hooked_scope_fn():
            res = orig_scope_fn()
            scope_calls["count"] += 1
            # Call sequence in handle_token_expiry:
            # 1: outer capture (A), 2: attempt 0 pre-check (A), 3: inside get_offline_tasks_by_page entry (A),
            # 4: except TimeoutError check (A), 5: attempt 1 retry pre-check (A) -> switch to B RIGHT AFTER call #5!
            if scope_calls["count"] == 5:
                client.set_tokens("acc_B_toctou", "ref_B_toctou", persist=False)
            return res

        def _fake_http_get(url, params=None, headers=None, timeout=None):
            http_auths.append((headers or {}).get("Authorization"))
            if len(http_auths) == 1:
                raise TimeoutError("attempt 0 timeout while still Account A")
            resp = MagicMock()
            resp.status_code = 200
            resp.elapsed = None
            resp.json.return_value = {
                "code": 0,
                "data": {
                    "page_count": 1,
                    "count": 1,
                    "tasks": [{"task_id": "99", "name": "B_DATA_LEAK", "url": "magnet:?xt=urn:btih:" + "b" * 40, "status": 2}],
                },
            }
            return resp

        client._current_account_cache_scope = _hooked_scope_fn
        client._http_get = MagicMock(side_effect=_fake_http_get)

        page_res = client.get_offline_tasks_by_page(page=1)
        assert http_auths == ["Bearer acc_A_toctou"], f"MUST NEVER send Bearer B! Seen: {http_auths!r}"
        assert isinstance(page_res, dict)
        assert page_res.get("account_switched") is True
        assert page_res.get("ok") is False
        assert page_res.get("tasks") == []

        # Also test switch occurring INSIDE _resolve_bound_headers right before _get_headers lock acquisition
        c2 = _make_clean_client()
        c2.set_tokens("acc_A_hdr", "ref_A_hdr", persist=False)
        http_auths_2 = []
        orig_get_headers = c2._get_headers
        hdr_calls = {"n": 0}

        def _switch_right_before_retry_headers():
            hdr_calls["n"] += 1
            if hdr_calls["n"] == 2:
                # Switch to B on attempt 1 right inside _get_headers entry BEFORE lock reads Authorization!
                c2.set_tokens("acc_B_hdr", "ref_B_hdr", persist=False)
            return orig_get_headers()

        def _fake_http_get_2(url, params=None, headers=None, timeout=None):
            http_auths_2.append((headers or {}).get("Authorization"))
            if len(http_auths_2) == 1:
                raise TimeoutError("attempt 0 timeout for get_user_info")
            resp = MagicMock()
            resp.status_code = 200
            resp.elapsed = None
            resp.json.return_value = {"code": 0, "data": {"user_name": "Account_B_Secret"}}
            return resp

        c2._get_headers = _switch_right_before_retry_headers
        c2._http_get = MagicMock(side_effect=_fake_http_get_2)
        user_res = c2.get_user_info()
        assert http_auths_2 == ["Bearer acc_A_hdr"], f"MUST NEVER send Bearer B in get_user_info! Seen: {http_auths_2!r}"
        assert user_res is None

        # 2. Strict type(v) is str across open_115_auth credential read paths
        c_str = OpenAPI_115.create_empty()
        c_str.access_token = True  # type: ignore[assignment]
        c_str.refresh_token = ["bad_list"]  # type: ignore[assignment]
        ver_s, fp_s = c_str._current_account_cache_scope()
        assert ver_s == 0 and fp_s == ""
        with pytest.raises(ValueError):
            c_str._get_headers()
        hdrs_b, rsn_b = c_str._resolve_bound_headers()
        assert hdrs_b is None and rsn_b == "invalid_credential_type"
        with pytest.raises(ValueError):
            c_str.set_tokens(True, "ref_ok", persist=False)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            c_str.set_tokens("acc_ok", ["ref_list"], persist=False)  # type: ignore[arg-type]
    finally:
        init.logger = old_logger
