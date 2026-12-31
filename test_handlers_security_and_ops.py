# -*- coding: utf-8 -*-
"""Comprehensive security, concurrency, reliability, dead-code removal, and container-ops regression tests."""

import asyncio
import hashlib
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter
from telegram.ext import Application, CallbackQueryHandler, ConversationHandler, MessageHandler

from app.core.open_115 import RateLimitAPIError
from app.handlers import (
    auth_handler,
    av_download_handler,
    download_batch,
    download_confirm,
    download_handler,
    download_helpers,
    download_single,
    menu_callbacks,
    menu_handler,
    menu_state,
    menu_views,
    offline_task_handler,
    sync_handler,
    video_handler,
)
from app.utils import message_queue as mq
from app.utils import task_tracker
from app.utils.archive_link_parser import ArchiveParseResult
from app.utils.tg_ui import (
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    clip_html_text_to_budget,
    has_balanced_blockquotes,
)


class _RecordingLogger:
    def __init__(self):
        self.records = []

    def debug(self, msg, **kw):
        self.records.append(("debug", str(msg)))

    def info(self, msg, **kw):
        self.records.append(("info", str(msg)))

    def warn(self, msg, **kw):
        self.records.append(("warn", str(msg)))

    def warning(self, msg, **kw):
        self.records.append(("warning", str(msg)))

    def error(self, msg, **kw):
        self.records.append(("error", str(msg)))


# =====================================================================
# P0-01: video_handler TempDir isolation, filename sanitize, streaming SHA1
# =====================================================================

def test_p0_01_video_handler_tempdir_isolation_and_streaming_sha1():
    init.logger = _RecordingLogger()
    with tempfile.TemporaryDirectory() as fake_temp:
        old_temp = init.TEMP
        init.TEMP = fake_temp
        try:
            log_file = os.path.join(fake_temp, "115bot.log")
            other_dir = os.path.join(fake_temp, "concurrent_archive_dir")
            os.makedirs(other_dir, exist_ok=True)
            other_file = os.path.join(other_dir, "keep.txt")
            with open(log_file, "w", encoding="utf-8") as f:
                f.write("important log")
            with open(other_file, "w", encoding="utf-8") as f:
                f.write("concurrent payload")

            big_blob = b"0123456789abcdef" * 80000  # ~1.28MB
            big_path = os.path.join(fake_temp, "big.bin")
            with open(big_path, "wb") as f:
                f.write(big_blob)
            assert video_handler.file_sha1(big_path) == hashlib.sha1(big_blob).hexdigest()

            assert video_handler._sanitize_video_filename("../../etc/passwd:bad*.mp4") == "passwd_bad_.mp4"

            init.bot_config = {
                "allowed_user": [42],
                "bot_name": "demo_bot",
                "category_folder": [
                    {
                        "name": "movies",
                        "display_name": "超长中文分类名称测试",
                        "path_map": [{"name": "超长中文子目录路径测试名称", "path": "/影视/电影/超长中文目录路径/子目录"}],
                    }
                ],
            }

            class _FakeTgUserClient:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

                async def get_messages(self, bot_name, limit=5):
                    return [MagicMock(id=55, chat_id=100, media=True, video=True, document=None, file_unique_id="uniq_vid_55")]

                async def download_media(self, msg, file=None):
                    assert os.path.dirname(file).startswith(os.path.join(fake_temp, "tg_video_"))
                    with open(file, "wb") as fp:
                        fp.write(b"\x00\x00\x00\x18\x66\x74\x79\x70" + b"payload")
                    return file

            init.tg_user_client = _FakeTgUserClient()
            fake_115 = MagicMock()
            fake_115.upload_file.return_value = (True, True)
            init.openapi_115 = fake_115

            bot = MagicMock()
            bot.send_message = AsyncMock()
            bot.set_message_reaction = AsyncMock(return_value=True)
            q = MagicMock(data="video:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
            upd = MagicMock(
                callback_query=q,
                effective_user=MagicMock(id=42),
                effective_chat=MagicMock(id=100),
            )
            ctx = MagicMock(
                bot=bot,
                user_data={
                    "video": {
                        "file_name": "../../evil.webm",
                        "chat_id": 100,
                        "message_id": 55,
                        "media_kind": "video",
                        "file_unique_id": "uniq_vid_55",
                    }
                },
            )

            asyncio.run(video_handler.select_sub_category_video(upd, ctx))

            fake_115.upload_file.assert_called_once()
            assert fake_115.upload_file.call_args.kwargs["file_name"] == "evil.webm"
            assert fake_115.upload_file.call_args.kwargs["file_path"].endswith("evil.mp4")
            assert os.path.exists(log_file)
            assert os.path.exists(other_file)
            assert not [n for n in os.listdir(fake_temp) if n.startswith("tg_video_")]

            # Verify video:quit branch works cleanly
            q_quit = MagicMock(data="video:quit", answer=AsyncMock(), edit_message_text=AsyncMock())
            res_quit = asyncio.run(
                video_handler.select_main_category_video(
                    MagicMock(callback_query=q_quit, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
                    ctx,
                )
            )
            assert res_quit == ConversationHandler.END
            assert "退出" in q_quit.edit_message_text.await_args.kwargs["text"]
        finally:
            init.TEMP = old_temp


# =====================================================================
# P0-02 & P1-14: No unpatterned CallbackQueryHandler; prefixed short callbacks
# =====================================================================

def test_p0_02_no_unpatterned_callback_handlers_and_short_prefixed_callbacks():
    init.logger = _RecordingLogger()
    long_chinese_path = "/超长中文根目录路径/电影电视剧纪录片合集分类目录/欧美日韩高清原盘资源保存路径/子分类"
    init.bot_config = {
        "allowed_user": [42],
        "category_folder": [
            {
                "name": "超长中文分类标识_" + "甲" * 20,
                "display_name": "超长中文展示名称",
                "path_map": [{"name": "超长中文目录", "path": long_chinese_path}],
            }
        ],
    }

    app = Application.builder().token("123456:TESTTOKEN").build()
    menu_handler.register_menu_handlers(app)
    auth_handler.register_auth_handlers(app)
    download_handler.register_download_handlers(app)
    av_download_handler.register_av_download_handlers(app)
    offline_task_handler.register_offline_task_handlers(app)
    sync_handler.register_sync_handlers(app)
    video_handler.register_video_handlers(app)
    menu_handler.register_fallback_handlers(app)

    for group_handlers in app.handlers.values():
        for h in group_handlers:
            if isinstance(h, CallbackQueryHandler):
                assert h.pattern is not None, f"Unpatterned top-level CallbackQueryHandler: {h.callback}"
            elif isinstance(h, ConversationHandler):
                for state, state_handlers in h.states.items():
                    for sh in state_handlers:
                        if isinstance(sh, CallbackQueryHandler):
                            assert sh.pattern is not None, f"Unpatterned ConversationHandler state {state}: {sh.callback}"

    for prefix, markup in (
        ("video:", video_handler._build_video_main_keyboard()),
        ("video:", video_handler._build_video_sub_keyboard(0, init.bot_config["category_folder"][0]["path_map"])),
        ("sync:", sync_handler._build_sync_main_keyboard()),
        ("sync:", sync_handler._build_sync_sub_keyboard(0, init.bot_config["category_folder"][0]["path_map"])),
        ("av:", av_download_handler._build_av_main_keyboard()),
        ("av:", av_download_handler._build_av_sub_keyboard(0, init.bot_config["category_folder"][0]["path_map"])),
    ):
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.callback_data.startswith(prefix), f"Expected prefix {prefix} in {btn.callback_data}"
                assert len(btn.callback_data.encode("utf-8")) <= 64


# =====================================================================
# P0-03: menu_handler cloud_cache bounded & cross-page delete prevention
# =====================================================================

def test_p0_03_cloud_cache_bounded_and_hash_bound_deletion():
    init.logger = _RecordingLogger()
    init.bot_config = {"allowed_user": [42]}
    menu_handler.reset_panel_states()

    fake_115 = MagicMock()
    init.openapi_115 = fake_115
    for page in range(1, 7):
        fake_115.get_offline_tasks_by_page.return_value = {
            "count": 60,
            "page_count": 6,
            "tasks": [
                {
                    "info_hash": f"{page:02d}{idx:02d}" + "a" * 36,
                    "name": f"P{page}_Movie_{idx}.mkv",
                    "status": 2,
                    "percentDone": 100,
                    "url": f"magnet:?xt=urn:btih:{page:02d}{idx:02d}" + "a" * 36,
                }
                for idx in range(1, 11)
            ],
        }
        _, markup = menu_handler.build_cloud_tasks_view(chat_id=100, page=page)
        for row in markup.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode("utf-8")) <= 64

    state = menu_handler.get_chat_panel_state(100)
    assert len(state["cloud_cache"]) == menu_handler.CLOUD_CACHE_MAX_ENTRIES == 50

    p6_hash = "0601" + "a" * 36
    p6_prefix = p6_hash[:16]
    item_text, item_markup = menu_handler.build_cloud_item_view(100, 6, "1", p6_prefix)
    assert p6_hash in item_text
    del_cbs = [btn.callback_data for row in item_markup.inline_keyboard for btn in row]
    del_keep_cb = next((cb for cb in del_cbs if cb.startswith(f"panel:cloud_del:6:1:{p6_prefix}:0:")), None)
    del_src_cb = next((cb for cb in del_cbs if cb.startswith(f"panel:cloud_del:6:1:{p6_prefix}:1:")), None)
    assert del_keep_cb is not None and del_src_cb is not None
    for cb in del_cbs:
        assert len(cb.encode("utf-8")) <= 64

    bot = MagicMock(set_message_reaction=AsyncMock(return_value=True))
    q_wrong_page = MagicMock(
        data=f"panel:cloud_del:5:1:{p6_prefix}:1",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=100, message_id=500, text="cloud"),
    )
    fake_115.del_faild_offline_task.reset_mock()
    asyncio.run(
        menu_handler.handle_panel_callback(
            MagicMock(callback_query=q_wrong_page, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=bot),
        )
    )
    fake_115.del_faild_offline_task.assert_not_called()

    fake_115.del_faild_offline_task.return_value = True
    q_ok = MagicMock(
        data=del_keep_cb,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=100, message_id=500, text="cloud"),
    )
    asyncio.run(
        menu_handler.handle_panel_callback(
            MagicMock(callback_query=q_ok, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=bot),
        )
    )
    fake_115.del_faild_offline_task.assert_called_once()
    assert fake_115.del_faild_offline_task.call_args.args[:2] == (p6_hash, False)


