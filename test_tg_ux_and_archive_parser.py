# -*- coding: utf-8 -*-
"""Comprehensive tests for Bot API 9.4 button colors, collapsible HTML & budget pagination,
large-file routing (<100MB), and safe selective archive parsing with smart password guessing."""

import asyncio
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import py7zr
import pytest
import rarfile

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init

os.makedirs(os.path.join(ROOT_DIR, "tmp"), exist_ok=True)
init.DB_FILE = os.path.join(ROOT_DIR, "tmp", "_test_tg_ux_archive.db")

from telegram import InlineKeyboardButton, ReactionTypeEmoji, ReplyParameters
from app.utils.tg_ui import (
    BTN_DANGER,
    BTN_PRIMARY,
    BTN_SUCCESS,
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,
    clip_html_lines_to_budget,
    expandable_blockquote,
    get_button_style,
    has_balanced_blockquotes,
    paginate_lines_by_budget,
    styled_button,
)
from app.utils.tg_file_downloader import (
    BOT_API_SAFE_DOWNLOAD_BYTES,
    MAX_ARCHIVE_SIZE_BYTES,
    FileTooLargeError,
    LargeFileDownloadUnavailableError,
    close_bot_mtproto_client,
    download_telegram_document_to_path,
)
from app.utils.archive_link_parser import (
    extract_password_candidates,
    get_archive_base_name,
    is_supported_archive_document,
    parse_archive_links,
)
from app.handlers.menu_handler import (
    build_batch_group_detail_view,
    build_cloud_item_view,
    build_cloud_tasks_view,
    build_help_text,
    build_home_panel,
    build_retry_cap_view,
    build_status_text,
    build_task_detail_view,
    build_tasks_view,
    handle_panel_callback,
    reset_panel_states,
)
from app.handlers.download_handler import (
    DOWNLOAD_LINK_FILTER,
    LINK_DOCUMENT_FILTER,
    _build_category_selection_markup,
    _build_file_confirm_keyboard,
    _build_sub_category_selection_markup,
    _download_tasks_batch_impl,
    clear_user_last_save_path,
    handle_txt_file,
    remember_user_last_save_path,
)
from app.utils.reaction import REACTION_ERROR
from app.utils import task_tracker


class _DummyLogger:
    def debug(self, msg, *a, **kw): pass
    def info(self, msg, *a, **kw): pass
    def warn(self, msg, *a, **kw): pass
    def warning(self, msg, *a, **kw): pass
    def error(self, msg, *a, **kw): pass


def _btn_map(markup):
    """Map button text -> (callback_data, effective_style)."""
    return {
        btn.text: (btn.callback_data, get_button_style(btn))
        for row in markup.inline_keyboard
        for btn in row
    }


# =====================================================================
# 1. Button semantic three-color tests (Bot API 9.4)
# =====================================================================

def test_styled_button_native_ptb228_and_fallback():
    # PTB 22.8 native `style` attribute
    b_ok = styled_button("确认", style="success", callback_data="ok")
    b_pri = styled_button("主操作", style="PRIMARY", callback_data="pri")
    b_del = styled_button("删除", style="danger", callback_data="del")
    b_neu = styled_button("翻页", callback_data="next")
    b_unk = styled_button("未知", style="purple_invalid", callback_data="unk")

    assert b_ok.style == "success"
    assert b_pri.style == "primary"
    assert b_del.style == "danger"
    assert b_neu.style is None
    assert b_unk.style is None

    # Fallback to api_kwargs when InlineKeyboardButton.__init__ lacks `style`
    class _LegacyButton:
        def __init__(self, text, callback_data=None, api_kwargs=None):
            self.text = text
            self.callback_data = callback_data
            self.api_kwargs = api_kwargs

    with patch("app.utils.tg_ui.InlineKeyboardButton", _LegacyButton):
        legacy = styled_button("删除", style="danger", callback_data="del")
        assert isinstance(legacy, _LegacyButton)
        assert legacy.api_kwargs == {"style": "danger"}
        assert get_button_style(legacy) == "danger"


