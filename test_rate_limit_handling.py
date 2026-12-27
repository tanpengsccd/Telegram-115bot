# -*- coding: utf-8 -*-
"""Regression tests for 115 OpenAPI rate-limit (code 770004 / HTTP 429) handling,
create_dir_recursive defensive guards, download_handler submission/polling isolation,
background retry short-circuiting, and Web/MCP/TG graceful degradation.
"""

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
from app.core.open_115 import (
    NonRetryableAPIError,
    OpenAPI_115,
    RateLimitAPIError,
    _is_rate_limit_response,
    reset_rate_limit_cooldown,
)
from app.handlers.download_handler import (
    _download_tasks_batch_impl,
    download_tasks_batch,
)
from app.utils import task_tracker
from app.utils.reaction import REACTION_ERROR
from app.utils.sqlitelib import SqlLiteLib


class _DummyLogger:
    def debug(self, msg, *a, **kw): pass
    def info(self, msg, *a, **kw): pass
    def warn(self, msg, *a, **kw): pass
    def warning(self, msg, *a, **kw): pass
    def error(self, msg, *a, **kw): pass


def _make_openapi_client() -> OpenAPI_115:
    init.logger = _DummyLogger()
    client = OpenAPI_115.__new__(OpenAPI_115)
    client.access_token = "test_access_token"
    client.refresh_token = "test_refresh_token"
    client.base_url = "https://proapi.115.com"
    client._rate_limit_lock = threading.Lock()
    client._last_request_time = 0
    client._rate_limit_interval = 0.0
    client._offline_page1_cache_lock = threading.Lock()
    client._offline_page1_cache_ts = 0.0
    client._offline_page1_cache_data = None
    client._offline_page1_cache_ttl = 3.0
    return client