# =====================================================================
# P0-04 / P0-05 / P1-12: is_dedicated_folder, failed_task_links=False,
# RateLimitAPIError abort in post-processing
# =====================================================================

def test_p0_04_05_p1_12_dedicated_folder_safe_cleanup_and_ratelimit_abort():
    init.logger = _RecordingLogger()
    init.bot_config = {"create_strm": False}
    task_tracker.clear_tasks()

    links = [
        {"link": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"},
        {"link": "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"},
    ]
    cloud_tasks = [
        {"url": links[0]["link"], "name": "Good.mp4", "status": 2, "percentDone": 100, "info_hash": "1" * 40, "wp_path_id": "8001"},
        {"url": links[1]["link"], "name": "Bad.mp4", "status": -1, "percentDone": 0, "info_hash": "2" * 40, "wp_path_id": "8001"},
    ]

    def _owned_submit_detail(urls, *, wp_path_id):
        return {
            "ok": True,
            "wp_path_id": wp_path_id,
            "results": [
                {"url": u, "status": "created", "owned_by_current_submit": True}
                for u in urls
            ],
        }

    # 1a. Existing directory WITHOUT verified new file_id on cloud task -> safely skips batch_auto_clean,
    #     and cleans owned terminal tasks by info_hash (delete_source_file=False)
    fake_115 = MagicMock()
    fake_115.create_dir_for_file_with_status.return_value = (True, False, "8001")
    fake_115.offline_download_specify_path_batch_with_detail.side_effect = lambda urls, _p: _owned_submit_detail(urls, wp_path_id="8001")
    fake_115.get_file_info.return_value = {"file_id": "8001"}
    fake_115.get_file_list.return_value = [{"fid": "8100", "fn": "ExistingOld.mp4", "fc": "1"}]
    fake_115.get_offline_tasks_for_links.side_effect = [[], cloud_tasks]
    fake_115.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_exist"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_handler._download_tasks_batch_impl(
            links, "/dl", 42, custom_folder_name="ExistingDir", tracker_id="dl_ex", origin_message_id=10
        )

    fake_115.batch_auto_clean.assert_not_called()
    del_calls = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115.del_faild_offline_task.call_args_list}
    assert del_calls == {"2" * 40: False, "1" * 40: False}

    # 1b. Existing directory WITH verified new file_id + consistent wp_path_id & owned_by_current_submit=True ->
    #     calls batch_auto_clean with is_dedicated_folder=False, expected_dir_cid & verified_new_file_ids
    cloud_tasks_verified = [
        {**cloud_tasks[0], "file_id": "8101", "wp_path_id": "8001"},
        {**cloud_tasks[1], "wp_path_id": "8001"},
    ]
    fake_115_v = MagicMock()
    fake_115_v.create_dir_for_file_with_status.return_value = (True, False, "8001")
    fake_115_v.offline_download_specify_path_batch_with_detail.side_effect = lambda urls, _p: _owned_submit_detail(urls, wp_path_id="8001")
    fake_115_v.get_file_info.return_value = {"file_id": "8001"}
    fake_115_v.get_file_list.return_value = [{"fid": "8100", "fn": "ExistingOld.mp4", "fc": "1"}]
    fake_115_v.get_offline_tasks_for_links.side_effect = [[], cloud_tasks_verified]
    fake_115_v.clear_cloud_task.return_value = True
    init.openapi_115 = fake_115_v

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_exist_v"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_handler._download_tasks_batch_impl(
            links, "/dl", 42, custom_folder_name="ExistingDir", tracker_id="dl_ex_v", origin_message_id=10
        )

    assert fake_115_v.batch_auto_clean.call_args.kwargs["is_dedicated_folder"] is False
    assert fake_115_v.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "8001"
    assert fake_115_v.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["8101"]
    del_calls_v = {c.args[0]: c.kwargs["delete_source_file"] for c in fake_115_v.del_faild_offline_task.call_args_list}
    assert del_calls_v == {"2" * 40: False, "1" * 40: False}

    # 1c. Newly created dedicated directory with verified dir_cid + owned new file_id:
    #     RateLimitAPIError inside batch_auto_clean MUST immediately abort remaining post-processing!
    cloud_tasks_rl = [
        {**cloud_tasks[0], "file_id": "8201", "wp_path_id": "8002"},
        {**cloud_tasks[1], "wp_path_id": "8002"},
    ]
    fake_115_rl = MagicMock()
    fake_115_rl.create_dir_for_file_with_status.return_value = (True, True, "8002")
    fake_115_rl.offline_download_specify_path_batch_with_detail.side_effect = lambda urls, _p: _owned_submit_detail(urls, wp_path_id="8002")
    fake_115_rl.get_file_info.return_value = {"file_id": "8002"}
    fake_115_rl.get_offline_tasks_for_links.side_effect = [[], cloud_tasks_rl]
    fake_115_rl.batch_auto_clean.side_effect = RateLimitAPIError("limit", code=770004)
    init.openapi_115 = fake_115_rl

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_rl"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status"), \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file") as mock_txt, \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_handler._download_tasks_batch_impl(
            links, "/dl", 42, custom_folder_name="NewDir", tracker_id="dl_rl", origin_message_id=11
        )

    assert fake_115_rl.batch_auto_clean.call_args.kwargs["is_dedicated_folder"] is True
    assert fake_115_rl.batch_auto_clean.call_args.kwargs["expected_dir_cid"] == "8002"
    assert fake_115_rl.batch_auto_clean.call_args.kwargs["verified_new_file_ids"] == ["8201"]
    fake_115_rl.clear_cloud_task.assert_not_called()
    fake_115_rl.del_faild_offline_task.assert_not_called()
    mock_txt.assert_not_called()


