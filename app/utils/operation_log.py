# -*- coding: utf-8 -*-
"""Persistent SQLite operation audit log unifying Web, REST API, and Telegram Bot actions."""

import os
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

import init
from app.utils.sqlitelib import SqlLiteLib

TZ_CN = timezone(timedelta(hours=8))
MAX_STORED_OPERATIONS = 500

_op_lock = threading.Lock()
# 按 DB 绝对路径缓存建表完成标记（附带 dev/ino 防同名重建 DB 文件后失效）
_initialized_db_cache: Dict[str, Optional[Tuple[int, int]]] = {}


def _get_db_file_signature(db_path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(db_path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _resolve_db_path(db_path: Optional[str] = None) -> str:
    return os.path.abspath(db_path or getattr(init, "DB_FILE", "config/db.db"))


def _is_db_initialized(db_path: str) -> bool:
    if db_path not in _initialized_db_cache:
        return False
    cached_sig = _initialized_db_cache.get(db_path)
    cur_sig = _get_db_file_signature(db_path)
    if cur_sig is None or cached_sig != cur_sig:
        _initialized_db_cache.pop(db_path, None)
        return False
    return True


def _mark_db_initialized(db_path: str) -> None:
    sig = _get_db_file_signature(db_path)
    if sig is not None:
        _initialized_db_cache[db_path] = sig


def reset_operation_log_cache() -> None:
    """重置建表完成路径缓存（供单测使用）。"""
    with _op_lock:
        _initialized_db_cache.clear()


def ensure_operation_log_table(sqlite, db_path: Optional[str] = None) -> None:
    resolved = _resolve_db_path(db_path)
    with sqlite.transaction():
        sqlite.execute_strict(
            """
            CREATE TABLE IF NOT EXISTS operation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                action TEXT NOT NULL,
                summary TEXT NOT NULL,
                detail TEXT DEFAULT '',
                status TEXT DEFAULT 'ok',
                created_at INTEGER NOT NULL
            )
            """
        )
        sqlite.execute_strict(
            "CREATE INDEX IF NOT EXISTS idx_operation_log_created_at ON operation_log(created_at DESC)"
        )
    _mark_db_initialized(resolved)


def _table_exists(sqlite) -> bool:
    return bool(
        sqlite.query_one(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'operation_log'"
        )
    )


def _fmt_ts(ts: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _insert_and_prune(sqlite, src: str, act: str, summ: str, det: str, st: str, now: int) -> None:
    with sqlite.transaction():
        sqlite.execute_strict(
            "INSERT INTO operation_log (source, action, summary, detail, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (src, act, summ, det, st, now),
        )
        total = sqlite.query_one_strict("SELECT COUNT(*) FROM operation_log") or 0
        if total > MAX_STORED_OPERATIONS:
            sqlite.execute_strict(
                """
                DELETE FROM operation_log
                WHERE id NOT IN (
                    SELECT id FROM operation_log ORDER BY id DESC LIMIT ?
                )
                """,
                (MAX_STORED_OPERATIONS,),
            )


def record_operation(
    source: str,
    action: str,
    summary: str,
    *,
    detail: str = "",
    status: str = "ok",
) -> None:
    """Append an operation entry to SQLite and prune oldest rows beyond MAX_STORED_OPERATIONS."""
    src = str(source or "System").strip() or "System"
    act = str(action or "操作").strip() or "操作"
    summ = str(summary or "").strip()[:300]
    det = str(detail or "").strip()[:500]
    st = "error" if status == "error" else ("warn" if status == "warn" else "ok")
    now = int(time.time())
    db_path = _resolve_db_path()

    try:
        with _op_lock:
            with SqlLiteLib() as sqlite:
                if not _is_db_initialized(db_path):
                    ensure_operation_log_table(sqlite, db_path=db_path)
                try:
                    _insert_and_prune(sqlite, src, act, summ, det, st, now)
                except sqlite3.OperationalError as oe:
                    if "no such table" in str(oe).lower():
                        _initialized_db_cache.pop(db_path, None)
                        ensure_operation_log_table(sqlite, db_path=db_path)
                        _insert_and_prune(sqlite, src, act, summ, det, st, now)
                    else:
                        raise
    except Exception:
        # Operation logging must never break primary user flows
        pass


def list_recent_operations(limit: int = 15, source: Optional[str] = None) -> List[Dict]:
    """Return latest operations newest-first for Dashboard & API."""
    lim = max(1, min(200, int(limit or 15)))
    try:
        with SqlLiteLib() as sqlite:
            if not _table_exists(sqlite):
                return []
            if source and source.strip():
                rows = sqlite.query_all(
                    """
                    SELECT id, source, action, summary, detail, status, created_at
                    FROM operation_log
                    WHERE source = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (source.strip(), lim),
                ) or []
            else:
                rows = sqlite.query_all(
                    """
                    SELECT id, source, action, summary, detail, status, created_at
                    FROM operation_log
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ) or []
        result: List[Dict] = []
        for r in rows:
            ts = int(r.get("created_at") or 0)
            result.append({
                "id": r.get("id"),
                "source": r.get("source") or "System",
                "action": r.get("action") or "",
                "summary": r.get("summary") or "",
                "detail": r.get("detail") or "",
                "status": r.get("status") or "ok",
                "created_at": ts,
                "created_text": _fmt_ts(ts),
            })
        return result
    except Exception:
        return []


def clear_operation_logs() -> int:
    try:
        with _op_lock:
            with SqlLiteLib() as sqlite:
                if not _table_exists(sqlite):
                    return 0
                with sqlite.transaction():
                    count = int(sqlite.query_one_strict("SELECT COUNT(*) FROM operation_log") or 0)
                    sqlite.execute_strict("DELETE FROM operation_log")
                return count
    except Exception:
        return 0