def test_semantic_button_colors_across_panels_and_dialogs():
    init.logger = _DummyLogger()
    init.bot_config = {
        "allowed_user": [42],
        "category_folder": [
            {
                "name": "movies",
                "display_name": "电影",
                "path_map": [
                    {"name": "外语", "path": "/Movies/Foreign"},
                    {"name": "华语", "path": "/Movies/Chinese"},
                ],
            }
        ],
    }
    reset_panel_states()

    # 1) Main panel page 1: restrained primary on core entries only
    _, p1 = build_home_panel(page=1, minimal_mode=True)
    m1 = _btn_map(p1)
    assert m1["📥 任务队列"][1] == BTN_PRIMARY
    assert m1["☁️ 115云端任务"][1] == BTN_PRIMARY
    assert m1["📊 账号与状态"][1] is None
    assert m1["❓ 帮助"][1] is None
    assert m1["📄 获取日志"][1] is None
    assert m1["➡️ 下一页"][1] is None

    # 2) Main panel page 2: active ON toggles = success, OFF = neutral, auth = primary
    _, p2_on = build_home_panel(page=2, minimal_mode=True, auto_retry_enabled=True, retry_cap_hours=24)
    m2_on = _btn_map(p2_on)
    assert m2_on["🔑 115 扫码授权"][1] == BTN_PRIMARY
    assert m2_on["✨ 对话极简：开启"][1] == BTN_SUCCESS
    assert m2_on["🔁 自动重试：开启"][1] == BTN_SUCCESS
    assert m2_on["🔄 重载配置"][1] is None
    assert m2_on["🗂 重置默认目录"][1] is None
    assert m2_on["⬅️ 上一页"][1] is None

    _, p2_off = build_home_panel(page=2, minimal_mode=False, auto_retry_enabled=False, retry_cap_hours=24)
    m2_off = _btn_map(p2_off)
    assert m2_off["✨ 对话极简：关闭"][1] is None
    assert m2_off["🔁 自动重试：关闭"][1] is None

    # 3) Task queue: active filter = primary, inactive = neutral, clear finished/failed = danger
    fake_115 = MagicMock()
    fake_115.get_offline_tasks_by_page.return_value = {"count": 0, "tasks": []}
    init.openapi_115 = fake_115
    with patch("app.handlers.menu_handler._load_queue_groups", return_value=[
        {"group_id": "g1", "display_name": "DoneTask", "category": "done", "s": 1, "f": 0, "d": 0, "p": 0, "total": 1, "attempt": 1}
    ]):
        _, q_markup = build_tasks_view("done")
    qm = _btn_map(q_markup)
    assert qm["▶ 已完成 1"][1] == BTN_PRIMARY
    assert qm["全部 1"][1] is None
    assert qm["待重试 0"][1] is None
    assert qm["☁️ 115云端任务"][1] == BTN_PRIMARY
    assert qm["🔄 刷新"][1] is None
    assert qm["🗑 清空全部已完成记录 (1 组)"][1] == BTN_DANGER

    # 4) Retry cap view: current cap = primary, toggle ON button = success, toggle OFF button = neutral
    from app.utils.bot_settings import set_auto_retry_enabled, set_retry_max_wait_hours
    old_db = init.DB_FILE
    test_db = os.path.join(ROOT_DIR, "tmp", "_test_colors_settings.db")
    if os.path.exists(test_db):
        os.remove(test_db)
    init.DB_FILE = test_db
    try:
        set_auto_retry_enabled(False)
        set_retry_max_wait_hours(48)
        _, cap_markup = build_retry_cap_view()
        cm = _btn_map(cap_markup)
        assert cm["🔁 开启自动重试"][1] == BTN_SUCCESS
        assert cm["✅ 48小时（2天）"][1] == BTN_PRIMARY
        assert cm["24小时"][1] is None

        set_auto_retry_enabled(True)
        _, cap_markup_on = build_retry_cap_view()
        cm_on = _btn_map(cap_markup_on)
        assert cm_on["⏸ 关闭自动重试"][1] is None
    finally:
        init.DB_FILE = old_db
        if os.path.exists(test_db):
            os.remove(test_db)

    # 5) Cloud list, single cloud item, and high-risk clear-all confirm dialog
    fake_115.get_offline_tasks_by_page.return_value = {
        "count": 2,
        "page_count": 2,
        "tasks": [
            {"info_hash": "h1", "name": "A.mp4", "status": 2, "percentDone": 100, "url": "magnet:?xt=urn:btih:1"},
            {"info_hash": "h2", "name": "B.mp4", "status": -1, "percentDone": 0, "url": "magnet:?xt=urn:btih:2"},
        ],
    }
    _, cloud_m = build_cloud_tasks_view(chat_id=100, page=1)
    clm = _btn_map(cloud_m)
    assert clm["管理 #1"][1] is None
    assert clm["🔄 刷新"][1] is None
    assert clm["➡️ 下一页"][1] is None
    assert clm["🧹 清空已完成"][1] is None
    assert clm["🗑 清空失败任务"][1] == BTN_DANGER
    assert clm["⚠️ 清空全部记录"][1] == BTN_DANGER
    assert clm["📥 返回任务队列"][1] is None

    _, item_m = build_cloud_item_view(chat_id=100, page=1, idx_str="1")
    itm = _btn_map(item_m)
    assert itm["🗑 仅移除任务记录（保留已下文件）"][1] == BTN_DANGER
    assert itm["⚠️ 删除任务并同时删除源文件"][1] == BTN_DANGER
    assert itm["⬅️ 返回云端列表"][1] is None

    # High-risk confirm dialog: confirm destroy = danger, cancel = neutral (anti-misclick!)
    bot = MagicMock(set_message_reaction=AsyncMock(return_value=True))
    q = MagicMock(
        data=clm["⚠️ 清空全部记录"][0],
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=MagicMock(chat_id=100, message_id=50, text="cloud"),
    )
    asyncio.run(handle_panel_callback(
        MagicMock(callback_query=q, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
        MagicMock(bot=bot),
    ))
    ask_markup = q.edit_message_text.await_args.kwargs["reply_markup"]
    ask_map = _btn_map(ask_markup)
    assert ask_map["✅ 确认清空全部记录"][1] == BTN_DANGER
    assert ask_map["取消"][1] is None

    # 6) Confirm download keyboard & category pickers
    confirm_m = _build_file_confirm_keyboard("cid1", "/115/Default", timeout_sec=30.0)
    fm = _btn_map(confirm_m)
    assert fm["✅ 确认下载至默认文件夹"][1] == BTN_SUCCESS
    assert fm["📂 确认并下载至其他文件夹"][1] == BTN_PRIMARY
    assert fm["⏸ 取消30秒自动倒计时"][1] is None
    assert fm["❌ 取消下载"][1] == BTN_DANGER

    cat_m = _build_category_selection_markup("cid1")
    cat_map = _btn_map(cat_m)
    assert cat_map["📁 电影"][1] is None
    assert cat_map["❌ 取消"][1] == BTN_DANGER

    sub_m = _build_sub_category_selection_markup("cid1", 0, [{"name": "外语", "path": "/a"}])
    sub_map = _btn_map(sub_m)
    assert sub_map["📁 外语"][1] is None
    assert sub_map["⬅️ 返回分类"][1] is None
    assert sub_map["❌ 取消"][1] == BTN_DANGER


# =====================================================================
# 2. Collapsible HTML blockquotes, dynamic budget pagination & HTML batch notify
# =====================================================================

def test_collapsible_html_and_dynamic_budget_pagination():
    init.logger = _DummyLogger()
    task_tracker.clear_tasks()

    # 1) 45 items -> fits in ONE collapsible page (< 4096 chars, balanced tags, no pagination buttons)
    items_45 = [
        {"index": i, "link": f"magnet:?xt=urn:btih:{i:040x}", "name": f"Movie_{i:02d}.1080p.mkv", "status": "success", "percent": 100}
        for i in range(1, 46)
    ]
    task_tracker.register_task("dl_45", "download", "45条合集", total=45, save_path="/dl", items=items_45)
    t45, m45 = build_task_detail_view("dl_45", page=1, mode="all")
    assert len(t45) <= TG_TEXT_LIMIT
    assert "<blockquote expandable>" in t45
    assert has_balanced_blockquotes(t45)
    assert "Movie_01.1080p.mkv" in t45 and "Movie_45.1080p.mkv" in t45
    cbs45 = [btn.callback_data for row in m45.inline_keyboard for btn in row]
    assert "panel:td:dl_45:2:all" not in cbs45

    # 2) 200 items -> dynamically paginated across multiple pages, EVERY page < 4096 & balanced
    items_200 = [
        {"index": i, "link": f"magnet:?xt=urn:btih:{i:040x}", "name": f"Long_Episode_Name_{i:03d}_BluRay.mkv", "status": "pending", "percent": 0}
        for i in range(1, 201)
    ]
    task_tracker.register_task("dl_200", "download", "200条超大合集", total=200, save_path="/dl", items=items_200)
    t1, m1 = build_task_detail_view("dl_200", page=1, mode="all")
    assert len(t1) <= TG_TEXT_LIMIT
    assert has_balanced_blockquotes(t1)
    assert "第 1/" in t1
    # Check total pages via paginate_lines_by_budget directly too
    sample_lines = [f"{i}. 🕒 Long_Episode_Name_{i:03d}_BluRay.mkv（等待中）" for i in range(1, 201)]
    p_lines, sp, tp, start0 = paginate_lines_by_budget(sample_lines, page=1, max_chars=2800, max_items=80)
    assert tp >= 3 and sp == 1 and start0 == 0
    for p in range(1, tp + 1):
        tp_text, _ = build_task_detail_view("dl_200", page=p, mode="all")
        assert len(tp_text) <= TG_TEXT_LIMIT
        assert has_balanced_blockquotes(tp_text)

    # 3) Cloud tasks with 18 items -> all 18 listed in collapsible blockquote, quick buttons capped at 10
    reset_panel_states()
    fake_115 = MagicMock()
    fake_115.get_offline_tasks_by_page.return_value = {
        "count": 18,
        "page_count": 1,
        "tasks": [
            {"info_hash": f"h{i}", "name": f"CloudMovie_{i:02d}.mkv", "status": 2, "percentDone": 100, "url": f"magnet:?xt=urn:btih:{i:040x}"}
            for i in range(1, 19)
        ],
    }
    init.openapi_115 = fake_115
    c_text, c_markup = build_cloud_tasks_view(chat_id=200, page=1)
    assert len(c_text) <= TG_TEXT_LIMIT
    assert "<blockquote expandable>" in c_text
    assert has_balanced_blockquotes(c_text)
    assert "CloudMovie_01.mkv" in c_text and "CloudMovie_18.mkv" in c_text
    manage_btns = [btn.text for row in c_markup.inline_keyboard for btn in row if btn.text.startswith("管理 #")]
    assert len(manage_btns) == 10

    # 4) Status text with >= 3 directories/quota details -> collapsible & balanced
    fake_115.get_user_info.return_value = {
        "user_id": 1001,
        "user_name": "DemoUser",
        "vip_info": {"level_name": "VIP", "expire": 253402271999},
        "rt_space_info": {
            "all_total": {"size_format": "10TB"},
            "all_use": {"size_format": "2TB"},
            "all_remain": {"size_format": "8TB"},
        },
    }
    fake_115.get_quota_info.return_value = {
        "count": 5000,
        "used": 100,
        "surplus": 4900,
        "package": [
            {"name": "月度配额", "expire_info": [{"surplus": 4900, "expire_time": 1900000000}]}
        ],
    }
    init.bot_config = {
        "category_folder": [
            {
                "name": "media",
                "display_name": "影视",
                "path_map": [
                    {"name": f"分类{i}", "path": f"/Media/Cat{i}"} for i in range(1, 6)
                ],
            }
        ]
    }
    s_text = build_status_text(42)
    assert len(s_text) <= TG_TEXT_LIMIT
    assert "<blockquote expandable>" in s_text
    assert has_balanced_blockquotes(s_text)
    assert "/Media/Cat5" in s_text

    # 5) Help text -> collapsible, balanced, documents <100MB archive & smart password guessing
    h_text = build_help_text()
    assert len(h_text) <= TG_TEXT_LIMIT
    assert "<blockquote expandable>" in h_text
    assert has_balanced_blockquotes(h_text)
    assert "100MB" in h_text and ".7z" in h_text and "智能猜密" in h_text

    # 6) clip_html_lines_to_budget never splits inside HTML tags
    html_lines = [f"{i}. <code>Item_{i}_with_long_name</code>" for i in range(1, 50)]
    clipped = clip_html_lines_to_budget(html_lines, 200)
    assert len(clipped) <= 200
    assert clipped.count("<code>") == clipped.count("</code>")
    task_tracker.clear_tasks()


def test_message_queue_html_mode_and_batch_completion_collapsible_notification():
    init.logger = _DummyLogger()
    from app.utils import message_queue as mq

    # 1) message_queue honors parse_mode="HTML"
    async def _run_mq():
        mq.message_queue = None
        mq.global_loop = None
        mq.global_bot = None
        bot = MagicMock()
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=555))
        loop = asyncio.get_running_loop()
        with patch("app.utils.message_queue.Bot", return_value=bot):
            worker = asyncio.create_task(mq.queue_worker(loop, "123:TEST"))
            for _ in range(50):
                if mq.message_queue is not None and mq.global_loop is not None:
                    break
                await asyncio.sleep(0.01)
            ok = await asyncio.to_thread(
                mq.add_task_to_queue,
                100,
                None,
                "<b>完成</b>\n<blockquote expandable>1. ✅ MovieA</blockquote>",
                None,
                0,
                888,
                "HTML",
            )
            assert ok is True
            await asyncio.wait_for(mq.message_queue.join(), timeout=5)
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        return bot

    bot = asyncio.run(_run_mq())
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["parse_mode"] == "HTML"
    assert "<blockquote expandable>" in kwargs["text"]

    # 2) _download_tasks_batch_impl sends HTML collapsible summary for multi-link completion
    old_db = init.DB_FILE
    test_db = os.path.join(ROOT_DIR, "tmp", "_test_batch_html_notify.db")
    if os.path.exists(test_db):
        os.remove(test_db)
    init.DB_FILE = test_db
    try:
        from app.core.batch_task_manager import initialize_batch_task_tables
        initialize_batch_task_tables(reset_sql=True)
        init.bot_config = {"create_strm": False}
        m1 = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
        m2 = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
        fake_115 = MagicMock()
        fake_115.create_dir_for_file.return_value = True
        fake_115.offline_download_specify_path_batch.return_value = True
        fake_115.get_offline_tasks_for_links.return_value = [
            {"url": m1, "name": "Movie_One.mkv", "status": 2, "percentDone": 100, "info_hash": "1" * 40},
            {"url": m2, "name": "Movie_Two.mkv", "status": 2, "percentDone": 100, "info_hash": "2" * 40},
        ]
        fake_115.clear_cloud_task.return_value = True
        init.openapi_115 = fake_115

        queued_calls = []
        with patch("app.utils.message_queue.add_task_to_queue", side_effect=lambda *a, **kw: queued_calls.append((a, kw))), \
             patch("app.handlers.download_handler.time.sleep"), \
             patch("app.handlers.download_handler.notice_emby_scan_library"), \
             patch("app.core.batch_task_manager.generate_magnet_txt_file", return_value=True):
            _download_tasks_batch_impl(
                [{"link": m1}, {"link": m2}],
                "/115/Movies",
                42,
                custom_folder_name="合集A",
                tracker_id="dl_html_1",
                origin_message_id=777,
                notify_tg=True,
            )

        assert len(queued_calls) == 1
        _, qkw = queued_calls[0]
        assert qkw.get("parse_mode") == "HTML"
        assert "<blockquote expandable>" in qkw["message"]
        assert has_balanced_blockquotes(qkw["message"])
        assert "Movie_One.mkv" in qkw["message"] and "Movie_Two.mkv" in qkw["message"]
        detail_btn = qkw["keyboard"].inline_keyboard[0][0]
        assert get_button_style(detail_btn) == BTN_PRIMARY
    finally:
        init.DB_FILE = old_db
        if os.path.exists(test_db):
            os.remove(test_db)


# =====================================================================
# 3. Password candidate extraction rules
# =====================================================================

