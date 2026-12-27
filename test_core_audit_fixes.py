# -*- coding: utf-8 -*-
"""Comprehensive regression tests for core 115/DB/config/TG-lifecycle audit fixes:
- Contracts: OpenAPI_115.create_empty(), set_tokens(), create_directory_with_status(),
  create_dir_for_file_with_status(), auth_pkce() -> bool, reset_rate_limit_cooldown(),
  init.load_yaml_config(strict=False/True)
- P0-04: auto_clean* / find_all_junk_files / batch_auto_clean anti-misdelete guardrails
- P0-05: del_faild_offline_task safe default + retry TOCTOU & running-task protection
- P0-06: Token refresh concurrency mutex & double-check deduplication
- P0-12: Upload token secret redaction, 0o600 atomic writes, CONFIG backup dir, create_tmp perms
- P1-11: SQLite busy_timeout=15000, single-init journal_mode, atomic transactions, no swallowed
  errors / total_count<=0 completed bug, operation_log DB-path table cache, init_db no nested conn
- P1-12: batch_task_retry _inflight_groups mutex, active task pending skip, full rate-limit defer,
  shared HTTP Session/pool, timeout=(10, 30), monotonic rate-limit & deadline, 770004 cooldown,
  offline_download_specify_path* NonRetryableAPIError
- P1-13 & P1-16: tg_bot_manager generation/stop_requested/timeout/mtproto cleanup,
  init.py strict reload, initialize_115open active-client preservation & no sync auth_pkce,
  explicit DATA_DIR/TEMP_DIR/APP_DIR resolution, config.yaml single source of truth
"""

import asyncio
import json
import os
import sqlite3
import stat
import sys
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
import yaml

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init
from app.core import batch_task_manager as btm
from app.core import batch_task_retry as btr
from app.core import config_store
from app.core.open_115 import (
    DEFAULT_HTTP_TIMEOUT,
    NonRetryableAPIError,
    OpenAPI_115,
    RateLimitAPIError,
    reset_rate_limit_cooldown,
)
from app.core.tg_bot_manager import TelegramBotManager
from app.utils import bot_settings, message_queue as mq, operation_log, task_tracker
from app.utils.sqlitelib import SqlLiteLib, configure_db_journal_mode


class _CaptureLogger:
    def __init__(self, level=20):
        self.records = []
        self.logger = MagicMock(level=level)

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


def _make_resp(status_code=200, payload=None, text=""):
    r = MagicMock()
    r.status_code = status_code
    r.reason = "OK" if status_code == 200 else "ERR"
    r.elapsed.total_seconds.return_value = 0.01
    if payload is not None:
        r.json.return_value = payload
        r.text = json.dumps(payload, ensure_ascii=False)
    else:
        r.json.side_effect = ValueError("not json")
        r.text = text
    return r


def test_openapi_create_empty_set_tokens_and_no_sync_auth_pkce(tmp_path):
    old = (init.TOKEN_FILE, init.bot_config, init.logger, mq.global_loop, mq.message_queue)
    try:
        init.logger = _CaptureLogger()
        init.TOKEN_FILE = str(tmp_path / "115_tokens.json")
        init.bot_config = {
            "115_app_id": "100199999",
            "allowed_user": [12345],
        }
        # Even if TG message queue is active, create_empty() & __init__() must NEVER call auth_pkce
        mq.global_loop = MagicMock()
        mq.message_queue = MagicMock()

        with patch.object(OpenAPI_115, "auth_pkce", side_effect=AssertionError("must not call auth_pkce")) as mock_pkce:
            empty = OpenAPI_115.create_empty()
            assert empty.access_token == ""
            assert empty.refresh_token == ""
            assert empty.base_url == "https://proapi.115.com"
            assert hasattr(empty, "_token_lock")
            assert hasattr(empty, "_rate_limit_lock")
            assert hasattr(empty, "_offline_page1_cache_lock")
            assert isinstance(empty._session, requests.Session)
            adapter = empty._session.get_adapter("https://proapi.115.com")
            assert adapter._pool_connections == 8
            assert adapter._pool_maxsize == 16
            assert not os.path.exists(init.TOKEN_FILE)

            # Normal __init__ also must not invoke auth_pkce synchronously
            inst = OpenAPI_115()
            assert inst.access_token == ""
            assert inst.refresh_token == ""
            mock_pkce.assert_not_called()

        # set_tokens(persist=False) updates memory only
        empty.set_tokens("mem_acc", "mem_ref", persist=False)
        assert empty.access_token == "mem_acc"
        assert empty.refresh_token == "mem_ref"
        assert not os.path.exists(init.TOKEN_FILE)

        # set_tokens(persist=True) atomically writes 0o600 file
        empty.set_tokens("disk_acc", "disk_ref", persist=True)
        assert os.path.exists(init.TOKEN_FILE)
        if os.name == "posix":
            assert (os.stat(init.TOKEN_FILE).st_mode & 0o777) == 0o600
        saved = json.loads(open(init.TOKEN_FILE, "r", encoding="utf-8").read())
        assert saved == {"access_token": "disk_acc", "refresh_token": "disk_ref"}
    finally:
        init.TOKEN_FILE, init.bot_config, init.logger, mq.global_loop, mq.message_queue = old


def test_create_directory_and_dir_for_file_with_status():
    init.logger = _CaptureLogger()
    client = OpenAPI_115.create_empty()
    client._rate_limit_interval = 0.0

    # code == 0 -> (True, True)
    client._make_api_request = MagicMock(return_value={"code": 0, "state": True, "data": {"file_id": "101"}})
    assert client.create_directory_with_status("10", "NewDir") == (True, True)
    assert client.create_directory("10", "NewDir") is True

    # code == 20004 (already exists) -> (True, False)
    client._make_api_request = MagicMock(return_value={"code": 20004, "state": False, "message": "目录已存在"})
    assert client.create_directory_with_status("10", "ExistingDir") == (True, False)
    assert client.create_directory("10", "ExistingDir") is True

    # Other failure -> (False, False)
    client._make_api_request = MagicMock(return_value={"code": 50001, "state": False, "message": "err"})
    assert client.create_directory_with_status("10", "BadDir") == (False, False)
    assert client.create_directory("10", "BadDir") is False

    # Token refresh failure returns None from @handle_token_expiry -> must still return (False, False) tuple!
    client._make_api_request = MagicMock(return_value={"code": 40140125, "state": False})
    client.refresh_access_token = MagicMock(return_value=False)
    assert client.create_directory_with_status("10", "ExpiredDir") == (False, False)

    # create_dir_for_file_with_status combines get_file_info + create_directory_with_status
    client.get_file_info = MagicMock(return_value={"file_id": "parent_99"})
    client._make_api_request = MagicMock(return_value={"code": 0, "state": True})
    assert client.create_dir_for_file_with_status("/Movies", "SubNew") == (True, True)
    assert client.create_dir_for_file("/Movies", "SubNew") is True

    client._make_api_request = MagicMock(return_value={"code": 20004, "state": False})
    assert client.create_dir_for_file_with_status("/Movies", "SubOld") == (True, False)
    assert client.create_dir_for_file("/Movies", "SubOld") is True

    client.get_file_info = MagicMock(return_value=None)
    assert client.create_dir_for_file_with_status("/Missing", "Sub") == (False, False)
    assert client.create_dir_for_file("/Missing", "Sub") is False


