# -*- coding: utf-8 -*-

import os
import sqlite3
import init
from typing import Optional


def get_db_user_version(db_file: Optional[str] = None) -> int:
    path = db_file or init.DB_FILE
    if not path or not os.path.exists(path):
        return 0
    conn = sqlite3.connect(path, timeout=15)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        conn.close()


def set_db_user_version(version: int, db_file: Optional[str] = None) -> None:
    path = db_file or init.DB_FILE
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
    finally:
        conn.close()


class SqlLiteLib:
    def __init__(self):
        self.conn: Optional[sqlite3.Connection] = None
        self.cursor: Optional[sqlite3.Cursor] = None
        self.logger = init.logger

    def __enter__(self):
        self.connect(init.DB_FILE)  # 自动连接
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()  # 自动关闭连接

    def connect(self, db_file: str):
        parent = os.path.dirname(os.path.abspath(db_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_file, timeout=15)
        self.cursor = self.conn.cursor()
        # 单文件安全事务模式（避免残留 -wal/-shm 副文件，保障外部脚本随时热备份 config/ 可完整恢复）
        self.cursor.execute("PRAGMA journal_mode = DELETE")
        self.cursor.execute("PRAGMA synchronous = FULL")
        self.cursor.execute("PRAGMA busy_timeout = 5000")

    def execute_sql(self, sql: str, params: tuple = ()):
        try:
            self.cursor.execute(sql, params)
            self.conn.commit()
        except Exception as e:
            self.conn.rollback()
            self.logger.error(f"执行查询时发生错误: {e}, sql: {sql}")

    def query(self, sql: str, params: tuple = ()):
        self.cursor.execute(sql, params)
        res_list = self.cursor.fetchall()
        return res_list
    
    def query_all(self, sql: str, params: tuple = ()):
        """查询所有记录，返回字典列表"""
        try:
            self.cursor.execute(sql, params)
            columns = [description[0] for description in self.cursor.description]
            rows = self.cursor.fetchall()
            return [dict(zip(columns, row)) for row in rows]
        except Exception as e:
            self.logger.error(f"执行查询时发生错误: {e}, sql: {sql}")
            return []
    
    def query_one(self, sql: str, params=None):
        try:
            self.cursor.execute(sql, params or ())
            res = self.cursor.fetchone()
            return res[0] if res else None
        except Exception as e:
            self.logger.error(f"执行查询时发生错误: {e}, sql: {sql}")
            return None
            
    def query_row(self, sql: str, params=None):
        try:
            self.cursor.execute(sql, params or ())
            res = self.cursor.fetchone()
            return res if res else None
        except Exception as e:
            self.logger.error(f"执行查询时发生错误: {e}, sql: {sql}")

    def close(self):
        if self.cursor is not None:
            self.cursor.close()
        if self.conn is not None:
            self.conn.close()