def test_password_candidate_extraction_rules():
    # 1) Keyword-followed password with Chinese period
    assert extract_password_candidates(["密码: secret123。"]) == ["secret123"]

    # 2) Domain password after keyword: preserves internal dots, cuts at Chinese period
    c2 = extract_password_candidates(["密码：www.demo-site.example。"])
    assert c2[0] == "www.demo-site.example"
    assert "demo-site.example" in c2

    # 3) Keyword followed by space or trailing English period
    assert extract_password_candidates(["密码: foo.bar.net 欢迎使用"])[0] == "foo.bar.net"
    assert extract_password_candidates(["密码：abc123."]) == ["abc123"]
    assert extract_password_candidates(["解压密码：「my.pass-2026」"]) == ["my.pass-2026"]

    # 4) URL & bare domain extraction + strict exclusion of pseudo-domain file extensions & versions
    c4 = extract_password_candidates([
        "访问 https://www.sub.example.org/dl 获取更多，附件 readme.txt video.mp4 part1.rar "
        "bundle.tar.gz setup.exe sheet.xlsx list.csv page.html v1.0.2 192.168.1.1"
    ])
    assert c4 == ["www.sub.example.org", "sub.example.org"]

    # 5) Keyword candidates ALWAYS precede domain candidates
    c5 = extract_password_candidates([
        "来源 https://site-a.example.com 附注：解压码=RealKey99！"
    ])
    assert c5[0] == "RealKey99"
    assert "site-a.example.com" in c5

    # 6) Strict 20-candidate cap
    many_domains = " ".join(f"d{i}.example.org" for i in range(1, 40))
    c6 = extract_password_candidates([many_domains])
    assert len(c6) == 20


# =====================================================================
# 4. Real archive parsing (ZIP, TAR/TAR.GZ/TAR.XZ, 7Z, Encrypted ZIP/7Z, Mock RAR)
# =====================================================================

def _make_sample_torrent_bytes(name: str = "SampleTorrent.mp4") -> bytes:
    name_b = name.encode("utf-8")
    info = b"d6:lengthi12345e4:name" + str(len(name_b)).encode() + b":" + name_b + b"12:piece lengthi16384e6:pieces0:e"
    return b"d4:info" + info + b"e"


def test_real_zip_selective_extraction_gbk_and_dedup():
    m1_lower = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Movie1"
    m1_upper = "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567"
    m2 = "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98"
    e1 = "ed2k://|file|Clip.mp4|1024|0123456789abcdef0123456789abcdef|/"
    torrent_bytes = _make_sample_torrent_bytes("InnerTorrent.mkv")
    expected_torrent_hash = hashlib.sha1(torrent_bytes[len(b"d4:info"):-1]).hexdigest()

    with tempfile.TemporaryDirectory() as d:
        zpath = os.path.join(d, "mixed.zip")
        nested_buf = io.BytesIO()
        with zipfile.ZipFile(nested_buf, "w") as nzf:
            nzf.writestr("should_not_read.txt", "magnet:?xt=urn:btih:9999999999999999999999999999999999999999\n")

        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("dir/list.txt", f"标题\n{m1_lower}\n")
            zf.writestr("table.csv", f'id,url\n1,"{m1_upper}"\n2,"{m2}"\n')
            zf.writestr("page.html", f'<a href="{e1}">ed2k</a>')
            zf.writestr("movie.torrent", torrent_bytes)
            # Non-whitelist & nested archives (MUST NEVER be opened/extracted!)
            zf.writestr("big_video.mp4", b"\x00" * (2 * 1024 * 1024))
            zf.writestr("installer.exe", b"MZ" + b"\x00" * 1024)
            zf.writestr("nested/inner.zip", nested_buf.getvalue())
            # macOS junk (ignored)
            zf.writestr("__MACOSX/._list.txt", b"junk")

            # Add genuine Windows GBK-encoded Chinese filename (raw GBK bytes, UTF-8 flag bit 0x800 unset)
            class _GbkZipInfo(zipfile.ZipInfo):
                def _encodeFilenameFlags(self):
                    return self.filename.encode("gbk"), self.flag_bits & ~0x800

            gbk_info = _GbkZipInfo(filename="中文清单.txt")
            zf.writestr(gbk_info, f"{m2}\n".encode("utf-8"))

        opened_names = []
        orig_open = zipfile.ZipFile.open

        def _spy_open(self, name, *a, **kw):
            fname = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
            opened_names.append(fname)
            return orig_open(self, name, *a, **kw)

        with patch.object(zipfile.ZipFile, "open", _spy_open):
            res = parse_archive_links(zpath)

        assert res.archive_format == "zip"
        assert res.error_message == ""
        # Non-whitelist & nested files were NEVER opened/decompressed!
        assert not any(n.endswith((".mp4", ".exe", ".zip")) for n in opened_names)
        assert res.skipped_non_text_count == 2
        assert dict(res.skipped_ext_summary) == {".mp4": 1, ".exe": 1}
        assert res.nested_archives == ["nested/inner.zip"]
        assert "中文清单.txt" in res.parsed_files
        assert res.parsed_file_count == 5

        # Cross-file deduplication: m1_lower + m1_upper merged, m2 duplicated in csv + 中文清单 merged!
        urls = [u for _, u in res.links]
        assert len(urls) == 4  # m1, m2, e1, torrent
        assert res.dedup_removed_count == 2
        assert any(expected_torrent_hash in u for u in urls)
        assert not any("9999999999999999999999999999999999999999" in u for u in urls)


def test_real_tar_gz_and_tar_xz_with_path_traversal_and_symlink():
    m1 = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    m2 = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    with tempfile.TemporaryDirectory() as d:
        for mode, ext in (("w:gz", "pack.tar.gz"), ("w:xz", "pack.tar.xz")):
            tpath = os.path.join(d, ext)
            assert get_archive_base_name(ext) == "pack"
            with tarfile.open(tpath, mode) as tf:
                data1 = f"{m1}\n".encode("utf-8")
                ti1 = tarfile.TarInfo("../evil/../../links.txt")
                ti1.size = len(data1)
                tf.addfile(ti1, io.BytesIO(data1))

                data2 = f"{m2}\n".encode("utf-8")
                ti2 = tarfile.TarInfo("notes.md")
                ti2.size = len(data2)
                tf.addfile(ti2, io.BytesIO(data2))

                vid = b"FAKE_MP4" * 500
                ti3 = tarfile.TarInfo("clip.mp4")
                ti3.size = len(vid)
                tf.addfile(ti3, io.BytesIO(vid))

                sym = tarfile.TarInfo("passwd.txt")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "/etc/passwd"
                tf.addfile(sym)

            res = parse_archive_links(tpath, file_name=ext)
            assert res.archive_format == "tar"
            assert res.parsed_files == ["evil/links.txt", "notes.md"]
            assert res.skipped_non_text_count == 1
            assert dict(res.skipped_ext_summary) == {".mp4": 1}
            assert [u for _, u in res.links] == [m1, m2]


def test_real_7z_plain_and_encrypted_auto_unlock():
    m1 = "magnet:?xt=urn:btih:1212121212121212121212121212121212121212"
    m2 = "magnet:?xt=urn:btih:3434343434343434343434343434343434343434"

    with tempfile.TemporaryDirectory() as d:
        # 1) Plain 7z: selective extraction skips .mp4
        p_plain = os.path.join(d, "plain.7z")
        with py7zr.SevenZipFile(p_plain, "w") as z:
            z.writestr(f"{m1}\n".encode("utf-8"), "links.txt")
            z.writestr(b"VIDEO" * 10000, "movie.mp4")
        r_plain = parse_archive_links(p_plain)
        assert r_plain.archive_format == "7z"
        assert r_plain.parsed_files == ["links.txt"]
        assert r_plain.skipped_non_text_count == 1
        assert [u for _, u in r_plain.links] == [m1]

        # 2) Data-encrypted 7z unlocked by caption keyword password
        p_data_enc = os.path.join(d, "data_enc.7z")
        with py7zr.SevenZipFile(p_data_enc, "w", password="secret123") as z:
            z.set_encrypted_header(False)
            z.writestr(f"{m1}\n".encode("utf-8"), "secret.txt")
        r_data = parse_archive_links(p_data_enc, caption="密码: secret123。")
        assert r_data.unlocked_by_password is True
        assert r_data.password_source_hint == "配文密码"
        assert [u for _, u in r_data.links] == [m1]

        # 3) Header-encrypted 7z unlocked by domain password from caption
        p_hdr_enc = os.path.join(d, "hdr_enc.7z")
        with py7zr.SevenZipFile(p_hdr_enc, "w", password="www.demo-site.example") as z:
            z.set_encrypted_header(True)
            z.writestr(f"{m2}\n".encode("utf-8"), "hidden/list.txt")
            z.writestr(b"EXE" * 100, "bad.exe")
        r_hdr = parse_archive_links(p_hdr_enc, caption="解压密码：www.demo-site.example。")
        assert r_hdr.header_encrypted is True
        assert r_hdr.unlocked_by_password is True
        assert r_hdr.skipped_non_text_count == 1
        assert [u for _, u in r_hdr.links] == [m2]

        # 4) Wrong password -> cleanly reports failed unlock
        r_fail = parse_archive_links(p_hdr_enc, caption="密码：wrongpass")
        assert r_fail.unlocked_by_password is False
        assert r_fail.password_tried_count == 1
        assert r_fail.links == []


def test_real_encrypted_zip_caption_stage2_unencrypted_domain_and_aes():
    m1 = "magnet:?xt=urn:btih:5656565656565656565656565656565656565656"
    m2 = "magnet:?xt=urn:btih:7878787878787878787878787878787878787878"

    with tempfile.TemporaryDirectory() as d:
        # 1) Mixed unencrypted readme (Stage 2 domain hint!) + ZipCrypto encrypted links.txt
        if shutil.which("zip"):
            plain_readme = os.path.join(d, "说明.txt")
            enc_links = os.path.join(d, "links.txt")
            with open(plain_readme, "w", encoding="utf-8") as f:
                f.write("更多资源请访问 https://www.sub.example.org 获取更多\n")
            with open(enc_links, "w", encoding="utf-8") as f:
                f.write(f"{m1}\n")

            z_stage2 = os.path.join(d, "stage2.zip")
            # First add encrypted links.txt using domain without www as password
            subprocess.run(["zip", "-j", "-P", "sub.example.org", z_stage2, enc_links], check=True, capture_output=True)
            # Then add unencrypted 说明.txt
            subprocess.run(["zip", "-j", z_stage2, plain_readme], check=True, capture_output=True)

            res = parse_archive_links(z_stage2)
            assert res.unlocked_by_password is True
            assert res.password_source_hint == "包内未加密文本域名"
            assert [u for _, u in res.links] == [m1]

            # 2) ZipCrypto encrypted ZIP with caption keyword password
            z_cap = os.path.join(d, "cap.zip")
            subprocess.run(["zip", "-j", "-P", "www.demo-site.example", z_cap, enc_links], check=True, capture_output=True)
            res_cap = parse_archive_links(z_cap, caption="密码：www.demo-site.example。")
            assert res_cap.unlocked_by_password is True
            assert res_cap.password_source_hint == "配文密码"
            assert [u for _, u in res_cap.links] == [m1]

        # 3) AES-256 encrypted ZIP via 7zz (tests stdlib NotImplementedError -> 7zz streaming fallback!)
        seven_z = shutil.which("7zz") or shutil.which("7z")
        if seven_z:
            aes_src = os.path.join(d, "aes_links.txt")
            with open(aes_src, "w", encoding="utf-8") as f:
                f.write(f"{m2}\n")
            z_aes = os.path.join(d, "aes.zip")
            subprocess.run(
                [seven_z, "a", "-tzip", "-mem=AES256", "-psecret123", z_aes, aes_src],
                check=True,
                capture_output=True,
            )
            res_aes = parse_archive_links(z_aes, caption="密码: secret123。")
            assert res_aes.unlocked_by_password is True
            assert [u for _, u in res_aes.links] == [m2]


