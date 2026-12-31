# -*- coding: utf-8 -*-
"""Comprehensive regression tests for:
1. Full-DB queue counts (>250 and >1050 groups) across Web REST, SSE, MCP, and TG;
2. Server-side pagination & full-DB search (including finding historical group #1000+);
3. Clear-preview & full-DB clear parity (zero 1000-group cap, excludes active running groups, keeps quarantine sentinel);
4. SQLite EXPLAIN QUERY PLAN index verification;
5. Auto-retry budget governance (per_round, daily including 0 hard-block, quota_reserve buffer, 3 backlog strategies,
   intra-group budget slicing without premature dead, cloud-completed items free of budget, zero-arg mock compat,
   manual retry exempt from auto budget);
6. Settings & full-config strict type/range validation & export/import round-trip.
"""

import json
import os
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

import pytest
import yaml

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.join(ROOT_DIR, "app")
for p in (ROOT_DIR, APP_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import init


class _CaptureLogger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg):
        self.records.append((level, str(msg)))

    def debug(self, msg, *a, **kw): self._add("DEBUG", msg)
    def info(self, msg, *a, **kw): self._add("INFO", msg)
    def warn(self, msg, *a, **kw): self._add("WARN", msg)
    def warning(self, msg, *a, **kw): self._add("WARN", msg)
    def error(self, msg, *a, **kw): self._add("ERROR", msg)


def _create_official_theme(parent_dir: str, theme_id: str, title: str):
    tdir = os.path.join(parent_dir, theme_id)
    os.makedirs(tdir, exist_ok=True)
    with open(os.path.join(tdir, "index.html"), "w", encoding="utf-8") as f:
        f.write(f"<!doctype html><html><head><title>{title}</title></head><body>{theme_id}</body></html>")
    with open(os.path.join(tdir, "theme.json"), "w", encoding="utf-8") as f:
        json.dump({"id": theme_id, "name": title, "title": title, "version": "1.0.0"}, f, ensure_ascii=False)


def _make_fake_115(quota_count: int = 1000, quota_used: int = 10):
    fake = MagicMock()
    fake.access_token = "tok_a_test"
    fake.refresh_token = "tok_r_test"
    fake.get_user_info.return_value = {
        "user_id": 10001,
        "user_name": "BudgetTestUser",
        "vip_info": {"level_name": "VIP", "expire": 253402271999},
        "rt_space_info": {
            "all_total": {"size": 1000, "size_format": "1.00TB"},
            "all_use": {"size": 200, "size_format": "200GB"},
            "all_remain": {"size": 800, "size_format": "800GB"},
        },
    }
    fake.get_quota_info.return_value = {
        "count": quota_count,
        "used": quota_used,
        "surplus": max(0, quota_count - quota_used),
        "max_size": 500,
    }
    fake.get_offline_tasks_by_page.return_value = {"count": 0, "page_count": 1, "tasks": []}
    fake.get_offline_tasks_for_links.return_value = []
    fake.find_offline_tasks_by_urls.return_value = {}
    fake.offline_download_specify_path.return_value = True
    fake.del_faild_offline_task.return_value = True
    return fake