# =====================================================================
# P0-07: Authorization checks + confirm_id ownership enforcement
# =====================================================================

def test_p0_07_authorization_and_confirm_ownership():
    init.logger = _RecordingLogger()
    init.bot_config = {"allowed_user": [42, 43]}
    init.pending_tasks = {
        "t1": {"user_id": 42, "resource_name": "A", "link": "m", "selected_path": "/dl", "final_path": "/dl/A", "add2retry": False}
    }

    unauth_user = MagicMock(id=999)
    ctx = MagicMock(bot=MagicMock(send_message=AsyncMock()), user_data={"rename_data": {"resource_name": "X"}})

    msg = MagicMock(message_id=1, text="NewName", reply_text=AsyncMock())
    asyncio.run(download_handler.reset_save_path_command(MagicMock(effective_user=unauth_user, effective_chat=MagicMock(id=999), message=msg), ctx))
    assert "无权" in msg.reply_text.await_args.args[0]

    for fn, cb_data in (
        (download_handler.handle_retry_callback, "retry_t1"),
        (download_handler.handle_download_failure, "cancel_download"),
        (download_handler.handle_manual_rename_callback, "rename_t1"),
        (offline_task_handler.handle_clear_retry_list, "clear_all"),
    ):
        q = MagicMock(data=cb_data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(chat_id=999))
        asyncio.run(fn(MagicMock(callback_query=q, effective_user=unauth_user, effective_chat=MagicMock(id=999)), ctx))
        q.answer.assert_awaited_once()
        assert q.answer.await_args.kwargs.get("show_alert") is True
        q.edit_message_text.assert_not_awaited()

    ctx.bot.send_message.reset_mock()
    asyncio.run(download_handler.handle_manual_rename(MagicMock(message=msg, effective_user=unauth_user, effective_chat=MagicMock(id=999)), ctx))
    ctx.bot.send_message.assert_not_awaited()

    init.pending_file_confirmations = {}
    cid = download_handler._register_pending_submission(
        user_id=42,
        chat_id=100,
        links=[{"link": "magnet:?xt=urn:btih:" + "a" * 40}],
        custom_folder_name="Own",
        reaction_targets=[],
    )
    q_other = MagicMock(
        data=f"fconfirm:go:{cid}",
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=100, message_id=77, text=None),
    )
    with patch("app.handlers.download_handler.download_executor.submit") as mock_sub:
        asyncio.run(
            download_handler.handle_file_confirm_callback(
                MagicMock(callback_query=q_other, effective_user=MagicMock(id=43)),
                ctx,
            )
        )
        mock_sub.assert_not_called()
    assert q_other.answer.await_args.kwargs.get("show_alert") is True
    assert "其他用户" in q_other.answer.await_args.args[0]
    assert cid in init.pending_file_confirmations


# =====================================================================
# P0-08: sync_handler pre-fetch safety, traversal guard & atomic swap
# =====================================================================

def test_p0_08_sync_handler_safe_fetch_traversal_and_atomic_swap():
    init.logger = _RecordingLogger()
    with tempfile.TemporaryDirectory() as base_dir:
        strm_root = Path(base_dir) / "strm"
        mount_root = Path(base_dir) / "mount"
        existing_dir = strm_root / "Movies" / "Foreign"
        existing_dir.mkdir(parents=True)
        old_strm = existing_dir / "keep_existing.strm"
        old_strm.write_text("/mount/Movies/Foreign/keep_existing.mp4", encoding="utf-8")

        init.bot_config = {
            "allowed_user": [42],
            "mount_root": str(mount_root),
            "strm_root": str(strm_root),
            "category_folder": [
                {
                    "name": "movies",
                    "display_name": "电影",
                    "path_map": [
                        {"name": "外语", "path": "/Movies/Foreign"},
                        {"name": "非法根目录", "path": "/"},
                        {"name": "非法穿越", "path": "/Movies/../../escape"},
                    ],
                }
            ],
        }

        for bad_path in ("/", "/Movies/../../escape", "/NotInWhitelist"):
            try:
                sync_handler._resolve_safe_sync_target(bad_path, strm_root, mount_root)
                raise AssertionError(f"Expected ValueError for {bad_path}")
            except ValueError:
                pass

        init.openapi_115 = None
        q = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        upd = MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100))
        asyncio.run(sync_handler.select_sub_category_sync(upd, MagicMock(user_data={})))
        assert old_strm.exists()

        fake_115 = MagicMock()
        fake_115.get_sync_dir.side_effect = RateLimitAPIError("limit", code=770004)
        init.openapi_115 = fake_115
        q2 = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(sync_handler.select_sub_category_sync(MagicMock(callback_query=q2, effective_user=MagicMock(id=42)), MagicMock(user_data={})))
        assert old_strm.exists()
        assert "本地 strm 未受影响" in q2.edit_message_text.await_args.kwargs["text"]

        keep_nfo = existing_dir / "movie.nfo"
        keep_nfo.write_text("<movie>keep</movie>", encoding="utf-8")

        # 1. Manifest containing an escaping entry (`../../evil_outside.mp4`) MUST abort the ENTIRE swap,
        #    leaving original directory completely intact!
        fake_115.get_sync_dir.side_effect = None
        fake_115.get_sync_dir.return_value = [
            "Sub/GoodMovie.mkv",
            "../../evil_outside.mp4",
        ]
        q3 = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(sync_handler.select_sub_category_sync(MagicMock(callback_query=q3, effective_user=MagicMock(id=42)), MagicMock(user_data={})))
        assert old_strm.exists()
        assert keep_nfo.exists()
        assert not (existing_dir / "Sub" / "GoodMovie.strm").exists()
        assert not (Path(base_dir) / "evil_outside.strm").exists()
        assert "本地 strm 未受影响" in q3.edit_message_text.await_args.kwargs["text"]

        # 2. Clean manifest (`["Sub/GoodMovie.mkv"]`) swaps atomically, replaces old .strm, and preserves non-.strm files!
        fake_115.get_sync_dir.return_value = ["Sub/GoodMovie.mkv"]
        q4 = MagicMock(data="sync:sub:0:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(sync_handler.select_sub_category_sync(MagicMock(callback_query=q4, effective_user=MagicMock(id=42)), MagicMock(user_data={})))
        assert (existing_dir / "Sub" / "GoodMovie.strm").exists()
        assert keep_nfo.exists()
        assert not (Path(base_dir) / "evil_outside.strm").exists()
        assert not old_strm.exists()


# =====================================================================
# P0-12: .dockerignore & /reload redaction + strict preservation
# =====================================================================

def test_p0_12_dockerignore_and_reload_strict_no_secret_logging():
    dockerignore_path = os.path.join(ROOT_DIR, ".dockerignore")
    assert os.path.isfile(dockerignore_path)
    content = Path(dockerignore_path).read_text(encoding="utf-8")
    for expected in (".git", ".venv", "config/", "tmp/", "**/__pycache__", "web-themes/node_modules", "app/web/themes", "test_*.py", "docs/"):
        assert expected in content, f"Missing {expected} in .dockerignore"

    rec_logger = _RecordingLogger()
    init.logger = rec_logger
    secret_tok = "987654:SUPER_SECRET_BOT_TOKEN_DO_NOT_LOG"
    original_cfg = {"allowed_user": [42], "bot_token": secret_tok, "api_key": "emby_secret_xyz"}
    init.bot_config = dict(original_cfg)
    menu_handler.reset_panel_states()

    bot = MagicMock(send_message=AsyncMock(return_value=MagicMock(message_id=10)), set_message_reaction=AsyncMock(return_value=True))
    upd = MagicMock(effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100), message=MagicMock(message_id=1, reply_text=AsyncMock()))

    calls = []

    def _fake_strict_reload(strict=False):
        calls.append(strict)

    with patch.object(init, "load_yaml_config", side_effect=_fake_strict_reload):
        asyncio.run(menu_handler.reload_command(upd, MagicMock(bot=bot)))

    assert calls == [True]
    all_logs = "\n".join(msg for _, msg in rec_logger.records)
    assert secret_tok not in all_logs
    assert "emby_secret_xyz" not in all_logs

    def _fake_bad_reload(strict=False):
        init.bot_config = {}
        raise ValueError("invalid yaml syntax")

    with patch.object(init, "load_yaml_config", side_effect=_fake_bad_reload):
        asyncio.run(menu_handler.reload_command(upd, MagicMock(bot=bot)))

    assert init.bot_config == original_cfg
    assert "重载配置失败" in bot.send_message.await_args.kwargs["text"]


