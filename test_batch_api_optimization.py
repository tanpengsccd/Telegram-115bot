# -*- coding: utf-8 -*-
"""Unit tests for the 4 batch API post-processing & speed optimizations:
1. Skip batch_process_downloads when create_strm is False (keep intact when True).
2. Flat recursive find_all_junk_files pagination fix + batch_auto_clean fast path (is_dedicated_folder=True)
   vs safe scoped path (is_dedicated_folder=False).
3. Batch cloud completed-record cleanup via clear_cloud_task(0) with concurrent-task safety +
   skipping redundant pre/post directory scans.
4. Enqueue quoted completion notification immediately before slow post-processing, and run
   generate_magnet_txt_file AFTER batch_auto_clean.
"""

import os
import sys
import threading
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init
from app.core.open_115 import OpenAPI_115
from app.handlers.download_handler import _download_tasks_batch_impl
from app.utils import task_tracker


class _DummyLogger:
    def debug(self, msg, *a, **kw): pass
    def info(self, msg, *a, **kw): pass
    def warn(self, msg, *a, **kw): pass
    def warning(self, msg, *a, **kw): pass
    def error(self, msg, *a, **kw): pass


def _make_openapi_client() -> OpenAPI_115:
    init.logger = _DummyLogger()
    client = OpenAPI_115.__new__(OpenAPI_115)
    client.access_token = "test_access"
    client.refresh_token = "test_refresh"
    client.base_url = "https://proapi.115.com"
    client._rate_limit_lock = threading.Lock()
    client._last_request_time = 0
    client._rate_limit_interval = 0.0
    client._offline_page1_cache_lock = threading.Lock()
    client._offline_page1_cache_ts = 0.0
    client._offline_page1_cache_data = None
    client._offline_page1_cache_ttl = 3.0
    return client


def test_skip_batch_process_downloads_when_create_strm_disabled():
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}

    links = [{"link": f"magnet:?xt=urn:btih:{i:040x}"} for i in range(1, 6)]
    cloud_tasks = [
        {"url": item["link"], "name": f"Folder_{i}", "status": 2, "percentDone": 100, "info_hash": f"{i:040x}"}
        for i, item in enumerate(links, 1)
    ]

    fake_115 = MagicMock()
    fake_115.offline_download_specify_path_batch.return_value = True
    fake_115.get_offline_tasks_for_links.side_effect = [[], cloud_tasks]
    fake_115.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.handlers.download_handler.create_strm_file") as mock_strm, \
         patch("app.handlers.download_handler.notice_emby_scan_library") as mock_emby, \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_nostrm"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue") as mock_queue:
        _download_tasks_batch_impl(
            links, "/dl", 100, custom_folder_name="NoStrmBatch", tracker_id="dl_nostrm", origin_message_id=101
        )

    # create_strm=False -> 0 calls to batch_process_downloads & create_strm_file
    fake_115.batch_process_downloads.assert_not_called()
    mock_strm.assert_not_called()
    mock_emby.assert_called_once()
    assert mock_queue.call_count == 1
    assert "5/5" in mock_queue.call_args.kwargs["message"]

    # create_strm=True -> batch_process_downloads & create_strm_file ARE called as expected
    init.bot_config = {"create_strm": True, "emby_server": "", "api_key": ""}
    fake_115.reset_mock()
    fake_115.offline_download_specify_path_batch.return_value = True
    fake_115.get_offline_tasks_for_links.side_effect = [[], cloud_tasks][:2]
    fake_115.batch_process_downloads.return_value = {
        "Folder_1": {"path": "/dl/WithStrm/Folder_1", "files": ["a.mp4"]},
        "Folder_2": {"path": "/dl/WithStrm/Folder_2", "files": ["b.mkv"]},
    }
    fake_115.clear_cloud_task.return_value = True

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.handlers.download_handler.create_strm_file") as mock_strm2, \
         patch("app.handlers.download_handler.notice_emby_scan_library"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_strm"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links[:2], "/dl", 100, custom_folder_name="WithStrm", tracker_id="dl_strm", origin_message_id=102
        )

    fake_115.batch_process_downloads.assert_called_once_with("/dl/WithStrm", ["Folder_1", "Folder_2"])
    assert mock_strm2.call_count == 2