def _make_http_response(status_code=200, json_payload=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.reason = "OK" if status_code == 200 else "Error"
    resp.elapsed.total_seconds.return_value = 0.01
    if json_payload is not None:
        resp.json.return_value = json_payload
        resp.text = json.dumps(json_payload, ensure_ascii=False)
    else:
        resp.json.side_effect = ValueError("not json")
        resp.text = text
    return resp


def test_rate_limit_detection_and_error_contract():
    assert issubclass(RateLimitAPIError, NonRetryableAPIError)

    err = RateLimitAPIError(code=770004, api_message="已达到当前访问上限，请稍后再试")
    assert err.code == 770004
    assert err.api_message == "已达到当前访问上限，请稍后再试"
    assert str(err) == (
        "115 开放平台触发访问上限（code: 770004），"
        "请稍后再试或排查同账号其他 115 应用的调用频率"
    )

    assert _is_rate_limit_response({"state": False, "code": 770004, "message": "已达到当前访问上限，请稍后再试"}) is True
    assert _is_rate_limit_response({"state": False, "code": "770004", "message": ""}) is True
    assert _is_rate_limit_response({"state": False, "code": 999999, "message": "已达到当前访问上限"}) is True
    assert _is_rate_limit_response({"code": 0, "message": "ok"}, status_code=429) is True
    assert _is_rate_limit_response(None, status_code=429) is True

    # Non-rate-limit responses must NOT match
    assert _is_rate_limit_response({"state": True, "code": 0, "message": "", "data": {"fn": "已达到当前访问上限.mp4"}}) is False
    assert _is_rate_limit_response({"state": False, "code": 10008, "message": "任务已存在"}) is False
    assert _is_rate_limit_response({"state": False, "code": 40140125, "message": "access_token 无效"}) is False
    assert _is_rate_limit_response({"state": False, "code": 20004, "message": "目录已存在"}) is False


def test_get_file_info_and_offline_submit_fail_fast_on_770004_and_429():
    rate_limit_body = {
        "state": False,
        "code": 770004,
        "message": "已达到当前访问上限，请稍后再试",
    }

    try:
        # 1. get_file_info hits 770004 -> raises RateLimitAPIError on 1st request, zero @handle_token_expiry retries
        reset_rate_limit_cooldown()
        client = _make_openapi_client()
        with patch("app.core.open_115.requests.get", return_value=_make_http_response(200, rate_limit_body)) as mock_get:
            with pytest.raises(RateLimitAPIError) as exc_info:
                client.get_file_info("/Movies/Action")
        assert exc_info.value.code == 770004
        assert "770004" in str(exc_info.value)
        assert mock_get.call_count == 1

        # 2. offline_download_specify_path_batch hits 770004 during get_file_info ->
        #    1 HTTP GET total, NEVER enters create_dir_recursive, NEVER retries via @handle_token_expiry, 0 POSTs
        reset_rate_limit_cooldown()
        client2 = _make_openapi_client()
        with patch("app.core.open_115.requests.get", return_value=_make_http_response(200, rate_limit_body)) as mock_get2, \
             patch("app.core.open_115.requests.post") as mock_post2, \
             patch.object(client2, "create_dir_recursive", wraps=client2.create_dir_recursive) as spy_mkdir:
            with pytest.raises(RateLimitAPIError) as exc_info2:
                client2.offline_download_specify_path_batch(
                    ["magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"],
                    "/Movies/Action/Batch1",
                )
        assert exc_info2.value.code == 770004
        assert mock_get2.call_count == 1
        spy_mkdir.assert_not_called()
        mock_post2.assert_not_called()

        # 3. offline_download_specify_path hits 770004 -> 1 HTTP GET total, no create_dir_recursive, no retry
        reset_rate_limit_cooldown()
        client3 = _make_openapi_client()
        with patch("app.core.open_115.requests.get", return_value=_make_http_response(200, rate_limit_body)) as mock_get3, \
             patch.object(client3, "create_dir_recursive") as mock_mkdir3:
            with pytest.raises(RateLimitAPIError):
                client3.offline_download_specify_path(
                    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                    "/Movies/Single",
                )
        assert mock_get3.call_count == 1
        mock_mkdir3.assert_not_called()

        # 4. HTTP 429 on non-JSON response -> raises RateLimitAPIError(code=429) on 1st request
        reset_rate_limit_cooldown()
        client4 = _make_openapi_client()
        with patch("app.core.open_115.requests.get", return_value=_make_http_response(429, text="Too Many Requests")) as mock_get4:
            with pytest.raises(RateLimitAPIError) as exc_info4:
                client4.get_quota_info()
        assert exc_info4.value.code == 429
        assert mock_get4.call_count == 1

        # 5. Even when _make_api_request itself is mocked to return 770004 dict, methods fail fast with 1 call
        reset_rate_limit_cooldown()
        client5 = _make_openapi_client()
        client5._make_api_request = MagicMock(return_value=rate_limit_body)
        for fn in (
            lambda: client5.get_file_info("/a"),
            lambda: client5.get_user_info(),
            lambda: client5.get_quota_info(),
            lambda: client5.get_offline_tasks_by_page(1),
        ):
            client5._make_api_request.reset_mock()
            with pytest.raises(RateLimitAPIError):
                fn()
            assert client5._make_api_request.call_count == 1
    finally:
        reset_rate_limit_cooldown()


def test_create_dir_recursive_defensive_guards_no_nonetype_crash():
    # Case A: create_directory returns None (failed) -> raises NonRetryableAPIError (not TypeError)
    client = _make_openapi_client()
    client.get_file_info = MagicMock(return_value=None)
    client.create_directory = MagicMock(return_value=None)
    with patch("app.core.open_115.time.sleep"):
        with pytest.raises(NonRetryableAPIError) as exc_a:
            client.create_dir_recursive("/A/B/C")
    assert not isinstance(exc_a.value, TypeError)
    assert client.create_directory.call_count == 1

    # Case B: root create_directory succeeds, but get_file_info(last_path) returns None -> NonRetryableAPIError (not TypeError)
    client2 = _make_openapi_client()
    client2.get_file_info = MagicMock(return_value=None)
    client2.create_directory = MagicMock(return_value=True)
    with patch("app.core.open_115.time.sleep"):
        with pytest.raises(NonRetryableAPIError) as exc_b:
            client2.create_dir_recursive("/A/B")
    assert "获取父目录信息失败" in str(exc_b.value)

    # Case C: get_file_info(last_path) returns dict missing file_id -> NonRetryableAPIError (not KeyError)
    client3 = _make_openapi_client()
    client3.get_file_info = MagicMock(side_effect=[None, None, None, {"file_name": "A"}])
    client3.create_directory = MagicMock(return_value=True)
    with patch("app.core.open_115.time.sleep"):
        with pytest.raises(NonRetryableAPIError) as exc_c:
            client3.create_dir_recursive("/A/B")
    assert "获取父目录信息失败" in str(exc_c.value)

    # Case D: get_file_info raises RateLimitAPIError -> propagates immediately without calling create_directory
    client4 = _make_openapi_client()
    client4.get_file_info = MagicMock(side_effect=RateLimitAPIError(code=770004))
    client4.create_directory = MagicMock()
    with pytest.raises(RateLimitAPIError):
        client4.create_dir_recursive("/A/B/C")
    assert client4.get_file_info.call_count == 1
    client4.create_directory.assert_not_called()


def test_batch_download_all_rate_limited_single_message_zero_polling(tmp_path):
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}
    init.IMAGE_PATH = "app/images"

    old_db = init.DB_FILE
    test_db = str(tmp_path / "rate_limit_batch.db")
    init.DB_FILE = test_db
    try:
        from app.core import batch_task_manager as btm
        btm.initialize_batch_task_tables(reset_sql=False)

        links = [
            {"link": f"magnet:?xt=urn:btih:{i:040x}"}
            for i in range(1, 4)
        ]

        # Subcase 1: create_dir_for_file succeeds, offline_download_specify_path_batch raises RateLimitAPIError
        fake_115 = MagicMock()
        fake_115.create_dir_for_file.return_value = True
        fake_115.offline_download_specify_path_batch.side_effect = RateLimitAPIError(
            code=770004,
            api_message="已达到当前访问上限，请稍后再试",
        )
        init.openapi_115 = fake_115

        with patch("app.handlers.download_handler.time.sleep") as mock_sleep, \
             patch("app.handlers.download_handler.schedule_reactions_batch") as mock_react, \
             patch("app.utils.message_queue.add_task_to_queue") as mock_queue:
            download_tasks_batch(
                links,
                "/Movies",
                1001,
                custom_folder_name="RateLimitTest",
                reaction_targets=[(1001, 555)],
                notify_tg=True,
                tracker_id="dl_rl_all",
            )

        # Must send EXACTLY ONE message, containing 770004, and NEVER "无法获取离线任务状态"
        assert mock_queue.call_count == 1
        sent_msg = mock_queue.call_args.kwargs.get("message") or mock_queue.call_args.args[2]
        assert "770004" in sent_msg
        assert "无法获取离线任务状态" not in sent_msg
        assert "排查" in sent_msg

        # Zero sleep, zero post-submit polling (only 1 pre-submit snapshot before rate-limited submit), zero post-processing
        mock_sleep.assert_not_called()
        assert fake_115.get_offline_tasks_for_links.call_count == 1
        fake_115.clear_cloud_task.assert_not_called()

        # Tracker marked failed & reaction is ERROR
        tracked = task_tracker.get_task("dl_rl_all")
        assert tracked["status"] == "failed"
        assert tracked["failed"] == 3
        mock_react.assert_called_once_with([(1001, 555)], REACTION_ERROR)

        # Pending DB items transitioned cleanly to 'failed' with 10-min defer cooldown
        gid = tracked["batch_group_id"]
        items = btm.get_batch_task_items(gid)
        assert len(items) == 3
        assert all(it["status"] == "failed" for it in items)
        assert all((it["next_retry_at"] or 0) > int(time.time()) + 500 for it in items)

        # Subcase 2: create_dir_for_file itself raises RateLimitAPIError -> must NOT be swallowed!
        fake_115_dir = MagicMock()
        fake_115_dir.create_dir_for_file.side_effect = RateLimitAPIError(
            code=770004,
            api_message="已达到当前访问上限，请稍后再试",
        )
        init.openapi_115 = fake_115_dir

        with patch("app.handlers.download_handler.time.sleep") as mock_sleep2, \
             patch("app.utils.message_queue.add_task_to_queue") as mock_queue2:
            res2 = _download_tasks_batch_impl(
                links, "/Movies", 1001, custom_folder_name="DirRL", tracker_id="dl_rl_dir", origin_message_id=556
            )
        assert res2["ok"] is False and res2["rate_limited"] is True
        assert mock_queue2.call_count == 1
        assert "770004" in (mock_queue2.call_args.kwargs.get("message") or "")
        fake_115_dir.offline_download_specify_path_batch.assert_not_called()
        fake_115_dir.get_offline_tasks_for_links.assert_not_called()
        mock_sleep2.assert_not_called()

        # Subcase 3: Non-rate-limit total failure (returns False) -> 0 sleeps, 0 polling, 1 error message
        fake_115_fail = MagicMock()
        fake_115_fail.create_dir_for_file.return_value = True
        fake_115_fail.offline_download_specify_path_batch.return_value = False
        init.openapi_115 = fake_115_fail

        with patch("app.handlers.download_handler.time.sleep") as mock_sleep3, \
             patch("app.utils.message_queue.add_task_to_queue") as mock_queue3:
            res3 = _download_tasks_batch_impl(
                links, "/Movies", 1001, custom_folder_name="AllFalse", origin_message_id=557
            )
        assert res3["ok"] is False and res3["rate_limited"] is False
        assert mock_queue3.call_count == 1
        assert "无法获取离线任务状态" not in (mock_queue3.call_args.kwargs.get("message") or "")
        assert fake_115_fail.get_offline_tasks_for_links.call_count == 1  # pre-submit snapshot only, 0 post-submit polls
        mock_sleep3.assert_not_called()
    finally:
        task_tracker.clear_tasks()
        init.DB_FILE = old_db