def test_mock_rar_with_comment_and_stage2_unencrypted_hint():
    m1 = "magnet:?xt=urn:btih:abababababababababababababababababababab"

    class _FakeRarInfo:
        def __init__(self, filename, size, encrypted):
            self.filename = filename
            self.file_size = size
            self._enc = encrypted

        def is_dir(self): return False
        def is_symlink(self): return False
        def needs_password(self): return self._enc

    class _FakeRarFile:
        def __init__(self, path):
            self.comment = "来自 https://www.comment-site.example 分享"
            self._infos = [
                _FakeRarInfo("readme.txt", 120, False),
                _FakeRarInfo("secret.txt", 120, True),
                _FakeRarInfo("video.mkv", 50_000_000, False),
            ]
            self.opened = []

        def __enter__(self): return self
        def __exit__(self, *a): pass
        def infolist(self): return self._infos
        def needs_password(self): return True

        def open(self, info, mode="r", pwd=None):
            self.opened.append((info.filename, pwd))
            if info.filename == "readme.txt":
                return io.BytesIO("密码：sub.inner.org。".encode("utf-8"))
            if info.filename == "secret.txt":
                if pwd == "sub.inner.org":
                    return io.BytesIO(f"{m1}\n".encode("utf-8"))
                raise rarfile.RarWrongPassword("wrong")
            raise AssertionError("video.mkv must never be extracted!")

    with tempfile.TemporaryDirectory() as d:
        fake_rar_path = os.path.join(d, "pack.rar")
        # Write valid RAR5 magic header
        with open(fake_rar_path, "wb") as f:
            f.write(b"Rar!\x1a\x07\x01\x00" + b"\x00" * 64)

        fake_rf = _FakeRarFile(fake_rar_path)
        with patch("app.utils.archive_link_parser.rarfile.RarFile", return_value=fake_rf), \
             patch("app.utils.archive_link_parser.configure_rarfile_backend", return_value="7zz"):
            res = parse_archive_links(fake_rar_path, file_name="pack.rar")

        assert res.archive_format == "rar"
        assert res.unlocked_by_password is True
        assert res.password_source_hint == "包内未加密文本密码"
        assert res.skipped_non_text_count == 1
        assert dict(res.skipped_ext_summary) == {".mkv": 1}
        assert [u for _, u in res.links] == [m1]
        assert not any(fn == "video.mkv" for fn, _ in fake_rf.opened)


def test_zip_bomb_single_member_and_total_extracted_guards():
    m1 = "magnet:?xt=urn:btih:cdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcd"

    with tempfile.TemporaryDirectory() as d:
        # 1) Single member > 10MB (highly compressed zeros, tiny ZIP on disk!)
        bomb1 = os.path.join(d, "single_bomb.zip")
        with zipfile.ZipFile(bomb1, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("good.txt", f"{m1}\n")
            zf.writestr("huge.txt", b"0" * (11 * 1024 * 1024))
        assert os.path.getsize(bomb1) < 200_000  # tiny compressed archive!
        r1 = parse_archive_links(bomb1)
        assert "huge.txt" in r1.skipped_oversize
        assert r1.parsed_files == ["good.txt"]
        assert [u for _, u in r1.links] == [m1]

        # 2) Cumulative > 50MB across 7 members of 8MB each (each <= 10MB, total 56MB > 50MB!)
        bomb2 = os.path.join(d, "total_bomb.zip")
        payload_8mb = (f"{m1}\n".encode("utf-8")) + (b" " * (8 * 1024 * 1024))
        with zipfile.ZipFile(bomb2, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(1, 8):
                zf.writestr(f"part{i}.txt", payload_8mb)
        assert os.path.getsize(bomb2) < 500_000
        r2 = parse_archive_links(bomb2)
        assert r2.truncated_reason == "total_bytes_limit"
        assert r2.parsed_file_count <= 6
        assert [u for _, u in r2.links] == [m1]


# =====================================================================
# 5. Size gate (>=100MB) & 20MB~100MB Telethon Bot downloader routing
# =====================================================================

def test_archive_size_gate_and_downloader_routing():
    init.logger = _DummyLogger()
    old_cfg_dir = init.CONFIG
    with tempfile.TemporaryDirectory() as cfg_dir, tempfile.TemporaryDirectory() as tmp_dir:
        init.CONFIG = cfg_dir
        init.bot_config = {
            "tg_api_id": 123456,
            "tg_api_hash": "demo_api_hash_placeholder",
            "bot_token": "123456:demo_token_placeholder",
        }
        dest = os.path.join(tmp_dir, "out.zip")

        # 1) >= 100MB rejected immediately with ZERO Bot API / Telethon calls
        bot = MagicMock()
        bot.get_file = AsyncMock()
        doc_100mb = MagicMock(file_id="f100", file_name="huge.zip", file_size=MAX_ARCHIVE_SIZE_BYTES)
        with patch("app.utils.tg_file_downloader.TelegramClient") as mock_tc:
            with pytest.raises(FileTooLargeError):
                asyncio.run(download_telegram_document_to_path(bot, doc_100mb, dest, chat_id=100, message_id=1))
            bot.get_file.assert_not_awaited()
            mock_tc.assert_not_called()

        # 2) <= 19.5MB uses Bot API
        async def _fake_dl_drive(custom_path):
            with open(custom_path, "wb") as f:
                f.write(b"PK\x03\x04small")
        fake_tg_file = MagicMock(download_to_drive=AsyncMock(side_effect=_fake_dl_drive))
        bot.get_file = AsyncMock(return_value=fake_tg_file)
        doc_small = MagicMock(file_id="f1", file_name="small.zip", file_size=5 * 1024 * 1024)
        saved_p, method = asyncio.run(download_telegram_document_to_path(bot, doc_small, dest, chat_id=100, message_id=2))
        assert method == "bot_api"
        assert saved_p == dest
        bot.get_file.assert_awaited_once_with("f1")

        # 3) > 19.5MB and < 100MB skips Bot API completely and uses Telethon Bot with bot_mtproto.session!
        bot.get_file.reset_mock()
        created_sessions = []

        class _FakeTelethonClient:
            def __init__(self, session_path, api_id, api_hash):
                created_sessions.append((session_path, api_id, api_hash))
                self._connected = False

            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self): return MagicMock(id=123456)
            async def start(self, bot_token=None):
                assert bot_token == "123456:demo_token_placeholder"
                self._connected = True
            async def disconnect(self):
                self._connected = False
            async def get_messages(self, entity, ids=None):
                return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=20))
            async def iter_download(self, media, **kwargs):
                yield b"PK\x03\x04large_payload"

        dest_big = os.path.join(tmp_dir, "big.zip")
        doc_35mb = MagicMock(file_id="f35", file_name="big.zip", file_size=35 * 1024 * 1024)

        async def _run_large():
            with patch("app.utils.tg_file_downloader.TelegramClient", _FakeTelethonClient):
                res = await download_telegram_document_to_path(bot, doc_35mb, dest_big, chat_id=100, message_id=3)
                await close_bot_mtproto_client()
                return res

        saved_big, method_big = asyncio.run(_run_large())
        assert method_big == "telethon_bot"
        assert saved_big == dest_big
        bot.get_file.assert_not_awaited()
        assert len(created_sessions) == 1
        assert created_sessions[0][0] == os.path.join(cfg_dir, "bot_mtproto_123456.session")
        assert "user_session.session" not in created_sessions[0][0]

        # 4) Missing tg_api_id / tg_api_hash -> clear LargeFileDownloadUnavailableError
        init.bot_config = {"bot_token": "123456:demo_token_placeholder"}
        with pytest.raises(LargeFileDownloadUnavailableError):
            asyncio.run(download_telegram_document_to_path(bot, doc_35mb, dest_big, chat_id=100, message_id=4))
    init.CONFIG = old_cfg_dir


# =====================================================================
# 6. End-to-end Telegram handler tests for archives
# =====================================================================