# =====================================================================
# P1-14: Caption <=1024, missing confirm_id no caption overwrite, cat debounce,
# token redaction, short temp files, Emby timeout=15
# =====================================================================

def test_p1_14_tg_hardening_captions_missing_entry_cat_debounce_and_redaction():
    init.logger = _RecordingLogger()
    init.bot_config = {
        "allowed_user": [42],
        "bot_token": "123456:SECRET_DEMO_TOKEN_9999999999",
        "tg_api_hash": "secret_api_hash_abcdef",
        "category_folder": [
            {"name": "m", "display_name": "电影", "path_map": [{"name": "A", "path": "/A"}, {"name": "B", "path": "/B"}]}
        ],
    }

    ar = ArchiveParseResult(
        archive_format="zip",
        parsed_file_count=20,
        parsed_files=["超长文件名_" + "影" * 40 + f"_{i}.txt" for i in range(25)],
    )
    full_cap, base_cap = download_handler._build_archive_preview_caption_html(
        file_name="超长压缩包名称_" + "片" * 80 + ".zip",
        link_count=125,
        archive_result=ar,
        path_hint_html="📁 默认文件夹：<code>" + "/很长的路径" * 40 + "</code>",
        quota_info_text="\n💾 配额说明 " + "X" * 200,
        quota_warning="\n⚠️ 警告 " + "Y" * 200,
        footer_html="请查阅上方匹配清单 TXT，确认无误后点击下方按钮开始下载：",
    )
    assert len(full_cap) <= TG_CAPTION_LIMIT
    assert len(base_cap) <= TG_CAPTION_LIMIT
    assert has_balanced_blockquotes(full_cap)
    assert has_balanced_blockquotes(base_cap)

    huge_html = "<b>Header</b>\n\n<blockquote expandable>" + "\n".join(f"{i}. <code>Item_{i}</code>" for i in range(100)) + "</blockquote>\n\n⏸ 已取消自动倒计时"
    clipped = download_handler._clip_caption_safe(huge_html, parse_mode="html", limit=TG_CAPTION_LIMIT)
    assert len(clipped) <= TG_CAPTION_LIMIT
    assert has_balanced_blockquotes(clipped)

    init.pending_file_confirmations = {}
    download_handler._mark_confirm_completed("doneauto", "auto")
    q_missing = MagicMock(
        data="fconfirm:go:doneauto",
        answer=AsyncMock(),
        edit_message_caption=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=100, message_id=99, text=None),
    )
    asyncio.run(
        download_handler.handle_file_confirm_callback(
            MagicMock(callback_query=q_missing, effective_user=MagicMock(id=42)),
            MagicMock(bot=MagicMock()),
        )
    )
    q_missing.answer.assert_awaited_once()
    assert q_missing.answer.await_args.kwargs.get("show_alert") is True
    assert "自动提交" in q_missing.answer.await_args.args[0]
    q_missing.edit_message_caption.assert_not_awaited()
    q_missing.edit_message_text.assert_not_awaited()

    cid = download_handler._register_pending_submission(
        user_id=42,
        chat_id=100,
        links=[{"link": "magnet:?xt=urn:btih:" + "b" * 40}],
        custom_folder_name="Dup",
        reaction_targets=[],
    )
    bot = MagicMock(send_message=AsyncMock(return_value=MagicMock(message_id=200)))
    q_cat1 = MagicMock(data=f"fconfirm:cat:{cid}", answer=AsyncMock(), edit_message_caption=AsyncMock(), message=MagicMock(chat_id=100, message_id=88, text=None))
    q_cat2 = MagicMock(data=f"fconfirm:cat:{cid}", answer=AsyncMock(), edit_message_caption=AsyncMock(), message=MagicMock(chat_id=100, message_id=88, text=None))
    asyncio.run(download_handler.handle_file_confirm_callback(MagicMock(callback_query=q_cat1, effective_user=MagicMock(id=42)), MagicMock(bot=bot)))
    asyncio.run(download_handler.handle_file_confirm_callback(MagicMock(callback_query=q_cat2, effective_user=MagicMock(id=42)), MagicMock(bot=bot)))
    assert bot.send_message.await_count == 1
    assert q_cat2.answer.await_args.kwargs.get("show_alert") is True

    redacted = download_handler._redact_tg_error(
        "HTTPError https://api.telegram.org/bot123456:SECRET_DEMO_TOKEN_9999999999/getFile hash=secret_api_hash_abcdef"
    )
    assert "SECRET_DEMO_TOKEN_9999999999" not in redacted
    assert "secret_api_hash_abcdef" not in redacted

    with tempfile.TemporaryDirectory() as td:
        old_temp = init.TEMP
        init.TEMP = td
        try:
            err_path = download_handler.generate_error_log_file(
                [{"status": "failed", "link": "magnet:?xt=urn:btih:" + "c" * 40}],
                1,
                custom_folder_name="超长中文名称/" + "错" * 80,
            )
            assert err_path.startswith(td)
            assert os.path.basename(err_path).startswith("err_")
            assert len(os.path.basename(err_path).encode("utf-8")) <= 20
        finally:
            init.TEMP = old_temp

    init.bot_config["emby_server"] = "http://192.0.2.10:8096"
    init.bot_config["api_key"] = "demo_key"
    with patch("app.handlers.download_handler.requests.post", return_value=MagicMock(status_code=204, text="")) as mock_post:
        assert download_handler.notice_emby_scan_library() is True
        assert mock_post.call_args.kwargs.get("timeout") == 15


# =====================================================================
# P1-15: message_queue, offline_task_handler, av_download_handler reliability
# =====================================================================

