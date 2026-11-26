# -*- coding: utf-8 -*-
"""Persistent SQLite operation audit log unifying Web, REST API, and Telegram Bot actions."""

import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

from app.utils.sqlitelib import SqlLiteLib

TZ_CN = timezone(timedelta(hours=8))
MAX_STORED_OPERATIONS = 500

_op_lock = threading.Lock()


def ensure_operation_log_table(sqlite) -> None:
    sqlite.execute_sql(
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
    sqlite.execute_sql(
        "CREATE INDEX IF NOT EXISTS idx_operation_log_created_at ON operation_log(created_at DESC)"
    )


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

    try:
        with _op_lock:
            with SqlLiteLib() as sqlite:
                ensure_operation_log_table(sqlite)
                sqlite.execute_sql(
                    "INSERT INTO operation_log (source, action, summary, detail, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (src, act, summ, det, st, now),
                )
                total = sqlite.query_one("SELECT COUNT(*) FROM operation_log") or 0
                if total > MAX_STORED_OPERATIONS:
                    sqlite.execute_sql(
                        """
                        DELETE FROM operation_log
                        WHERE id NOT IN (
                            SELECT id FROM operation_log ORDER BY id DESC LIMIT ?
                        )
                        """,
                        (MAX_STORED_OPERATIONS,),
                    )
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
                count = int(sqlite.query_one("SELECT COUNT(*) FROM operation_log") or 0)
                sqlite.execute_sql("DELETE FROM operation_log")
                return count
    except Exception:
        return 0