def test_batch_download_partial_success_then_rate_limit_and_poll_rate_limit(tmp_path):
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}
    init.IMAGE_PATH = "app/images"

    # 1. Partial batch success: 150 links -> batch 1 (115) succeeds, batch 2 (35) hits 770004
    links_150 = [{"link": f"magnet:?xt=urn:btih:{i:040x}"} for i in range(1, 151)]
    fake_115 = MagicMock()
    fake_115.create_dir_for_file.return_value = True
    fake_115.offline_download_specify_path_batch.side_effect = [
        True,
        RateLimitAPIError(code=770004, api_message="已达到当前访问上限，请稍后再试"),
    ]
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_partial"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status") as mock_upd_item, \
         patch("app.core.batch_task_manager.update_task_group_counts") as mock_upd_cnt, \
         patch("app.utils.message_queue.add_task_to_queue") as mock_queue:
        res = _download_tasks_batch_impl(
            links_150, "/Movies", 1001, custom_folder_name="BigBatch", origin_message_id=701
        )

    assert res["ok"] is False and res["rate_limited"] is True
    assert fake_115.offline_download_specify_path_batch.call_count == 2
    assert fake_115.get_offline_tasks_for_links.call_count == 1  # pre-submit snapshot only, 0 post-submit polls
    assert mock_queue.call_count == 1
    msg = mock_queue.call_args.kwargs.get("message") or ""
    assert "115/150" in msg
    assert "35" in msg
    assert "770004" in msg
    assert "无法获取离线任务状态" not in msg
    assert mock_upd_item.call_count == 35
    mock_upd_cnt.assert_called_once_with("grp_partial")

    # 2. Submission succeeds, then polling raises RateLimitAPIError -> 1 clear rate-limit message, no "无法获取离线任务状态"
    fake_115_poll = MagicMock()
    fake_115_poll.offline_download_specify_path_batch.return_value = True
    fake_115_poll.get_file_info.return_value = {"file_id": "1001"}
    fake_115_poll.get_file_list.return_value = []
    fake_115_poll.get_offline_tasks_for_links.side_effect = [[], RateLimitAPIError(code=770004)]
    init.openapi_115 = fake_115_poll

    single_link = [{"link": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}]
    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_poll_rl"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.utils.message_queue.add_task_to_queue") as mock_queue_poll:
        res_poll = _download_tasks_batch_impl(
            single_link, "/Movies", 1001, origin_message_id=702
        )

    assert res_poll["ok"] is False and res_poll["rate_limited"] is True
    assert mock_queue_poll.call_count == 1
    poll_msg = mock_queue_poll.call_args.kwargs.get("message") or ""
    assert "770004" in poll_msg
    assert "无法获取离线任务状态" not in poll_msg
    fake_115_poll.clear_cloud_task.assert_not_called()