def test_p0_04_auto_clean_no_dir_delete_missing_fs_and_root_guard():
    old_cfg = init.bot_config
    try:
        init.logger = _CaptureLogger()
        client = OpenAPI_115.create_empty()
        client._batch_delete_files = MagicMock()

        # 1. Fractional less_than parsing (e.g. 1.5G) & invalid values
        assert client._parse_clean_policy_byte_size({"less_than": "1.5G"}) == int(1.5 * 1024 * 1024 * 1024)
        assert client._parse_clean_policy_byte_size({"less_than": "0.5M"}) == int(0.5 * 1024 * 1024)
        assert client._parse_clean_policy_byte_size({"less_than": "-5M"}) == 0
        assert client._parse_clean_policy_byte_size({"less_than": None}) == 0

        # 2. Switch values False / "off" / "false" / "0" / "" all disable cleaning
        client.get_file_info = MagicMock(return_value={"file_id": "cid_123"})
        client.get_file_list = MagicMock(return_value=[{"fid": "f1", "fn": "a.txt", "fc": "1", "fs": 10}])
        for off_val in (False, "off", "OFF", "false", "0", "", None):
            init.bot_config = {"clean_policy": {"switch": off_val, "less_than": "100M"}}
            client.auto_clean("/Movies/Sub")
            client.auto_clean_by_id("cid_123")
            client.auto_clean_all("/Movies/Sub")
            client.batch_auto_clean("/Movies/Sub", ["Sub"], is_dedicated_folder=True)
        client._batch_delete_files.assert_not_called()

        # 3. Root path "/" / "///" / "" and root cid "0" / 0 / "" are unconditionally rejected
        init.bot_config = {"clean_policy": {"switch": "on", "less_than": "100M"}}
        client.get_file_info.reset_mock()
        client.get_file_list.reset_mock()
        for bad_path in ("/", "///", "", "   "):
            client.auto_clean(bad_path)
            client.auto_clean_all(bad_path)
            client.batch_auto_clean(bad_path, ["Sub"], is_dedicated_folder=True)
            client.batch_auto_clean(bad_path, ["Sub"], is_dedicated_folder=False)
        for bad_cid in ("0", 0, "", None):
            client.auto_clean_by_id(bad_cid)
            assert client.find_all_junk_files(bad_cid, 0, 1024 * 1024) == []
        client.get_file_info.assert_not_called()
        client.get_file_list.assert_not_called()
        client._batch_delete_files.assert_not_called()

        # 4. auto_clean / auto_clean_by_id require positive integer expected_dir_cid & verified_new_file_ids,
        #    NEVER delete directories (fc=='0'), NEVER delete missing/None/bool/negative/str fs,
        #    and handle file_list=None gracefully
        client.get_file_info = MagicMock(return_value={"file_id": "9000"})
        client.get_file_list = MagicMock(return_value=None)
        client.auto_clean("/Movies/Sub", expected_dir_cid="9000", verified_new_file_ids={"9000"})
        client.auto_clean_by_id("9000", expected_dir_cid="9000", verified_new_file_ids={"9000"})
        client._batch_delete_files.assert_not_called()

        mixed_items = [
            {"fid": "9001", "fn": "ImportantSubdir", "fc": "0"},
            {"fid": "9002", "fn": "NoSize.mkv", "fc": "1"},
            {"fid": "9003", "fn": "NoneSize.mkv", "fc": "1", "fs": None},
            {"fid": "9004", "fn": "BoolSize.mkv", "fc": "1", "fs": False},
            {"fid": "9005", "fn": "NegSize.mkv", "fc": "1", "fs": -1},
            {"fid": "9006", "fn": "StrSize.mkv", "fc": "1", "fs": "100"},
            {"fid": "9007", "fn": "empty.txt", "fc": "1", "fs": 0},
            {"fid": "9008", "fn": "ad.jpg", "fc": "1", "fs": 1024},
            {"fid": "9009", "fn": "movie.mp4", "fc": "1", "fs": 2 * 1024 * 1024 * 1024},
        ]
        client.get_file_list = MagicMock(return_value={"count": len(mixed_items), "data": mixed_items})
        init.bot_config = {"clean_policy": {"switch": "on", "less_than": "1.5G"}}

        # Missing expected_dir_cid or verified_new_file_ids MUST be rejected (fail-closed)
        client.auto_clean("/Movies/Sub")
        client.auto_clean_by_id("9000")
        client._batch_delete_files.assert_not_called()

        client.auto_clean("/Movies/Sub", expected_dir_cid="9000", verified_new_file_ids={"9000"})
        client._batch_delete_files.assert_called_once_with(["9007", "9008"])

        client._batch_delete_files.reset_mock()
        client.auto_clean_by_id("9000", expected_dir_cid="9000", verified_new_file_ids={"9000"})
        client._batch_delete_files.assert_called_once_with(["9007", "9008"])

        # 5. find_all_junk_files & batch_auto_clean NEVER delete missing/None fs entries (strict positive IDs + count)
        junk = client.find_all_junk_files("9000", 0, 1024 * 1024)
        assert [f["fid"] for f in junk] == ["9007", "9008"]

        client._batch_delete_files.reset_mock()
        client.get_file_list = MagicMock(
            side_effect=[
                {"count": 1, "data": [{"fid": "9100", "fn": "MovieFolder", "fc": "0"}]},
                {"count": len(mixed_items), "data": mixed_items},
                {"count": 0, "data": []},  # recursive strict check of ImportantSubdir (9001)
            ]
        )
        # Shared directory without expected_dir_cid / verified_new_file_ids MUST skip cleanup safely
        client.batch_auto_clean("/Movies/Shared", ["MovieFolder"], is_dedicated_folder=False)
        client.get_file_list.assert_not_called()
        client._batch_delete_files.assert_not_called()

        # Shared directory WITH positive integer expected_dir_cid + verified_new_file_ids deletes ONLY verified junk
        client.batch_auto_clean(
            "/Movies/Shared",
            ["MovieFolder"],
            is_dedicated_folder=False,
            expected_dir_cid="9000",
            verified_new_file_ids={"9100"},
        )
        client._batch_delete_files.assert_called_once_with(["9007", "9008"], batch_size=100)
    finally:
        init.bot_config = old_cfg