def test_find_all_junk_files_pagination_and_fast_dedicated_batch_auto_clean():
    # 1. find_all_junk_files strict pagination (R4 P1-01): requires positive int IDs + valid count dict;
    #    bare list without count fails closed (returns None), valid dict stops immediately when len < limit.
    client = _make_openapi_client()
    client.get_file_list = MagicMock(
        return_value=[
            {"fid": "1001", "fn": "poster.jpg", "fs": 50 * 1024, "fc": "1"},
        ]
    )
    assert client.find_all_junk_files("1000", 0, 10 * 1024 * 1024, limit=1150) is None

    client.get_file_list = MagicMock(
        return_value={
            "count": 2,
            "data": [
                {"fid": "1001", "fn": "poster.jpg", "fs": 50 * 1024, "fc": "1"},
                {"fid": "1002", "fn": "readme.url", "fs": 1024, "fc": "1"},
            ],
        }
    )
    with patch("app.core.open_115.time.sleep") as mock_sleep:
        res = client.find_all_junk_files("1000", 0, 10 * 1024 * 1024, limit=1150)
    assert [f["fid"] for f in res] == ["1001", "1002"]
    assert client.get_file_list.call_count == 1
    mock_sleep.assert_not_called()

    # 2. find_all_junk_files paginates across pages cleanly with strict count & positive integer IDs
    client2 = _make_openapi_client()
    page1 = [{"fid": f"200{i + 1}", "fn": f"a{i}.jpg", "fs": 100, "fc": "1"} for i in range(3)]
    page2 = [
        {"fid": "2004", "fn": "small.nfo", "fs": 200, "fc": "1"},
        {"fid": "2005", "fn": "movie.mp4", "fs": 999999999, "fc": "1"},
    ]
    client2.get_file_list = MagicMock(
        side_effect=[{"count": 5, "data": page1}, {"count": 5, "data": page2}]
    )
    res2 = client2.find_all_junk_files("1000", 0, 1024 * 1024, limit=3)
    assert [f["fid"] for f in res2] == ["2001", "2002", "2003", "2004"]
    assert client2.get_file_list.call_count == 2
    assert client2.get_file_list.call_args_list[1].args[0]["offset"] == 3
    assert client2.get_file_list.call_args_list[1].args[0]["limit"] == 3

    # 3. batch_auto_clean(is_dedicated_folder=True) (R4 P0-02):
    #    MUST fail-closed without positive int expected_dir_cid & non-empty verified_new_file_ids;
    #    with verified inputs, queries strict paginated directory entries ONCE and respects case-insensitive exclude_filenames
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "50m"}}
    client3 = _make_openapi_client()
    client3.get_file_info = MagicMock(return_value={"file_id": "3000"})
    client3.get_file_list = MagicMock(
        return_value={
            "count": 4,
            "data": [
                {"fid": "3001", "fn": "ad.jpg", "fs": 1024, "fc": "1"},
                {"fid": "3002", "fn": "MyBatch.TXT", "fs": 512, "fc": "1"},
                {"fid": "3003", "fn": "sample.nfo", "fs": 2048, "fc": "1"},
                {"fid": "3004", "fn": "video.mp4", "fs": 800 * 1024 * 1024, "fc": "1"},
            ],
        }
    )
    client3._batch_delete_files = MagicMock()

    # Fail-closed without expected_dir_cid / verified_new_file_ids even for dedicated folder
    client3.batch_auto_clean(
        "/dl/MyBatch",
        [f"Sub_{i}" for i in range(10)],
        is_dedicated_folder=True,
        exclude_filenames=["mybatch.txt"],
    )
    client3.get_file_list.assert_not_called()
    client3._batch_delete_files.assert_not_called()

    with patch("app.core.open_115.time.sleep") as mock_sleep3:
        client3.batch_auto_clean(
            "/dl/MyBatch",
            [f"Sub_{i}" for i in range(100)],
            is_dedicated_folder=True,
            exclude_filenames=["mybatch.txt"],
            expected_dir_cid="3000",
            verified_new_file_ids={"3001", "3002", "3003", "3004"},
        )

    client3.get_file_info.assert_called_once_with("/dl/MyBatch")
    assert client3.get_file_list.call_count == 1
    query_params = client3.get_file_list.call_args.args[0]
    assert query_params["cid"] == "3000"
    assert query_params["show_dir"] == 1
    assert query_params["limit"] == 1000
    mock_sleep3.assert_not_called()
    # Excluded MyBatch.TXT (case-insensitive) and big video.mp4; deleted only 3001 & 3003
    client3._batch_delete_files.assert_called_once_with(["3001", "3003"], batch_size=100)

    # 4. Missing clean_policy in bot_config never raises KeyError
    init.bot_config = {}
    client4 = _make_openapi_client()
    client4.get_file_info = MagicMock()
    client4.batch_auto_clean("/dl/MyBatch", ["Sub_1"], is_dedicated_folder=True)
    client4.get_file_info.assert_not_called()