def test_handle_txt_file_end_to_end_archive_flows():
    init.logger = _DummyLogger()
    init.bot_config = {
        "allowed_user": [42],
        "file_confirm_auto_timeout_sec": 0,
        "category_folder": [
            {"name": "movies", "display_name": "电影", "path_map": [{"name": "电影", "path": "/115/Movies"}]}
        ],
    }
    init.TEMP = os.path.join(ROOT_DIR, "tmp")
    os.makedirs(init.TEMP, exist_ok=True)
    init.pending_file_confirmations = {}
    reset_panel_states()
    clear_user_last_save_path()
    remember_user_last_save_path(42, "/115/Movies")

    fake_115 = MagicMock()
    fake_115.get_quota_info.return_value = {"count": 5000, "used": 20}
    init.openapi_115 = fake_115

    # Filters route archives to LINK_DOCUMENT_FILTER and NOT DOWNLOAD_LINK_FILTER
    arch_msg_probe = MagicMock(
        text=None,
        caption="密码: abc magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        document=MagicMock(file_name="pack.tar.gz", mime_type="application/gzip"),
        entities=[],
        caption_entities=[],
    )
    assert is_supported_archive_document(arch_msg_probe.document) is True
    assert LINK_DOCUMENT_FILTER.filter(arch_msg_probe) is True
    assert DOWNLOAD_LINK_FILTER.filter(arch_msg_probe) is False

    # Case A: >= 100MB archive rejected immediately before any download!
    bot = MagicMock(get_file=AsyncMock(), set_message_reaction=AsyncMock(return_value=True))
    msg_100 = MagicMock(
        message_id=10,
        from_user=MagicMock(id=42),
        caption="",
        document=MagicMock(file_id="f100", file_name="too_big.zip", file_size=105 * 1024 * 1024, mime_type="application/zip"),
        reply_text=AsyncMock(),
    )
    asyncio.run(handle_txt_file(
        MagicMock(message=msg_100, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
        MagicMock(bot=bot, user_data={}),
    ))
    bot.get_file.assert_not_awaited()
    assert "小于 100MB" in msg_100.reply_text.await_args.args[0]
    assert bot.set_message_reaction.await_args.kwargs["reaction"] == [ReactionTypeEmoji(REACTION_ERROR)]

    # Case B: Valid multi-link ZIP with .mp4 skipped -> sends HTML preview TXT + balanced blockquote + <=1024 caption + 3-color buttons
    m1 = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111"
    m2 = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("a.txt", f"{m1}\n")
        zf.writestr("b.txt", f"{m2}\n{m1}\n")
        zf.writestr("sample.mp4", b"\x00" * 1024)
    zbytes = zbuf.getvalue()

    async def _dl_drive(custom_path):
        with open(custom_path, "wb") as f:
            f.write(zbytes)

    sent_docs = []

    async def _cap_doc(**kwargs):
        sent_docs.append({
            "filename": kwargs["filename"],
            "caption": kwargs["caption"],
            "parse_mode": kwargs.get("parse_mode"),
            "reply_markup": kwargs["reply_markup"],
            "content": kwargs["document"].read().decode("utf-8"),
        })
        return MagicMock(message_id=601)

    bot_ok = MagicMock(
        get_file=AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock(side_effect=_dl_drive))),
        send_document=AsyncMock(side_effect=_cap_doc),
        set_message_reaction=AsyncMock(return_value=True),
    )
    msg_ok = MagicMock(
        message_id=11,
        from_user=MagicMock(id=42),
        caption="",
        document=MagicMock(file_id="f_ok", file_name="合集.tar.zip", file_size=len(zbytes), mime_type="application/zip"),
        forward_origin=None,
        forward_date=None,
        date=datetime(2026, 11, 24, 19, 10, tzinfo=timezone.utc),
        reply_text=AsyncMock(),
    )
    asyncio.run(handle_txt_file(
        MagicMock(message=msg_ok, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
        MagicMock(bot=bot_ok, user_data={}),
    ))
    assert len(sent_docs) == 1
    doc_sent = sent_docs[0]
    assert doc_sent["filename"] == "合集.tar+2V+20261125_0310.txt"
    assert doc_sent["parse_mode"] == "html"
    assert len(doc_sent["caption"]) <= TG_CAPTION_LIMIT
    assert "<blockquote expandable>" in doc_sent["caption"]
    assert has_balanced_blockquotes(doc_sent["caption"])
    assert ".mp4×1" in doc_sent["caption"]
    assert "移除重复 1 条" in doc_sent["caption"]
    assert m1 in doc_sent["content"] and m2 in doc_sent["content"]
    btn_styles = _btn_map(doc_sent["reply_markup"])
    assert btn_styles["✅ 确认下载至默认文件夹"][1] == BTN_SUCCESS
    assert btn_styles["📂 确认并下载至其他文件夹"][1] == BTN_PRIMARY
    assert btn_styles["❌ 取消下载"][1] == BTN_DANGER

    # Case C: Video-only ZIP -> zero extraction & clear HTML report
    vbuf = io.BytesIO()
    with zipfile.ZipFile(vbuf, "w") as zf:
        zf.writestr("only_movie.mp4", b"\x00" * 512)
    vbytes = vbuf.getvalue()

    async def _dl_vid(custom_path):
        with open(custom_path, "wb") as f:
            f.write(vbytes)

    bot_v = MagicMock(
        get_file=AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock(side_effect=_dl_vid))),
        set_message_reaction=AsyncMock(return_value=True),
    )
    msg_v = MagicMock(
        message_id=12,
        from_user=MagicMock(id=42),
        caption="",
        document=MagicMock(file_id="f_v", file_name="videos.zip", file_size=len(vbytes), mime_type="application/zip"),
        reply_text=AsyncMock(),
    )
    asyncio.run(handle_txt_file(
        MagicMock(message=msg_v, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
        MagicMock(bot=bot_v, user_data={}),
    ))
    v_reply = msg_v.reply_text.await_args.args[0]
    assert msg_v.reply_text.await_args.kwargs.get("parse_mode") == "html"
    assert "已跳过解压" in v_reply
    assert "<blockquote expandable>" in v_reply and has_balanced_blockquotes(v_reply)

    # Case D: Wrong-password encrypted 7z -> clear password guidance HTML + REACTION_ERROR
    enc_7z_path = os.path.join(init.TEMP, "_test_locked_e2e.7z")
    try:
        with py7zr.SevenZipFile(enc_7z_path, "w", password="real_secret_password") as z:
            z.set_encrypted_header(True)
            z.writestr(f"{m1}\n".encode("utf-8"), "links.txt")
        with open(enc_7z_path, "rb") as f:
            locked_bytes = f.read()
    finally:
        if os.path.exists(enc_7z_path):
            os.remove(enc_7z_path)

    async def _dl_locked(custom_path):
        with open(custom_path, "wb") as f:
            f.write(locked_bytes)

    bot_l = MagicMock(
        get_file=AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock(side_effect=_dl_locked))),
        set_message_reaction=AsyncMock(return_value=True),
    )
    msg_l = MagicMock(
        message_id=13,
        from_user=MagicMock(id=42),
        caption="密码: wrong_guess",
        document=MagicMock(file_id="f_l", file_name="locked.7z", file_size=len(locked_bytes), mime_type="application/x-7z-compressed"),
        reply_text=AsyncMock(),
    )
    asyncio.run(handle_txt_file(
        MagicMock(message=msg_l, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
        MagicMock(bot=bot_l, user_data={}),
    ))
    l_reply = msg_l.reply_text.await_args.args[0]
    assert msg_l.reply_text.await_args.kwargs.get("parse_mode") == "html"
    assert "已加密" in l_reply and "密码:xxx" in l_reply
    assert "<blockquote expandable>" in l_reply and has_balanced_blockquotes(l_reply)
    assert bot_l.set_message_reaction.await_args.kwargs["reaction"] == [ReactionTypeEmoji(REACTION_ERROR)]

    # Case E: Single-link archive -> direct submit using remembered path with concise archive note
    sbuf = io.BytesIO()
    with zipfile.ZipFile(sbuf, "w") as zf:
        zf.writestr("one.txt", f"{m1}\n")
    sbytes = sbuf.getvalue()

    async def _dl_single(custom_path):
        with open(custom_path, "wb") as f:
            f.write(sbytes)

    bot_s = MagicMock(
        get_file=AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock(side_effect=_dl_single))),
        send_message=AsyncMock(return_value=MagicMock(message_id=700)),
        set_message_reaction=AsyncMock(return_value=True),
    )
    msg_s = MagicMock(
        message_id=14,
        from_user=MagicMock(id=42),
        caption="",
        document=MagicMock(file_id="f_s", file_name="single.zip", file_size=len(sbytes), mime_type="application/zip"),
        forward_origin=None,
        forward_date=None,
        date=datetime(2026, 11, 24, 19, 10, tzinfo=timezone.utc),
        reply_text=AsyncMock(),
    )
    with patch("app.handlers.download_handler.download_executor.submit") as mock_submit:
        asyncio.run(handle_txt_file(
            MagicMock(message=msg_s, effective_user=MagicMock(id=42), effective_chat=MagicMock(id=100)),
            MagicMock(bot=bot_s, user_data={}),
        ))
        mock_submit.assert_called_once()
        assert len(mock_submit.call_args.args[1]) == 1
    assert "压缩包解析" in bot_s.send_message.await_args.kwargs["text"]
    clear_user_last_save_path()


def test_bot_api_file_too_big_fallback_and_other_handler_button_colors():
    init.logger = _DummyLogger()
    # 1) Bot API throws "File is too big" even when size <= 19.5MB -> falls back to Telethon Bot
    old_cfg_dir = init.CONFIG
    with tempfile.TemporaryDirectory() as cfg_dir, tempfile.TemporaryDirectory() as tmp_dir:
        init.CONFIG = cfg_dir
        init.bot_config = {
            "allowed_user": [42],
            "tg_api_id": 654321,
            "tg_api_hash": "demo_hash_placeholder",
            "bot_token": "654321:demo_token_placeholder",
            "category_folder": [
                {"name": "movies", "display_name": "电影", "path_map": [{"name": "默认", "path": "/Movies"}]}
            ],
        }
        bot = MagicMock(get_file=AsyncMock(side_effect=Exception("Bad Request: file is too big")))
        dest = os.path.join(tmp_dir, "fb.zip")
        doc = MagicMock(file_id="f_fb", file_name="fb.zip", file_size=18 * 1024 * 1024)

        class _FakeTC:
            def __init__(self, session_path, api_id, api_hash):
                self._c = False
            def is_connected(self): return self._c
            async def is_user_authorized(self): return True
            async def get_me(self): return MagicMock(id=654321)
            async def start(self, bot_token=None): self._c = True
            async def disconnect(self): self._c = False
            async def get_messages(self, entity, ids=None): return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=10))
            async def iter_download(self, media, **kwargs):
                yield b"PK\x03\x04fb"

        async def _run_fb():
            with patch("app.utils.tg_file_downloader.TelegramClient", _FakeTC):
                res = await download_telegram_document_to_path(bot, doc, dest, chat_id=100, message_id=9)
                await close_bot_mtproto_client()
                return res

        saved, method = asyncio.run(_run_fb())
        assert method == "telethon_bot"
        assert os.path.exists(saved)

        # 2) Verify sync / av semantic colors (Aria2 removed per P3-02)
        from app.handlers.sync_handler import sync_strm_files
        from app.handlers.av_download_handler import start_av_command

        init.bot_session = {"av_last_save": "/AV"}
        bot_ui = MagicMock(send_message=AsyncMock())
        upd_sync = MagicMock(
            message=MagicMock(from_user=MagicMock(id=42), reply_text=AsyncMock()),
            effective_chat=MagicMock(id=100),
        )
        asyncio.run(sync_strm_files(upd_sync, MagicMock(bot=bot_ui)))
        sync_map = _btn_map(bot_ui.send_message.await_args.kwargs["reply_markup"])
        assert sync_map["退出"][1] == BTN_DANGER
        assert sync_map["📁 电影"][1] is None

        bot_ui.send_message.reset_mock()
        upd_av = MagicMock(
            message=MagicMock(from_user=MagicMock(id=42), reply_text=AsyncMock()),
            effective_chat=MagicMock(id=100),
        )
        asyncio.run(start_av_command(upd_av, MagicMock(bot=bot_ui, args=["SSIS-001"], user_data={})))
        av_map = _btn_map(bot_ui.send_message.await_args.kwargs["reply_markup"])
        assert av_map["📁 上次保存: /AV"][1] == BTN_SUCCESS
        assert av_map["取消"][1] == BTN_DANGER
    init.CONFIG = old_cfg_dir