def test_p1_15_message_queue_same_loop_retry_after_fallback_and_shutdown():
    rec_logger = _RecordingLogger()
    init.logger = rec_logger

    async def _scenario():
        mq.message_queue = None
        mq.global_loop = None
        mq.global_bot = None

        bot = MagicMock()
        bot.shutdown = AsyncMock()
        send_calls = []
        md_attempts = {"n": 0}

        async def _fake_send_message(**kwargs):
            send_calls.append(kwargs)
            if kwargs.get("text") == "broken *md*":
                md_attempts["n"] += 1
                if md_attempts["n"] == 1:
                    raise RetryAfter(1)
                if md_attempts["n"] == 2 and kwargs.get("parse_mode") is not None:
                    raise Exception("Bad Request: can't parse entities: Can't find end of entity")
            return MagicMock(message_id=100 + len(send_calls))

        bot.send_message = AsyncMock(side_effect=_fake_send_message)
        bot.send_photo = AsyncMock(side_effect=Exception("Bad Request: wrong file identifier/HTTP URL specified"))

        loop = asyncio.get_running_loop()
        real_sleep = asyncio.sleep
        sleep_calls = []

        async def _fast_sleep(sec):
            sleep_calls.append(sec)
            await real_sleep(0)

        kb_utf8 = InlineKeyboardMarkup([[InlineKeyboardButton("Btn", callback_data="中" * 25)]])

        with patch("app.utils.message_queue.Bot", return_value=bot), \
             patch("app.utils.message_queue.asyncio.sleep", side_effect=_fast_sleep):
            worker = asyncio.create_task(mq.queue_worker(loop, "123:TEST"))
            for _ in range(50):
                if mq.message_queue is not None and mq.global_loop is not None:
                    break
                await real_sleep(0.01)

            assert mq.add_task_to_queue(42, None, "broken *md*", keyboard=kb_utf8) is True
            assert mq.add_task_to_queue(42, "http://example.com/bad.jpg", "photo caption fallback") is True

            await asyncio.wait_for(mq.message_queue.join(), timeout=5)
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

        return bot, send_calls, sleep_calls

    bot, send_calls, sleep_calls = asyncio.run(_scenario())
    assert 2.0 in sleep_calls
    assert any(c.get("text") == "broken *md*" and c.get("parse_mode") is None for c in send_calls)
    assert any(c.get("text") == "photo caption fallback" for c in send_calls)
    assert any("按钮数据过长: 75 bytes" in msg for _, msg in rec_logger.records)
    bot.shutdown.assert_awaited_once()


def test_p1_15_offline_and_av_reliability():
    init.logger = _RecordingLogger()
    init.bot_config = {"allowed_user": [42]}

    m1 = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
    m2 = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
    fake_115_off = MagicMock()
    fake_115_off.get_quota_info.return_value = {"count": 100, "used": 0}
    fake_115_off.get_file_info.side_effect = lambda p: {"file_id": "7001" if p == "/PathA" else "7002"}
    fake_115_off.offline_download_specify_path_with_detail.side_effect = lambda u, p: {
        "ok": True,
        "wp_path_id": "7001" if p == "/PathA" else "7002",
        "results": [{
            "url": u,
            "status": "created",
            "owned_by_current_submit": True,
            "wp_path_id": "7001" if p == "/PathA" else "7002",
            "info_hash": ("1" * 40) if u == m1 else ("2" * 40),
        }],
    }
    fake_115_off.get_offline_tasks_for_links.return_value = [
        {"url": m1, "name": "SingleFile.mkv", "status": 2, "percentDone": 100, "info_hash": "1" * 40, "wp_path_id": "7001"},
        {"url": m2, "name": "SlowFile.mkv", "status": 1, "percentDone": 10, "info_hash": "2" * 40, "wp_path_id": "7002"},
    ]
    fake_115_off.is_directory.return_value = False
    fake_115_off.get_files_from_dir.return_value = []
    init.openapi_115 = fake_115_off

    tasks_rows = [
        {"id": 1, "magnet": m1, "title": "SingleFile", "save_path": "/PathA", "retry_count": 0},
        {"id": 2, "magnet": m2, "title": "SlowFile", "save_path": "/PathB", "retry_count": 0},
    ]
    queued_off = []
    with patch("app.handlers.offline_task_handler.get_failed_tasks", return_value=tasks_rows), \
         patch("app.handlers.offline_task_handler.mark_task_as_completed"), \
         patch("app.handlers.offline_task_handler.update_retry_time"), \
         patch("app.handlers.offline_task_handler.get_movie_cover", return_value=""), \
         patch("app.handlers.offline_task_handler.time.sleep"), \
         patch("app.handlers.download_handler.create_strm_file"), \
         patch("app.handlers.download_handler.notice_emby_scan_library"), \
         patch("app.handlers.offline_task_handler.add_task_to_queue", side_effect=lambda *a, **kw: queued_off.append((a, kw))):
        offline_task_handler.try_to_offline2115_again()

    submit_paths = [c.args[1] for c in fake_115_off.offline_download_specify_path_with_detail.call_args_list]
    assert submit_paths == ["/PathA", "/PathB"]
    fake_115_off.move_file.assert_called_once_with("/PathA/SingleFile.mkv", "/PathA/temp")
    fake_115_off.clear_cloud_task.assert_not_called()
    del_args = [(c.args[0], c.kwargs["delete_source_file"]) for c in fake_115_off.del_faild_offline_task.call_args_list]
    # R4-P0-01: completed owned ih_off_1 is cleaned with delete_source_file=False; active (10%) ih_off_2 MUST NOT be deleted!
    assert del_args == [("1" * 40, False)]
    assert queued_off and queued_off[0][1].get("parse_mode") == "HTML"

    assert av_download_handler.sanitize_av_number("../../SSIS-001") == "SSIS-001"
    sample_html = """
    <table>
      <tr class="default">
        <td><a href="/view/1">No Magnet Row</a></td>
      </tr>
      <tr class="default">
        <td><a href="/view/2">Good Row</a></td>
        <td><a href="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">Magnet</a></td>
      </tr>
    </table>
    """
    with patch("app.handlers.av_download_handler.requests.get", return_value=MagicMock(status_code=200, text=sample_html)) as mock_get:
        res = av_download_handler.get_av_result("SSIS-001")
        assert mock_get.call_args.kwargs["params"]["q"] == "SSIS-001"
        assert mock_get.call_args.kwargs["timeout"] == 15
    assert len(res) == 1 and res[0]["magnet"].startswith("magnet:")

    # 1. Newly created AV cloud task with explicit owned_by_current_submit=True ->
    #    cleaned by exact info_hash (delete_source_file=False)
    fake_115_av = MagicMock()
    fake_115_av.get_file_info.return_value = {"file_id": "9001"}
    fake_115_av.offline_download_specify_path_with_detail.return_value = {
        "ok": True,
        "wp_path_id": "9001",
        "results": [{"url": res[0]["magnet"], "status": "created", "owned_by_current_submit": True}],
    }
    fake_115_av.check_offline_download_success.return_value = (True, "raw_folder")
    _av_done_task = {
        "url": res[0]["magnet"],
        "info_hash": "a" * 40,
        "status": 2,
        "percentDone": 100,
        "wp_path_id": "9001",
    }
    fake_115_av.get_offline_tasks_for_links.side_effect = [
        [],  # 1) pre-submit snapshot: not yet in cloud
        [_av_done_task],  # 2) post-download ownership & terminal-state verification
        [_av_done_task],  # 3) finally cleanup by exact info_hash
    ]
    init.openapi_115 = fake_115_av
    queued_av = []
    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "AV Title <Test>")), \
         patch("app.utils.message_queue.add_task_to_queue", side_effect=lambda *a, **kw: queued_av.append((a, kw))):
        av_download_handler.download_task(res, "../SSIS-001", "/AV", 42)

    fake_115_av.clear_cloud_task.assert_not_called()
    fake_115_av.del_faild_offline_task.assert_called_once_with("a" * 40, delete_source_file=False)
    assert queued_av and queued_av[0][1].get("parse_mode") == "HTML"
    assert "**" not in queued_av[0][0][2]
    assert "&lt;Test&gt;" in queued_av[0][0][2]

    # 2. Pre-existing AV cloud task (already present before submit) -> MUST be protected and NOT deleted!
    fake_115_av_pre = MagicMock()
    fake_115_av_pre.offline_download_specify_path.return_value = True
    fake_115_av_pre.check_offline_download_success.return_value = (True, "raw_folder")
    fake_115_av_pre.get_offline_tasks_for_links.return_value = [
        {"url": res[0]["magnet"], "info_hash": "ih_av_existing", "status": 2, "percentDone": 100}
    ]
    init.openapi_115 = fake_115_av_pre
    with patch("app.handlers.av_download_handler.get_av_cover", return_value=("", "AV Title <Test>")), \
         patch("app.utils.message_queue.add_task_to_queue"):
        av_download_handler.download_task(res, "../SSIS-001", "/AV", 42)
    fake_115_av_pre.clear_cloud_task.assert_not_called()
    fake_115_av_pre.del_faild_offline_task.assert_not_called()