def test_batch_auto_clean_safe_scoped_mode_for_shared_directory():
    init.bot_config = {"clean_policy": {"switch": "on", "less_than": "10M"}}
    client = _make_openapi_client()
    client.get_file_info = MagicMock(return_value={"file_id": "4000"})
    client.find_all_junk_files = MagicMock()
    client._batch_delete_files = MagicMock()

    def _fake_list(params):
        if params["cid"] == "4000":
            return {
                "count": 3,
                "data": [
                    {"fid": "4100", "fn": "TargetMovie", "fc": "0"},
                    {"fid": "4200", "fn": "OtherUserFolder", "fc": "0"},
                    {"fid": "4001", "fn": "shared_readme.txt", "fc": "1", "fs": 100},
                ],
            }
        if params["cid"] == "4100":
            return {
                "count": 2,
                "data": [
                    {"fid": "4101", "fn": "promo.jpg", "fc": "1", "fs": 2048},
                    {"fid": "4102", "fn": "movie.mkv", "fc": "1", "fs": 500 * 1024 * 1024},
                ],
            }
        raise AssertionError(f"Should never inspect cid={params['cid']}")

    client.get_file_list = MagicMock(side_effect=_fake_list)

    # Without expected_dir_cid or verified_new_file_ids (or with empty set), shared directory cleanup MUST be skipped safely
    client.batch_auto_clean("/dl/SharedMovies", ["TargetMovie"], is_dedicated_folder=False)
    client.batch_auto_clean(
        "/dl/SharedMovies",
        ["TargetMovie"],
        is_dedicated_folder=False,
        expected_dir_cid="4000",
        verified_new_file_ids=set(),
    )
    client.find_all_junk_files.assert_not_called()
    client.get_file_list.assert_not_called()
    client._batch_delete_files.assert_not_called()

    # With verified_new_file_ids + expected_dir_cid (R4 P0-02), cleans ONLY verified new TargetMovie directory
    client.batch_auto_clean(
        "/dl/SharedMovies",
        ["TargetMovie"],
        is_dedicated_folder=False,
        expected_dir_cid="4000",
        expected_parent_cid="4000",
        verified_new_file_ids={"4100"},
    )

    # MUST NOT call find_all_junk_files on shared parent directory!
    client.find_all_junk_files.assert_not_called()
    assert client.get_file_list.call_count == 2
    # Only deletes junk inside verified new TargetMovie, never OtherUserFolder or shared_readme.txt
    client._batch_delete_files.assert_called_once_with(["4101"], batch_size=100)