def test_batch_group_detail_collapsible_and_buttons():
    init.logger = _DummyLogger()
    old_db = init.DB_FILE
    test_db = os.path.join(ROOT_DIR, "tmp", "_test_bg_detail_fold.db")
    if os.path.exists(test_db):
        os.remove(test_db)
    init.DB_FILE = test_db
    try:
        from app.core import batch_task_manager as btm
        btm.initialize_batch_task_tables(reset_sql=True)
        links_45 = [{"link": f"magnet:?xt=urn:btih:{i:040x}"} for i in range(1, 46)]
        gid = btm.create_batch_task_group("Batch45", "/dl", 45, chat_id=100, origin_message_id=1)
        btm.save_batch_task_items(gid, links_45)
        btm.update_task_item_status(links_45[0]["link"], gid, "failed", "FailedOne.mkv")
        for item in links_45[1:]:
            btm.update_task_item_status(item["link"], gid, "success", f"Ok_{item['link'][-4:]}.mkv")
        btm.update_task_group_counts(gid)

        text, markup = build_batch_group_detail_view(gid, page=1, mode="all", back="all")
        assert len(text) <= TG_TEXT_LIMIT
        assert "<blockquote expandable>" in text and has_balanced_blockquotes(text)
        assert "共 45 条" in text
        bm = _btn_map(markup)
        assert bm["🔄 立即重试"][1] == BTN_PRIMARY
        assert bm["🗑 删除记录"][1] == BTN_DANGER
        assert bm["⬅️ 返回任务队列"][1] is None
    finally:
        init.DB_FILE = old_db
        if os.path.exists(test_db):
            os.remove(test_db)


# =====================================================================
# 7. P1-09 & P1-10 hardening regression tests (TAR, solid 7z, RAR, MTProto)
# =====================================================================

def test_tar_streaming_bomb_sparse_entry_cap_and_timeout():
    """P1-09 (TAR): streaming r|*, never calls getmembers(), catches bomb/timeout cleanly, skips sparse, enforces entry cap."""
    import gzip
    import time
    from app.utils import archive_link_parser as alp

    m1 = "magnet:?xt=urn:btih:1010101010101010101010101010101010101010"

    with tempfile.TemporaryDirectory() as d:
        # 1) Compressed .tar.gz bomb (20MB zeros in non-whitelist file -> ~20KB compressed) with 1MB limit
        bomb_tgz = os.path.join(d, "bomb.tar.gz")
        raw_tar = io.BytesIO()
        with tarfile.open(fileobj=raw_tar, mode="w") as tf:
            txt_bytes = f"{m1}\n".encode("utf-8")
            ti0 = tarfile.TarInfo("first.txt")
            ti0.size = len(txt_bytes)
            tf.addfile(ti0, io.BytesIO(txt_bytes))

            ti1 = tarfile.TarInfo("huge.bin")
            ti1.size = 20 * 1024 * 1024
            tf.addfile(ti1, io.BytesIO(b"\x00" * (20 * 1024 * 1024)))
        with gzip.open(bomb_tgz, "wb") as gf:
            gf.write(raw_tar.getvalue())
        assert os.path.getsize(bomb_tgz) < 100_000

        with patch.object(tarfile.TarFile, "getmembers", side_effect=AssertionError("getmembers() must not be called!")):
            res_bomb = parse_archive_links(bomb_tgz, max_total_extracted_bytes=1 * 1024 * 1024)
        assert res_bomb.truncated_reason == "total_bytes_limit"
        assert res_bomb.error_message == ""
        assert [u for _, u in res_bomb.links] == [m1]

        # 2) TAR streaming timeout -> caught cleanly, no internal _TimeoutLimitError escapes!
        orig_read = alp._BoundedTarStream.read

        def _slow_read(self, size=-1):
            time.sleep(0.03)
            return orig_read(self, size)

        with patch.object(alp._BoundedTarStream, "read", _slow_read):
            res_to = parse_archive_links(bomb_tgz, timeout_sec=0.05)
        assert res_to.truncated_reason == "timeout"
        assert res_to.error_message == ""

        # 3) Sparse member skipped (member.issparse() == True)
        sparse_tar = os.path.join(d, "sparse.tar")
        with tarfile.open(sparse_tar, "w") as tf:
            ti_s = tarfile.TarInfo("fake_sparse.txt")
            ti_s.size = len(txt_bytes)
            tf.addfile(ti_s, io.BytesIO(txt_bytes))
            ti_ok = tarfile.TarInfo("real.txt")
            ti_ok.size = len(txt_bytes)
            tf.addfile(ti_ok, io.BytesIO(txt_bytes))

        orig_issparse = tarfile.TarInfo.issparse
        with patch.object(tarfile.TarInfo, "issparse", lambda self: True if self.name == "fake_sparse.txt" else orig_issparse(self)):
            res_sp = parse_archive_links(sparse_tar)
        assert res_sp.parsed_files == ["real.txt"]

        # 4) Entry scan cap (MAX_TAR_SCAN_ENTRIES)
        many_tgz = os.path.join(d, "many.tar.gz")
        with tarfile.open(many_tgz, "w:gz") as tf:
            for i in range(15):
                ti = tarfile.TarInfo(f"f{i}.txt")
                ti.size = len(txt_bytes)
                tf.addfile(ti, io.BytesIO(txt_bytes))
        with patch.object(alp, "MAX_TAR_SCAN_ENTRIES", 5):
            res_cap = parse_archive_links(many_tgz)
        assert res_cap.truncated_reason == "file_count_limit"
        assert res_cap.parsed_file_count <= 5


def test_solid_7z_max_extract_size_and_prefix_budget():
    """P1-09 (7z): file-stream open disables parallel=True, max_extract_size catches solid bomb, zf.list() caps prefix bytes."""
    from app.utils import archive_link_parser as alp

    m1 = "magnet:?xt=urn:btih:2020202020202020202020202020202020202020"

    with tempfile.TemporaryDirectory() as d:
        solid_7z = os.path.join(d, "solid_bomb.7z")
        # Write 3MB non-whitelist zero-filled blob BEFORE links.txt in a solid 7z stream
        with py7zr.SevenZipFile(solid_7z, "w") as z:
            z.writestr(b"\x00" * (3 * 1024 * 1024), "00_pad.mp4")
            z.writestr(f"{m1}\n".encode("utf-8"), "01_links.txt")
        assert os.path.getsize(solid_7z) < 50_000

        # 1) max_extract_size (1MB) triggers py7zr DecompressionBombError -> truncated_reason='total_bytes_limit'
        seen_init_args = []
        orig_szf = py7zr.SevenZipFile

        def _spy_szf(file, mode="r", **kw):
            seen_init_args.append((isinstance(file, (io.IOBase, io.BufferedReader)), kw.get("max_extract_size"), kw.get("blocksize")))
            return orig_szf(file, mode, **kw)

        with patch("app.utils.archive_link_parser.py7zr.SevenZipFile", side_effect=_spy_szf):
            res_bomb = parse_archive_links(solid_7z, max_total_extracted_bytes=1 * 1024 * 1024)

        assert res_bomb.truncated_reason == "total_bytes_limit"
        assert res_bomb.error_message == ""
        assert res_bomb.links == []
        # Verify file stream (disabling parallel=True), max_extract_size, and 1MB blocksize were passed
        assert any(is_fp and msz == 1 * 1024 * 1024 and bsz == 1024 * 1024 for is_fp, msz, bsz in seen_init_args)

        # 2) Pre-check via zf.list() prefix non-whitelist budget skips target without decompressing
        with patch.object(alp, "SOLID_7Z_MAX_PREFIX_BYTES", 1 * 1024 * 1024):
            with patch.object(py7zr.SevenZipFile, "extract", side_effect=AssertionError("must skip before extract!")):
                res_prefix = parse_archive_links(solid_7z)
        assert res_prefix.error_message == ""
        assert res_prefix.truncated_reason == "total_bytes_limit"
        assert res_prefix.skipped_non_text_count == 1
        assert res_prefix.links == []


