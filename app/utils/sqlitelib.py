# -*- coding: utf-8 -*-

from contextlib import contextmanager
import os
import sqlite3
import threading
import init
from typing import Optional

# 模块级可重入写锁，串行化进程内并发 SQLite 写事务，消除 SQLITE_BUSY / 锁升级死锁
_db_write_lock = threading.RLock()


def get_db_user_version(db_file: Optional[str] = None) -> int:
    path = db_file or init.DB_FILE
    if not path or not os.path.exists(path):
        return 0
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.execute("PRAGMA busy_timeout = 15000")
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        conn.close()


def set_db_user_version(version: int, db_file: Optional[str] = None, sqlite_conn: Optional["SqlLiteLib"] = None) -> None:
    if sqlite_conn is not None and getattr(sqlite_conn, "conn", None) is not None:
        with _db_write_lock:
            sqlite_conn.cursor.execute(f"PRAGMA user_version = {int(version)}")
            if not getattr(sqlite_conn, "_in_explicit_tx", False):
                sqlite_conn.conn.commit()
        return
    path = db_file or init.DB_FILE
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _db_write_lock:
        conn = sqlite3.connect(path, timeout=15)
        try:
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.commit()
        finally:
            conn.close()


def configure_db_journal_mode(mode: str = "DELETE", db_file: Optional[str] = None, sqlite_conn: Optional["SqlLiteLib"] = None) -> None:
    """仅在初始化阶段配置一次 journal_mode，避免每次 connect() 争抢排他锁。"""
    clean_mode = str(mode or "DELETE").strip().upper()
    if clean_mode not in ("DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"):
        raise ValueError(f"Unsupported SQLite journal_mode: {mode!r}")
    if sqlite_conn is not None and getattr(sqlite_conn, "conn", None) is not None:
        with _db_write_lock:
            sqlite_conn.cursor.execute(f"PRAGMA journal_mode = {clean_mode}")
            if not getattr(sqlite_conn, "_in_explicit_tx", False):
                sqlite_conn.conn.commit()
        return
    path = db_file or init.DB_FILE
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _db_write_lock:
        conn = sqlite3.connect(path, timeout=15)
        try:
            conn.execute("PRAGMA busy_timeout = 15000")
            conn.execute(f"PRAGMA journal_mode = {clean_mode}")
            conn.commit()
        finally:
            conn.close()


class SqlLiteLib:
    def __init__(self):
        self.conn: Optional[sqlite3.Connection] = None
        self.cursor: Optional[sqlite3.Cursor] = None
        self.logger = init.logger
        self._in_explicit_tx: bool = False

    def __enter__(self):
        self.connect(init.DB_FILE)  # 自动连接
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()  # 自动关闭连接

    def _log_error(self, msg: str) -> None:
        lg = self.logger or getattr(init, "logger", None)
        if lg is not None:
            lg.error(msg)

    def connect(self, db_file: str):
        parent = os.path.dirname(os.path.abspath(db_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_file, timeout=15)
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA busy_timeout = 15000")
            cursor.execute("PRAGMA synchronous = FULL")
            self.conn = conn
            self.cursor = cursor
            self._in_explicit_tx = False
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            self.conn = None
            self.cursor = None
            self._in_explicit_tx = False
            raise

    @contextmanager
    def transaction(self, *, immediate: bool = True):
        """
        在单连接单事务内原子执行多条读写，绝不吞异常：
        - 持有模块级写锁并执行 BEGIN IMMEDIATE，避免并发读写锁升级触发 SQLITE_BUSY；
        - 正常退出统一 COMMIT；发生任何异常自动 ROLLBACK 并原样上抛。
        """
        if self.conn is None or self.cursor is None:
            raise RuntimeError("SQLite connection is not open")
        with _db_write_lock:
            if self._in_explicit_tx:
                # 已处于外层显式事务内，直接复用同一事务边界
                yield self
                return
            begin_sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
            self._in_explicit_tx = True
            try:
                self.conn.execute(begin_sql)
                yield self
                self.conn.commit()
            except Exception:
                try:
                    if self.conn is not None and self.conn.in_transaction:
                        self.conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                self._in_explicit_tx = False

    def execute_strict(self, sql: str, params: tuple = ()):
        """不吞异常的写入执行：在 transaction() 内延后提交，否则持写锁单条提交并失败回滚抛异常。"""
        if self._in_explicit_tx:
            self.cursor.execute(sql, params)
            return self.cursor
        with _db_write_lock:
            try:
                self.cursor.execute(sql, params)
                self.conn.commit()
                return self.cursor
            except Exception as e:
                try:
                    if self.conn is not None:
                        self.conn.rollback()
                except Exception:
                    pass
                self._log_error(f"执行写入时发生错误: {e}, sql: {sql}")
                raise

    def executemany_strict(self, sql: str, seq_of_params):
        """不吞异常的批量写入执行。"""
        if self._in_explicit_tx:
            self.cursor.executemany(sql, seq_of_params)
            return self.cursor
        with _db_write_lock:
            try:
                self.cursor.executemany(sql, seq_of_params)
                self.conn.commit()
                return self.cursor
            except Exception as e:
                try:
                    if self.conn is not None:
                        self.conn.rollback()
                except Exception:
                    pass
                self._log_error(f"执行批量写入时发生错误: {e}, sql: {sql}")
                raise

    def query_one_strict(self, sql: str, params=None):
        """不吞异常的单值查询，失败直接上抛。"""
        try:
            self.cursor.execute(sql, params or ())
            res = self.cursor.fetchone()
            return res[0] if res else None
        except Exception as e:
            self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")
            raise

    def query_all_strict(self, sql: str, params=None):
        """不吞异常的字典列表查询，失败直接上抛。"""
        try:
            self.cursor.execute(sql, params or ())
            columns = [description[0] for description in (self.cursor.description or [])]
            rows = self.cursor.fetchall()
            return [dict(zip(columns, row)) for row in rows]
        except Exception as e:
            self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")
            raise

    def execute_sql(self, sql: str, params: tuple = ()):
        if self._in_explicit_tx:
            self.cursor.execute(sql, params)
            return
        with _db_write_lock:
            try:
                self.cursor.execute(sql, params)
                self.conn.commit()
            except Exception as e:
                try:
                    if self.conn is not None:
                        self.conn.rollback()
                except Exception:
                    pass
                self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")

    def query(self, sql: str, params: tuple = ()):
        self.cursor.execute(sql, params)
        res_list = self.cursor.fetchall()
        return res_list

    def query_all(self, sql: str, params: tuple = ()):
        """查询所有记录，返回字典列表"""
        try:
            self.cursor.execute(sql, params)
            columns = [description[0] for description in (self.cursor.description or [])]
            rows = self.cursor.fetchall()
            return [dict(zip(columns, row)) for row in rows]
        except Exception as e:
            self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")
            return []

    def query_one(self, sql: str, params=None):
        try:
            self.cursor.execute(sql, params or ())
            res = self.cursor.fetchone()
            return res[0] if res else None
        except Exception as e:
            self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")
            return None

    def query_row(self, sql: str, params=None):
        try:
            self.cursor.execute(sql, params or ())
            res = self.cursor.fetchone()
            return res if res else None
        except Exception as e:
            self._log_error(f"执行查询时发生错误: {e}, sql: {sql}")
            return None

    def close(self):
        try:
            if self.cursor is not None:
                self.cursor.close()
        finally:
            self.cursor = None
            try:
                if self.conn is not None:
                    self.conn.close()
            finally:
                self.conn = None
                self._in_explicit_tx = False