# =====================================================================
# P2-08: tg_ui off-by-1 & cross-line HTML closing; panel lock, 4096 edit budget,
# bg_retry lock, random-hex log snapshot
# =====================================================================

def test_p2_08_tg_ui_clip_and_menu_concurrency_hardening():
    init.logger = _RecordingLogger()
    init.bot_config = {"allowed_user": [42]}
    menu_handler.reset_panel_states()

    # 1. First-line truncation off-by-1 fix: 3 lines where line 0 itself exceeds budget -> omitted = 2 (NOT 3!)
    clipped_3 = clip_html_lines_to_budget(["A" * 100, "B", "C"], max_chars=50)
    assert len(clipped_3) <= 50
    assert "另有 2 条已省略" in clipped_3
    assert "另有 3 条已省略" not in clipped_3

    # Single-line truncation: 0 other lines omitted -> no bogus "另有 1 条已省略"
    clipped_1 = clip_html_lines_to_budget(["A" * 100], max_chars=40)
    assert len(clipped_1) <= 40
    assert "已省略" not in clipped_1

    # 2. Cross-line unclosed HTML tags closed before overflow hint
    cross_lines = ["<b>Section Title", "Body line 1", "Body line 2</b>", "Footer"]
    clipped_cross = clip_html_lines_to_budget(cross_lines, max_chars=45)
    assert len(clipped_cross) <= 45
    assert clipped_cross.count("<b>") == clipped_cross.count("</b>")

    bq_lines = ["<blockquote expandable>Line 1", "Line 2", "Line 3", "Line 4</blockquote>"]
    clipped_bq = clip_html_lines_to_budget(bq_lines, max_chars=70)
    assert len(clipped_bq) <= 70
    assert has_balanced_blockquotes(clipped_bq)

    # 3. _safe_edit_query_html enforces 4096-char budget
    huge_text = "<b>Header</b>\n" + "\n".join(f"<code>row_{i}_" + "x" * 60 + "</code>" for i in range(100))
    q_edit = MagicMock(edit_message_text=AsyncMock(), message=MagicMock(text="old"))
    asyncio.run(menu_handler._safe_edit_query_html(q_edit, huge_text))
    edited = q_edit.edit_message_text.await_args.kwargs["text"]
    assert len(edited) <= TG_TEXT_LIMIT
    assert edited.count("<code>") == edited.count("</code>")

    # 4. send_panel_result acquires per-chat panel lock (serialized delete+send)
    async def _test_panel_lock():
        order = []
        state = menu_handler.get_chat_panel_state(200)
        state["minimal_mode"] = True
        msg_id = [10]

        async def _slow_send(**kwargs):
            order.append(("send_start", kwargs["text"]))
            await asyncio.sleep(0.03)
            msg_id[0] += 1
            order.append(("send_end", kwargs["text"]))
            return MagicMock(message_id=msg_id[0])

        bot = MagicMock(send_message=AsyncMock(side_effect=_slow_send), delete_message=AsyncMock(return_value=True))
        await asyncio.gather(
            menu_handler.send_panel_result(bot, 200, "first"),
            menu_handler.send_panel_result(bot, 200, "second"),
        )
        # Strict non-interleaved lock serialization: first send_end precedes second send_start
        assert order[0][0] == "send_start" and order[1][0] == "send_end"
        assert order[2][0] == "send_start" and order[3][0] == "send_end"

    asyncio.run(_test_panel_lock())

    # 5. panel:bg_retry per-group_id concurrency lock blocks duplicate click
    async def _test_bg_retry_lock():
        menu_handler.reset_panel_states()
        gate = asyncio.Event()

        def _blocking_retry(gid):
            # Sync function called in to_thread; wait briefly
            time.sleep(0.08)
            return {"ok": True, "message": "done"}

        bot = MagicMock(set_message_reaction=AsyncMock(return_value=True))
        q1 = MagicMock(data="panel:bg_retry:grp_dup:retry", answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(chat_id=100, message_id=1, text="detail"))
        q2 = MagicMock(data="panel:bg_retry:grp_dup:retry", answer=AsyncMock(), edit_message_text=AsyncMock(), message=MagicMock(chat_id=100, message_id=1, text="detail"))

        with patch("app.core.batch_task_retry.retry_batch_group_now", side_effect=_blocking_retry), \
             patch("app.handlers.menu_handler.build_batch_group_detail_view", return_value=("detail", InlineKeyboardMarkup([]))):
            await menu_handler.handle_panel_callback(
                MagicMock(callback_query=q1, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
                MagicMock(bot=bot),
            )
            # Second click while first is inflight MUST be rejected with show_alert=True
            await menu_handler.handle_panel_callback(
                MagicMock(callback_query=q2, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
                MagicMock(bot=bot),
            )
            assert q2.answer.await_args.kwargs.get("show_alert") is True
            assert "请勿重复点击" in q2.answer.await_args.args[0]
            # Wait for background task to release lock
            await asyncio.sleep(0.15)
            assert "grp_dup" not in menu_handler._INFLIGHT_BG_RETRIES

    asyncio.run(_test_bg_retry_lock())

    # 6. prepare_log_snapshot appends 6-hex random suffix so concurrent exports never collide
    with tempfile.TemporaryDirectory() as td:
        old_temp, old_log = init.TEMP, getattr(init, "LOG_FILE", None)
        init.TEMP = td
        log_path = os.path.join(td, "115bot.log")
        Path(log_path).write_text("line1\n", encoding="utf-8")
        init.LOG_FILE = log_path
        try:
            p1, _, _ = menu_handler.prepare_log_snapshot()
            p2, _, _ = menu_handler.prepare_log_snapshot()
            assert p1 != p2
            assert re.match(r"^115bot_\d{8}_\d{6}_[0-9a-f]{6}\.log$", os.path.basename(p1))
            assert re.match(r"^115bot_\d{8}_\d{6}_[0-9a-f]{6}\.log$", os.path.basename(p2))
        finally:
            init.TEMP = old_temp
            init.LOG_FILE = old_log


# =====================================================================
# P2-09: auth_pkce bool return & openapi_115=None, UpdateType.MESSAGE,
# no double unauthorized reply for documents
# =====================================================================

def test_p2_09_auth_pkce_bool_update_type_message_and_no_unauth_doc_double_reply():
    init.logger = _RecordingLogger()
    init.bot_config = {"allowed_user": [42], "115_app_id": "100195123"}
    menu_handler.reset_panel_states()

    # 1. auth_handler: openapi_115 is None -> friendly error, no AttributeError
    auth_handler.reset_active_auth_tasks()
    init.openapi_115 = None
    msg = MagicMock(message_id=10, reply_text=AsyncMock())
    bot = MagicMock(send_message=AsyncMock(), set_message_reaction=AsyncMock(return_value=True))
    asyncio.run(
        auth_handler.auth_pkce_115(
            MagicMock(message=msg, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=bot),
        )
    )
    assert "尚未初始化" in msg.reply_text.await_args.args[0]

    # 2. auth_handler: auth_pkce() runs in supervised background task and returns False even with STALE tokens ->
    #    MUST report failure after background task completes!
    async def _run_auth_bg(return_val: bool):
        stale_client = MagicMock(access_token="stale_at", refresh_token="stale_rt")
        stale_client.auth_pkce.return_value = return_val
        init.openapi_115 = stale_client
        msg.reply_text.reset_mock()
        bot.send_message.reset_mock()
        await auth_handler.auth_pkce_115(
            MagicMock(message=msg, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=bot),
        )
        assert "后台启动" in msg.reply_text.await_args.args[0]
        bg_task = auth_handler._ACTIVE_AUTH_TASKS.get(42)
        if bg_task is not None:
            await bg_task
        return bot.send_message.await_args.kwargs["text"]

    fail_text = asyncio.run(_run_auth_bg(False))
    assert "失败" in fail_text

    # 3. auth_handler: auth_pkce() returns True -> reports success via background task
    ok_text = asyncio.run(_run_auth_bg(True))
    assert "授权成功" in ok_text
    auth_handler.reset_active_auth_tasks()

    stale_client = MagicMock(access_token="stale_at", refresh_token="stale_rt")
    init.openapi_115 = stale_client

    # 4. menu_handler panel:auth strictly honors auth_pkce() bool return (False with stale tokens -> failure)
    async def _test_panel_auth_false():
        stale_client.auth_pkce.return_value = False
        sent_texts = []

        async def _cap_send(**kwargs):
            sent_texts.append(kwargs.get("text", ""))
            return MagicMock(message_id=len(sent_texts) + 10)

        pbot = MagicMock(
            send_message=AsyncMock(side_effect=_cap_send),
            delete_message=AsyncMock(return_value=True),
            set_message_reaction=AsyncMock(return_value=True),
        )
        q = MagicMock(data="panel:auth", answer=AsyncMock(), message=MagicMock(chat_id=100, message_id=5))
        await menu_handler.handle_panel_callback(
            MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=pbot),
        )
        await asyncio.sleep(0.05)
        assert any("授权未完成" in t for t in sent_texts)
        assert not any("115 扫码授权成功" in t for t in sent_texts)

    asyncio.run(_test_panel_auth_false())

    # 5. All MessageHandlers include UpdateType.MESSAGE (edited updates do NOT crash handlers)
    app = Application.builder().token("123456:TESTTOKEN").build()
    download_handler.register_download_handlers(app)
    video_handler.register_video_handlers(app)
    menu_handler.register_fallback_handlers(app)

    edited_update = MagicMock(message=None, edited_message=MagicMock(text="magnet:?xt=urn:btih:" + "a" * 40))
    for group_handlers in app.handlers.values():
        for h in group_handlers:
            if isinstance(h, MessageHandler):
                assert h.check_update(edited_update) in (False, None), f"MessageHandler matched edited_message: {h.callback}"
            elif isinstance(h, ConversationHandler):
                for ep in h.entry_points:
                    if isinstance(ep, MessageHandler):
                        assert ep.check_update(edited_update) in (False, None), f"Entry MessageHandler matched edited_message: {ep.callback}"

    # Direct call with update.message=None must NOT raise AttributeError
    asyncio.run(download_handler.start_d_command(MagicMock(message=None), MagicMock()))
    asyncio.run(download_handler.handle_txt_file(MagicMock(message=None), MagicMock()))
    asyncio.run(video_handler.save_video2115(MagicMock(message=None), MagicMock()))
    asyncio.run(auth_handler.auth_pkce_115(MagicMock(message=None), MagicMock()))

    # 6. Unauthorized user sending a supported .txt / .zip document gets ONLY 1 reply (NOT 2 across group=-1 & group=0)
    unauth_doc_msg = MagicMock(
        message_id=99,
        from_user=MagicMock(id=999),
        document=MagicMock(file_name="links.txt", mime_type="text/plain"),
        text=None,
        caption=None,
        photo=[],
        reply_text=AsyncMock(),
    )
    unauth_upd = MagicMock(message=unauth_doc_msg, effective_user=MagicMock(id=999), effective_chat=MagicMock(id=999))
    ctx = MagicMock(bot=MagicMock(send_message=AsyncMock()), user_data={})
    asyncio.run(download_handler.handle_txt_file(unauth_upd, ctx))
    asyncio.run(menu_handler.handle_unrecognized_message(unauth_upd, ctx))
    assert unauth_doc_msg.reply_text.await_count == 1


# =====================================================================
# P2-10: create_strm_file traversal guard, sanitize_folder_name hardening,
# pending_tasks TTL+cap, 2-round polling grace period, new_files.remove,
# dead code completely removed
# =====================================================================

def test_p2_10_strm_guard_sanitize_pending_tasks_ttl_grace_poll_and_dead_code():
    init.logger = _RecordingLogger()

    # 1. sanitize_folder_name blocks .., control chars, leading/trailing dots/spaces, and long names
    cleaned_bad = download_handler.sanitize_folder_name("../../evil\x00\n:dir?")
    assert ".." not in cleaned_bad and "/" not in cleaned_bad and "\x00" not in cleaned_bad and "\n" not in cleaned_bad and ":" not in cleaned_bad and "?" not in cleaned_bad
    assert "evildir" in cleaned_bad
    assert download_handler.sanitize_folder_name("  ...  ") == ""
    assert download_handler.sanitize_folder_name("miru(坂道みる/坂道美琉)原档合集:20251007") == "miru(坂道みる-坂道美琉)原档合集20251007"
    long_sanitized = download_handler.sanitize_folder_name("影" * 200)
    assert len(long_sanitized.encode("utf-8")) <= 180

    # 2. create_strm_file blocks path traversal via is_relative_to(strm_root)
    with tempfile.TemporaryDirectory() as base:
        strm_root = Path(base) / "strm"
        mount_root = Path(base) / "mount"
        strm_root.mkdir()
        mount_root.mkdir()
        init.bot_config = {"create_strm": True, "strm_root": str(strm_root), "mount_root": str(mount_root)}

        # Traversal in new_name blocked
        download_handler.create_strm_file("/../../outside_dir", ["a.mp4"])
        assert not (Path(base) / "outside_dir").exists()

        # Traversal in file_list blocked, valid file written safely
        download_handler.create_strm_file("/Movies/Good", ["../../evil.mp4", "Sub/ok.mkv"])
        assert not (Path(base) / "evil.strm").exists()
        assert (strm_root / "Movies" / "Good" / "Sub" / "ok.strm").exists()

    # 3. pending_tasks TTL (30 min) + capacity cap (200)
    init.pending_tasks = {}
    download_handler._register_pending_task("expired_1", {"created_at": time.time() - 3600, "user_id": 42})
    for i in range(210):
        download_handler._register_pending_task(f"k_{i}", {"user_id": 42})
    store = download_handler._get_pending_tasks()
    assert "expired_1" not in store
    assert len(store) == 200
    assert "k_0" not in store and "k_209" in store

    # 4. Batch polling 2-round grace period: link absent on round 1, appears on round 2 -> SUCCEEDS!
    init.bot_config = {"create_strm": False}
    task_tracker.clear_tasks()
    m1 = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    poll_round = {"n": 0}

    def _grace_fetch(target_links, **kwargs):
        poll_round["n"] += 1
        if poll_round["n"] == 1:
            return []  # Not yet indexed on round 1!
        return [{"url": m1, "name": "DelayedVisible.mkv", "status": 2, "percentDone": 100, "info_hash": "a" * 40}]

    fake_115 = MagicMock()
    fake_115.offline_download_specify_path_batch.return_value = True
    fake_115.get_file_info.return_value = {"file_id": "9101"}
    fake_115.get_file_list.return_value = []
    fake_115.get_offline_tasks_for_links.side_effect = _grace_fetch
    init.openapi_115 = fake_115

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_grace"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status") as mock_item_st, \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_handler._download_tasks_batch_impl([{"link": m1}], "/dl", 42, tracker_id="dl_grace")

    assert poll_round["n"] == 2
    mock_item_st.assert_called_with(m1, "grp_grace", "success", "DelayedVisible.mkv")

    # 5. Exact-match new_files.remove prevents duplicate consumption by two identical-name ed2k links
    ed1 = "ed2k://|file|SameName.mp4|1000|11111111111111111111111111111111|/"
    ed2 = "ed2k://|file|SameName.mp4|1000|22222222222222222222222222222222|/"
    fake_115_dup = MagicMock()
    fake_115_dup.create_dir_for_file_with_status.return_value = (True, True, "9102")
    fake_115_dup.offline_download_specify_path_batch.return_value = True
    fake_115_dup.get_offline_tasks_for_links.return_value = []  # absent past grace rounds -> dir fallback
    fake_115_dup.get_file_info.return_value = {"file_id": "9102"}
    fake_115_dup.get_file_list.return_value = [{"fid": "9201", "fn": "SameName.mp4", "fc": "1"}]  # ONLY 1 file exists!
    init.openapi_115 = fake_115_dup

    with patch("app.handlers.download_handler.time.sleep"), \
         patch("app.core.batch_task_manager.create_batch_task_group", return_value="grp_dup2"), \
         patch("app.core.batch_task_manager.save_batch_task_items"), \
         patch("app.core.batch_task_manager.confirm_group_effective_target_path", return_value=True), \
         patch("app.core.batch_task_manager.update_task_item_status") as mock_dup_st, \
         patch("app.core.batch_task_manager.update_task_group_counts"), \
         patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True), \
         patch("app.utils.message_queue.add_task_to_queue"):
        download_handler._download_tasks_batch_impl(
            [{"link": ed1}, {"link": ed2}], "/dl", 42, custom_folder_name="DupFolder", tracker_id="dl_dup2"
        )

    statuses = {c.args[0]: c.args[2] for c in mock_dup_st.call_args_list}
    assert statuses[ed1] == "success"
    assert statuses[ed2] == "failed"

    # 6. Dead legacy symbols completely removed from download_handler
    for dead_sym in (
        "SELECT_MAIN_CATEGORY",
        "SELECT_SUB_CATEGORY",
        "select_main_category",
        "select_sub_category",
        "handle_category_selection_global",
        "download_task",
        "format_batch_progress_message",
        "process_successful_download",
        "process_successful_download_silent",
        "process_failed_download",
        "process_failed_download_silent",
        "handle_batch_move",
        "push2aria2",
    ):
        assert not hasattr(download_handler, dead_sym), f"Dead symbol {dead_sym} still present!"