def test_rar_pipe_timeout_kill_hack_tmp_dir_and_kdf_cap():
    """P1-09 (RAR): PipeReader select timeout kills subprocess before close(), HACK_TMP_DIR=init.TEMP, RAR5 kdf>18 caps guesses."""
    import time

    init.TEMP = os.path.join(ROOT_DIR, "tmp")
    os.makedirs(init.TEMP, exist_ok=True)

    with tempfile.TemporaryDirectory() as d:
        fake_rar = os.path.join(d, "slow.rar")
        with open(fake_rar, "wb") as f:
            f.write(b"Rar!\x1a\x07\x01\x00" + b"\x00" * 64)

        # 1) PipeReader subprocess hanging on stdout -> select timeout kills subprocess immediately without wait() deadlock!
        spawned_procs = []

        class _FakeHangingPipeStream:
            def __init__(self):
                self._proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                spawned_procs.append(self._proc)
                self._returncode = 0
                self._remain = 100
                self._md_context = None
                self._inf = None

            def __enter__(self): return self
            def __exit__(self, *a): self.close()
            def close(self):
                # Emulate rarfile.PipeReader._close_proc() unbounded wait() if _proc wasn't killed & cleared!
                if self._proc is not None:
                    self._proc.wait()

        class _FakeHangingRarInfo:
            filename = "hang.txt"
            file_size = 100
            def is_dir(self): return False
            def is_symlink(self): return False
            def needs_password(self): return False

        class _FakeHangingRarFile:
            comment = None
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def infolist(self): return [_FakeHangingRarInfo()]
            def needs_password(self): return False
            def open(self, info, mode="r", pwd=None): return _FakeHangingPipeStream()

        t0 = time.monotonic()
        with patch("app.utils.archive_link_parser.rarfile.RarFile", return_value=_FakeHangingRarFile()), \
             patch("app.utils.archive_link_parser.configure_rarfile_backend", return_value="unrar"):
            res_hang = parse_archive_links(fake_rar, file_name="slow.rar", timeout_sec=0.15)
        elapsed = time.monotonic() - t0

        assert res_hang.truncated_reason == "timeout"
        assert elapsed < 3.0, f"RAR subprocess kill took too long ({elapsed:.2f}s)"
        assert len(spawned_procs) == 1
        assert spawned_procs[0].poll() is not None  # Subprocess was killed & reaped!
        assert rarfile.HACK_TMP_DIR == init.TEMP

        # 2) RAR5 kdf_count > 18 caps password candidates to 3
        class _FakeHighKdfInfo:
            filename = "secret.txt"
            file_size = 64
            file_encryption = (0, 0, 20, b"", b"", b"")  # kdf_count = 20 (> 18)
            def is_dir(self): return False
            def is_symlink(self): return False
            def needs_password(self): return True

        class _FakeHighKdfRarFile:
            comment = None
            def __init__(self):
                self.tried = []
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def infolist(self): return [_FakeHighKdfInfo()]
            def needs_password(self): return True
            def open(self, info, mode="r", pwd=None):
                self.tried.append(pwd)
                raise rarfile.RarWrongPassword("wrong")

        fake_kdf_rf = _FakeHighKdfRarFile()
        many_domains = " ".join(f"d{i}.example.org" for i in range(1, 12))
        with patch("app.utils.archive_link_parser.rarfile.RarFile", return_value=fake_kdf_rf), \
             patch("app.utils.archive_link_parser.configure_rarfile_backend", return_value="unrar"):
            res_kdf = parse_archive_links(fake_rar, file_name="slow.rar", caption=many_domains)

        assert res_kdf.password_tried_count == 3
        assert len(fake_kdf_rf.tried) == 3


def test_telethon_concurrency_session_isolation_entity_none_and_redaction():
    """P1-10: Semaphore(2) outside lock, bot_id session isolation & me.id check, entity=None fallback, streaming cap & redaction."""
    from telethon.tl import types as tl_types
    from app.utils.tg_file_downloader import (
        get_bot_mtproto_session_path,
        redact_tg_secrets,
    )

    init.logger = _DummyLogger()
    old_cfg_dir = init.CONFIG
    with tempfile.TemporaryDirectory() as cfg_dir, tempfile.TemporaryDirectory() as tmp_dir:
        init.CONFIG = cfg_dir
        init.bot_config = {
            "tg_api_id": 123456,
            "tg_api_hash": "secret_api_hash_value",
            "bot_token": "111111:AAAABBBBCCCCDDDDEEEEFFFF11111",
        }

        # 1) redact_tg_secrets & Bot API exception sanitization
        raw_err = (
            "Client error on https://api.telegram.org/file/bot111111:AAAABBBBCCCCDDDDEEEEFFFF11111/doc.zip "
            "hash=secret_api_hash_value other=bot999999:ZZZZYYYYXXXXWWWWVVVV00000"
        )
        sanitized = redact_tg_secrets(raw_err)
        assert "AAAABBBBCCCCDDDDEEEEFFFF11111" not in sanitized
        assert "secret_api_hash_value" not in sanitized
        assert "ZZZZYYYYXXXXWWWWVVVV00000" not in sanitized
        assert "***REDACTED***" in sanitized

        bot_err = MagicMock(get_file=AsyncMock(side_effect=RuntimeError(raw_err)))
        doc_small = MagicMock(file_id="f_err", file_name="a.zip", file_size=1024)
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(download_telegram_document_to_path(
                bot_err, doc_small, os.path.join(tmp_dir, "err.zip"), chat_id=42, message_id=1
            ))
        assert "AAAABBBBCCCCDDDDEEEEFFFF11111" not in str(exc_info.value)
        assert "secret_api_hash_value" not in str(exc_info.value)

        # 2) Concurrency: 3 parallel downloads run OUTSIDE lock & bounded by Semaphore(2) -> max_concurrent == 2!
        active_dl = 0
        max_concurrent = 0
        created_sessions = []

        class _ConcurrentTC:
            def __init__(self, session_path, api_id, api_hash):
                self.session_path = session_path
                created_sessions.append(session_path)
                self._connected = False
                self.disconnected = False

            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self):
                # Derive bot id from session filename
                base = os.path.basename(self.session_path)
                bid = int(base.split("_")[-1].split(".")[0]) if "bot_mtproto_" in base else 111111
                return MagicMock(id=bid)
            async def start(self, bot_token=None): self._connected = True
            async def disconnect(self):
                self._connected = False
                self.disconnected = True
            async def get_messages(self, entity, ids=None):
                return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=100))
            async def iter_download(self, media, **kwargs):
                nonlocal active_dl, max_concurrent
                active_dl += 1
                max_concurrent = max(max_concurrent, active_dl)
                try:
                    await asyncio.sleep(0.08)
                    yield b"PK\x03\x04chunk1"
                    await asyncio.sleep(0.02)
                    yield b"chunk2"
                finally:
                    active_dl -= 1

        async def _run_concurrent_and_hotswap():
            bot_noop = MagicMock(get_file=AsyncMock())
            doc_big = MagicMock(file_id="f_big", file_name="big.zip", file_size=30 * 1024 * 1024)
            with patch("app.utils.tg_file_downloader.TelegramClient", _ConcurrentTC):
                await asyncio.gather(*[
                    download_telegram_document_to_path(
                        bot_noop, doc_big, os.path.join(tmp_dir, f"c{i}.zip"), chat_id=42, message_id=10 + i
                    )
                    for i in range(3)
                ])
                # Hot-swap bot_token -> must isolate session into bot_mtproto_222222.session!
                init.bot_config["bot_token"] = "222222:BBBBCCCCDDDDEEEEFFFF22222"
                assert get_bot_mtproto_session_path().endswith("bot_mtproto_222222.session")
                await download_telegram_document_to_path(
                    bot_noop, doc_big, os.path.join(tmp_dir, "swap.zip"), chat_id=42, message_id=20
                )
                await close_bot_mtproto_client()

        asyncio.run(_run_concurrent_and_hotswap())
        assert max_concurrent == 2, f"Expected Semaphore(2) concurrency == 2, got {max_concurrent}"
        assert created_sessions[0].endswith("bot_mtproto_111111.session")
        assert created_sessions[-1].endswith("bot_mtproto_222222.session")

        # 3) me.id mismatch triggers stale session cleanup & relogin
        mismatch_calls = []

        class _MismatchTC:
            def __init__(self, session_path, api_id, api_hash):
                self.session_path = session_path
                self._connected = False
                mismatch_calls.append(session_path)
                # Touch dummy session file on first instantiation
                if len(mismatch_calls) == 1:
                    with open(session_path, "wb") as f:
                        f.write(b"stale_session")

            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self):
                # First instance returns wrong bot id 999999; second returns expected 222222
                return MagicMock(id=999999 if len(mismatch_calls) == 1 else 222222)
            async def start(self, bot_token=None): self._connected = True
            async def disconnect(self): self._connected = False
            async def get_messages(self, entity, ids=None):
                return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=10))
            async def iter_download(self, media, **kwargs):
                yield b"ok"

        async def _run_mismatch():
            doc_big = MagicMock(file_id="f_mm", file_name="mm.zip", file_size=25 * 1024 * 1024)
            with patch("app.utils.tg_file_downloader.TelegramClient", _MismatchTC):
                await download_telegram_document_to_path(
                    MagicMock(), doc_big, os.path.join(tmp_dir, "mm.zip"), chat_id=42, message_id=30
                )
                await close_bot_mtproto_client()

        asyncio.run(_run_mismatch())
        assert len(mismatch_calls) == 2

        # 4) entity=None fallback (private chat & basic group OK, peer mismatch rejected, -100 channel skipped, no get_input_entity!)
        get_msg_calls = []

        class _FallbackTC:
            def __init__(self, session_path, api_id, api_hash):
                self._connected = False
            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self): return MagicMock(id=222222)
            async def start(self, bot_token=None): self._connected = True
            async def disconnect(self): self._connected = False
            async def get_input_entity(self, *a, **kw):
                raise AssertionError("Redundant get_input_entity() fallback must NOT be called!")
            async def get_messages(self, entity, ids=None):
                get_msg_calls.append((entity, ids))
                if entity is not None:
                    raise ValueError("Could not find the input entity")
                if ids == 101:
                    return MagicMock(id=101, chat_id=None, media=MagicMock(), file=MagicMock(size=4), peer_id=tl_types.PeerUser(42))
                if ids == 102:
                    return MagicMock(id=102, chat_id=None, media=MagicMock(), file=MagicMock(size=4), peer_id=tl_types.PeerChat(500))
                if ids == 103:
                    # Wrong peer! Must be rejected!
                    return MagicMock(id=103, chat_id=None, media=MagicMock(), file=MagicMock(size=4), peer_id=tl_types.PeerUser(999))
                return None
            async def iter_download(self, media, **kwargs):
                yield b"data"

        async def _run_fallbacks():
            doc_big = MagicMock(file_id="f_fb2", file_name="fb2.zip", file_size=25 * 1024 * 1024)
            with patch("app.utils.tg_file_downloader.TelegramClient", _FallbackTC):
                # Private chat (42) -> fallback succeeds
                p1, m1 = await download_telegram_document_to_path(
                    MagicMock(), doc_big, os.path.join(tmp_dir, "p1.zip"), chat_id=42, message_id=101
                )
                assert m1 == "telethon_bot" and os.path.exists(p1)

                # Basic group (-500) -> fallback succeeds
                p2, m2 = await download_telegram_document_to_path(
                    MagicMock(), doc_big, os.path.join(tmp_dir, "p2.zip"), chat_id=-500, message_id=102
                )
                assert m2 == "telethon_bot" and os.path.exists(p2)

                # Peer mismatch (42 vs PeerUser(999)) -> rejected!
                with pytest.raises(RuntimeError):
                    await download_telegram_document_to_path(
                        MagicMock(), doc_big, os.path.join(tmp_dir, "p3.zip"), chat_id=42, message_id=103
                    )

                # Channel/supergroup (-1001234567890) -> must NOT call get_messages(None, ...)
                get_msg_calls.clear()
                with pytest.raises(RuntimeError):
                    await download_telegram_document_to_path(
                        MagicMock(), doc_big, os.path.join(tmp_dir, "p4.zip"), chat_id=-1001234567890, message_id=104
                    )
                assert get_msg_calls == [(-1001234567890, 104)]
                await close_bot_mtproto_client()

        asyncio.run(_run_fallbacks())

        # 5) Streaming iter_download abort & msg.file.size pre-check + partial file cleanup
        class _OversizeStreamTC:
            def __init__(self, session_path, api_id, api_hash):
                self._connected = False
                self.iter_called = False
            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self): return MagicMock(id=222222)
            async def start(self, bot_token=None): self._connected = True
            async def disconnect(self): self._connected = False
            async def get_messages(self, entity, ids=None):
                if ids == 201:
                    return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=2048))  # >= max_bytes=1024
                return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=512))  # forged small size
            async def iter_download(self, media, **kwargs):
                self.iter_called = True
                yield b"a" * 600
                yield b"b" * 600  # cumulative 1200 >= 1024 -> abort & delete file!

        async def _run_oversize_stream():
            doc_unknown = MagicMock(file_id="f_ov", file_name="ov.zip", file_size=500)
            bot_too_big = MagicMock(get_file=AsyncMock(side_effect=Exception("file is too big")))
            p_pre = os.path.join(tmp_dir, "pre.zip")
            p_str = os.path.join(tmp_dir, "str.zip")
            with patch("app.utils.tg_file_downloader.TelegramClient", _OversizeStreamTC):
                # Pre-check via msg.file.size
                with pytest.raises(FileTooLargeError):
                    await download_telegram_document_to_path(
                        bot_too_big, doc_unknown, p_pre, chat_id=42, message_id=201, max_bytes=1024
                    )
                assert not os.path.exists(p_pre)

                # Mid-stream abort via iter_download -> deletes partial file!
                with pytest.raises(FileTooLargeError):
                    await download_telegram_document_to_path(
                        bot_too_big, doc_unknown, p_str, chat_id=42, message_id=202, max_bytes=1024
                    )
                assert not os.path.exists(p_str)
                await close_bot_mtproto_client()

        asyncio.run(_run_oversize_stream())

        # 6) MTProto download wait_for timeout aborts cleanly and deletes partial file
        from app.utils import tg_file_downloader as tgd

        class _SlowStreamTC:
            def __init__(self, session_path, api_id, api_hash):
                self._connected = False
            def is_connected(self): return self._connected
            async def is_user_authorized(self): return True
            async def get_me(self): return MagicMock(id=222222)
            async def start(self, bot_token=None): self._connected = True
            async def disconnect(self): self._connected = False
            async def get_messages(self, entity, ids=None):
                return MagicMock(id=ids, chat_id=entity, peer_id=None, media=MagicMock(), file=MagicMock(size=1024))
            async def iter_download(self, media, **kwargs):
                yield b"partial"
                await asyncio.sleep(5.0)
                yield b"never"

        async def _run_timeout_stream():
            p_to = os.path.join(tmp_dir, "timeout.zip")
            doc_big = MagicMock(file_id="f_to", file_name="to.zip", file_size=25 * 1024 * 1024)
            with patch.object(tgd, "MTPROTO_DOWNLOAD_TIMEOUT_SEC", 0.08), \
                 patch("app.utils.tg_file_downloader.TelegramClient", _SlowStreamTC):
                with pytest.raises(RuntimeError, match="超时"):
                    await download_telegram_document_to_path(
                        MagicMock(), doc_big, p_to, chat_id=42, message_id=203
                    )
                assert not os.path.exists(p_to)
                await close_bot_mtproto_client()

        asyncio.run(_run_timeout_stream())
    init.CONFIG = old_cfg_dir