def test_clear_cloud_task_0_and_concurrent_download_safety():
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}

    links = [{"link": f"magnet:?xt=urn:btih:{i:040x}"} for i in range(1, 11)]
    cloud_tasks = [
        {"url": item["link"], "name": f"Vid_{i}.mp4", "status": 2, "percentDone": 100, "info_hash": f"{i:040x}", "wp_path_id": "5001"}
        for i, item in enumerate(links, 1)
    ]

    # Case A: All-completed 10-link batch with NO other active download task ->
    # NEVER calls global clear_cloud_task(0); cleans ONLY this batch's newly created tasks by info_hash
    # with delete_source_file=False (preserving source files and any unrelated cloud tasks)!
    task_tracker.clear_tasks()
    task_tracker.register_task("dl_self", task_type="download", title="self", total=10)
    task_tracker.register_task("up_other", task_type="upload", title="upload", total=1)
    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (True, True, "5001")
    fake_115.get_file_info.return_value = {"file_id": "5001"}
    fake_115.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "5001",
        "results": [
            {"url": x["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "5001"}
            for x in links
        ],
    }
    fake_115.get_offline_tasks_for_links.side_effect = [[], cloud_tasks]
    fake_115.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115

    try:
        with patch("app.handlers.download_handler.time.sleep"), \
             patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_bulk"), \
             patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
             patch("app.core.batch_task_manager.save_batch_task_items"), \
             patch("app.core.batch_task_manager.update_task_item_status"), \
             patch("app.core.batch_task_manager.update_task_group_counts"), \
             patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
             patch("app.utils.message_queue.add_task_to_queue"):
            _download_tasks_batch_impl(
                links, "/dl", 100, custom_folder_name="Bulk10", tracker_id="dl_self", origin_message_id=201
            )

        fake_115.clear_cloud_task.assert_not_called()
        del_calls_a = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115.del_faild_offline_task.call_args_list}
        assert del_calls_a == {f"{i:040x}": False for i in range(1, 11)}

        # Case B: Another active download task IS running concurrently + link[0] reused a pre-existing cloud task ->
        # MUST NOT call clear_cloud_task(0); MUST protect pre-existing ih_1; cleans ONLY newly created ih_2..ih_10!
        task_tracker.register_task("dl_concurrent", task_type="download", title="other", total=5)
        fake_115.reset_mock()
        fake_115.create_dir_for_file_with_status.return_value = (True, True, "5002")
        fake_115.get_file_info.return_value = {"file_id": "5002"}
        fake_115.offline_download_specify_path_batch_with_detail.return_value = {
            "ok": True,
            "wp_path_id": "5002",
            "preexisting_urls": [links[0]["link"]],
            "results": [
                {"url": links[0]["link"], "status": "reused_done", "owned_by_current_submit": False, "wp_path_id": "5002"},
                *[
                    {"url": x["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "5002"}
                    for x in links[1:]
                ],
            ],
        }
        fake_115.get_offline_tasks_for_links.side_effect = [
            [],
            [{**t, "wp_path_id": "5002"} for t in cloud_tasks],
        ]

        with patch("app.handlers.download_handler.time.sleep"), \
             patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_conc"), \
             patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
             patch("app.core.batch_task_manager.save_batch_task_items"), \
             patch("app.core.batch_task_manager.update_task_item_status"), \
             patch("app.core.batch_task_manager.update_task_group_counts"), \
             patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
             patch("app.utils.message_queue.add_task_to_queue"):
            _download_tasks_batch_impl(
                links, "/dl", 100, custom_folder_name="Conc10", tracker_id="dl_self", origin_message_id=202
            )

        fake_115.clear_cloud_task.assert_not_called()
        del_calls_b = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115.del_faild_offline_task.call_args_list}
        assert f"{1:040x}" not in del_calls_b
        assert del_calls_b == {f"{i:040x}": False for i in range(2, 11)}

        # Case C: Mixed batch (8 success + 2 failed, all_completed=True)
        # -> NEVER calls global clear_cloud_task(0); cleans all 10 terminal tasks of this batch by info_hash
        #    with delete_source_file=False (safe default)
        task_tracker.clear_tasks()
        task_tracker.register_task("dl_mixed", task_type="download", title="mixed", total=10)
        mixed_cloud = [{**t, "wp_path_id": "5003"} for t in cloud_tasks[:8]] + [
            {"url": links[8]["link"], "name": "Bad9", "status": -1, "percentDone": 0, "info_hash": f"{9:040x}", "wp_path_id": "5003"},
            {"url": links[9]["link"], "name": "Bad10", "status": -1, "percentDone": 0, "info_hash": f"{10:040x}", "wp_path_id": "5003"},
        ]
        fake_115.reset_mock()
        fake_115.create_dir_for_file_with_status.return_value = (True, True, "5003")
        fake_115.get_file_info.return_value = {"file_id": "5003"}
        fake_115.offline_download_specify_path_batch_with_detail.return_value = {
            "ok": True,
            "wp_path_id": "5003",
            "preexisting_urls": [],
            "results": [
                {"url": x["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "5003"}
                for x in links
            ],
        }
        fake_115.get_offline_tasks_for_links.side_effect = [[], mixed_cloud]
        fake_115.clear_cloud_task.return_value = True

        with patch("app.handlers.download_handler.time.sleep"), \
             patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_mixed"), \
             patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
             patch("app.core.batch_task_manager.save_batch_task_items"), \
             patch("app.core.batch_task_manager.update_task_item_status"), \
             patch("app.core.batch_task_manager.update_task_group_counts"), \
             patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
             patch("app.utils.message_queue.add_task_to_queue"):
            _download_tasks_batch_impl(
                links, "/dl", 100, custom_folder_name="Mixed10", tracker_id="dl_mixed", origin_message_id=203
            )

        fake_115.clear_cloud_task.assert_not_called()
        del_calls = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115.del_faild_offline_task.call_args_list}
        assert del_calls == {f"{i:040x}": False for i in range(1, 11)}

        # Case D: Single-link success -> deletes only that 1 record with delete_source_file=False (does NOT call clear_cloud_task)
        task_tracker.clear_tasks()
        fake_115.reset_mock()
        fake_115.offline_download_specify_path_batch_with_detail.return_value = {
            "ok": True,
            "wp_path_id": "5004",
            "results": [
                {"url": links[0]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "5004"}
            ],
        }
        fake_115.get_file_info.return_value = {"file_id": "5004"}
        fake_115.get_file_list.return_value = []
        fake_115.get_offline_tasks_for_links.side_effect = [[], [{**cloud_tasks[0], "wp_path_id": "5004"}]]

        with patch("app.handlers.download_handler.time.sleep"), \
             patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_one"), \
             patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
             patch("app.core.batch_task_manager.save_batch_task_items"), \
             patch("app.core.batch_task_manager.update_task_item_status"), \
             patch("app.core.batch_task_manager.update_task_group_counts"), \
             patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True) as mock_txt, \
             patch("app.utils.message_queue.add_task_to_queue"):
            _download_tasks_batch_impl(
                links[:1], "/dl", 100, custom_folder_name="", tracker_id="dl_one", origin_message_id=204
            )

        fake_115.clear_cloud_task.assert_not_called()
        fake_115.del_faild_offline_task.assert_called_once_with(f"{1:040x}", delete_source_file=False)
        mock_txt.assert_not_called()
    finally:
        task_tracker.clear_tasks()


def test_notification_before_postprocessing_and_txt_after_clean():
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}

    events = []
    links = [
        {"link": "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"link": "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
    ]
    cloud_tasks = [
        {"url": links[0]["link"], "name": "A", "status": 2, "percentDone": 100, "info_hash": "a" * 40, "file_id": "6101", "wp_path_id": "6001"},
        {"url": links[1]["link"], "name": "B", "status": 2, "percentDone": 100, "info_hash": "b" * 40, "file_id": "6102", "wp_path_id": "6001"},
    ]

    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (True, True, "6001")
    fake_115.get_file_info.return_value = {"file_id": "6001"}
    fake_115.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "6001",
        "results": [
            {"url": links[0]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "6001"},
            {"url": links[1]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "6001"},
        ],
    }
    fake_115.get_offline_tasks_for_links.side_effect = [[], cloud_tasks]
    fake_115.batch_auto_clean.side_effect = lambda *a, **kw: events.append(
        ("batch_auto_clean", kw.get("is_dedicated_folder"), kw.get("expected_dir_cid"))
    )
    fake_115.del_faild_offline_task.side_effect = lambda ih, **kw: (
        events.append(("del_cloud_task", ih, kw.get("delete_source_file"))) or True
    )
    fake_115.clear_cloud_task.side_effect = lambda flag: (events.append(("clear_cloud_task", flag)) or True)
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.handlers.download_handler.notice_emby_scan_library", side_effect=lambda: events.append(("emby", None))), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_order"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts", side_effect=lambda gid: events.append(("update_counts", gid))), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", side_effect=lambda *a, **kw: (events.append(("generate_txt", a[2])) or True)), \
         patch("app.utils.message_queue.add_task_to_queue", side_effect=lambda *a, **kw: events.append(("notify", kw.get("reply_to_message_id")))):
        _download_tasks_batch_impl(
            links, "/dl", 100, custom_folder_name="OrderFolder", tracker_id="dl_order", origin_message_id=301
        )

    names = [e[0] for e in events]
    assert names == [
        "update_counts",
        "notify",
        "batch_auto_clean",
        "del_cloud_task",
        "del_cloud_task",
        "generate_txt",
        "emby",
    ], f"Unexpected execution order: {events}"
    # Verify dedicated folder flag + verified dir_cid, reply_to_message_id, and exact per-hash cleanup (no global clear_cloud_task)
    assert events[1] == ("notify", 301)
    assert events[2] == ("batch_auto_clean", True, "6001")
    assert events[3] == ("del_cloud_task", "a" * 40, False)
    assert events[4] == ("del_cloud_task", "b" * 40, False)
    assert events[5] == ("generate_txt", "OrderFolder")
    fake_115.clear_cloud_task.assert_not_called()