def test_p0_05_del_faild_default_safe_and_retry_running_toctou(tmp_path):
    old = (init.DB_FILE, init.bot_config, init.openapi_115, init.logger)
    try:
        init.logger = _CaptureLogger()
        init.DB_FILE = str(tmp_path / "p0_05.db")
        init.bot_config = {"allowed_user": [100], "auto_retry_enabled": True}
        btm.initialize_batch_task_tables(reset_sql=False)

        # 1. del_faild_offline_task defaults to delete_source_file=False (del_source_file=0)
        client = OpenAPI_115.create_empty()
        client._make_api_request = MagicMock(return_value={"state": True})
        assert client.del_faild_offline_task("ih_safe_default") is True
        sent_data = client._make_api_request.call_args.kwargs["data"]
        assert sent_data == {"info_hash": "ih_safe_default", "del_source_file": 0}

        # 2. Strict terminal state & conflict checking in _is_offline_task_completed / _is_offline_task_active / _is_offline_task_conflicted
        assert OpenAPI_115._is_offline_task_completed({"status": "2", "percentDone": 100}) is True
        assert OpenAPI_115._is_offline_task_completed({"status": "2"}) is True
        # Conflicted states (status=2 with percentDone=0, status=1 with percentDone=100, status=-1 with percentDone=100) MUST NOT be treated as completed/active/failed!
        assert OpenAPI_115._is_offline_task_completed({"status": "2", "percentDone": 0}) is False
        assert OpenAPI_115._is_offline_task_conflicted({"status": "2", "percentDone": 0}) is True
        assert OpenAPI_115._is_offline_task_completed({"status": "1", "percentDone": "100"}) is False
        assert OpenAPI_115._is_offline_task_active({"status": "1", "percentDone": "100"}) is False
        assert OpenAPI_115._is_offline_task_conflicted({"status": "1", "percentDone": "100"}) is True
        assert OpenAPI_115._is_offline_task_active({"status": "1", "percentDone": 40}) is True
        assert OpenAPI_115._is_offline_task_active({"status": "0", "percentDone": 0}) is True
        assert OpenAPI_115._is_offline_task_active({"status": "-1", "percentDone": 0}) is False
        assert OpenAPI_115._is_offline_task_active({"status": "2", "percentDone": 100}) is False

        # 3. _safe_del_cloud (R4-P0-01):
        #    - Requires explicit owned_by_current_submit=True AND matching expected_wp_path_id;
        #    - Refuses active (0/1), unknown (None), conflicted (status=1/percent=100 or status=-1/percent=100), or cross-dir tasks;
        #    - NEVER passes delete_source_file=True on automatic cleanup (ALWAYS forces delete_source_file=False)!
        fake_115 = MagicMock()
        init.openapi_115 = fake_115
        # Missing ownership or wp_path_id -> blocked!
        assert btr._safe_del_cloud({"info_hash": "ih_0", "status": -1, "percentDone": 0, "wp_path_id": "555"}) is False
        assert btr._safe_del_cloud(
            {"info_hash": "ih_0", "status": -1, "percentDone": 0, "wp_path_id": "999"},
            expected_wp_path_id="555",
            owned_by_current_submit=True,
        ) is False
        fake_115.del_faild_offline_task.assert_not_called()

        assert btr._safe_del_cloud(
            {"info_hash": "ih_0", "status": -1, "percentDone": 0, "wp_path_id": "555"},
            expected_wp_path_id="555",
            owned_by_current_submit=True,
        ) is True
        fake_115.del_faild_offline_task.assert_called_once_with("ih_0", delete_source_file=False)

        # Active (status=0/1), unknown (status=None), and conflicted (status=-1 & percentDone=100, status=1 & percentDone=100)
        # MUST NOT invoke del_faild_offline_task at all!
        for protected_task in (
            {"info_hash": "ih_run_str", "status": "1", "percentDone": 50, "wp_path_id": "555"},
            {"info_hash": "ih_run_100", "status": "1", "percentDone": "100", "wp_path_id": "555"},
            {"info_hash": "ih_pend", "status": 0, "percentDone": 0, "wp_path_id": "555"},
            {"info_hash": "ih_unknown", "status": None, "percentDone": 0, "wp_path_id": "555"},
            {"info_hash": "ih_pct100", "status": -1, "percentDone": 100, "wp_path_id": "555"},
        ):
            fake_115.del_faild_offline_task.reset_mock()
            assert btr._safe_del_cloud(
                protected_task,
                delete_source=True,
                expected_wp_path_id="555",
                owned_by_current_submit=True,
            ) is False
            fake_115.del_faild_offline_task.assert_not_called()

        # Both completed (status=2) AND confirmed failed (status=-1) ALWAYS force delete_source_file=False on auto path!
        for terminal_task in (
            {"info_hash": "ih_done_str", "status": "2", "percentDone": 100, "wp_path_id": "555"},
            {"info_hash": "ih_real_fail", "status": "-1", "percentDone": 0, "wp_path_id": "555"},
        ):
            fake_115.del_faild_offline_task.reset_mock()
            assert btr._safe_del_cloud(
                terminal_task,
                delete_source=True,
                expected_wp_path_id="555",
                owned_by_current_submit=True,
            ) is True
            fake_115.del_faild_offline_task.assert_called_once_with(
                terminal_task["info_hash"], delete_source_file=False
            )

        # 4. batch_task_retry MUST NOT kill/delete or resubmit status==1 ("1") running cloud tasks
        m_run = "magnet:?xt=urn:btih:1234567890abcdef1234567890abcdef12345678"
        gid = btm.create_single_retry_group("", m_run, "/dl", chat_id=100, origin_message_id=11)
        with SqlLiteLib() as sqlite:
            sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = 0 WHERE group_id = ?", (gid,))

        fake_115.reset_mock()
        fake_115.get_offline_tasks_for_links.return_value = [
            {"url": m_run, "name": "Downloading.mkv", "status": "1", "percentDone": 42, "info_hash": "1234567890abcdef1234567890abcdef12345678"}
        ]
        with patch("app.core.batch_task_retry.time.sleep"), \
             patch("app.core.batch_task_retry.add_task_to_queue"):
            btr.execute_batch_retry()

        fake_115.del_faild_offline_task.assert_not_called()
        fake_115.offline_download_specify_path.assert_not_called()
        items = btm.get_batch_task_items(gid)
        assert items[0]["status"] == "failed"
        assert items[0]["retry_count"] == 0
        assert (items[0]["next_retry_at"] or 0) > int(time.time()) + 500
    finally:
        init.DB_FILE, init.bot_config, init.openapi_115, init.logger = old


def test_p0_06_token_refresh_concurrency_mutex_and_dedup(tmp_path):
    old = (init.TOKEN_FILE, init.logger)
    try:
        init.logger = _CaptureLogger()
        init.TOKEN_FILE = str(tmp_path / "tokens_concurrent.json")
        client = OpenAPI_115.create_empty()
        client._rate_limit_interval = 0.0
        client.set_tokens("expired_token_v1", "refresh_v1", persist=True)

        refresh_http_calls = []

        def _fake_http_post(url, **kwargs):
            if "refreshToken" in url:
                refresh_http_calls.append(kwargs.get("data", {}).get("refresh_token"))
                time.sleep(0.05)  # hold lock long enough for peer threads to queue up
                return _make_resp(200, {
                    "state": True,
                    "data": {"access_token": "fresh_token_v2", "refresh_token": "refresh_v2"},
                })
            raise AssertionError(f"unexpected POST {url}")

        def _fake_make_req(method, url, params=None, data=None, headers=None):
            # First attempt with expired_token_v1 returns 40140125; retry with fresh_token_v2 succeeds
            if client.access_token == "expired_token_v1":
                return {"code": 40140125, "state": False, "message": "access_token expired"}
            return {"code": 0, "state": True, "data": {"user_name": "ok_user"}}

        client._http_post = _fake_http_post
        client._make_api_request = _fake_make_req

        barrier = threading.Barrier(5)
        results = []
        errors = []

        def _worker():
            try:
                barrier.wait(timeout=5)
                results.append(client.get_user_info())
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert not errors
        assert len(results) == 5
        assert all(r == {"user_name": "ok_user"} for r in results)
        # Crucial: refreshToken HTTP endpoint must be hit ONLY ONCE across all 5 concurrent threads!
        assert len(refresh_http_calls) == 1
        assert refresh_http_calls[0] == "refresh_v1"
        assert client.access_token == "fresh_token_v2"
        assert client.refresh_token == "refresh_v2"
    finally:
        init.TOKEN_FILE, init.logger = old


def test_p0_12_upload_token_no_secret_log_and_create_tmp_perms(tmp_path):
    old = (init.CONFIG, init.TEMP, init.logger)
    try:
        cap_logger = _CaptureLogger(level=10)  # even at DEBUG level!
        init.logger = cap_logger
        client = OpenAPI_115.create_empty()
        client._rate_limit_interval = 0.0
        secret_payload = {
            "code": 0,
            "state": True,
            "data": {
                "AccessKeyId": "STS.DEMO_AK_ID",
                "AccessKeySecret": "DEMO_SUPER_SECRET_KEY_XYZ",
                "SecurityToken": "DEMO_SECURITY_TOKEN_ABC",
                "endpoint": "https://oss-cn-shenzhen.aliyuncs.com",
            },
        }
        with patch.object(client._session, "get", return_value=_make_resp(200, secret_payload)):
            tok = client.get_upload_token()
        assert tok["AccessKeySecret"] == "DEMO_SUPER_SECRET_KEY_XYZ"
        all_logs = "\n".join(msg for _, msg in cap_logger.records)
        assert "DEMO_SUPER_SECRET_KEY_XYZ" not in all_logs
        assert "DEMO_SECURITY_TOKEN_ABC" not in all_logs
        assert "STS.DEMO_AK_ID" not in all_logs

        # init.create_tmp() sets 0o750 for non-/tmp dir and NEVER chmods /tmp
        init.CONFIG = str(tmp_path / "cfg_priv")
        custom_tmp = tmp_path / "private_tmp"
        init.TEMP = str(custom_tmp)
        init.create_tmp()
        assert custom_tmp.is_dir()
        if os.name == "posix":
            assert (os.stat(custom_tmp).st_mode & 0o777) == 0o750

        init.TEMP = "/tmp"
        with patch("os.chmod") as mock_chmod:
            init.create_tmp()
            mock_chmod.assert_not_called()
    finally:
        init.CONFIG, init.TEMP, init.logger = old