def test_p2_05_7z_cli_spd_password_sanitize_dual_pipe_drain_and_dangerous_entry_normalization():
    """P2-05: 7z CLI -spd + password control-char strip + dual stdout/stderr drain (no 64KB deadlock) + dangerous 7z filter & POSIX path normalization."""
    import time
    from types import SimpleNamespace
    from app.utils import archive_link_parser as alp

    m1 = "magnet:?xt=urn:btih:3131313131313131313131313131313131313131"

    # 1) 7z CLI passes '-spd', strips \x00/\r/\n from -p..., drains >128KB stderr without deadlock, and closes pipes in finally
    orig_popen = subprocess.Popen
    captured_cmds = []
    spawned_procs = []

    def _fake_popen(cmd, **kw):
        captured_cmds.append(list(cmd))
        # Spawn a real Python subprocess that writes 160KB (>64KB OS pipe buffer!) to stderr BEFORE writing payload to stdout!
        script = (
            "import sys; "
            "sys.stderr.buffer.write(b'W' * (160 * 1024)); sys.stderr.buffer.flush(); "
            "sys.stdout.buffer.write(b'PAYLOAD_OK'); sys.stdout.buffer.flush()"
        )
        p = orig_popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        spawned_procs.append(p)
        return p

    guard = alp._ExtractionGuard(timeout_sec=5.0)
    t0 = time.monotonic()
    with patch("app.utils.archive_link_parser._find_7z_binary", return_value="/fake/7zz"), \
         patch("app.utils.archive_link_parser.subprocess.Popen", side_effect=_fake_popen):
        data = alp._extract_single_member_via_7z("/fake/a.zip", "dir/*.txt", "pass\x00word\r\n123", guard)
    elapsed = time.monotonic() - t0

    assert data == b"PAYLOAD_OK"
    assert elapsed < 3.0, f"Dual-pipe drain took too long ({elapsed:.2f}s) — possible stderr deadlock"
    assert len(captured_cmds) == 1
    assert "-spd" in captured_cmds[0]
    assert "-ppassword123" in captured_cmds[0]
    assert all("\x00" not in a and "\r" not in a and "\n" not in a for a in captured_cmds[0])
    assert spawned_procs[0].stdout.closed
    assert spawned_procs[0].stderr.closed
    assert spawned_procs[0].poll() is not None

    # 2) Verify stderr > 8KB is capped in memory while still detecting wrong password on non-zero exit
    def _fake_popen_wrong_pwd(cmd, **kw):
        script = (
            "import sys; "
            "sys.stderr.buffer.write(b'Wrong password error\\n' + b'X' * (100 * 1024)); "
            "sys.stderr.buffer.flush(); sys.exit(2)"
        )
        return orig_popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    with patch("app.utils.archive_link_parser._find_7z_binary", return_value="/fake/7zz"), \
         patch("app.utils.archive_link_parser.subprocess.Popen", side_effect=_fake_popen_wrong_pwd):
        with pytest.raises(alp._WrongPasswordError):
            alp._extract_single_member_via_7z("/fake/a.zip", "secret.txt", "bad\npwd", alp._ExtractionGuard(timeout_sec=5.0))

    # 2b) Verify timeout kills process group and closes all pipes in finally
    timeout_procs = []

    def _fake_popen_hang(cmd, **kw):
        p = orig_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        timeout_procs.append(p)
        return p

    with patch("app.utils.archive_link_parser._find_7z_binary", return_value="/fake/7zz"), \
         patch("app.utils.archive_link_parser.subprocess.Popen", side_effect=_fake_popen_hang):
        with pytest.raises(alp._TimeoutLimitError):
            alp._extract_single_member_via_7z("/fake/a.zip", "hang.txt", "pw", alp._ExtractionGuard(timeout_sec=0.15))
    assert len(timeout_procs) == 1
    assert timeout_procs[0].poll() is not None
    assert timeout_procs[0].stdout.closed and timeout_procs[0].stderr.closed

    # 3) 7z dangerous entries (junction / socket / symlink / is_file=False / '..' / absolute root / Windows drive) are filtered,
    #    and Windows backslash member paths align with POSIX factory keys!
    fake_infos = [
        SimpleNamespace(filename="junction_link.txt", uncompressed=50, is_directory=False, is_symlink=False, is_junction=True, is_socket=False, is_file=False),
        SimpleNamespace(filename="sock_entry.txt", uncompressed=50, is_directory=False, is_symlink=False, is_junction=False, is_socket=True, is_file=False),
        SimpleNamespace(filename="sym_entry.txt", uncompressed=50, is_directory=False, is_symlink=True, is_junction=False, is_socket=False, is_file=False),
        SimpleNamespace(filename="implicit_special.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=False),
        SimpleNamespace(filename="../escape.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=True),
        SimpleNamespace(filename="sub/../../escape2.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=True),
        SimpleNamespace(filename="/etc/passwd.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=True),
        SimpleNamespace(filename="\\Windows\\win.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=True),
        SimpleNamespace(filename="C:\\secret\\links.txt", uncompressed=50, is_directory=False, is_symlink=False, is_file=True),
        # Legitimate Windows-packed backslash path & ./ prefix path
        SimpleNamespace(filename="movies\\2026\\list.txt", uncompressed=100, is_directory=False, is_symlink=False, is_file=True),
        SimpleNamespace(filename=".\\extra\\more.txt", uncompressed=100, is_directory=False, is_symlink=False, is_file=True),
    ]

    extracted_targets_seen = []

    class _FakeWin7z:
        def __init__(self, fp, mode="r", **kw):
            pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def needs_password(self): return False
        def list(self): return fake_infos
        def extract(self, targets=None, factory=None):
            extracted_targets_seen.append(list(targets or []))
            # Simulate py7zr passing POSIX-normalized keys to WriterFactory.create()!
            w1 = factory.create("movies/2026/list.txt")
            w1.write(f"{m1}\n".encode("utf-8"))
            w2 = factory.create("extra/more.txt")
            w2.write(b"no links here\n")

    with tempfile.TemporaryDirectory() as d:
        fake_7z_path = os.path.join(d, "win_pack.7z")
        with open(fake_7z_path, "wb") as f:
            f.write(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)

        with patch("app.utils.archive_link_parser.py7zr.SevenZipFile", _FakeWin7z):
            res = parse_archive_links(fake_7z_path, file_name="win_pack.7z")

    assert res.error_message == ""
    assert extracted_targets_seen == [["movies\\2026\\list.txt", ".\\extra\\more.txt"]]
    assert res.parsed_files == ["movies/2026/list.txt", "extra/more.txt"]
    assert [u for _, u in res.links] == [m1]