def test_skip_pre_and_post_dir_scans_for_dedicated_folder():
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}

    links = [
        {"link": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"},
        {"link": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"},
    ]
    cloud_tasks = [
        {"url": links[0]["link"], "name": "One.mp4", "status": 2, "percentDone": 100, "info_hash": "1" * 40},
        {"url": links[1]["link"], "name": "Two.mp4", "status": 2, "percentDone": 100, "info_hash": "2" * 40},
    ]

    # Case A: Newly-created dedicated batch folder returning verified dir_cid + all links found in cloud list
    #         with matching wp_path_id & verified file_id ->
    #         0 pre-download scans & 0 get_file_list calls; 1 post-download get_file_info CID re-check (R4 P0-02),
    #         and batch_auto_clean receives expected_dir_cid + verified_new_file_ids!
    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (True, True, "7001")
    fake_115.get_file_info.return_value = {"file_id": "7001"}
    fake_115.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "7001",
        "results": [
            {"url": links[0]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "7001"},
            {"url": links[1]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "7001"},
        ],
    }
    fake_115.get_offline_tasks_for_links.side_effect = [
        [],
        [
            {**cloud_tasks[0], "file_id": "7101", "wp_path_id": "7001"},
            {**cloud_tasks[1], "file_id": "7102", "wp_path_id": "7001"},
        ],
    ]
    fake_115.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_noscan"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links, "/dl", 100, custom_folder_name="FreshBatch", tracker_id="dl_noscan", origin_message_id=401
        )

    fake_115.get_file_info.assert_called_once_with("/dl/FreshBatch")
    fake_115.get_file_list.assert_not_called()
    assert fake_115.batch_auto_clean.call_args.kwargs["is_dedicated_folder"] is True
    assert fake_115.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "7001"
    assert fake_115.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["7101", "7102"]

    # Case B: One link missing from offline_task_status -> post-download directory scan IS executed as fallback!
    fake_115_b = MagicMock()
    fake_115_b.create_dir_for_file_with_status.return_value = (True, True, "7002")
    fake_115_b.offline_download_specify_path_batch.return_value = True
    fake_115_b.get_offline_tasks_for_links.side_effect = [[], [cloud_tasks[0]]]  # link[1] absent from cloud list
    fake_115_b.get_file_info.return_value = {"file_id": "7002"}
    fake_115_b.get_file_list.return_value = [{"fid": "7201", "fn": "FallbackTwo.mp4", "fc": "1", "fs": 1000}]
    fake_115_b.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115_b

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_fallback"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status") as mock_st, \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links, "/dl", 100, custom_folder_name="FallbackBatch", tracker_id="dl_fb", origin_message_id=402
        )

    # Pre-download scan was skipped, post-download scan ran ONCE (1 get_file_info + 1 get_file_list)
    fake_115_b.get_file_info.assert_called_once_with("/dl/FallbackBatch")
    assert fake_115_b.get_file_list.call_count == 1
    statuses = {c.args[0]: (c.args[2], c.args[3]) for c in mock_st.call_args_list}
    assert statuses[links[1]["link"]] == ("success", "FallbackTwo.mp4")

    # Case C1: Shared folder (single link, is_dedicated_folder=False) without verified file_id ->
    #          pre-download scan runs (1 get_file_list call), post-download only re-verifies CID (2nd get_file_info),
    #          and batch_auto_clean is skipped safely because ownership cannot be verified by new file_id!
    fake_115_c = MagicMock()
    fake_115_c.offline_download_specify_path_batch.return_value = True
    fake_115_c.get_offline_tasks_for_links.side_effect = [[], [cloud_tasks[0]]]
    fake_115_c.get_file_info.return_value = {"file_id": "7003"}
    fake_115_c.get_file_list.return_value = [{"fid": "7300", "fn": "existing.mp4", "fc": "1"}]
    init.openapi_115 = fake_115_c

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_shared"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links[:1], "/dl/Shared", 100, custom_folder_name="", tracker_id="dl_sh", origin_message_id=403
        )

    assert fake_115_c.get_file_info.call_count == 2
    assert fake_115_c.get_file_list.call_count == 1
    fake_115_c.batch_auto_clean.assert_not_called()

    # Case C2: Shared folder with cloud task carrying verified new file_id + matching wp_path_id + owned_by_current_submit ->
    #          pre-download scan runs (1 get_file_list), post-download re-verifies CID (2nd get_file_info), and
    #          batch_auto_clean runs with is_dedicated_folder=False + expected_dir_cid + verified_new_file_ids!
    fake_115_c2 = MagicMock()
    fake_115_c2.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "7003",
        "results": [
            {"url": links[0]["link"], "status": "created", "owned_by_current_submit": True, "wp_path_id": "7003"},
        ],
    }
    fake_115_c2.get_offline_tasks_for_links.side_effect = [
        [],
        [{**cloud_tasks[0], "file_id": "7301", "wp_path_id": "7003"}],
    ]
    fake_115_c2.get_file_info.return_value = {"file_id": "7003"}
    fake_115_c2.get_file_list.return_value = [{"fid": "7300", "fn": "existing.mp4", "fc": "1"}]
    init.openapi_115 = fake_115_c2

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_shared_verified"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links[:1], "/dl/Shared", 100, custom_folder_name="", tracker_id="dl_sh2", origin_message_id=404
        )

    assert fake_115_c2.get_file_info.call_count == 2
    assert fake_115_c2.get_file_list.call_count == 1
    assert fake_115_c2.batch_auto_clean.call_args.kwargs["is_dedicated_folder"] is False
    assert fake_115_c2.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "7003"
    assert fake_115_c2.batch_auto_clean.call_args.kwargs["expected_parent_cid"] == "7003"
    assert fake_115_c2.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["7301"]