def test_p1_11_sqlite_busy_timeout_atomic_tx_total_zero_guard_and_oplog_cache(tmp_path):
    old = (init.DB_FILE, init.CONFIG_FILE, init.logger)
    try:
        init.logger = _CaptureLogger()
        db_file = str(tmp_path / "p1_11.db")
        init.DB_FILE = db_file
        init.CONFIG_FILE = str(tmp_path / "config.yaml")

        # 1. connect() sets busy_timeout=15000 and does NOT run PRAGMA journal_mode=DELETE
        executed_sql = []
        orig_connect = sqlite3.connect

        class _SpyCursor:
            def __init__(self, real_cur):
                self._c = real_cur
            def execute(self, sql, *a, **kw):
                executed_sql.append(sql)
                return self._c.execute(sql, *a, **kw)
            def __getattr__(self, name):
                return getattr(self._c, name)

        class _SpyConn:
            def __init__(self, real_conn):
                self._conn = real_conn
            def cursor(self):
                return _SpyCursor(self._conn.cursor())
            def __getattr__(self, name):
                return getattr(self._conn, name)

        with patch("app.utils.sqlitelib.sqlite3.connect", side_effect=lambda *a, **kw: _SpyConn(orig_connect(*a, **kw))):
            with SqlLiteLib() as sqlite:
                assert sqlite.query_one("PRAGMA busy_timeout") == 15000
        assert not any("journal_mode" in s.lower() for s in executed_sql)

        # 2. connect() mid-setup exception MUST close raw connection
        bad_conn = MagicMock()
        bad_cur = MagicMock()
        bad_cur.execute.side_effect = sqlite3.OperationalError("pragma boom")
        bad_conn.cursor.return_value = bad_cur
        with patch("app.utils.sqlitelib.sqlite3.connect", return_value=bad_conn):
            sl = SqlLiteLib()
            with pytest.raises(sqlite3.OperationalError):
                sl.connect(db_file)
            bad_conn.close.assert_called_once()
            assert sl.conn is None

        # 3. init_db() runs PRAGMA journal_mode=DELETE once without nested SqlLiteLib connections
        open_depth = {"cur": 0, "max": 0}
        orig_enter = SqlLiteLib.__enter__
        orig_exit = SqlLiteLib.__exit__

        def _track_enter(self):
            open_depth["cur"] += 1
            open_depth["max"] = max(open_depth["max"], open_depth["cur"])
            return orig_enter(self)

        def _track_exit(self, *a):
            open_depth["cur"] -= 1
            return orig_exit(self, *a)

        with patch.object(SqlLiteLib, "__enter__", _track_enter), \
             patch.object(SqlLiteLib, "__exit__", _track_exit):
            init.init_db()
        assert open_depth["max"] == 1
        with SqlLiteLib() as sqlite:
            assert str(sqlite.query_one("PRAGMA journal_mode")).lower() == "delete"

        # 4. update_task_group_counts NEVER marks completed when total_count <= 0 or query fails
        gid_zero = btm.create_batch_task_group("ZeroGroup", "/dl", 0)
        btm.update_task_group_counts(gid_zero)
        info_zero = btm.get_batch_task_group_info(gid_zero)
        assert info_zero["status"] == "pending"  # MUST NOT be 'completed'!

        gid_real = btm.create_batch_task_group("RealGroup", "/dl", 2)
        btm.save_batch_task_items(gid_real, [
            {"link": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"},
            {"link": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"},
        ])
        with patch.object(SqlLiteLib, "query_one_strict", side_effect=sqlite3.OperationalError("simulated read failure")):
            with pytest.raises(sqlite3.OperationalError):
                btm.update_task_group_counts(gid_real)
        assert btm.get_batch_task_group_info(gid_real)["status"] == "pending"

        # 5. delete_batch_task_group rolls back atomically if second DELETE fails
        orig_exec_strict = SqlLiteLib.execute_strict

        def _fail_group_delete(self, sql, params=()):
            if "DELETE FROM batch_task_group" in sql:
                raise sqlite3.OperationalError("boom on group delete")
            return orig_exec_strict(self, sql, params)

        with patch.object(SqlLiteLib, "execute_strict", _fail_group_delete):
            with pytest.raises(sqlite3.OperationalError):
                btm.delete_batch_task_group(gid_real)
        # Because of atomic transaction rollback, items MUST still exist!
        assert len(btm.get_batch_task_items(gid_real)) == 2
        assert btm.get_batch_task_group_info(gid_real) is not None

        # Normal atomic delete removes both
        assert btm.delete_batch_task_group(gid_real) is True
        assert btm.get_batch_task_items(gid_real) == []
        assert btm.get_batch_task_group_info(gid_real) is None

        # 6. operation_log caches table creation per DB path (ensure_operation_log_table called ONCE across 5 writes)
        operation_log.reset_operation_log_cache()
        with patch.object(operation_log, "ensure_operation_log_table", wraps=operation_log.ensure_operation_log_table) as spy_ensure:
            for i in range(5):
                operation_log.record_operation("Web", "测试", f"entry #{i}")
        assert spy_ensure.call_count == 1
        assert len(operation_log.list_recent_operations(limit=10)) == 5

        # Self-heals when DB file is deleted and recreated at the exact same path
        os.remove(db_file)
        operation_log.record_operation("Web", "重建", "after recreate")
        rows = operation_log.list_recent_operations(limit=5)
        assert len(rows) == 1 and rows[0]["summary"] == "after recreate"
    finally:
        operation_log.reset_operation_log_cache()
        init.DB_FILE, init.CONFIG_FILE, init.logger = old


def test_p1_12_retry_mutex_active_skip_rate_limit_defer_and_open115_http_hardening(tmp_path):
    old = (init.DB_FILE, init.bot_config, init.openapi_115, init.logger, init.IMAGE_PATH, init.TOKEN_FILE)
    try:
        reset_rate_limit_cooldown()
        task_tracker.clear_tasks()
        init.logger = _CaptureLogger()
        init.DB_FILE = str(tmp_path / "p1_12.db")
        init.IMAGE_PATH = str(tmp_path / "images")
        init.TOKEN_FILE = str(tmp_path / "tokens.json")
        init.bot_config = {"allowed_user": [100], "auto_retry_enabled": True}
        btm.initialize_batch_task_tables(reset_sql=False)

        # 1. _inflight_groups mutex: scheduler skips inflight group; manual retry returns friendly conflict
        gid = btm.create_batch_task_group("MutexBatch", "/dl", 2, chat_id=100)
        m1 = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        m2 = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        btm.save_batch_task_items(gid, [{"link": m1}, {"link": m2}])
        btm.update_task_item_status(m1, gid, "failed", "")
        btm.update_task_item_status(m2, gid, "failed", "")
        with SqlLiteLib() as sqlite:
            sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = 0 WHERE group_id = ?", (gid,))

        fake_115 = MagicMock()
        init.openapi_115 = fake_115
        with btr._inflight_lock:
            btr._inflight_groups.add(gid)
        try:
            btr.execute_batch_retry()
            fake_115.get_offline_tasks_for_links.assert_not_called()

            res_conflict = btr.retry_batch_group_now(gid)
            assert res_conflict["ok"] is False
            assert res_conflict.get("conflict") is True
            assert "正在" in res_conflict["message"]
        finally:
            with btr._inflight_lock:
                btr._inflight_groups.discard(gid)

        # 2. retry_batch_group_now skips pending items of active running group in task_tracker
        gid_act = btm.create_batch_task_group("ActiveBatch", "/dl", 2, chat_id=100)
        m_p = "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc"
        m_f = "magnet:?xt=urn:btih:dddddddddddddddddddddddddddddddddddddddd"
        btm.save_batch_task_items(gid_act, [{"link": m_p}, {"link": m_f}])
        btm.update_task_item_status(m_f, gid_act, "failed", "")
        task_tracker.register_task("dl_active_1", "download", "Active", total=2)
        task_tracker.update_task("dl_active_1", batch_group_id=gid_act)

        fake_115.reset_mock()
        fake_115.get_quota_info.return_value = {"count": 1000, "used": 0}
        fake_115.get_offline_tasks_for_links.return_value = []
        fake_115.offline_download_specify_path.return_value = True
        with patch("app.core.batch_task_retry.time.sleep"), \
             patch("app.core.batch_task_retry.add_task_to_queue"):
            res_act = btr.retry_batch_group_now(gid_act)
        assert res_act["submitted"] == 1
        submitted_urls = fake_115.offline_download_specify_path.call_args.args[0]
        assert m_f in submitted_urls
        assert m_p not in submitted_urls
        task_tracker.clear_tasks()

        # 3. RateLimitAPIError mid-loop defers ALL un-succeeded items (not just to_resubmit!)
        gid_rl = btm.create_batch_task_group("RLMidLoop", "/dl", 3, chat_id=100)
        m_a = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
        m_b = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
        m_c = "magnet:?xt=urn:btih:3333333333333333333333333333333333333333"
        btm.save_batch_task_items(gid_rl, [{"link": m_a}, {"link": m_b}, {"link": m_c}])
        for m in (m_a, m_b, m_c):
            btm.update_task_item_status(m, gid_rl, "failed", "")
        with SqlLiteLib() as sqlite:
            sqlite.execute_sql("UPDATE batch_task_group SET target_cid = '777' WHERE group_id = ?", (gid_rl,))
            sqlite.execute_sql(
                "UPDATE batch_task_item SET next_retry_at = 0, owned_by_current_submit = 1, cloud_wp_path_id = '777' WHERE group_id = ?",
                (gid_rl,),
            )

        fake_115_rl = MagicMock()
        fake_115_rl.get_offline_tasks_for_links.return_value = [
            {"url": m_b, "info_hash": "2" * 40, "status": -1, "percentDone": 0, "wp_path_id": "777"},
        ]
        # m_a enters to_resubmit (no cloud task); m_b triggers 770004 inside del_faild_offline_task;
        # m_c hasn't even been visited yet -> BOTH m_a, m_b AND m_c must be deferred!
        fake_115_rl.del_faild_offline_task.side_effect = RateLimitAPIError(code=770004)
        init.openapi_115 = fake_115_rl

        items_rl = btm.get_batch_task_items(gid_rl)
        res_rl = btr._process_retry_group(gid_rl, items_rl)
        assert res_rl["rate_limited"] is True
        after_rl = btm.get_batch_task_items(gid_rl)
        now_ts = int(time.time())
        assert all((it["next_retry_at"] or 0) > now_ts + 500 for it in after_rl)

        # 4. Shared Session timeout=(10, 30) & global 770004 cooldown + reset_rate_limit_cooldown()
        client = OpenAPI_115.create_empty()
        client._rate_limit_interval = 0.0
        client.set_tokens("tok_a", "tok_r", persist=False)

        with patch.object(client._session, "get", return_value=_make_resp(200, {"code": 0, "data": {"ok": 1}})) as s_get:
            res_ok = client._make_api_request("GET", f"{client.base_url}/open/user/info")
            assert res_ok["code"] == 0
            assert s_get.call_args.kwargs["timeout"] == DEFAULT_HTTP_TIMEOUT == (10, 30)

        # Trigger 770004 once -> cooldown blocks 2nd request with 0 HTTP calls until reset_rate_limit_cooldown()
        with patch.object(client._session, "get", return_value=_make_resp(200, {"code": 770004, "state": False})) as s_get_rl:
            with pytest.raises(RateLimitAPIError):
                client._make_api_request("GET", f"{client.base_url}/open/user/info")
            assert s_get_rl.call_count == 1

            # Second request short-circuits at entry without calling _session.get!
            with pytest.raises(RateLimitAPIError):
                client._make_api_request("GET", f"{client.base_url}/open/user/info")
            assert s_get_rl.call_count == 1

        reset_rate_limit_cooldown()
        with patch.object(client._session, "get", return_value=_make_resp(200, {"code": 0, "data": {"ok": 2}})) as s_get_after:
            assert client._make_api_request("GET", f"{client.base_url}/open/user/info")["code"] == 0
            assert s_get_after.call_count == 1

        # 5. offline_download_specify_path* business failures raise NonRetryableAPIError (no retry)
        client.get_file_info = MagicMock(return_value={"file_id": "101"})
        client._make_api_request = MagicMock(return_value={"state": False, "code": 911, "message": "invalid magnet"})
        with pytest.raises(NonRetryableAPIError) as exc1:
            client.offline_download_specify_path("magnet:?xt=urn:btih:0000", "/dl")
        assert exc1.value.code == 911
        assert client._make_api_request.call_count == 1

        client._make_api_request.reset_mock()
        with pytest.raises(NonRetryableAPIError) as exc2:
            client.offline_download_specify_path_batch(["magnet:?xt=urn:btih:0000"], "/dl")
        assert exc2.value.code == 911
        assert client._make_api_request.call_count == 1

        # 6. auth_pkce returns True on success, False on deviceCodeToToken failure (breaks!) & False on timeout
        with patch.object(client._session, "post", side_effect=[
            _make_resp(200, {"data": {"uid": "u1", "time": 1, "qrcode": "https://example.com/q1", "sign": "s1"}}),
            _make_resp(200, {"state": False, "code": 40001, "message": "bad verifier"}),
        ]) as p_fail, \
             patch.object(client._session, "get", return_value=_make_resp(200, {"state": 1, "data": {"status": 2}})), \
             patch("app.core.open_115.add_task_to_queue"), \
             patch("app.core.open_115.time.sleep"):
            assert client.auth_pkce(100, "100199999") is False
            assert p_fail.call_count == 2  # broke immediately after deviceCodeToToken failure!
            assert p_fail.call_args.kwargs["timeout"] == (10, 30)

        # auth_pkce success returns True and persists tokens
        with patch.object(client._session, "post", side_effect=[
            _make_resp(200, {"data": {"uid": "u2", "time": 2, "qrcode": "https://example.com/q2", "sign": "s2"}}),
            _make_resp(200, {"data": {"access_token": "pkce_acc", "refresh_token": "pkce_ref", "expires_in": 7200}}),
        ]), \
             patch.object(client._session, "get", return_value=_make_resp(200, {"state": 1, "data": {"status": 2}})), \
             patch("app.core.open_115.add_task_to_queue"), \
             patch("app.core.open_115.time.sleep"):
            assert client.auth_pkce(100, "100199999") is True
            assert client.access_token == "pkce_acc"
            assert client.refresh_token == "pkce_ref"

        # auth_pkce wall-clock deadline timeout returns False without polling after deadline
        time_vals = iter([100.0, 300.0])  # deadline=280.0, first loop check=300.0 -> exits immediately
        with patch.object(client._session, "post", return_value=_make_resp(
            200, {"data": {"uid": "u3", "time": 3, "qrcode": "https://example.com/q3", "sign": "s3"}}
        )), \
             patch.object(client._session, "get", side_effect=AssertionError("should not poll after deadline")), \
             patch("app.core.open_115_auth.time.time", side_effect=lambda: next(time_vals, 400.0)), \
             patch("app.core.open_115.add_task_to_queue"), \
             patch("app.core.open_115.time.sleep"):
            assert client.auth_pkce(100, "100199999") is False
    finally:
        reset_rate_limit_cooldown()
        task_tracker.clear_tasks()
        init.DB_FILE, init.bot_config, init.openapi_115, init.logger, init.IMAGE_PATH, init.TOKEN_FILE = old


def test_p1_13_tg_bot_manager_generation_timeout_and_mtproto_cleanup():
    old_cfg, old_logger = init.bot_config, init.logger
    old_mq = (mq.global_loop, mq.global_bot, mq.message_queue)
    try:
        init.logger = _CaptureLogger()
        init.bot_config = {"tg_enabled": True, "bot_token": "123456:TEST_TOKEN_AAA"}

        mgr = TelegramBotManager()
        assert hasattr(mgr, "_op_lock")
        assert mgr._generation == 0
        assert mgr.stop_requested is False

        # 1. Stale generation exiting _run_loop finally MUST NOT clobber newer generation's mq.* or _state
        sentinel_loop = object()
        sentinel_bot = object()
        sentinel_queue = object()
        mq.global_loop = sentinel_loop
        mq.global_bot = sentinel_bot
        mq.message_queue = sentinel_queue
        mgr._generation = 2
        mgr._state = "running"

        mgr._run_loop("123456:OLD", my_gen=1)
        assert mq.global_loop is sentinel_loop
        assert mq.global_bot is sentinel_bot
        assert mq.message_queue is sentinel_queue
        assert mgr._state == "running"

        # 2. stop() timeout keeps _thread intact and refuses re-entrant start()
        mgr2 = TelegramBotManager()
        release_evt = threading.Event()

        def _stuck_worker():
            release_evt.wait(timeout=5)

        stuck_t = threading.Thread(target=_stuck_worker, daemon=True)
        stuck_t.start()
        try:
            with mgr2._lock:
                mgr2._thread = stuck_t
                mgr2._generation = 1
                mgr2._state = "running"
                mgr2._running_token = "123456:OLD_TOKEN"

            mgr2.stop(timeout=0.05)
            # Thread is still alive -> _thread MUST NOT be cleared!
            assert mgr2._thread is stuck_t
            assert mgr2.stop_requested is True

            # Attempting to start with a new token while stuck thread is alive MUST refuse spawning duplicate thread
            init.bot_config = {"tg_enabled": True, "bot_token": "999999:NEW_TOKEN"}
            with patch.object(mgr2, "stop", wraps=lambda timeout=0.05: TelegramBotManager.stop(mgr2, timeout=0.05)):
                st = mgr2.start()
            assert mgr2._thread is stuck_t
            assert mgr2._generation == 1
            assert st["state"] == "error"
        finally:
            release_evt.set()
            stuck_t.join(timeout=2)

        # 3. _serve finally calls close_bot_mtproto_client()
        mgr3 = TelegramBotManager()
        mgr3._generation = 1

        fake_app = MagicMock()
        fake_app.initialize = AsyncMock()
        fake_app.start = AsyncMock()
        fake_app.stop = AsyncMock()
        fake_app.shutdown = AsyncMock()
        fake_app.bot.get_me = AsyncMock(return_value=MagicMock(username="testbot"))
        fake_app.bot.set_my_commands = AsyncMock()
        fake_app.updater = MagicMock(running=True)
        fake_app.updater.start_polling = AsyncMock()
        fake_app.updater.stop = AsyncMock()

        fake_builder = MagicMock()
        for m in ("token", "request", "get_updates_request", "concurrent_updates"):
            getattr(fake_builder, m).return_value = fake_builder
        fake_builder.build.return_value = fake_app

        async def _fake_queue_worker(loop, token):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise

        close_mtproto_mock = AsyncMock()

        async def _run_serve():
            loop = asyncio.get_running_loop()
            stop_evt = asyncio.Event()
            stop_evt.set()
            with patch("app.core.tg_bot_manager.Application.builder", return_value=fake_builder), \
                 patch("app.core.tg_bot_manager._register_all_handlers"), \
                 patch("app.core.tg_bot_manager.mq.queue_worker", side_effect=_fake_queue_worker), \
                 patch("app.utils.tg_file_downloader.close_bot_mtproto_client", close_mtproto_mock):
                await mgr3._serve(loop, "123456:TEST", stop_evt, my_gen=1)

        asyncio.run(_run_serve())
        close_mtproto_mock.assert_awaited_once()
    finally:
        init.bot_config, init.logger = old_cfg, old_logger
        mq.global_loop, mq.global_bot, mq.message_queue = old_mq


def test_p1_13_p1_16_strict_reload_active_115_preserve_env_paths_and_ssot(tmp_path):
    old = (
        init.CONFIG,
        init.TEMP,
        init.CONFIG_FILE,
        init.DB_FILE,
        init.TOKEN_FILE,
        init.bot_config,
        init.openapi_115,
        init.logger,
    )
    try:
        init.logger = _CaptureLogger()
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        init.CONFIG = str(cfg_dir)
        init.TEMP = str(tmp_path / "tmp")
        init.CONFIG_FILE = str(cfg_dir / "config.yaml")
        init.DB_FILE = str(cfg_dir / "db.db")
        init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")

        # 1. load_yaml_config(strict=True) raises on broken YAML and preserves existing in-memory bot_config
        orig_cfg = {"config_version": 2, "bot_token": "keep_me:123", "allowed_user": [7]}
        init.bot_config = dict(orig_cfg)
        with open(init.CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write(":::invalid_yaml: [unclosed\n")
        with pytest.raises(Exception):
            init.load_yaml_config(strict=True)
        assert init.bot_config == orig_cfg

        # 2. initialize_115open() builds candidate locally; on failure NEVER sets active openapi_115 to None
        active_client = OpenAPI_115.create_empty()
        active_client.set_tokens("live_acc", "live_ref", persist=False)
        init.openapi_115 = active_client

        with patch.object(init, "OpenAPI_115", side_effect=RuntimeError("boom")):
            assert init.initialize_115open() is False
            assert init.openapi_115 is active_client

        broken_candidate = OpenAPI_115.create_empty()
        broken_candidate.set_tokens("bad_acc", "bad_ref", persist=False)
        with patch.object(init, "OpenAPI_115", return_value=broken_candidate), \
             patch.object(broken_candidate, "get_user_info", return_value=None):
            assert init.initialize_115open() is False
            assert init.openapi_115 is active_client

        # 3. _resolve_runtime_paths prioritizes explicit DATA_DIR / TEMP_DIR / APP_DIR over /.dockerenv
        with patch.dict(os.environ, {
            "DATA_DIR": "/custom/data",
            "TEMP_DIR": "/custom/tmp",
            "APP_DIR": "/srv/app/app",
        }, clear=False), patch("os.path.exists", return_value=False):
            _, cfg_p, tmp_p, app_p = init._resolve_runtime_paths()
            assert (cfg_p, tmp_p, app_p) == ("/custom/data", "/custom/tmp", "/srv/app/app")

        # 4. Single Source of Truth: v1 -> v2 migrates DB settings ONCE; later config.yaml edits survive restart!
        # Step A: Start with legacy v1 config.yaml (no config_version) + legacy db.db bot_setting
        with open(init.CONFIG_FILE, "w", encoding="utf-8") as f:
            yaml.safe_dump({"allowed_user": [42], "auto_retry_enabled": False, "retry_max_wait_hours": 24}, f)
        bot_settings.set_setting("auto_retry_enabled", "1")
        bot_settings.set_setting("retry_max_wait_hours", "96")

        init.load_yaml_config()
        init.init_db()
        # One-time migration from v1 imported DB values into config.yaml
        disk_after_v1 = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        assert disk_after_v1["config_version"] == 2
        assert disk_after_v1["auto_retry_enabled"] is True
        assert disk_after_v1["retry_max_wait_hours"] == 96
        assert bot_settings.is_auto_retry_enabled() is True
        assert bot_settings.get_retry_max_wait_hours() == 96

        # Step B: User manually edits v2 config.yaml (db.db still holds stale auto_retry=1, cap=96)
        disk_after_v1["auto_retry_enabled"] = False
        disk_after_v1["retry_max_wait_hours"] = 48
        with open(init.CONFIG_FILE, "w", encoding="utf-8") as f:
            yaml.safe_dump(disk_after_v1, f)

        # Simulate restart: load_yaml_config() + init_db()
        init.load_yaml_config()
        init.init_db()
        disk_after_restart = yaml.safe_load(open(init.CONFIG_FILE, "r", encoding="utf-8"))
        # Stale db.db MUST NOT overwrite user-edited v2 config.yaml!
        assert disk_after_restart["auto_retry_enabled"] is False
        assert disk_after_restart["retry_max_wait_hours"] == 48
        assert bot_settings.is_auto_retry_enabled() is False
        assert bot_settings.get_retry_max_wait_hours() == 48
    finally:
        (
            init.CONFIG,
            init.TEMP,
            init.CONFIG_FILE,
            init.DB_FILE,
            init.TOKEN_FILE,
            init.bot_config,
            init.openapi_115,
            init.logger,
        ) = old


# ==============================================================================
# Phase 2 Regression Tests (P2-07 / P3-02 / P3-03)
# ==============================================================================


def test_p2_07_config_file_lock_reentrant_and_cross_process_flock(tmp_path):
    import subprocess

    old_cfg_file, old_cfg = init.CONFIG_FILE, init.bot_config
    cfg_path = str(tmp_path / "config.yaml")
    lock_path = f"{cfg_path}.lock"
    try:
        init.CONFIG_FILE = cfg_path
        init.bot_config = config_store.build_default_config()

        # 1. Nested same-thread re-entry + save_config_atomic MUST NOT deadlock, and lock file has 0o600 mode
        with config_store.config_file_lock(cfg_path) as lp1:
            assert os.path.abspath(lp1) == os.path.abspath(lock_path)
            if os.name == "posix":
                assert (os.stat(lock_path).st_mode & 0o777) == 0o600
            with config_store.config_file_lock(cfg_path):
                saved = config_store.save_config_atomic({"log_level": "debug"}, config_file=cfg_path)
                assert saved["log_level"] == "debug"

            # 2. Cross-process fcntl.flock blocks non-blocking LOCK_EX while parent holds lock
            if os.name == "posix":
                probe_code = (
                    "import fcntl, os, sys\n"
                    f"fd = os.open({lock_path!r}, os.O_RDWR)\n"
                    "try:\n"
                    "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                    "    sys.exit(0)\n"
                    "except BlockingIOError:\n"
                    "    sys.exit(42)\n"
                    "finally:\n"
                    "    os.close(fd)\n"
                )
                proc = subprocess.run([sys.executable, "-c", probe_code], timeout=5)
                assert proc.returncode == 42, f"Expected cross-process flock contention (42), got {proc.returncode}"

        # Once released, another process can immediately acquire flock
        if os.name == "posix":
            probe_free = (
                "import fcntl, os, sys; "
                f"fd = os.open({lock_path!r}, os.O_RDWR); "
                "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
                "fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd); sys.exit(0)"
            )
            proc2 = subprocess.run([sys.executable, "-c", probe_free], timeout=5)
            assert proc2.returncode == 0
    finally:
        init.CONFIG_FILE, init.bot_config = old_cfg_file, old_cfg


def test_p2_07_batch_task_indexes_12hex_group_id_and_integrity_retry(tmp_path):
    old_db, old_logger = init.DB_FILE, init.logger
    try:
        init.logger = _CaptureLogger()
        init.DB_FILE = str(tmp_path / "p2_07_idx.db")
        btm.initialize_batch_task_tables(reset_sql=False)

        with SqlLiteLib() as sqlite:
            idx_rows = sqlite.query_all(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'batch_task_item'"
            )
            idx_names = {r["name"] for r in idx_rows}
            assert "idx_bti_group_id" in idx_names
            assert "idx_bti_status_next_retry" in idx_names

            # Verify hot query plans leverage the indexes (no full table scan on group_id lookup)
            plan_gid = " ".join(
                str(r) for r in sqlite.query("EXPLAIN QUERY PLAN SELECT * FROM batch_task_item WHERE group_id = ?", ("abc",))
            )
            assert "idx_bti_group_id" in plan_gid

        # Newly created group_id is 12-char hex
        gid = btm.create_batch_task_group("Hex12", "/dl", 1)
        assert len(gid) == 12
        assert all(c in "0123456789abcdef" for c in gid)

        # Legacy 8-char group_id remains 100% readable/updatable/deletable
        now_ts = int(time.time())
        with SqlLiteLib() as sqlite:
            sqlite.execute_strict(
                """
                INSERT INTO batch_task_group
                (group_id, folder_name, save_path, total_count, status, created_at, updated_at)
                VALUES ('abcd1234', 'Legacy8', '/dl', 1, 'pending', ?, ?)
                """,
                (now_ts, now_ts),
            )
        assert btm.get_batch_task_group_info("abcd1234")["folder_name"] == "Legacy8"
        assert btm.delete_batch_task_group("abcd1234") is True

        # IntegrityError on colliding group_id triggers automatic retry with next UUID
        u_collision = MagicMock(hex=gid + "0" * 20)
        u_fresh = MagicMock(hex="fedcba987654" + "0" * 20)
        with patch("app.core.batch_task_manager.uuid.uuid4", side_effect=[u_collision, u_fresh]):
            gid2 = btm.create_batch_task_group("RetryCollision", "/dl", 1)
        assert gid2 == "fedcba987654"
    finally:
        init.DB_FILE, init.logger = old_db, old_logger


def test_p2_07_delete_settings_by_prefix_escapes_like_wildcards(tmp_path):
    old_db, old_logger = init.DB_FILE, init.logger
    try:
        init.logger = _CaptureLogger()
        init.DB_FILE = str(tmp_path / "p2_07_like.db")

        bot_settings.set_setting("default_save_path_100", "/a")
        bot_settings.set_setting("defaultXsaveXpathX100", "/keep_underscore")
        bot_settings.set_setting("a%b_1", "del_pct")
        bot_settings.set_setting("aZZbX1", "keep_pct")
        bot_settings.set_setting("p\\q_1", "del_bs")
        bot_settings.set_setting("pXq_1", "keep_bs")

        assert bot_settings.delete_settings_by_prefix("default_save_path_") is True
        assert bot_settings.get_setting("default_save_path_100") is None
        assert bot_settings.get_setting("defaultXsaveXpathX100") == "/keep_underscore"

        assert bot_settings.delete_settings_by_prefix("a%b_") is True
        assert bot_settings.get_setting("a%b_1") is None
        assert bot_settings.get_setting("aZZbX1") == "keep_pct"

        assert bot_settings.delete_settings_by_prefix("p\\q_") is True
        assert bot_settings.get_setting("p\\q_1") is None
        assert bot_settings.get_setting("pXq_1") == "keep_bs"
    finally:
        init.DB_FILE, init.logger = old_db, old_logger


def test_p2_07_scheduler_background_idempotent_and_shutdown():
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.core import scheduler as sched_mod

    try:
        sched_mod.shutdown_scheduler(wait=True)
        s1 = sched_mod.start_scheduler()
        assert isinstance(s1, BackgroundScheduler)
        assert s1.running is True
        assert sched_mod.get_scheduler() is s1
        assert [j.id for j in s1.get_jobs()] == ["batch_task_retry"]

        # Second call is idempotent and does not raise or duplicate jobs
        s2 = sched_mod.start_scheduler()
        assert s2 is s1
        assert [j.id for j in s2.get_jobs()] == ["batch_task_retry"]

        # Graceful shutdown + clean re-start
        sched_mod.shutdown_scheduler(wait=True)
        assert sched_mod._scheduler is None
        s3 = sched_mod.start_scheduler()
        assert s3.running is True
    finally:
        sched_mod.shutdown_scheduler(wait=True)


def test_p3_02_logger_rotating_init_order_aria2_removal_and_docs_default(tmp_path):
    import logging
    from logging.handlers import RotatingFileHandler
    from app.utils.logger import LOG_BACKUP_COUNT, LOG_MAX_BYTES, Logger

    # 1. RotatingFileHandler (20MB, backupCount=3, append mode)
    old_log_file = init.LOG_FILE
    root_lg = logging.getLogger()
    orig_handlers = list(root_lg.handlers)
    root_lg.handlers.clear()
    try:
        log_path = str(tmp_path / "rot_test.log")
        init.LOG_FILE = log_path
        lg1 = Logger(level=logging.INFO)
        rot_handlers = [h for h in root_lg.handlers if isinstance(h, RotatingFileHandler)]
        assert len(rot_handlers) == 1
        assert rot_handlers[0].maxBytes == LOG_MAX_BYTES == 20 * 1024 * 1024
        assert rot_handlers[0].backupCount == LOG_BACKUP_COUNT == 3
        assert rot_handlers[0].mode == "a"
        lg1.info("first_boot_line")

        for h in list(root_lg.handlers):
            h.close()
        root_lg.handlers.clear()

        # Second boot appends rather than wiping prior log history
        lg2 = Logger(level=logging.INFO)
        lg2.info("second_boot_line")
        for h in list(root_lg.handlers):
            h.flush()
        text = open(log_path, "r", encoding="utf-8").read()
        assert "first_boot_line" in text and "second_boot_line" in text
    finally:
        for h in list(root_lg.handlers):
            try:
                h.close()
            except Exception:
                pass
        root_lg.handlers[:] = orig_handlers
        init.LOG_FILE = old_log_file

    # 2. init.init() runs create_tmp() BEFORE create_logger()
    call_order = []
    with patch.object(init, "load_yaml_config", side_effect=lambda: call_order.append("load_yaml_config")), \
         patch.object(init, "create_tmp", side_effect=lambda: call_order.append("create_tmp")), \
         patch.object(init, "create_logger", side_effect=lambda: call_order.append("create_logger")), \
         patch.object(init, "init_db", side_effect=lambda: call_order.append("init_db")), \
         patch.object(init, "initialize_tg_usr_client", side_effect=lambda: call_order.append("initialize_tg_usr_client")):
        init.init()
    assert call_order.index("create_tmp") < call_order.index("create_logger")

    # 3. Aria2 completely removed; DEFAULT_CONFIG has web.docs_enabled=False & no aria2; legacy YAML with aria2 loads silently
    assert not os.path.exists(os.path.join(ROOT_DIR, "app", "utils", "aria2.py"))
    assert not hasattr(init, "aria2_client")
    assert not hasattr(init, "init_aria2")
    assert config_store.DEFAULT_CONFIG["web"]["docs_enabled"] is False
    assert "aria2" not in config_store.DEFAULT_CONFIG

    legacy_with_aria2 = {
        "config_version": 2,
        "allowed_user": [123],
        "aria2": {"enable": True, "host": "http://127.0.0.1", "port": 6800, "rpc_secret": "legacy"},
    }
    migrated, _ = config_store.migrate_config_dict(legacy_with_aria2)
    assert "aria2" not in migrated
    assert migrated["web"]["docs_enabled"] is False

    # 4. requirements.txt & config.yaml.example templates aligned
    req_lines = [
        line.strip().lower()
        for line in open(os.path.join(ROOT_DIR, "requirements.txt"), encoding="utf-8").read().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_pkgs = {line.split("==")[0].split(">=")[0].strip() for line in req_lines}
    assert "httpx" in req_pkgs and "pydantic" in req_pkgs
    assert "aria2p" not in req_pkgs and "bs4" not in req_pkgs and "nest-asyncio" not in req_pkgs

    for ex_rel in ("config/config.yaml.example", "app/config.yaml.example"):
        ex_cfg = yaml.safe_load(open(os.path.join(ROOT_DIR, ex_rel), encoding="utf-8"))
        assert "aria2" not in ex_cfg
        assert ex_cfg["web"]["docs_enabled"] is False


def test_p3_02_open_115_five_bugfixes_and_p3_03_modular_split():
    from app.core import open_115, open_115_auth, open_115_clean, open_115_files, open_115_offline

    # 0. P3-03 modular assembly & symbol re-export check
    assert issubclass(OpenAPI_115, open_115_auth.OpenAPI115AuthMixin)
    assert issubclass(OpenAPI_115, open_115_files.OpenAPI115FilesMixin)
    assert issubclass(OpenAPI_115, open_115_offline.OpenAPI115OfflineMixin)
    assert issubclass(OpenAPI_115, open_115_clean.OpenAPI115CleanMixin)
    for sym in (
        "OpenAPI_115",
        "NonRetryableAPIError",
        "RateLimitAPIError",
        "reset_rate_limit_cooldown",
        "canonical_offline_key",
        "build_offline_task_index",
        "lookup_offline_task",
        "file_sha1",
        "get_parent_paths",
    ):
        assert hasattr(open_115, sym)

    old_cfg, old_logger = init.bot_config, init.logger
    try:
        init.logger = _CaptureLogger()
        client = OpenAPI_115.create_empty()
        client._rate_limit_interval = 0.0

        # Bugfix 1: get_files_from_dir honors file_type and handles None file_list
        client.get_file_info = MagicMock(return_value={"file_id": "cid_img"})
        client.get_file_list = MagicMock(return_value=None)
        assert client.get_files_from_dir("/Pics", file_type=2) == []
        assert client.get_file_list.call_args.args[0]["type"] == 2

        client.get_file_list = MagicMock(return_value=[{"fn": "a.jpg"}, {"fn": "b.png"}])
        assert client.get_files_from_dir("/Pics", file_type=2) == ["a.jpg", "b.png"]

        # Bugfix 2: get_file_download_url uses videos[i]['pc'] for each video (not videos[0] every time)
        client.get_file_info = MagicMock(return_value={"file_id": "cid_vid"})
        client.get_file_list = MagicMock(return_value=[
            {"fid": "f1", "pc": "pc_first"},
            {"fid": "f2", "pc": "pc_second"},
        ])
        client._make_api_request = MagicMock(side_effect=[
            {"state": True, "data": {"f1": {"url": {"url": "https://cdn.example.com/1.mp4"}}}},
            {"state": True, "data": {"f2": {"url": {"url": "https://cdn.example.com/2.mp4"}}}},
        ])
        with patch("app.core.open_115.time.sleep"):
            urls = client.get_file_download_url("/Movies/Multi")
        assert urls == ["https://cdn.example.com/1.mp4", "https://cdn.example.com/2.mp4"]
        posted_pcs = [c.kwargs["data"]["pick_code"] for c in client._make_api_request.call_args_list]
        assert posted_pcs == ["pc_first", "pc_second"]

        # Bugfix 3: offline_download falls back to default_save_path when offline_path is empty/missing
        init.bot_config = {"default_save_path": "/FallbackDir"}
        client.get_file_info = MagicMock(return_value={"file_id": "cid_fb"})
        client._make_api_request = MagicMock(return_value={"state": True, "message": "ok"})
        assert client.offline_download("magnet:?xt=urn:btih:1234") is True
        client.get_file_info.assert_called_once_with("/FallbackDir")

        init.bot_config = {}
        assert client.offline_download("magnet:?xt=urn:btih:1234") is False

        # Bugfix 4: get_offline_tasks reuses page-1 response and only fetches page 2..N
        client._make_api_request = MagicMock(return_value={
            "code": 0,
            "data": {
                "page_count": 2,
                "tasks": [{"name": "P1", "url": "magnet:?xt=urn:btih:1", "status": 2, "percentDone": 100, "info_hash": "1"}],
            },
        })
        client.get_offline_tasks_by_page = MagicMock(return_value={
            "page_count": 2,
            "tasks": [{"name": "P2", "url": "magnet:?xt=urn:btih:2", "status": 1, "percentDone": 50, "info_hash": "2"}],
        })
        with patch("app.core.open_115.time.sleep"):
            all_tasks = client.get_offline_tasks()
        assert [t["name"] for t in all_tasks] == ["P1", "P2"]
        # Crucially: page 1 was NOT re-fetched via get_offline_tasks_by_page!
        client.get_offline_tasks_by_page.assert_called_once_with(2)

        # Single page -> 0 calls to get_offline_tasks_by_page and 0 sleeps
        client._make_api_request = MagicMock(return_value={
            "code": 0,
            "data": {"page_count": 1, "tasks": [{"name": "Only1", "url": "u", "status": 2, "percentDone": 100, "info_hash": "h1"}]},
        })
        client.get_offline_tasks_by_page.reset_mock()
        with patch("app.core.open_115.time.sleep") as spy_sleep:
            one_page = client.get_offline_tasks()
        assert [t["name"] for t in one_page] == ["Only1"]
        client.get_offline_tasks_by_page.assert_not_called()
        spy_sleep.assert_not_called()

        # Bugfix 5: upload_file returns (False, False) on token refresh failure or unexpected exception
        client.get_file_info = MagicMock(return_value={"file_id": "cid_up"})
        client._make_api_request = MagicMock(return_value={"code": 40140125, "state": False})
        client.refresh_access_token = MagicMock(return_value=False)
        assert client.upload_file(target="/Up", file_name="a.txt", file_size=10, fileid="abc", file_path="/tmp/a") == (False, False)

        client._make_api_request = MagicMock(side_effect=RuntimeError("network reset"))
        assert client.upload_file(target="/Up", file_name="a.txt", file_size=10, fileid="abc", file_path="/tmp/a") == (False, False)

        # RateLimitAPIError still propagates out of upload_file
        client._make_api_request = MagicMock(side_effect=RateLimitAPIError(code=770004))
        with pytest.raises(RateLimitAPIError):
            client.upload_file(target="/Up", file_name="a.txt", file_size=10, fileid="abc", file_path="/tmp/a")
    finally:
        init.bot_config, init.logger = old_cfg, old_logger