def test_web_service_rest_mcp_tg_and_retry_handle_rate_limit(tmp_path):
    from fastapi.testclient import TestClient
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.core.config_store import build_default_config, save_config_atomic
    from app.handlers import menu_handler
    from app.web.app import create_web_app
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches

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

    cfg_dir = tmp_path / "config"
    tmp_dir = tmp_path / "tmp"
    cfg_dir.mkdir()
    tmp_dir.mkdir()

    try:
        init.CONFIG = str(cfg_dir)
        init.TEMP = str(tmp_dir)
        init.CONFIG_FILE = str(cfg_dir / "config.yaml")
        init.DB_FILE = str(cfg_dir / "db.db")
        init.TOKEN_FILE = str(cfg_dir / "115_tokens.json")
        init.LOG_FILE = str(tmp_dir / "115bot.log")
        init.logger = _DummyLogger()

        web_api_key = "t115_rate_limit_test_key_0123456789abcdef"
        mcp_token = "t115_mcp_rate_limit_test_token_01234567"
        cfg = build_default_config()
        cfg.update({
            "allowed_user": [777],
            "115_app_id": "100199999",
            "default_save_path": "/Movies",
        })
        cfg["web"].update({
            "enabled": True,
            "username": "admin",
            "password": "",
            "password_hash": hash_password("test_pass_123"),
            "session_secret": "a" * 64,
            "api_key": web_api_key,
            "initialized": True,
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

        rl_err = RateLimitAPIError(code=770004, api_message="已达到当前访问上限，请稍后再试")
        fake_115 = MagicMock()
        fake_115.access_token = "valid_access"
        fake_115.refresh_token = "valid_refresh"
        fake_115.get_user_info.side_effect = rl_err
        fake_115.get_quota_info.side_effect = rl_err
        fake_115.get_offline_tasks_by_page.side_effect = rl_err
        fake_115.get_offline_tasks_for_links.side_effect = rl_err
        fake_115.del_faild_offline_task.side_effect = rl_err
        fake_115.clear_cloud_task.side_effect = rl_err
        init.openapi_115 = fake_115

        client = TestClient(create_web_app())
        hdr = {"X-API-Key": web_api_key}

        # 1. GET /api/v1/status: graceful 200 with rate_limited=True, NOT falsely marked unauthorized, NOT cached
        r_st = client.get("/api/v1/status", headers=hdr)
        assert r_st.status_code == 200
        st_body = r_st.json()
        assert st_body["rate_limited"] is True
        assert st_body["error_code"] == 770004
        assert "770004" in st_body["error"]
        assert st_body["authorized"] is True  # tokens exist locally; do NOT misreport as logged out

        # Because rate-limit error is NOT cached, a subsequent recovery succeeds immediately without force=true
        fake_115.get_user_info.side_effect = None
        fake_115.get_user_info.return_value = {"user_id": 1, "user_name": "RecoveredUser", "vip_info": {}, "rt_space_info": {}}
        fake_115.get_quota_info.side_effect = None
        fake_115.get_quota_info.return_value = {"count": 100, "used": 10, "surplus": 90}
        r_st_ok = client.get("/api/v1/status", headers=hdr)
        assert r_st_ok.status_code == 200
        assert r_st_ok.json()["rate_limited"] is False
        assert r_st_ok.json()["account"]["user_name"] == "RecoveredUser"

        # Now hit rate limit on force=true refresh -> preserves cached account instead of wiping it!
        fake_115.get_user_info.side_effect = rl_err
        r_st_stale = client.get("/api/v1/status?force=true", headers=hdr)
        assert r_st_stale.status_code == 200
        stale_body = r_st_stale.json()
        assert stale_body["rate_limited"] is True
        assert stale_body["account"]["user_name"] == "RecoveredUser"

        # 2. GET /api/v1/cloud/tasks: graceful 200 with ok=False, rate_limited=True, Chinese hint (NOT auth error)
        r_cloud = client.get("/api/v1/cloud/tasks?page=1", headers=hdr)
        assert r_cloud.status_code == 200
        c_body = r_cloud.json()
        assert c_body["ok"] is False
        assert c_body["rate_limited"] is True
        assert c_body["error_code"] == 770004
        assert "770004" in c_body["error"]
        assert "授权状态" not in c_body["error"]

        # 3. Cloud mutation REST APIs return HTTP 429 JSON (NEVER raw 500)
        r_del = client.delete("/api/v1/cloud/tasks/ih_test_1", headers=hdr)
        assert r_del.status_code == 429
        assert r_del.json()["error"] == "rate_limited"
        assert r_del.json()["code"] == 770004
        assert "770004" in r_del.json()["detail"]

        r_clr = client.post("/api/v1/cloud/tasks/clear", json={"flag": 0}, headers=hdr)
        assert r_clr.status_code == 429
        assert r_clr.json()["code"] == 770004

        fake_115.del_faild_offline_task.reset_mock()
        r_bdel = client.post(
            "/api/v1/cloud/tasks/batch-delete",
            json={"info_hashes": ["ih1", "ih2", "ih3", "ih4"]},
            headers=hdr,
        )
        assert r_bdel.status_code == 429
        # Stopped on 1st hash without hammering remaining 3
        assert fake_115.del_faild_offline_task.call_count == 1

        # 4. MCP tools return structured isError=True with rate_limited + Chinese message (no crash)
        def _mcp_call(tool_name, arguments=None):
            resp = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments or {}},
                },
                headers={"Authorization": f"Bearer {mcp_token}", "Content-Type": "application/json"},
            )
            assert resp.status_code == 200
            return resp.json()["result"]

        mcp_cloud = _mcp_call("tg115_list_cloud_tasks", {"page": 1, "force_refresh": True})
        assert mcp_cloud["isError"] is True
        assert mcp_cloud["structuredContent"]["error"] == "rate_limited"
        assert mcp_cloud["structuredContent"]["code"] == 770004

        mcp_del = _mcp_call("tg115_delete_cloud_task", {"info_hash": "ih_1"})
        assert mcp_del["isError"] is True
        assert mcp_del["structuredContent"]["error"] == "rate_limited"

        mcp_clear = _mcp_call("tg115_clear_cloud_tasks", {"flag": 0})
        assert mcp_clear["isError"] is True
        assert mcp_clear["structuredContent"]["error"] == "rate_limited"

        mcp_ov = _mcp_call("tg115_get_overview", {"force_refresh": True})
        assert mcp_ov["isError"] is False
        assert mcp_ov["structuredContent"]["rate_limited"] is True
        assert "770004" in mcp_ov["structuredContent"]["error"]

        # 5. TG menu_handler distinguishes rate limit from "未授权"
        status_html = menu_handler.build_status_text(777)
        assert "770004" in status_html
        assert "尚未授权" not in status_html

        cloud_html, _ = menu_handler.build_cloud_tasks_view(777, page=1)
        assert "770004" in cloud_html
        assert "未授权" not in cloud_html

        # 6. Startup initialize_115open preserves client on rate limit
        with patch.object(init, "OpenAPI_115", return_value=fake_115):
            ok_init = init.initialize_115open()
        assert ok_init is True
        assert init.openapi_115 is fake_115

        # 7. Background batch retry short-circuits across groups & never marks tasks dead on 770004
        from app.utils.bot_settings import set_auto_retry_enabled
        set_auto_retry_enabled(True)
        gid1 = btm.create_single_retry_group("", "magnet:?xt=urn:btih:1111111111111111111111111111111111111111", "/Movies", chat_id=777)
        gid2 = btm.create_single_retry_group("", "magnet:?xt=urn:btih:2222222222222222222222222222222222222222", "/Movies", chat_id=777)
        with SqlLiteLib() as sqlite:
            # Make group 1 appear at max wait cap so a buggy swallow would mark it dead!
            sqlite.execute_sql(
                "UPDATE batch_task_item SET last_retry_at = ?, current_wait = 999999, next_retry_at = 0 WHERE group_id IN (?, ?)",
                (int(time.time()) - 3600, gid1, gid2),
            )
        fake_115.get_offline_tasks_for_links.reset_mock()
        btr.execute_batch_retry()
        # Only called ONCE for group 1, immediately broke out before group 2
        assert fake_115.get_offline_tasks_for_links.call_count == 1
        with SqlLiteLib() as sqlite:
            st1 = sqlite.query_one("SELECT status FROM batch_task_item WHERE group_id = ?", (gid1,))
            next1 = sqlite.query_one("SELECT next_retry_at FROM batch_task_item WHERE group_id = ?", (gid1,))
        assert st1 == "failed"  # NOT marked dead!
        assert next1 > int(time.time()) + 500  # deferred cleanly
    finally:
        reset_rate_limit_cooldown()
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