# =====================================================================
# P1-16 / P3-02 / P3-03: Container files, Aria2 removal, README_EN desensitization,
# shutdown_download_executor, and zero-breakage submodule split
# =====================================================================

def test_p1_16_p3_02_p3_03_container_aria2_removal_readme_and_submodule_split():
    # Container files
    dockerfile = Path(os.path.join(ROOT_DIR, "Dockerfile")).read_text(encoding="utf-8")
    dockerfile_base = Path(os.path.join(ROOT_DIR, "Dockerfile.base")).read_text(encoding="utf-8")
    compose = Path(os.path.join(ROOT_DIR, "docker-compose.yaml")).read_text(encoding="utf-8")

    assert "FROM node:22-alpine AS themes-builder" in dockerfile
    assert "FROM python:3.13-slim" in dockerfile
    assert "ARG INSTALL_PLAYWRIGHT=false" in dockerfile
    assert "ARG BASE_IMAGE=115bot:base" not in dockerfile
    assert "WORKDIR /srv/app" in dockerfile
    assert "COPY ./app /srv/app/app" in dockerfile
    assert "COPY --from=themes-builder /build/app/web/themes /srv/app/app/web/themes" in dockerfile
    assert 'DATA_DIR="/config"' in dockerfile
    assert 'TEMP_DIR="/tmp"' in dockerfile
    assert 'APP_DIR="/srv/app/app"' in dockerfile
    assert "/app/.." not in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "http://127.0.0.1:8115/api/v1/health" in dockerfile
    assert 'CMD ["python", "-m", "app.115bot"]' in dockerfile

    # P3-02 Dockerfile.base upgraded to python:3.13-slim & cleaned redundant Chromium apt deps
    assert "FROM python:3.13-slim" in dockerfile_base
    assert "python:3.13.0-slim" not in dockerfile_base
    assert "libnss3" not in dockerfile_base
    assert "libgtk-3-0" not in dockerfile_base
    assert "WORKDIR /srv/app" in dockerfile_base

    assert not compose.lstrip().startswith("version:")
    for mount in ("/config", "/tmp", "/media", "/CloudNAS:rslave", "8115:8115"):
        assert mount in compose

    # P3-02 Aria2 completely removed from handlers
    assert not os.path.exists(os.path.join(APP_DIR, "handlers", "aria2_handler.py"))
    assert not hasattr(av_download_handler, "push2aria2")
    assert not hasattr(download_handler, "push2aria2")

    # P3-02 README_EN.md personal Alist link removed
    readme_en = Path(os.path.join(ROOT_DIR, "README_EN.md")).read_text(encoding="utf-8")
    assert "alist.qiqiandfei.fun" not in readme_en

    # P3-02 shutdown_download_executor exported & idempotent (mocking actual shutdown to keep pool usable for other tests)
    assert callable(download_handler.shutdown_download_executor)
    with patch.object(download_batch.download_executor, "shutdown") as mock_sd:
        old_flag = download_batch._executor_shutdown
        download_batch._executor_shutdown = False
        try:
            download_handler.shutdown_download_executor(wait=False)
            download_handler.shutdown_download_executor(wait=False)  # idempotent 2nd call
            mock_sd.assert_called_once_with(wait=False)
        finally:
            download_batch._executor_shutdown = old_flag

    # P3-03 Submodules split cleanly and facades re-export identical symbols
    assert download_handler.download_tasks_batch is download_batch.download_tasks_batch
    assert download_handler.handle_file_confirm_callback is download_confirm.handle_file_confirm_callback
    assert download_handler.handle_txt_file is download_single.handle_txt_file
    assert download_handler.sanitize_folder_name is download_helpers.sanitize_folder_name
    assert menu_handler.send_panel_result is menu_state.send_panel_result
    assert menu_handler.build_tasks_view is menu_views.build_tasks_view
    assert menu_handler.handle_panel_callback is menu_callbacks.handle_panel_callback