def test_clear_cloud_task_anti_delete_source_guardrails():
    from app.core.open_115 import (
        CLEAR_TASK_COMPLETED,
        CLEAR_TASK_ALL,
        CLEAR_TASK_FAILED,
        CLEAR_TASK_RUNNING,
        CLEAR_TASK_COMPLETED_WITH_SOURCE,
        CLEAR_TASK_ALL_WITH_SOURCE,
    )

    assert (
        CLEAR_TASK_COMPLETED,
        CLEAR_TASK_ALL,
        CLEAR_TASK_FAILED,
        CLEAR_TASK_RUNNING,
        CLEAR_TASK_COMPLETED_WITH_SOURCE,
        CLEAR_TASK_ALL_WITH_SOURCE,
    ) == (0, 1, 2, 3, 4, 5)

    client = _make_openapi_client()
    client._make_api_request = MagicMock(return_value={"state": True})

    # 1. flag in (3, 4, 5) MUST raise ValueError unconditionally (even with allow_delete_source=True) and NEVER send HTTP
    for dangerous_flag in (3, 4, 5):
        for allow_opt in (False, True):
            raised = False
            try:
                if allow_opt:
                    client.clear_cloud_task(dangerous_flag, allow_delete_source=True)
                else:
                    client.clear_cloud_task(dangerous_flag)
            except ValueError as exc:
                raised = True
                assert "安全白名单" in str(exc)
            assert raised, f"Expected ValueError for dangerous flag={dangerous_flag} (allow_delete_source={allow_opt})"
    client._make_api_request.assert_not_called()

    # 2. Invalid / non-int / bool flags MUST raise ValueError and NEVER send any HTTP request
    for invalid_flag in (-1, 6, 99, "0", True, False, None):
        raised = False
        try:
            client.clear_cloud_task(invalid_flag)
        except ValueError:
            raised = True
        assert raised, f"Expected ValueError for invalid flag={invalid_flag!r}"
    client._make_api_request.assert_not_called()

    # 3. flag=0 sends {"flag": 0} (clear completed records ONLY, preserving source files)
    assert client.clear_cloud_task(0) is True
    client._make_api_request.assert_called_once_with(
        "POST",
        "https://proapi.115.com/open/offline/clear_task",
        data={"flag": 0},
    )

    # 4. Default no-arg clear_cloud_task() remains flag=1 (all records, preserving source files), and flag=2 (failed) is allowed
    client._make_api_request.reset_mock()
    assert client.clear_cloud_task() is True
    client._make_api_request.assert_called_once_with(
        "POST",
        "https://proapi.115.com/open/offline/clear_task",
        data={"flag": 1},
    )

    client._make_api_request.reset_mock()
    assert client.clear_cloud_task(2) is True
    client._make_api_request.assert_called_once_with(
        "POST",
        "https://proapi.115.com/open/offline/clear_task",
        data={"flag": 2},
    )

    # 5. Even explicit allow_delete_source=True MUST still reject flag in (3, 4, 5) under strict whitelist {0, 1, 2}
    client._make_api_request.reset_mock()
    for blocked_flag in (3, 4, 5):
        raised = False
        try:
            client.clear_cloud_task(blocked_flag, allow_delete_source=True)
        except ValueError:
            raised = True
        assert raised, f"Expected ValueError for flag={blocked_flag} even with allow_delete_source=True"
    client._make_api_request.assert_not_called()

    # 6. clear_failed_task (R4-P0-01): requires explicit owned_by_current_submit=True + matching wp_path_id,
    #    and ALWAYS forces delete_source_file=False (NEVER delete source files in automatic paths!)
    client2 = _make_openapi_client()
    done_url = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    fail_url = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    done_ih = "a" * 40
    fail_ih = "b" * 40
    client2.get_offline_tasks = MagicMock(
        return_value=[
            {"url": done_url, "info_hash": done_ih, "status": 2, "percentDone": 100, "wp_path_id": "8001"},
            {"url": fail_url, "info_hash": fail_ih, "status": -1, "percentDone": 0, "wp_path_id": "8001"},
        ]
    )
    client2.del_faild_offline_task = MagicMock(return_value=True)
    # Fail-closed without explicit ownership or with cross-dir wp_path_id
    client2.clear_failed_task(done_url)
    client2.clear_failed_task(done_url, expected_wp_path_id="9999", owned_by_current_submit=True)
    client2.del_faild_offline_task.assert_not_called()

    client2.clear_failed_task(done_url, expected_wp_path_id="8001", owned_by_current_submit=True)
    client2.del_faild_offline_task.assert_called_once_with(done_ih, delete_source_file=False)
    client2.del_faild_offline_task.reset_mock()
    client2.clear_failed_task(fail_url, expected_wp_path_id="8001", owned_by_current_submit=True)
    client2.del_faild_offline_task.assert_called_once_with(fail_ih, delete_source_file=False)

    # 7. download_handler individual cleanup guardrail: if a link originally marked failed
    #    refreshes as completed (status==2) right before deletion,
    #    MUST force delete_source_file=False so source files are NEVER deleted!
    task_tracker.clear_tasks()
    init.logger = _DummyLogger()
    init.bot_config = {"create_strm": False, "emby_server": "", "api_key": ""}

    link_ok = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
    link_late_done = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
    link_real_fail = "magnet:?xt=urn:btih:3333333333333333333333333333333333333333"
    links = [{"link": link_ok}, {"link": link_late_done}, {"link": link_real_fail}]

    poll_calls = {"n": 0}

    ih_ok = "1" * 40
    ih_late_done = "2" * 40
    ih_fail = "3" * 40

    def _fake_get_offline_tasks_for_links(target_links, **kwargs):
        poll_calls["n"] += 1
        # During batch polling (multiple target links, incl. 2-round grace window):
        # link_ok is done, link_real_fail failed, link_late_done stays missing
        if len(target_links) > 1:
            return [
                {"url": link_ok, "name": "Ok.mp4", "status": 2, "percentDone": 100, "info_hash": ih_ok, "wp_path_id": "8002"},
                {"url": link_real_fail, "name": "RealFail.mp4", "status": -1, "percentDone": 0, "info_hash": ih_fail, "wp_path_id": "8002"},
            ]
        # During cleanup single-link refresh for missing link_late_done: it finished in the meantime!
        return [
            {"url": link_late_done, "name": "LateDone.mp4", "status": 2, "percentDone": 100, "info_hash": ih_late_done, "wp_path_id": "8002"},
        ]

    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (True, True, "8002")
    fake_115.offline_download_specify_path_batch_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "8002",
        "results": [
            {
                "url": x["link"],
                "status": "created",
                "owned_by_current_submit": True,
                "wp_path_id": "8002",
                "info_hash": ih,
            }
            for x, ih in zip(links, (ih_ok, ih_late_done, ih_fail))
        ],
    }
    fake_115.get_offline_tasks_for_links.side_effect = _fake_get_offline_tasks_for_links
    fake_115.get_file_info.return_value = {"file_id": "8002"}
    fake_115.get_file_list.return_value = []
    fake_115.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115

    # Simulate timeout / no-progress early exit on link_late_done by making poll loop finish after 1st check
    # (link_late_done missing in cloud -> wait_count hits max_wait_without_progress or timeout).
    fake_time = [0.0]

    def _advancing_time():
        val = fake_time[0]
        fake_time[0] += 700.0  # exceed no-progress timeout after first poll
        return val

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.handlers.download_handler.time.time", side_effect=_advancing_time), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_race"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        _download_tasks_batch_impl(
            links, "/dl", 100, custom_folder_name="RaceFolder", tracker_id="dl_race", origin_message_id=501
        )

    del_calls = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115.del_faild_offline_task.call_args_list}
    assert del_calls.get(ih_late_done) is False, f"Completed task source file MUST be preserved! calls={del_calls}"
    assert del_calls.get(ih_fail) is False, f"Batch post-processing cleanup must default to delete_source_file=False! calls={del_calls}"
    task_tracker.clear_tasks()


if __name__ == "__main__":
    test_skip_batch_process_downloads_when_create_strm_disabled()
    test_find_all_junk_files_pagination_and_fast_dedicated_batch_auto_clean()
    test_batch_auto_clean_safe_scoped_mode_for_shared_directory()
    test_clear_cloud_task_0_and_concurrent_download_safety()
    test_notification_before_postprocessing_and_txt_after_clean()
    test_skip_pre_and_post_dir_scans_for_dedicated_folder()
    test_clear_cloud_task_anti_delete_source_guardrails()
    print("All batch API optimization tests passed!")