def _setup_isolated_env(base_dir: str):
    cfg_dir = os.path.join(base_dir, "config")
    tmp_dir = os.path.join(base_dir, "tmp")
    official_dir = os.path.join(base_dir, "official_themes")
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(tmp_dir, exist_ok=True)
    os.makedirs(official_dir, exist_ok=True)
    _create_official_theme(official_dir, "obsidian-prism", "Obsidian Prism")
    _create_official_theme(official_dir, "emerald-command", "Emerald Command")

    old_state = (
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

    init.CONFIG = cfg_dir
    init.TEMP = tmp_dir
    init.CONFIG_FILE = os.path.join(cfg_dir, "config.yaml")
    init.DB_FILE = os.path.join(cfg_dir, "db.db")
    init.TOKEN_FILE = os.path.join(cfg_dir, "115_tokens.json")
    init.LOG_FILE = os.path.join(tmp_dir, "115bot.log")
    logger = _CaptureLogger()
    init.logger = logger
    fake_115 = _make_fake_115()
    init.openapi_115 = fake_115

    from app.core.config_store import build_default_config, save_config_atomic
    from app.web.auth import hash_password
    from app.web.services import reset_web_caches
    from app.utils import task_tracker
    from app.web import mcp as mcp_mod
    from app.web import themes as themes_mod

    old_themes_dir = themes_mod.OFFICIAL_THEMES_DIR
    themes_mod.OFFICIAL_THEMES_DIR = official_dir
    mcp_mod.reset_mcp_auth_rate_limiter()

    web_api_key = "t115_web_budget_test_key_0000111122223333"
    mcp_token = "t115_mcp_budget_test_tok_0000111122223333"
    cfg = build_default_config()
    cfg.update({
        "allowed_user": [42],
        "115_app_id": "100199999",
        "default_save_path": "/Downloads/Media",
        "auto_retry_enabled": False,
        "retry_max_wait_hours": 24,
        "retry_budget_per_round": 20,
        "retry_budget_daily": 100,
        "retry_quota_reserve": 50,
        "retry_backlog_strategy": "newest_first",
    })
    cfg["web"].update({
        "enabled": True,
        "username": "admin",
        "password": "",
        "password_hash": hash_password("test_pass_123456"),
        "session_secret": "s" * 64,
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
    task_tracker.clear_tasks()
    reset_web_caches()

    from app.web.app import create_web_app
    from fastapi.testclient import TestClient

    client = TestClient(create_web_app())

    def _cleanup():
        themes_mod.OFFICIAL_THEMES_DIR = old_themes_dir
        mcp_mod.reset_mcp_auth_rate_limiter()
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
        ) = old_state

    return {
        "client": client,
        "headers": {"X-API-Key": web_api_key},
        "mcp_token": mcp_token,
        "fake_115": fake_115,
        "logger": logger,
        "cfg_file": init.CONFIG_FILE,
        "cleanup": _cleanup,
    }


def _mcp_call(client, token: str, tool_name: str, arguments=None):
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        },
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "result" in data, f"MCP error: {data}"
    return data["result"]


def _bulk_seed_groups(specs):
    """Fast bulk SQLite insert of (group_id, folder_name, save_path, group_status, created_at, items_list).
    Each item in items_list is (magnet, resource_name, status, retry_count, current_wait, next_retry_at)."""
    from app.utils.sqlitelib import SqlLiteLib

    g_rows = []
    i_rows = []
    for gid, folder, save_path, g_status, created_at, items in specs:
        eff = f"{save_path.rstrip('/')}/{folder}" if folder else save_path
        s_cnt = sum(1 for it in items if it[2] == "success")
        f_cnt = sum(1 for it in items if it[2] in ("failed", "dead"))
        g_rows.append((gid, folder, save_path, eff, len(items), s_cnt, f_cnt, g_status, 42, 100, created_at, created_at))
        for mag, rname, st, rc, cwait, next_at in items:
            i_rows.append((gid, mag, rname, st, rc, cwait, next_at, created_at))
    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            sqlite.executemany_strict(
                """
                INSERT INTO batch_task_group
                (group_id, folder_name, save_path, effective_target_path, total_count,
                 success_count, failed_count, status, chat_id, origin_message_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                g_rows,
            )
            sqlite.executemany_strict(
                """
                INSERT INTO batch_task_item
                (group_id, magnet, resource_name, status, retry_count, current_wait, next_retry_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                i_rows,
            )


def test_full_counts_server_pagination_search_and_large_scale_over_1050():
    """Verify zero truncation at 260 and 1060+ groups across Web REST, SSE, MCP, and TG + historical search."""
    from app.handlers.menu_views import build_tasks_view, build_clear_queue_confirm_view
    from app.utils import task_tracker

    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            client = env["client"]
            headers = env["headers"]
            mcp_token = env["mcp_token"]
            now = int(time.time())

            # Seed 1,060 groups:
            # - 520 done (1 item each)
            # - 400 retry (2 failed items each = 800 failed items; 300 due now, 100 future -> 600 due items)
            # - 140 fail (1 dead item each)
            # Put unique searchable targets at historical index > 1000!
            specs = []
            for idx in range(1060):
                created_at = now - idx * 120  # idx=0 newest, idx=1059 oldest
                gid = f"grp_{idx:04d}"
                if idx < 400:
                    due_ts = now - 60 if idx < 300 else now + 3600
                    folder = f"RetryPack_{idx:04d}"
                    items = [
                        (f"magnet:?xt=urn:btih:{idx:038x}a1", f"RetryRes_{idx}_1.mkv", "failed", 0, 600, due_ts),
                        (f"magnet:?xt=urn:btih:{idx:038x}a2", f"RetryRes_{idx}_2.mkv", "failed", 0, 600, due_ts),
                    ]
                    specs.append((gid, folder, "/Downloads/Retry", "partial", created_at, items))
                elif idx < 920:
                    folder = f"DonePack_{idx:04d}"
                    items = [
                        (f"magnet:?xt=urn:btih:{idx:038x}b1", f"DoneRes_{idx}.mp4", "success", 0, 600, None),
                    ]
                    specs.append((gid, folder, "/Downloads/Done", "completed", created_at, items))
                else:
                    folder = "HistoryTarget_1059" if idx == 1059 else f"DeadPack_{idx:04d}"
                    rname = "RareHistoricalFilm_1055.mkv" if idx == 1055 else f"DeadRes_{idx}.mkv"
                    items = [
                        (f"magnet:?xt=urn:btih:{idx:038x}c1", rname, "dead", 5, 86400, now - 10),
                    ]
                    specs.append((gid, folder, "/Downloads/Fail", "partial", created_at, items))

            _bulk_seed_groups(specs)

            # Register 1 live unlinked running task in memory
            task_tracker.register_task(
                "dl_live_alpha", "download", "LiveSpecialTarget", total=2, save_path="/Downloads/Live"
            )

            # 1. Web GET /api/v1/tasks (page 1, page_size 20) -> full true counts, NOT truncated to 200!
            r1 = client.get("/api/v1/tasks?filter=all&page=1&page_size=20", headers=headers)
            assert r1.status_code == 200
            b1 = r1.json()
            assert b1["counts"] == {"all": 1061, "run": 1, "retry": 400, "done": 520, "fail": 140}
            assert b1["persisted_counts"] == {"all": 1060, "run": 0, "retry": 400, "done": 520, "fail": 140}
            assert b1["item_counts"] == {"failed_items": 800, "due_retry_items": 600}
            assert b1["page"] == 1
            assert b1["page_size"] == 20
            assert b1["total_matched"] == 1061
            assert b1["total_pages"] == 54  # ceil(1061 / 20)
            assert len(b1["tasks"]) == 20
            assert b1["tasks"][0]["kind"] == "live"
            assert b1["retry_budget"]["backlog_groups"] == 400
            assert b1["retry_budget"]["backlog_items"] == 800
            assert b1["retry_budget"]["due_items"] == 600

            # Page 54 (last page) & page overshoot clamping
            r_last = client.get("/api/v1/tasks?filter=all&page=54&page_size=20", headers=headers)
            assert r_last.status_code == 200
            assert r_last.json()["page"] == 54
            assert len(r_last.json()["tasks"]) == 1  # 1061 % 20 == 1
            assert r_last.json()["tasks"][0]["id"] == "grp_1059"

            r_over = client.get("/api/v1/tasks?filter=all&page=9999&page_size=20", headers=headers)
            assert r_over.status_code == 200
            assert r_over.json()["page"] == 54
            assert len(r_over.json()["tasks"]) == 1

            # 2. Server-side search finds historical group #1059 (past 1000!) and resource name at #1055
            r_q1 = client.get("/api/v1/tasks?q=HistoryTarget_1059", headers=headers)
            assert r_q1.status_code == 200
            q1 = r_q1.json()
            assert q1["query"] == "HistoryTarget_1059"
            assert q1["total_matched"] == 1
            assert q1["total_pages"] == 1
            assert len(q1["tasks"]) == 1
            assert q1["tasks"][0]["id"] == "grp_1059"
            # Full counts remain intact even during filtered search
            assert q1["counts"]["all"] == 1061

            r_q2 = client.get("/api/v1/tasks?filter=fail&q=RareHistoricalFilm_1055", headers=headers)
            assert r_q2.status_code == 200
            assert r_q2.json()["total_matched"] == 1
            assert r_q2.json()["tasks"][0]["id"] == "grp_1055"

            # Search also matches live tasks
            r_qlive = client.get("/api/v1/tasks?q=LiveSpecialTarget", headers=headers)
            assert r_qlive.status_code == 200
            assert r_qlive.json()["total_matched"] == 1
            assert r_qlive.json()["tasks"][0]["id"] == "dl_live_alpha"

            # 3. SSE /api/v1/events/stream?once=true carries full counts & lightweight 50 tasks
            r_sse = client.get("/api/v1/events/stream?once=true", headers=headers)
            assert r_sse.status_code == 200
            data_lines = [ln[6:] for ln in r_sse.text.splitlines() if ln.startswith("data: ")]
            assert data_lines
            sse_payload = json.loads(data_lines[0])
            assert sse_payload["counts"]["all"] == 1061
            assert sse_payload["persisted_counts"]["done"] == 520
            assert sse_payload["item_counts"]["failed_items"] == 800
            assert len(sse_payload["tasks"]) == 50
            assert sse_payload["retry_budget"]["backlog_groups"] == 400

            # 4. Health & Status endpoints include version/build meta & retry_budget
            r_health = client.get("/api/v1/health")
            assert r_health.status_code == 200
            h_body = r_health.json()
            assert h_body["ok"] is True
            assert h_body["version"]
            assert "build_channel" in h_body and "git_commit" in h_body

            r_status = client.get("/api/v1/status", headers=headers)
            assert r_status.status_code == 200
            st_body = r_status.json()
            assert st_body["version"] == h_body["version"]
            assert st_body["retry_budget"]["backlog_groups"] == 400
            assert st_body["retry_budget"]["backlog_items"] == 800

            # 5. MCP tg115_get_overview reports full 1061 counts (no 100-group truncation!)
            ov = _mcp_call(client, mcp_token, "tg115_get_overview")
            assert ov["isError"] is False
            ov_sc = ov["structuredContent"]
            assert ov_sc["task_queue_summary"] == {"all": 1061, "run": 1, "retry": 400, "done": 520, "fail": 140}
            assert ov_sc["task_queue_persisted_summary"] == {"all": 1060, "run": 0, "retry": 400, "done": 520, "fail": 140}
            assert ov_sc["retry_queue_items"] == {"failed_items": 800, "due_retry_items": 600}
            assert ov_sc["retry_budget"]["backlog_groups"] == 400

            # 6. MCP tg115_list_task_groups supports page & query (finds historical #1059)
            mcp_page2 = _mcp_call(client, mcp_token, "tg115_list_task_groups", {"status": "done", "page": 2, "limit": 25})
            assert mcp_page2["isError"] is False
            mp2 = mcp_page2["structuredContent"]
            assert mp2["page"] == 2
            assert mp2["total_matched"] == 520
            assert mp2["total_pages"] == 21
            assert len(mp2["tasks"]) == 25
            assert mp2["counts"]["done"] == 520
            assert mp2["persisted_counts"]["done"] == 520
            assert mp2["item_counts"]["failed_items"] == 800
            assert mp2["retry_budget"]["backlog_groups"] == 400

            mcp_search = _mcp_call(client, mcp_token, "tg115_list_task_groups", {"status": "all", "query": "HistoryTarget_1059"})
            assert mcp_search["isError"] is False
            assert mcp_search["structuredContent"]["total_matched"] == 1
            assert mcp_search["structuredContent"]["tasks"][0]["id"] == "grp_1059"

            # MCP mask_sensitive=True masks query & prevents keyword-oracle leak
            r_mask = client.patch("/api/v1/mcp/settings", json={"mask_sensitive": True}, headers=headers)
            assert r_mask.status_code == 200
            mcp_masked_q = _mcp_call(
                client, mcp_token, "tg115_list_task_groups", {"status": "all", "query": "HistoryTarget_1059"}
            )
            assert mcp_masked_q["isError"] is False
            masked_dump = json.dumps(mcp_masked_q, ensure_ascii=False)
            assert "HistoryTarget_1059" not in masked_dump
            assert mcp_masked_q["structuredContent"]["query"] == "[MASKED_QUERY]"
            assert mcp_masked_q["structuredContent"]["total_matched"] == 0
            assert mcp_masked_q["structuredContent"]["tasks"] == []
            assert mcp_masked_q["structuredContent"]["counts"]["all"] == 1061

            # 7. TG build_tasks_view & build_clear_queue_confirm_view show exact full counts & pagination
            tg_text, tg_markup = build_tasks_view("done", page=2)
            assert "已完成 <b>520</b>" in tg_text
            assert "待重试 <b>400</b>（800 条链接）" in tg_text
            assert "第 2/" in tg_text
            tg_cbs = [btn.callback_data for row in tg_markup.inline_keyboard for btn in row]
            assert "panel:tq:done:1" in tg_cbs
            assert "panel:tq:done:3" in tg_cbs
            assert "panel:tq_clear_ask:done" in tg_cbs

            cfm_text, _ = build_clear_queue_confirm_view("done")
            assert "<b>520</b> 个任务组" in cfm_text
            assert "<b>520</b> 条本地链接记录" in cfm_text
        finally:
            env["cleanup"]()


def test_clear_preview_and_full_clear_parity_over_1050_excluding_running_and_preserving_sentinel():
    """Verify clear-preview and DELETE /api/v1/tasks/groups are 100% consistent beyond 1000 groups,
    never delete active running groups, and never remove global quarantine sentinel item_id=0."""
    from app.core import batch_task_manager as btm
    from app.utils import task_tracker
    from app.utils.sqlitelib import SqlLiteLib

    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            client = env["client"]
            headers = env["headers"]
            now = int(time.time())

            # Seed 1,051 done groups (2 items each = 2,102 items), 5 retry groups, 4 fail groups
            specs = []
            for idx in range(1051):
                created_at = now - (1051 - idx) * 60
                gid = f"done_{idx:04d}"
                items = [
                    (f"magnet:?xt=urn:btih:{idx:038x}11", f"D_{idx}_a.mp4", "success", 0, 600, None),
                    (f"magnet:?xt=urn:btih:{idx:038x}22", f"D_{idx}_b.mp4", "success", 0, 600, None),
                ]
                specs.append((gid, f"DoneFolder_{idx:04d}", "/dl/done", "completed", created_at, items))
            for idx in range(5):
                gid = f"retry_{idx:04d}"
                items = [(f"magnet:?xt=urn:btih:{idx:038x}33", "", "failed", 0, 600, now - 10)]
                specs.append((gid, f"RetryFolder_{idx}", "/dl/retry", "partial", now - 10, items))
            for idx in range(4):
                gid = f"fail_{idx:04d}"
                items = [(f"magnet:?xt=urn:btih:{idx:038x}44", "", "dead", 5, 86400, now - 10)]
                specs.append((gid, f"FailFolder_{idx}", "/dl/fail", "partial", now - 20, items))
            _bulk_seed_groups(specs)

            # Mark done_0000 as actively running in task_tracker -> MUST NOT be counted or deleted!
            task_tracker.register_task("dl_running_guard", "download", "ActiveJob", total=2)
            task_tracker.update_task("dl_running_guard", batch_group_id="done_0000")

            # Insert global quarantine sentinel (item_id=0) -> MUST survive full clear!
            btm.record_ownership_quarantine_in_db([], group_id="done_0001", reason="test_sentinel", global_block=True)

            # Invalid category rejected with 400
            assert client.get("/api/v1/tasks/groups/clear-preview?category=retry", headers=headers).status_code == 400
            assert client.delete("/api/v1/tasks/groups?category=retry", headers=headers).status_code == 400

            # Preview exact count: 1050 groups (1051 - 1 running), 2100 items
            r_prev = client.get("/api/v1/tasks/groups/clear-preview?category=done", headers=headers)
            assert r_prev.status_code == 200
            prev = r_prev.json()
            assert prev["ok"] is True
            assert prev["category"] == "done"
            assert prev["label"] == "已完成"
            assert prev["scope"] == "all_persisted"
            assert prev["group_count"] == 1050
            assert prev["item_count"] == 2100
            assert prev["oldest_created_at"] is not None
            assert prev["newest_created_at"] is not None
            assert prev["oldest_created_at"] < prev["newest_created_at"]
            assert prev["oldest_created_text"] and prev["newest_created_text"]

            # Execute full clear -> matches preview 100% (no 1000 cap!)
            r_clr = client.delete("/api/v1/tasks/groups?category=done", headers=headers)
            assert r_clr.status_code == 200
            clr = r_clr.json()
            assert clr == {"ok": True, "category": "done", "removed": 1050, "removed_items": 2100}

            # Verify active running group, retry groups, fail groups, and global quarantine sentinel all survived
            assert btm.get_batch_task_group_info("done_0000") is not None
            assert btm.get_batch_task_group_info("done_1050") is None
            summary_after = btm.get_queue_groups_summary(exclude_group_ids={"done_0000"})
            assert summary_after["counts"] == {"all": 9, "run": 0, "retry": 5, "done": 0, "fail": 4}
            with SqlLiteLib() as sqlite:
                sentinel_cnt = sqlite.query_one("SELECT COUNT(*) FROM ownership_quarantine WHERE item_id = 0")
                assert sentinel_cnt == 1
        finally:
            env["cleanup"]()


def test_explain_query_plan_uses_core_indexes():
    """Verify EXPLAIN QUERY PLAN uses idx_bti_status_next_retry, idx_bti_group_status,
    idx_btg_created_id, and batch_task_group unique group_id index."""
    from app.core import batch_task_manager as btm
    from app.utils.sqlitelib import SqlLiteLib

    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            now = int(time.time())
            specs = [
                (
                    f"ix_{i:04d}",
                    f"Folder_{i}",
                    "/dl",
                    "partial" if i % 2 == 0 else "completed",
                    now - i * 60,
                    [(f"magnet:?xt=urn:btih:{i:040x}", f"F_{i}.mp4", "failed" if i % 2 == 0 else "success", 0, 600, now - 5)],
                )
                for i in range(260)
            ]
            _bulk_seed_groups(specs)

            with SqlLiteLib() as sqlite:
                sqlite.execute_sql("ANALYZE")

                def _plan(sql, params=()):
                    rows = sqlite.query_all("EXPLAIN QUERY PLAN " + sql, params) or []
                    return " | ".join(str(r.get("detail") or "") for r in rows)

                p_due = _plan(
                    f"""
                    SELECT bti.* FROM batch_task_item bti
                    INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
                    WHERE bti.status = 'failed'
                    AND btg.status IN {btm._CONFIRMED_GROUP_STATUSES_SQL}
                    AND COALESCE(bti.next_retry_at, 0) <= ?
                    ORDER BY btg.created_at DESC, bti.next_retry_at ASC, bti.id ASC
                    LIMIT 100
                    """,
                    (now,),
                )
                assert "USING INDEX idx_bti_status_next_retry" in p_due, f"Unexpected plan: {p_due}"
                assert "SEARCH btg USING INDEX" in p_due, f"Unexpected plan: {p_due}"

                p_grp_due = _plan(
                    f"""
                    SELECT bti.* FROM batch_task_item bti
                    INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
                    WHERE bti.group_id = ?
                    AND bti.status = 'failed'
                    AND btg.status IN {btm._CONFIRMED_GROUP_STATUSES_SQL}
                    AND COALESCE(bti.next_retry_at, 0) <= ?
                    ORDER BY bti.id ASC
                    """,
                    ("ix_0000", now),
                )
                assert "USING INDEX idx_bti_group_status" in p_grp_due, f"Unexpected plan: {p_grp_due}"

                p_agg = _plan(
                    f"""
                    {btm._QUEUE_GROUPS_BASE_CTE}
                    SELECT category, COUNT(*) AS cnt FROM classified GROUP BY category
                    """
                )
                assert "SEARCH i USING INDEX idx_bti_group_status" in p_agg, f"Unexpected plan: {p_agg}"

                p_recent = _plan("SELECT * FROM batch_task_group ORDER BY created_at DESC, id DESC LIMIT 20")
                assert "USING INDEX idx_btg_created_id" in p_recent, f"Unexpected plan: {p_recent}"
        finally:
            env["cleanup"]()


def test_auto_retry_budget_daily_zero_per_round_slicing_quota_reserve_strategies_and_manual_exempt():
    """Verify full auto-retry budget control, quota reserve, intra-group slicing, 3 backlog strategies,
    zero-arg mock compat, and manual retry exemption."""
    from app.core import batch_task_manager as btm
    from app.core import batch_task_retry as btr
    from app.utils.bot_settings import (
        get_retry_daily_usage,
        set_auto_retry_enabled,
        set_retry_backlog_strategy,
        set_retry_budget_daily,
        set_retry_budget_per_round,
        set_retry_quota_reserve,
    )
    from app.utils.sqlitelib import SqlLiteLib

    # --- Case 1: daily_limit == 0 MUST hard-block with ZERO 115 API calls ---
    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            now = int(time.time())
            set_auto_retry_enabled(True)
            set_retry_budget_daily(0)
            set_retry_budget_per_round(20)
            set_retry_quota_reserve(0)

            _bulk_seed_groups([
                ("g_zero", "ZeroTest", "/dl", "partial", now - 60, [
                    (f"magnet:?xt=urn:btih:{'1'*40}", "", "failed", 0, 600, now - 10),
                ])
            ])
            fake_115 = env["fake_115"]
            fake_115.reset_mock()

            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()

            fake_115.get_quota_info.assert_not_called()
            fake_115.get_offline_tasks_for_links.assert_not_called()
            fake_115.offline_download_specify_path.assert_not_called()
            assert get_retry_daily_usage()["used"] == 0

            # Manual retry MUST NOT be blocked even when daily_limit == 0 and auto_retry_enabled == False!
            set_auto_retry_enabled(False)
            fake_115.get_quota_info.return_value = {"count": 100, "used": 99}  # even below reserve
            fake_115.get_offline_tasks_for_links.return_value = []
            fake_115.offline_download_specify_path.return_value = True
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                mres = btr.retry_batch_group_now("g_zero")
            assert mres["ok"] is True
            assert mres["submitted"] == 1
        finally:
            env["cleanup"]()

    # --- Case 2: intra-group budget slicing + cloud-done items free of budget + daily cumulative cap ---
    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            now = int(time.time())
            set_auto_retry_enabled(True)
            set_retry_budget_per_round(2)
            set_retry_budget_daily(3)
            set_retry_quota_reserve(0)
            set_retry_backlog_strategy("newest_first")

            mags = [f"magnet:?xt=urn:btih:{i:040x}" for i in range(1, 7)]
            _bulk_seed_groups([
                ("g_slice", "SliceGroup", "/dl/slice", "partial", now - 60, [
                    (m, f"Res_{i}.mkv", "failed", 0, 600, now - 10) for i, m in enumerate(mags, 1)
                ])
            ])

            fake_115 = env["fake_115"]
            fake_115.get_quota_info.return_value = {"count": 1000, "used": 0}
            # First 2 magnets are already completed on cloud; remaining 4 need resubmit
            fake_115.get_offline_tasks_for_links.return_value = [
                {"url": mags[0], "name": "Done1.mkv", "status": 2, "percentDone": 100, "info_hash": f"{1:040x}"},
                {"url": mags[1], "name": "Done2.mkv", "status": 2, "percentDone": 100, "info_hash": f"{2:040x}"},
            ]
            submitted_calls = []

            def _record_submit(urls_str, save_path):
                submitted_calls.append(urls_str.splitlines())
                return True

            fake_115.offline_download_specify_path.side_effect = _record_submit

            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                # Round 1: 2 cloud-done become success (0 budget spent!), 2 submitted (budget=2), 2 untouched!
                btr.execute_batch_retry()

            assert len(submitted_calls) == 1
            assert submitted_calls[0] == [mags[2], mags[3]]
            items_r1 = {it["magnet"]: it for it in btm.get_batch_task_items("g_slice")}
            assert items_r1[mags[0]]["status"] == "success"
            assert items_r1[mags[1]]["status"] == "success"
            assert items_r1[mags[2]]["status"] == "failed" and items_r1[mags[2]]["retry_count"] == 1
            assert items_r1[mags[3]]["status"] == "failed" and items_r1[mags[3]]["retry_count"] == 1
            # Overflow items MUST remain failed, retry_count == 0, NEVER prematurely dead!
            assert items_r1[mags[4]]["status"] == "failed" and items_r1[mags[4]]["retry_count"] == 0
            assert items_r1[mags[5]]["status"] == "failed" and items_r1[mags[5]]["retry_count"] == 0
            u1 = get_retry_daily_usage()
            assert u1["used"] == 2 and u1["rounds"] == 1

            # Round 2: daily_remaining = 3 - 2 = 1 -> only 1 more item submitted (mags[4]), mags[5] still untouched!
            fake_115.get_offline_tasks_for_links.return_value = []
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()

            assert len(submitted_calls) == 2
            assert submitted_calls[1] == [mags[4]]
            items_r2 = {it["magnet"]: it for it in btm.get_batch_task_items("g_slice")}
            assert items_r2[mags[4]]["retry_count"] == 1
            assert items_r2[mags[5]]["status"] == "failed" and items_r2[mags[5]]["retry_count"] == 0
            u2 = get_retry_daily_usage()
            assert u2["used"] == 3 and u2["rounds"] == 2

            # Round 3: daily_remaining == 0 -> hard-skip with ZERO 115 calls!
            fake_115.get_quota_info.reset_mock()
            fake_115.get_offline_tasks_for_links.reset_mock()
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            fake_115.get_quota_info.assert_not_called()
            fake_115.get_offline_tasks_for_links.assert_not_called()
        finally:
            env["cleanup"]()

    # --- Case 3: quota_reserve buffer (hard abort at usable<=0, clamp when usable < per_round, fallback on None) ---
    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            now = int(time.time())
            set_auto_retry_enabled(True)
            set_retry_budget_per_round(10)
            set_retry_budget_daily(100)
            set_retry_quota_reserve(50)

            mags = [f"magnet:?xt=urn:btih:{i:040x}" for i in range(10, 16)]
            _bulk_seed_groups([
                ("g_q", "QuotaGroup", "/dl/q", "partial", now - 60, [
                    (m, "", "failed", 0, 600, now - 10) for m in mags
                ])
            ])

            fake_115 = env["fake_115"]
            # Surplus = 40 <= reserve 50 -> usable_quota = 0 -> abort before any offline task lookup/submit!
            fake_115.get_quota_info.return_value = {"count": 100, "used": 60}
            fake_115.get_offline_tasks_for_links.reset_mock()
            fake_115.offline_download_specify_path.reset_mock()
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert fake_115.get_quota_info.call_count == 1
            fake_115.get_offline_tasks_for_links.assert_not_called()
            fake_115.offline_download_specify_path.assert_not_called()

            # Surplus = 52, reserve = 50 -> usable_quota = 2 -> effective_budget clamped to 2!
            fake_115.get_quota_info.return_value = {"count": 100, "used": 48}
            sub_batches = []
            fake_115.offline_download_specify_path.side_effect = lambda u, p: (sub_batches.append(u.splitlines()), True)[1]
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert len(sub_batches) == 1
            assert len(sub_batches[0]) == 2

            # get_quota_info returns None -> conservatively fall back to round_budget and proceed!
            fake_115.get_quota_info.return_value = None
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert len(sub_batches) == 2
            assert len(sub_batches[1]) == 4  # remaining 4 items submitted
        finally:
            env["cleanup"]()

    # --- Case 4: 3 backlog strategies (newest_first, oldest_first, recent_only_7d) & zero-arg mock compat ---
    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            now = int(time.time())
            set_auto_retry_enabled(True)
            set_retry_budget_per_round(1)
            set_retry_budget_daily(100)
            set_retry_quota_reserve(0)

            m_old = f"magnet:?xt=urn:btih:{'a'*40}"
            m_mid = f"magnet:?xt=urn:btih:{'b'*40}"
            m_new = f"magnet:?xt=urn:btih:{'c'*40}"
            _bulk_seed_groups([
                ("g_old_10d", "Old10d", "/dl", "partial", now - 10 * 86400, [(m_old, "", "failed", 0, 600, now - 5000)]),
                ("g_mid_2d", "Mid2d", "/dl", "partial", now - 2 * 86400, [(m_mid, "", "failed", 0, 600, now - 2000)]),
                ("g_new_1h", "New1h", "/dl", "partial", now - 3600, [(m_new, "", "failed", 0, 600, now - 100)]),
            ])

            fake_115 = env["fake_115"]
            fake_115.get_quota_info.return_value = {"count": 1000, "used": 0}
            seen_urls = []
            fake_115.offline_download_specify_path.side_effect = lambda u, p: (seen_urls.append(u.strip()), True)[1]

            # 4a. newest_first -> picks g_new_1h first
            set_retry_backlog_strategy("newest_first")
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert seen_urls == [m_new]

            # Reset all due timestamps & retry_count for next strategy test
            with SqlLiteLib() as sqlite:
                sqlite.execute_sql("UPDATE batch_task_item SET retry_count = 0, last_retry_at = NULL")
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_old_10d'", (now - 5000,))
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_mid_2d'", (now - 2000,))
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_new_1h'", (now - 100,))

            # 4b. oldest_first -> picks g_old_10d (earliest next_retry_at) first
            seen_urls.clear()
            set_retry_backlog_strategy("oldest_first")
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert seen_urls == [m_old]

            # Reset all due timestamps & test recent_only_7d with per_round=10 -> skips g_old_10d completely!
            with SqlLiteLib() as sqlite:
                sqlite.execute_sql("UPDATE batch_task_item SET retry_count = 0, last_retry_at = NULL")
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_old_10d'", (now - 5000,))
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_mid_2d'", (now - 2000,))
                sqlite.execute_sql("UPDATE batch_task_item SET next_retry_at = ? WHERE group_id = 'g_new_1h'", (now - 100,))

            seen_urls.clear()
            set_retry_budget_per_round(10)
            set_retry_backlog_strategy("recent_only_7d")
            with patch("app.core.batch_task_retry.time.sleep"), \
                 patch("app.core.batch_task_retry.add_task_to_queue"):
                btr.execute_batch_retry()
            assert seen_urls == [m_new, m_mid]
            old_row = btm.get_batch_task_items("g_old_10d")[0]
            assert old_row["status"] == "failed" and old_row["retry_count"] == 0

            # 4c. Zero-arg monkeypatched get_pending_retry_tasks() stays compatible (no TypeError)
            with patch.object(btr, "get_pending_retry_tasks", lambda: []):
                btr.execute_batch_retry()
        finally:
            env["cleanup"]()


def test_settings_and_full_config_retry_budget_strict_validation_and_persistence():
    """Verify GET/PATCH /api/v1/settings and GET/PUT /api/v1/config + export/import for all 4 retry budget fields."""
    with tempfile.TemporaryDirectory() as td:
        env = _setup_isolated_env(td)
        try:
            client = env["client"]
            headers = env["headers"]

            # 1. GET /api/v1/settings exposes all budget fields, status, and options
            r_get = client.get("/api/v1/settings", headers=headers)
            assert r_get.status_code == 200
            sb = r_get.json()
            assert sb["retry_budget_per_round"] == 20
            assert sb["retry_budget_daily"] == 100
            assert sb["retry_quota_reserve"] == 50
            assert sb["retry_backlog_strategy"] == "newest_first"
            assert sb["retry_budget"]["per_round"] == 20
            assert sb["retry_budget"]["daily_limit"] == 100
            assert sb["retry_budget"]["quota_reserve"] == 50
            assert sb["retry_budget_options"]["per_round"] == [10, 20, 50, 100]
            assert sb["retry_budget_options"]["daily"] == [50, 100, 200, 500]
            assert sb["retry_budget_options"]["quota_reserve"] == [0, 50, 100, 200]
            strat_values = [s["value"] for s in sb["retry_budget_options"]["backlog_strategies"]]
            assert strat_values == ["newest_first", "oldest_first", "recent_only_7d"]

            # 2. PATCH /api/v1/settings persists while auto_retry_enabled stays False (including 0 boundary values)
            r_patch = client.patch(
                "/api/v1/settings",
                json={
                    "retry_budget_per_round": 50,
                    "retry_budget_daily": 0,
                    "retry_quota_reserve": 0,
                    "retry_backlog_strategy": "recent_only_7d",
                },
                headers=headers,
            )
            assert r_patch.status_code == 200
            pb = r_patch.json()
            assert pb["auto_retry_enabled"] is False
            assert pb["retry_budget_per_round"] == 50
            assert pb["retry_budget_daily"] == 0
            assert pb["retry_quota_reserve"] == 0
            assert pb["retry_backlog_strategy"] == "recent_only_7d"
            assert pb["retry_budget"]["daily_remaining"] == 0

            disk_cfg = yaml.safe_load(open(env["cfg_file"], "r", encoding="utf-8"))
            assert disk_cfg["retry_budget_per_round"] == 50
            assert disk_cfg["retry_budget_daily"] == 0
            assert disk_cfg["retry_quota_reserve"] == 0
            assert disk_cfg["retry_backlog_strategy"] == "recent_only_7d"

            # 3. PATCH /api/v1/settings rejects bool/wrong types with 422 and out-of-range/invalid enum with 400
            for bad_422 in (
                {"retry_budget_per_round": True},
                {"retry_budget_daily": False},
                {"retry_quota_reserve": True},
                {"retry_budget_per_round": "20"},
                {"retry_backlog_strategy": 123},
                {"retry_backlog_strategy": True},
            ):
                resp_bad = client.patch("/api/v1/settings", json=bad_422, headers=headers)
                assert resp_bad.status_code == 422, f"Expected 422 for {bad_422}, got {resp_bad.status_code}"

            for bad_400 in (
                {"retry_budget_per_round": 0},
                {"retry_budget_per_round": 501},
                {"retry_budget_daily": -1},
                {"retry_budget_daily": 5001},
                {"retry_quota_reserve": -1},
                {"retry_quota_reserve": 2001},
                {"retry_backlog_strategy": "random_mode"},
                # Partial write guard: valid auto_retry_enabled paired with invalid budget must fail atomically!
                {"auto_retry_enabled": True, "retry_budget_per_round": 0},
            ):
                resp_bad = client.patch("/api/v1/settings", json=bad_400, headers=headers)
                assert resp_bad.status_code == 400, f"Expected 400 for {bad_400}, got {resp_bad.status_code}"

            # Confirm auto_retry_enabled was NOT partially mutated by the rejected payload above
            assert client.get("/api/v1/settings", headers=headers).json()["auto_retry_enabled"] is False

            # 4. GET & PUT /api/v1/config full round-trip + strict 422 rejection
            r_cfg = client.get("/api/v1/config", headers=headers)
            assert r_cfg.status_code == 200
            assert r_cfg.json()["retry_budget_per_round"] == 50
            assert r_cfg.json()["retry_budget_daily"] == 0
            assert r_cfg.json()["retry_backlog_strategy"] == "recent_only_7d"

            with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
                for bad_cfg in (
                    {"retry_budget_per_round": True},
                    {"retry_budget_per_round": 0},
                    {"retry_budget_daily": False},
                    {"retry_budget_daily": 99999},
                    {"retry_quota_reserve": -5},
                    {"retry_backlog_strategy": "invalid"},
                ):
                    r_bad_cfg = client.put("/api/v1/config", json=bad_cfg, headers=headers)
                    assert r_bad_cfg.status_code == 422, f"Expected 422 for PUT {bad_cfg}, got {r_bad_cfg.status_code}"

                r_put = client.put(
                    "/api/v1/config",
                    json={
                        "retry_budget_per_round": 30,
                        "retry_budget_daily": 250,
                        "retry_quota_reserve": 80,
                        "retry_backlog_strategy": "oldest_first",
                    },
                    headers=headers,
                )
                assert r_put.status_code == 200
                put_b = r_put.json()
                assert put_b["retry_budget_per_round"] == 30
                assert put_b["retry_budget_daily"] == 250
                assert put_b["retry_quota_reserve"] == 80
                assert put_b["retry_backlog_strategy"] == "oldest_first"

            # 5. Export & re-import preserve all 4 budget fields
            r_exp = client.get("/api/v1/config/export", headers=headers)
            assert r_exp.status_code == 200
            exp_doc = yaml.safe_load(r_exp.text)
            assert exp_doc["retry_budget_per_round"] == 30
            assert exp_doc["retry_budget_daily"] == 250
            assert exp_doc["retry_quota_reserve"] == 80
            assert exp_doc["retry_backlog_strategy"] == "oldest_first"

            exp_doc["retry_budget_per_round"] = 15
            exp_doc["retry_budget_daily"] = 75
            exp_doc["retry_quota_reserve"] = 25
            exp_doc["retry_backlog_strategy"] = "newest_first"
            with patch("app.core.tg_bot_manager.tg_bot_manager.sync_with_config", return_value={"state": "disabled", "running": False}):
                r_imp = client.post(
                    "/api/v1/config/import",
                    files={"file": ("config.yaml", yaml.safe_dump(exp_doc).encode("utf-8"), "application/x-yaml")},
                    headers=headers,
                )
                assert r_imp.status_code == 200

            after_imp = client.get("/api/v1/settings", headers=headers).json()
            assert after_imp["retry_budget_per_round"] == 15
            assert after_imp["retry_budget_daily"] == 75
            assert after_imp["retry_quota_reserve"] == 25
            assert after_imp["retry_backlog_strategy"] == "newest_first"
        finally:
            env["cleanup"]()


if __name__ == "__main__":
    test_full_counts_server_pagination_search_and_large_scale_over_1050()
    test_clear_preview_and_full_clear_parity_over_1050_excluding_running_and_preserving_sentinel()
    test_explain_query_plan_uses_core_indexes()
    test_auto_retry_budget_daily_zero_per_round_slicing_quota_reserve_strategies_and_manual_exempt()
    test_settings_and_full_config_retry_budget_strict_validation_and_persistence()
    print("All queue, budget, and clear regression tests passed!")
