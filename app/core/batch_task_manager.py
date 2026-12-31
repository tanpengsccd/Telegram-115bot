# -*- coding: utf-8 -*-

"""
批量任务管理模块
负责批量下载任务的创建、追踪、重试管理
"""

import init
import os
import re
import sqlite3
import uuid
import time
from datetime import datetime, timedelta
from app.utils.file_link_parser import canonicalize_download_link
from app.utils.sqlitelib import SqlLiteLib
from typing import List, Dict, Optional

PATH_UNCONFIRMED_STATUS = "path_unconfirmed"
_CONFIRMED_GROUP_STATUSES_SQL = "('pending', 'partial', 'completed', 'failed')"
_VALID_INITIAL_STATUSES = frozenset({"pending", PATH_UNCONFIRMED_STATUS})


def normalize_cloud_path(path: Optional[str]) -> str:
    """规范化 115 云盘路径（统一正斜杠、折叠重复斜杠、去末尾斜杠但保留根 '/'）。"""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    raw = re.sub(r"/+", "/", raw)
    if raw != "/":
        raw = raw.rstrip("/")
    return raw


def join_cloud_path(parent_path: Optional[str], folder_name: Optional[str]) -> str:
    """按明确父目录 + 子目录名语义拼接完整目标路径（绝不使用 endswith 猜测父目录是否已含子目录）。"""
    norm_parent = normalize_cloud_path(parent_path)
    norm_folder = str(folder_name or "").strip().replace("\\", "/").strip("/")
    if norm_parent and norm_folder:
        if norm_parent == "/":
            return f"/{norm_folder}"
        return f"{norm_parent}/{norm_folder}"
    if norm_parent:
        return norm_parent
    return f"/{norm_folder}" if norm_folder else ""


def initialize_batch_task_tables(reset_sql=False, sqlite: Optional[SqlLiteLib] = None, run_migration: bool = True):
    """
    初始化批量任务相关数据库表

    Args:
        reset_sql: 是否重置数据库表（默认False，仅当需要清空数据时设为True）
        sqlite: 可选复用的 SqlLiteLib 连接（避免 init_db 内部嵌套打开子连接）
        run_migration: 是否在建表后执行旧版 offline_task 迁移（默认 True）
    """
    def _init_tables(conn: SqlLiteLib) -> None:
        # 只有在 reset_sql=True 时才删除旧表
        if reset_sql:
            conn.execute_sql("DROP TABLE IF EXISTS batch_task_group")
            conn.execute_sql("DROP TABLE IF EXISTS batch_task_item")
            conn.execute_sql("DROP TABLE IF EXISTS ownership_quarantine")
            if getattr(init, "logger", None):
                init.logger.info("🗑️ 已清理旧的批量任务数据库表（RESET_SQL=True）")

        # 批量任务组表（使用整数时间戳，记录原始消息ID、实际生效目标路径与目录 CID）
        create_group_table = """
        CREATE TABLE IF NOT EXISTS batch_task_group (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT UNIQUE NOT NULL,
            folder_name TEXT NOT NULL,
            save_path TEXT NOT NULL,
            effective_target_path TEXT DEFAULT '',
            target_cid TEXT DEFAULT '',
            total_count INTEGER NOT NULL,
            success_count INTEGER DEFAULT 0,
            failed_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            chat_id INTEGER,
            origin_message_id INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
        conn.execute_sql(create_group_table)

        # 兼容旧库：若缺少 chat_id / origin_message_id / target_cid / effective_target_path 字段则自动迁移补列
        existing_cols = {
            row.get("name") for row in (conn.query_all("PRAGMA table_info(batch_task_group)") or [])
            if isinstance(row, dict)
        }
        if "chat_id" not in existing_cols:
            conn.execute_sql("ALTER TABLE batch_task_group ADD COLUMN chat_id INTEGER")
        if "origin_message_id" not in existing_cols:
            conn.execute_sql("ALTER TABLE batch_task_group ADD COLUMN origin_message_id INTEGER")
        if "target_cid" not in existing_cols:
            conn.execute_sql("ALTER TABLE batch_task_group ADD COLUMN target_cid TEXT DEFAULT ''")
        if "effective_target_path" not in existing_cols:
            conn.execute_sql("ALTER TABLE batch_task_group ADD COLUMN effective_target_path TEXT DEFAULT ''")

        # 批量任务项表（使用整数时间戳，持久化归属标记、目录 CID、云端哈希与 task_id 供重试/孤儿恢复安全校验）
        create_item_table = """
        CREATE TABLE IF NOT EXISTS batch_task_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            magnet TEXT NOT NULL,
            resource_name TEXT,
            status TEXT DEFAULT 'pending',
            retry_count INTEGER DEFAULT 0,
            max_retry INTEGER DEFAULT 5,
            last_retry_at INTEGER,
            next_retry_at INTEGER,
            completed_at INTEGER,
            created_at INTEGER NOT NULL,
            owned_by_current_submit INTEGER DEFAULT 0,
            cloud_wp_path_id TEXT DEFAULT '',
            cloud_info_hash TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            account_fingerprint TEXT DEFAULT '',
            account_token_version INTEGER DEFAULT 0
        )
        """
        conn.execute_sql(create_item_table)

        # 兼容旧库：补充「本轮等待时长」与「提交归属/目标目录 CID/云端哈希/task_id/账号指纹与版本」字段
        item_cols = {
            row.get("name") for row in (conn.query_all("PRAGMA table_info(batch_task_item)") or [])
            if isinstance(row, dict)
        }
        if "current_wait" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN current_wait INTEGER")
        if "owned_by_current_submit" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN owned_by_current_submit INTEGER DEFAULT 0")
        if "cloud_wp_path_id" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN cloud_wp_path_id TEXT DEFAULT ''")
        if "cloud_info_hash" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN cloud_info_hash TEXT DEFAULT ''")
        if "task_id" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN task_id TEXT DEFAULT ''")
        if "account_fingerprint" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN account_fingerprint TEXT DEFAULT ''")
        if "account_token_version" not in item_cols:
            conn.execute_sql("ALTER TABLE batch_task_item ADD COLUMN account_token_version INTEGER DEFAULT 0")

        # 独立持久化归属隔离表（P1-06：当 batch_task_item UPDATE 被阻断或 sidecar 写失败时仍保留跨重启隔离记录；item_id=0 表示全局 fail-closed 锁）
        conn.execute_sql(
            """
            CREATE TABLE IF NOT EXISTS ownership_quarantine (
                item_id INTEGER PRIMARY KEY,
                group_id TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )

        # 幂等创建热路径查询索引（按 group_id 查明细 + 按 status/next_retry_at 扫描到期重试任务 + 全量队列分页聚合）
        conn.execute_sql("CREATE INDEX IF NOT EXISTS idx_bti_group_id ON batch_task_item(group_id)")
        conn.execute_sql(
            "CREATE INDEX IF NOT EXISTS idx_bti_status_next_retry ON batch_task_item(status, next_retry_at)"
        )
        conn.execute_sql(
            "CREATE INDEX IF NOT EXISTS idx_bti_group_status ON batch_task_item(group_id, status)"
        )
        conn.execute_sql(
            "CREATE INDEX IF NOT EXISTS idx_btg_created_id ON batch_task_group(created_at DESC, id DESC)"
        )

        # 面板可配置项存储表（如重试最长等待上限）
        from app.utils.bot_settings import ensure_settings_table
        ensure_settings_table(conn)

        if getattr(init, "logger", None):
            if reset_sql:
                init.logger.info("✅ 批量任务数据库表已重置（使用时间戳格式）")
            else:
                init.logger.info("✅ 批量任务数据库表初始化完成（使用时间戳格式）")

    if sqlite is not None:
        _init_tables(sqlite)
    else:
        with SqlLiteLib() as own_sqlite:
            _init_tables(own_sqlite)

    # 将旧版 /rl 重试列表（offline_task）迁移到统一任务组（独立连接，避免嵌套）
    if run_migration:
        try:
            migrated = migrate_legacy_offline_tasks()
            if migrated and getattr(init, "logger", None):
                init.logger.info(f"📦 已将 {migrated} 条旧版 /rl 重试记录迁移到统一任务队列")
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"迁移旧版重试记录失败: {e}")


def generate_batch_folder_name(task_count: int) -> str:
    """
    生成默认批量任务文件夹名
    格式: {yyyyMMdd HHmmss}+{任务数量}V

    Args:
        task_count: 任务数量

    Returns:
        文件夹名称，例如: "20251011 143025+5V"
    """
    now = datetime.now()
    timestamp = now.strftime("%Y%m%d %H%M%S")
    folder_name = f"{timestamp}+{task_count}V"
    return folder_name


def create_batch_task_group(
    folder_name: str,
    save_path: str,
    total_count: int,
    chat_id: Optional[int] = None,
    origin_message_id: Optional[int] = None,
    created_at: Optional[int] = None,
    *,
    initial_status: str = "pending",
) -> str:
    """
    创建任务组（批量或单链接）

    Args:
        folder_name: 文件夹名称（单链接任务为空字符串）
        save_path: 保存路径
        total_count: 总任务数
        chat_id: 用户聊天ID（用于后台重试通知）
        origin_message_id: 原始添加任务的消息ID（用于引用回复）
        created_at: 任务添加时间（默认当前时间）
        initial_status: 初始状态（'pending' 或隔离态 'path_unconfirmed'）

    Returns:
        group_id: 任务组唯一标识
    """
    eff_status = str(initial_status or "pending").strip()
    if eff_status not in _VALID_INITIAL_STATUSES:
        raise ValueError(f"非法任务组初始状态: {initial_status!r}")
    current_timestamp = int(time.time())
    created_timestamp = int(created_at) if created_at else current_timestamp
    norm_save = normalize_cloud_path(save_path)
    norm_folder = str(folder_name or "").strip().replace("\\", "/").strip("/")
    eff_target = join_cloud_path(norm_save, norm_folder)
    sql = """
    INSERT INTO batch_task_group
    (group_id, folder_name, save_path, effective_target_path, total_count, status, chat_id, origin_message_id, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    group_id = ""
    max_attempts = 5
    with SqlLiteLib() as sqlite:
        for attempt in range(max_attempts):
            candidate_id = uuid.uuid4().hex[:12]  # 12位 hex 降低碰撞概率，完全兼容存量 8 位历史 ID
            try:
                sqlite.execute_strict(
                    sql,
                    (
                        candidate_id,
                        norm_folder,
                        norm_save,
                        eff_target,
                        total_count,
                        eff_status,
                        chat_id,
                        origin_message_id,
                        created_timestamp,
                        current_timestamp,
                    ),
                )
                group_id = candidate_id
                break
            except sqlite3.IntegrityError:
                if attempt >= max_attempts - 1:
                    raise

    if getattr(init, "logger", None):
        init.logger.info(
            f"📦 创建批量任务组: {group_id}, 文件夹: {folder_name}, 任务数: {total_count}, 初始状态: {eff_status}"
        )
    return group_id


def save_batch_task_items(
    group_id: str,
    links: List[Dict],
    *,
    initial_status: str = "pending",
) -> None:
    """
    保存批量任务项（单连接单事务原子写入，不吞异常）

    Args:
        group_id: 任务组ID
        links: 链接列表，格式: [{"link": "magnet:...", "type": DownloadUrlType}, ...]
        initial_status: 初始状态（'pending' 或隔离态 'path_unconfirmed'）
    """
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS

    eff_status = str(initial_status or "pending").strip()
    if eff_status not in _VALID_INITIAL_STATUSES:
        raise ValueError(f"非法任务项初始状态: {initial_status!r}")

    current_timestamp = int(time.time())
    next_retry_val = None if eff_status == PATH_UNCONFIRMED_STATUS else current_timestamp
    from app.core.open_115_offline import OpenAPI115OfflineMixin

    rows = []
    for link_info in (links or []):
        magnet = (link_info.get("link", "") if isinstance(link_info, dict) else "") or ""
        if not magnet:
            continue
        owned_flag = 1 if (isinstance(link_info, dict) and link_info.get("owned_by_current_submit") is True) else 0
        wp_cid = str(link_info.get("wp_path_id") or "").strip() if isinstance(link_info, dict) else ""
        ih_val = (
            str(link_info.get("cloud_info_hash") or link_info.get("info_hash") or "").strip()
            if isinstance(link_info, dict)
            else ""
        )
        tid_val = ""
        if isinstance(link_info, dict):
            alias_vals: List[str] = []
            tid_conflict = False
            for tid_key in ("task_id", "cloud_task_id", "id"):
                if tid_key in link_info and link_info.get(tid_key) is not None and link_info.get(tid_key) != "":
                    parsed_t, inv_t = OpenAPI115OfflineMixin._parse_valid_task_id(link_info.get(tid_key))
                    if inv_t:
                        tid_conflict = True
                        break
                    if parsed_t:
                        alias_vals.append(parsed_t)
            if tid_conflict or len(set(alias_vals)) > 1:
                owned_flag = 0
                tid_val = ""
            elif alias_vals:
                tid_val = alias_vals[0]
        acct_fp = str(link_info.get("account_fingerprint") or "").strip() if isinstance(link_info, dict) else ""
        raw_acct_ver = link_info.get("account_token_version") if isinstance(link_info, dict) else 0
        acct_ver = raw_acct_ver if (type(raw_acct_ver) is int and raw_acct_ver > 0) else 0
        rows.append((
            group_id,
            magnet,
            eff_status,
            BASE_RETRY_WAIT_SECONDS,
            next_retry_val,
            current_timestamp,
            owned_flag,
            wp_cid,
            ih_val,
            tid_val,
            acct_fp,
            acct_ver,
        ))

    if rows:
        sql = """
        INSERT INTO batch_task_item
        (group_id, magnet, status, retry_count, current_wait, next_retry_at, created_at,
         owned_by_current_submit, cloud_wp_path_id, cloud_info_hash, task_id, account_fingerprint, account_token_version)
        VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with SqlLiteLib() as sqlite:
            with sqlite.transaction():
                sqlite.executemany_strict(sql, rows)

    if getattr(init, "logger", None):
        init.logger.info(f"💾 已保存 {len(rows)} 个批量任务项到组 {group_id} (status={eff_status})")


def _ensure_ownership_quarantine_table(sqlite: SqlLiteLib) -> None:
    sqlite.execute_strict(
        """
        CREATE TABLE IF NOT EXISTS ownership_quarantine (
            item_id INTEGER PRIMARY KEY,
            group_id TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )
        """
    )


def record_ownership_quarantine_in_db(
    item_ids: Optional[List[int]] = None,
    *,
    group_id: str = "",
    reason: str = "",
    global_block: bool = False,
) -> bool:
    """将撤销归属失败或 sidecar 损坏的隔离记录写入独立 SQLite 表 ownership_quarantine（不受 batch_task_item 触发器影响）。"""
    clean_ids = sorted({
        int(x) for x in (item_ids or [])
        if x is not None and not isinstance(x, bool) and int(x) > 0
    })
    if global_block:
        clean_ids = [0] + clean_ids
    if not clean_ids and not str(group_id or "").strip():
        return True
    gid = str(group_id or "").strip()
    rsn = str(reason or "revoke_failed").strip()[:200]
    now_ts = int(time.time())
    try:
        with SqlLiteLib() as sqlite:
            with sqlite.transaction():
                _ensure_ownership_quarantine_table(sqlite)
                if clean_ids:
                    for qid in clean_ids:
                        sqlite.execute_strict(
                            """
                            INSERT OR REPLACE INTO ownership_quarantine (item_id, group_id, reason, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (qid, gid, rsn, now_ts),
                        )
                elif gid:
                    sqlite.execute_strict(
                        """
                        INSERT OR REPLACE INTO ownership_quarantine (item_id, group_id, reason, created_at)
                        VALUES (0, ?, ?, ?)
                        """,
                        (gid, rsn, now_ts),
                    )
        return True
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.warn(f"写入 SQLite 归属隔离表 ownership_quarantine 失败: {e}")
        return False


def clear_ownership_quarantine_in_db(item_ids: Optional[List[int]] = None) -> bool:
    """当某任务项在后续事务中确认成功撤销旧归属后，从 SQLite 隔离表移除对应 item_id（绝不清零全局锁 item_id=0）。"""
    clean_ids = sorted({
        int(x) for x in (item_ids or [])
        if x is not None and not isinstance(x, bool) and int(x) > 0
    })
    if not clean_ids:
        return True
    db_file = str(getattr(init, "DB_FILE", "") or "").strip()
    if not db_file:
        return True
    if db_file != ":memory:" and not db_file.startswith("file:") and not os.path.exists(db_file):
        return True
    try:
        with SqlLiteLib() as sqlite:
            exists = sqlite.query_one(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'ownership_quarantine'"
            )
            if not exists:
                return True
            with sqlite.transaction():
                placeholders = ",".join("?" for _ in clean_ids)
                sqlite.execute_strict(
                    f"DELETE FROM ownership_quarantine WHERE item_id IN ({placeholders})",
                    tuple(clean_ids),
                )
        return True
    except Exception:
        return False


def is_ownership_quarantined_in_db(
    item_id: Optional[int] = None,
    *,
    group_id: str = "",
) -> bool:
    """
    查询 SQLite 独立表 ownership_quarantine 是否命中全局锁 (item_id=0)、指定 item_id 或指定 group_id；
    若表存在且查询抛异常则 fail-closed 返回 True！
    """
    db_file = str(getattr(init, "DB_FILE", "") or "").strip()
    if not db_file:
        return False
    if db_file != ":memory:" and not db_file.startswith("file:") and not os.path.exists(db_file):
        return False
    gid = str(group_id or "").strip()
    try:
        with SqlLiteLib() as sqlite:
            exists = sqlite.query_one_strict(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'ownership_quarantine'"
            )
            if not exists:
                return False
            # 全局锁 item_id=0 立即阻断所有自动删记录与清理
            global_cnt = sqlite.query_one_strict(
                "SELECT COUNT(*) FROM ownership_quarantine WHERE item_id = 0"
            )
            if int(global_cnt or 0) > 0:
                return True
            if item_id is not None and not isinstance(item_id, bool) and int(item_id) > 0:
                item_cnt = sqlite.query_one_strict(
                    "SELECT COUNT(*) FROM ownership_quarantine WHERE item_id = ?",
                    (int(item_id),),
                )
                if int(item_cnt or 0) > 0:
                    return True
            if gid:
                grp_cnt = sqlite.query_one_strict(
                    "SELECT COUNT(*) FROM ownership_quarantine WHERE group_id = ?",
                    (gid,),
                )
                if int(grp_cnt or 0) > 0:
                    return True
            return False
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.warn(f"查询 SQLite 归属隔离表异常，启用 fail-closed 保护: {e}")
        return True


def mark_task_items_ownership(
    group_id: str,
    owned_keys: List[str],
    *,
    wp_path_id: str = "",
    account_fingerprint: str = "",
    account_token_version: int = 0,
    info_hash_map: Optional[Dict[str, str]] = None,
    task_id_map: Optional[Dict[str, str]] = None,
) -> int:
    """将经请求级明细显式确认 owned_by_current_submit=True 的任务项持久化归属标记、目标目录 CID、哈希、task_id 与账号范围。"""
    from app.core.open_115_offline import OpenAPI115OfflineMixin

    gid = str(group_id or "").strip()
    norm_keys = {str(k or "").strip() for k in (owned_keys or []) if str(k or "").strip()}
    if not gid or not norm_keys:
        return 0
    wp_clean = str(wp_path_id or "").strip()
    fp_clean = str(account_fingerprint or "").strip()
    ver_clean = account_token_version if (type(account_token_version) is int and account_token_version > 0) else 0
    ih_lookup = info_hash_map if isinstance(info_hash_map, dict) else {}
    tid_lookup = task_id_map if isinstance(task_id_map, dict) else {}
    updated = 0
    with SqlLiteLib() as sqlite:
        rows = sqlite.query_all(
            "SELECT id, magnet FROM batch_task_item WHERE group_id = ?",
            (gid,),
        ) or []
        matched = []
        for row in rows:
            m = str(row.get("magnet") or "").strip()
            ck = canonicalize_download_link(m) or m
            if m in norm_keys or ck in norm_keys:
                ih_val = str(ih_lookup.get(ck) or ih_lookup.get(m) or "").strip()
                raw_tid = tid_lookup.get(ck) if ck in tid_lookup else tid_lookup.get(m)
                tid_parsed, tid_inv = OpenAPI115OfflineMixin._parse_valid_task_id(raw_tid)
                if tid_inv:
                    continue
                matched.append((int(row["id"]), ih_val, tid_parsed or ""))
        if matched:
            with sqlite.transaction():
                for item_id, ih_val, tid_val in matched:
                    cur = sqlite.execute_strict(
                        """
                        UPDATE batch_task_item
                        SET owned_by_current_submit = 1,
                            cloud_wp_path_id = CASE WHEN ? != '' THEN ? ELSE cloud_wp_path_id END,
                            cloud_info_hash = CASE WHEN ? != '' THEN ? ELSE cloud_info_hash END,
                            task_id = CASE WHEN ? != '' THEN ? ELSE task_id END,
                            account_fingerprint = CASE WHEN ? != '' THEN ? ELSE account_fingerprint END,
                            account_token_version = CASE WHEN ? > 0 THEN ? ELSE account_token_version END
                        WHERE id = ?
                        """,
                        (wp_clean, wp_clean, ih_val, ih_val, tid_val, tid_val, fp_clean, fp_clean, ver_clean, ver_clean, item_id),
                    )
                    updated += int(cur.rowcount or 0)
    return updated


def revoke_task_items_ownership(
    group_id: str,
    *,
    item_ids: Optional[List[int]] = None,
    magnets: Optional[List[str]] = None,
) -> int:
    """
    在发起新一轮重提之前，在同一 SQLite 事务中原子撤销待重提项的全部旧归属证据：
    - 置 owned_by_current_submit=0, cloud_wp_path_id='', cloud_info_hash='', task_id='',
      account_fingerprint='', account_token_version=0；
    - 严格走 execute_strict，并在同一事务内校验：
      1) 目标行集合实际总更新行数 rowcount == len(unique_ids)（阻断 SQLite RAISE(IGNORE) 触发器 0 行更新旁路！）；
      2) UPDATE 后立即 SELECT 复核每一目标行确实满足 owned_by_current_submit == 0 及清空后字段；
      任一行未成功撤销时先尽力将对应项写入独立 ownership_quarantine 表，再立即抛出 RuntimeError 并回滚事务！
    """
    gid = str(group_id or "").strip()
    target_ids: set = set()
    for raw_id in (item_ids or []):
        if raw_id is not None and not isinstance(raw_id, bool):
            target_ids.add(int(raw_id))

    magnet_keys: set = set()
    for raw_m in (magnets or []):
        m = str(raw_m or "").strip()
        if not m:
            continue
        ck = canonicalize_download_link(m) or m
        magnet_keys.add(m)
        if ck:
            magnet_keys.add(ck)

    if not target_ids and not (gid and magnet_keys):
        return 0

    cleared = 0
    unique_ids: List[int] = sorted(target_ids)
    try:
        with SqlLiteLib() as sqlite:
            with sqlite.transaction():
                if gid and magnet_keys:
                    rows = sqlite.query_all_strict(
                        "SELECT id, magnet FROM batch_task_item WHERE group_id = ?",
                        (gid,),
                    ) or []
                    for row in rows:
                        m = str(row.get("magnet") or "").strip()
                        ck = canonicalize_download_link(m) or m
                        if m in magnet_keys or ck in magnet_keys:
                            target_ids.add(int(row["id"]))

                unique_ids = sorted(target_ids)
                if not unique_ids:
                    return 0

                for item_id in unique_ids:
                    cur = sqlite.execute_strict(
                        """
                        UPDATE batch_task_item
                        SET owned_by_current_submit = 0,
                            cloud_wp_path_id = '',
                            cloud_info_hash = '',
                            task_id = '',
                            account_fingerprint = '',
                            account_token_version = 0
                        WHERE id = ?
                        """,
                        (item_id,),
                    )
                    rc = int(cur.rowcount or 0)
                    if rc != 1:
                        raise RuntimeError(
                            f"撤销任务项归属影响行数异常 (item_id={item_id}, rowcount={rc}, expected=1)"
                        )
                    cleared += rc

                if cleared != len(unique_ids):
                    raise RuntimeError(
                        f"撤销任务项归属总影响行数异常 (cleared={cleared}, expected={len(unique_ids)})"
                    )

                placeholders = ",".join("?" for _ in unique_ids)
                verify_rows = sqlite.query_all_strict(
                    f"""
                    SELECT id, owned_by_current_submit, cloud_wp_path_id, cloud_info_hash,
                           task_id, account_fingerprint, account_token_version
                    FROM batch_task_item
                    WHERE id IN ({placeholders})
                    """,
                    tuple(unique_ids),
                ) or []
                if len(verify_rows) != len(unique_ids):
                    raise RuntimeError(
                        f"撤销任务项归属后复核行数缺失 (found={len(verify_rows)}, expected={len(unique_ids)})"
                    )
                for vrow in verify_rows:
                    vid = int(vrow["id"])
                    if (
                        int(vrow.get("owned_by_current_submit") or 0) != 0
                        or str(vrow.get("cloud_wp_path_id") or "") != ""
                        or str(vrow.get("cloud_info_hash") or "") != ""
                        or str(vrow.get("task_id") or "") != ""
                        or str(vrow.get("account_fingerprint") or "") != ""
                        or int(vrow.get("account_token_version") or 0) != 0
                    ):
                        raise RuntimeError(
                            f"撤销任务项归属后状态复核失败 (item_id={vid}, row={vrow!r})"
                        )
        return cleared
    except Exception as rev_exc:
        if unique_ids or gid:
            record_ownership_quarantine_in_db(
                unique_ids,
                group_id=gid,
                reason=f"revoke_failed:{type(rev_exc).__name__}",
            )
        raise


def set_task_items_ownership_from_detail(
    group_id: str,
    detail,
    *,
    submitted_magnets: Optional[List[str]] = None,
) -> Dict[str, int]:
    """
    根据每一轮离线提交返回的请求级不可变明细，在同一事务中**原子覆盖**本轮提交子项的数据库归属状态：
    - 显式 owned_by_current_submit is True 且 task_id/id 与 info_hash 无别名冲突的子项 -> 置 owned_by_current_submit=1，
      并持久化 cloud_wp_path_id、cloud_info_hash、task_id、account_fingerprint 与 account_token_version；
    - 本轮提交但非归属或存在身份冲突的子项（如 existing / existing_active / existing_done / failed / unknown）->
      强制清零 owned_by_current_submit=0、cloud_wp_path_id=''、cloud_info_hash=''、task_id=''、
      account_fingerprint=''、account_token_version=0！
    """
    from collections.abc import Mapping
    from app.core.open_115_offline import OpenAPI115OfflineMixin, extract_owned_submit_keys

    gid = str(group_id or "").strip()
    if not gid:
        return {"owned_updated": 0, "cleared_updated": 0}

    _ok, owned_keys, non_owned_keys = extract_owned_submit_keys(detail)
    detail_wp = str(detail.get("wp_path_id") or "").strip() if isinstance(detail, Mapping) else ""
    detail_fp = str(detail.get("account_fingerprint") or "").strip() if isinstance(detail, Mapping) else ""
    raw_det_ver = detail.get("account_token_version") if isinstance(detail, Mapping) else 0
    detail_ver = raw_det_ver if (type(raw_det_ver) is int and raw_det_ver > 0) else 0

    owned_meta_by_key: Dict[str, Dict[str, str]] = {}
    conflicted_keys: set = set()
    if isinstance(detail, Mapping):
        for item in (detail.get("results") or ()):
            if not isinstance(item, Mapping):
                continue
            u = str(item.get("url") or item.get("link") or "").strip()
            ck = str(item.get("canonical_key") or "").strip() or canonicalize_download_link(u) or u
            if not ck:
                continue
            if item.get("owned_by_current_submit") is True and ck in owned_keys:
                tid_val, tid_inv = OpenAPI115OfflineMixin._extract_canonical_task_id(item)
                ih_val, ih_inv = OpenAPI115OfflineMixin._extract_canonical_info_hash(item)
                if tid_inv or ih_inv:
                    conflicted_keys.add(ck)
                    if u:
                        conflicted_keys.add(u)
                    continue
                owned_meta_by_key[ck] = {
                    "wp_path_id": str(item.get("wp_path_id") or detail_wp).strip(),
                    "info_hash": ih_val or "",
                    "task_id": tid_val or "",
                }
                if u:
                    owned_meta_by_key[u] = owned_meta_by_key[ck]

    owned_keys = set(owned_keys) - conflicted_keys
    non_owned_keys = set(non_owned_keys) | conflicted_keys

    submitted_keys = set(non_owned_keys)
    for raw_m in (submitted_magnets or []):
        m = str(raw_m or "").strip()
        if not m:
            continue
        ck = canonicalize_download_link(m) or m
        submitted_keys.add(m)
        if ck:
            submitted_keys.add(ck)

    owned_updated = 0
    cleared_updated = 0
    with SqlLiteLib() as sqlite:
        rows = sqlite.query_all(
            "SELECT id, magnet FROM batch_task_item WHERE group_id = ?",
            (gid,),
        ) or []
        to_own = []
        to_clear = []
        for row in rows:
            item_id = int(row["id"])
            m = str(row.get("magnet") or "").strip()
            ck = canonicalize_download_link(m) or m
            if (m in owned_keys or ck in owned_keys) and not (m in non_owned_keys or ck in non_owned_keys):
                meta = owned_meta_by_key.get(ck) or owned_meta_by_key.get(m) or {}
                to_own.append((
                    item_id,
                    str(meta.get("wp_path_id") or detail_wp).strip(),
                    str(meta.get("info_hash") or "").strip(),
                    str(meta.get("task_id") or "").strip(),
                ))
            elif m in submitted_keys or ck in submitted_keys:
                to_clear.append(item_id)

        if to_own or to_clear:
            with sqlite.transaction():
                for item_id, wp_val, ih_val, tid_val in to_own:
                    cur = sqlite.execute_strict(
                        """
                        UPDATE batch_task_item
                        SET owned_by_current_submit = 1,
                            cloud_wp_path_id = CASE WHEN ? != '' THEN ? ELSE cloud_wp_path_id END,
                            cloud_info_hash = ?,
                            task_id = ?,
                            account_fingerprint = ?,
                            account_token_version = ?
                        WHERE id = ?
                        """,
                        (wp_val, wp_val, ih_val, tid_val, detail_fp, detail_ver, item_id),
                    )
                    rc = int(cur.rowcount or 0)
                    if rc != 1:
                        raise RuntimeError(
                            f"写回任务项归属影响行数异常 (item_id={item_id}, rowcount={rc}, expected=1)"
                        )
                    owned_updated += rc
                for item_id in to_clear:
                    cur = sqlite.execute_strict(
                        """
                        UPDATE batch_task_item
                        SET owned_by_current_submit = 0,
                            cloud_wp_path_id = '',
                            cloud_info_hash = '',
                            task_id = '',
                            account_fingerprint = '',
                            account_token_version = 0
                        WHERE id = ?
                        """,
                        (item_id,),
                    )
                    rc = int(cur.rowcount or 0)
                    if rc != 1:
                        raise RuntimeError(
                            f"清零任务项归属影响行数异常 (item_id={item_id}, rowcount={rc}, expected=1)"
                        )
                    cleared_updated += rc
                if to_clear:
                    placeholders = ",".join("?" for _ in to_clear)
                    vrows = sqlite.query_all_strict(
                        f"SELECT id, owned_by_current_submit, task_id FROM batch_task_item WHERE id IN ({placeholders})",
                        tuple(to_clear),
                    ) or []
                    if len(vrows) != len(to_clear) or any(
                        int(r.get("owned_by_current_submit") or 0) != 0 or str(r.get("task_id") or "") != ""
                        for r in vrows
                    ):
                        raise RuntimeError(f"清零任务项归属后状态复核失败: {vrows!r}")

    return {"owned_updated": owned_updated, "cleared_updated": cleared_updated}


def update_task_item_status(magnet: str, group_id: str, status: str, resource_name: Optional[str] = None) -> None:
    """
    更新批量任务项状态

    Args:
        magnet: 磁力链接
        group_id: 任务组ID
        status: 状态 (success/failed/pending)
        resource_name: 资源名称（可选）
    """
    with SqlLiteLib() as sqlite:
        if status == 'success':
            # 成功任务：更新状态、资源名称、完成时间（使用Unix时间戳）
            completed_timestamp = int(time.time())
            sql = """
            UPDATE batch_task_item
            SET status = ?, resource_name = COALESCE(NULLIF(?, ''), resource_name), completed_at = ?
            WHERE magnet = ? AND group_id = ?
            """
            sqlite.execute_sql(sql, (status, resource_name or "", completed_timestamp, magnet, group_id))
        elif status == 'failed':
            # 失败任务：进入待重试；若尚未进行过后台重试，则下一轮调度立即重新提交（等待时间从基数开始翻倍）
            from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS
            now_ts = int(time.time())
            sql = """
            UPDATE batch_task_item
            SET status = ?,
                resource_name = COALESCE(NULLIF(?, ''), resource_name),
                current_wait = COALESCE(current_wait, ?),
                next_retry_at = CASE WHEN last_retry_at IS NULL THEN ? ELSE next_retry_at END
            WHERE magnet = ? AND group_id = ?
            """
            sqlite.execute_sql(sql, (status, resource_name or "", BASE_RETRY_WAIT_SECONDS, now_ts, magnet, group_id))
        else:
            sql = """
            UPDATE batch_task_item
            SET status = ?
            WHERE magnet = ? AND group_id = ?
            """
            sqlite.execute_sql(sql, (status, magnet, group_id))


def update_task_group_counts(group_id: str) -> None:
    """
    更新批量任务组的成功/失败计数（单连接单事务原子更新；查询失败或 total_count <= 0 时绝不误标 completed）

    Args:
        group_id: 任务组ID
    """
    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            total_raw = sqlite.query_one_strict(
                "SELECT total_count FROM batch_task_group WHERE group_id = ?",
                (group_id,),
            )
            if total_raw is None:
                return
            total_count = int(total_raw)

            success_raw = sqlite.query_one_strict(
                "SELECT COUNT(*) FROM batch_task_item WHERE group_id = ? AND status = 'success'",
                (group_id,),
            )
            failed_raw = sqlite.query_one_strict(
                "SELECT COUNT(*) FROM batch_task_item WHERE group_id = ? AND (status = 'failed' OR status = 'dead')",
                (group_id,),
            )
            unconfirmed_raw = sqlite.query_one_strict(
                "SELECT COUNT(*) FROM batch_task_item WHERE group_id = ? AND status = 'path_unconfirmed'",
                (group_id,),
            )
            if success_raw is None or failed_raw is None:
                return
            success_count = int(success_raw)
            failed_count = int(failed_raw)
            unconfirmed_count = int(unconfirmed_raw or 0)

            current_timestamp = int(time.time())
            new_status = None
            if unconfirmed_count > 0:
                new_status = PATH_UNCONFIRMED_STATUS
            elif total_count > 0 and (success_count + failed_count >= total_count):
                new_status = "completed" if failed_count == 0 else "partial"

            if new_status is not None:
                sqlite.execute_strict(
                    """
                    UPDATE batch_task_group
                    SET success_count = ?, failed_count = ?, status = ?, updated_at = ?
                    WHERE group_id = ?
                    """,
                    (success_count, failed_count, new_status, current_timestamp, group_id),
                )
            else:
                sqlite.execute_strict(
                    """
                    UPDATE batch_task_group
                    SET success_count = ?, failed_count = ?, updated_at = ?
                    WHERE group_id = ?
                    """,
                    (success_count, failed_count, current_timestamp, group_id),
                )

    if getattr(init, "logger", None):
        if new_status == "completed":
            init.logger.info(f"✅ 批量任务组 {group_id} 已全部完成")
        elif new_status == "partial":
            init.logger.info(f"⚠️ 批量任务组 {group_id} 部分完成 (成功:{success_count}, 失败:{failed_count})")


def calculate_next_retry_time(retry_count: int) -> int:
    """
    计算下次检查时间（2 倍指数退避）：
    第 n 轮后台重试等待 = 基数(10分钟) × 2^n，且不超过面板配置的最长等待上限（默认 24 小时）。

    Args:
        retry_count: 当前已进行的后台重试次数

    Returns:
        下次检查时间（Unix时间戳）
    """
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS, get_retry_max_wait_seconds
    wait = min(BASE_RETRY_WAIT_SECONDS * (2 ** (max(0, int(retry_count)) + 1)), get_retry_max_wait_seconds())
    return int(time.time()) + int(wait)


def get_pending_retry_tasks(
    limit: int = 100,
    *,
    strategy: str = "oldest_first",
    recent_days: int = 7,
    now: Optional[int] = None,
) -> List[Dict]:
    """
    获取已到期的待重试任务（next_retry_at <= now；仅接受已确认组状态，彻底排除 path_unconfirmed）。
    支持积压调度策略：
      - oldest_first: 优先处理最早到期的任务（历史默认）
      - newest_first: 优先处理最新创建的任务组，防止新任务被历史积压饿死
      - recent_only_7d: 仅处理近 recent_days 天内创建的任务组（新任务优先），跳过更老的历史积压
    """
    current_timestamp = int(time.time()) if now is None else int(now)
    safe_limit = max(1, min(1000, int(limit or 100)))
    strat = str(strategy or "oldest_first").strip().lower()

    extra_where = ""
    params: list = [current_timestamp]
    if strat == "recent_only_7d":
        cutoff_ts = current_timestamp - max(1, int(recent_days or 7)) * 86400
        extra_where = " AND btg.created_at >= ?"
        params.append(cutoff_ts)
        order_sql = "btg.created_at DESC, bti.next_retry_at ASC, bti.id ASC"
    elif strat == "newest_first":
        order_sql = "btg.created_at DESC, bti.next_retry_at ASC, bti.id ASC"
    else:
        order_sql = "bti.next_retry_at ASC, bti.id ASC"

    params.append(safe_limit)

    with SqlLiteLib() as sqlite:
        sql = f"""
        SELECT bti.* FROM batch_task_item bti
        INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
        WHERE bti.status = 'failed'
        AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
        AND COALESCE(bti.next_retry_at, 0) <= ?
        {extra_where}
        ORDER BY {order_sql}
        LIMIT ?
        """
        tasks = sqlite.query_all(sql, tuple(params))
        return tasks if tasks else []


def get_due_retry_tasks_for_group(group_id: str, now: Optional[int] = None) -> List[Dict]:
    """在持有组锁后重新查询该任务组当前仍到期的 failed 子项（仅接受已确认组状态），杜绝使用加锁前过期快照。"""
    current_timestamp = int(time.time()) if now is None else int(now)
    with SqlLiteLib() as sqlite:
        sql = f"""
        SELECT bti.* FROM batch_task_item bti
        INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
        WHERE bti.group_id = ?
        AND bti.status = 'failed'
        AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
        AND COALESCE(bti.next_retry_at, 0) <= ?
        ORDER BY bti.id ASC
        """
        tasks = sqlite.query_all(sql, (group_id, current_timestamp))
        return tasks if tasks else []


get_due_retry_tasks = get_due_retry_tasks_for_group


def get_orphaned_pending_tasks(
    stale_seconds: int = 1800,
    exclude_group_ids: Optional[set] = None,
    now: Optional[int] = None,
) -> List[Dict]:
    """查询超时且非当前活跃执行者的遗留 pending 子项（仅接受已确认组状态，彻底排除 path_unconfirmed）。"""
    now_ts = int(time.time()) if now is None else int(now)
    cutoff = now_ts - max(0, int(stale_seconds))
    excluded = {str(g) for g in (exclude_group_ids or set()) if g}

    with SqlLiteLib() as sqlite:
        if int(stale_seconds) <= 0:
            sql = f"""
            SELECT bti.* FROM batch_task_item bti
            INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
            WHERE bti.status = 'pending'
            AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
            AND COALESCE(bti.next_retry_at, 0) <= ?
            ORDER BY bti.created_at ASC, bti.id ASC
            LIMIT 200
            """
            rows = sqlite.query_all(sql, (now_ts,)) or []
        else:
            sql = f"""
            SELECT bti.* FROM batch_task_item bti
            INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
            WHERE bti.status = 'pending'
            AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
            AND bti.created_at <= ?
            AND COALESCE(bti.next_retry_at, 0) <= ?
            ORDER BY bti.created_at ASC, bti.id ASC
            LIMIT 200
            """
            rows = sqlite.query_all(sql, (cutoff, now_ts)) or []

    if excluded:
        rows = [r for r in rows if str(r.get("group_id") or "") not in excluded]
    return rows


def get_pending_items_for_group(
    group_id: str,
    stale_seconds: int = 1800,
    now: Optional[int] = None,
) -> List[Dict]:
    """在组锁内重查该组待恢复的孤立 pending 子项（仅接受已确认组状态，彻底排除 path_unconfirmed）。"""
    now_ts = int(time.time()) if now is None else int(now)
    cutoff = now_ts - max(0, int(stale_seconds))
    with SqlLiteLib() as sqlite:
        if int(stale_seconds) <= 0:
            sql = f"""
            SELECT bti.* FROM batch_task_item bti
            INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
            WHERE bti.group_id = ? AND bti.status = 'pending'
            AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
            AND COALESCE(bti.next_retry_at, 0) <= ?
            ORDER BY bti.id ASC
            """
            return sqlite.query_all(sql, (group_id, now_ts)) or []
        sql = f"""
        SELECT bti.* FROM batch_task_item bti
        INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
        WHERE bti.group_id = ? AND bti.status = 'pending'
        AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
        AND bti.created_at <= ?
        AND COALESCE(bti.next_retry_at, 0) <= ?
        ORDER BY bti.id ASC
        """
        return sqlite.query_all(sql, (group_id, cutoff, now_ts)) or []


def transition_pending_item_to_failed(item_id: int, defer_seconds: int = 0) -> bool:
    """条件将单个孤立 pending 子项转为可重试 failed（仅在自身为 pending 且所属任务组已确认路径时生效）。"""
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS

    next_at = int(time.time()) + max(0, int(defer_seconds or 0))
    with SqlLiteLib() as sqlite:
        cur = sqlite.execute_strict(
            f"""
            UPDATE batch_task_item
            SET status = 'failed', current_wait = COALESCE(current_wait, ?), next_retry_at = ?
            WHERE id = ? AND status = 'pending'
            AND EXISTS (
                SELECT 1 FROM batch_task_group btg
                WHERE btg.group_id = batch_task_item.group_id
                AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
            )
            """,
            (BASE_RETRY_WAIT_SECONDS, next_at, int(item_id)),
        )
        return (cur.rowcount or 0) > 0


def defer_pending_item(item_id: int, delay_seconds: int) -> bool:
    """推迟孤立 pending 子项的下一次云端复查时间（仅在仍为 pending 时生效）。"""
    next_at = int(time.time()) + max(1, int(delay_seconds))
    with SqlLiteLib() as sqlite:
        cur = sqlite.execute_strict(
            "UPDATE batch_task_item SET next_retry_at = ? WHERE id = ? AND status = 'pending'",
            (next_at, int(item_id)),
        )
        return (cur.rowcount or 0) > 0


def update_task_item_status_conditional(
    item_id: int,
    new_status: str,
    *,
    expected_statuses: tuple = ("failed", "pending", "dead"),
    expected_retry_count: Optional[int] = None,
    resource_name: Optional[str] = None,
) -> bool:
    """带旧状态与 retry_count 乐观校验的任务项状态更新；受影响行数为 0 时返回 False。"""
    if not expected_statuses:
        return False
    placeholders = ",".join("?" for _ in expected_statuses)
    where_parts = [f"id = ?", f"status IN ({placeholders})"]
    where_params: list = [int(item_id), *expected_statuses]
    if expected_retry_count is not None:
        where_parts.append("COALESCE(retry_count, 0) = ?")
        where_params.append(int(expected_retry_count))
    where_sql = " AND ".join(where_parts)

    with SqlLiteLib() as sqlite:
        if new_status == "success":
            completed_ts = int(time.time())
            sql = f"""
            UPDATE batch_task_item
            SET status = 'success',
                resource_name = COALESCE(NULLIF(?, ''), resource_name),
                completed_at = ?
            WHERE {where_sql}
            """
            cur = sqlite.execute_strict(sql, (resource_name or "", completed_ts, *where_params))
        elif new_status == "failed":
            from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS
            now_ts = int(time.time())
            sql = f"""
            UPDATE batch_task_item
            SET status = 'failed',
                resource_name = COALESCE(NULLIF(?, ''), resource_name),
                current_wait = COALESCE(current_wait, ?),
                next_retry_at = CASE WHEN last_retry_at IS NULL THEN ? ELSE next_retry_at END
            WHERE {where_sql}
            """
            cur = sqlite.execute_strict(sql, (resource_name or "", BASE_RETRY_WAIT_SECONDS, now_ts, *where_params))
        else:
            sql = f"UPDATE batch_task_item SET status = ? WHERE {where_sql}"
            cur = sqlite.execute_strict(sql, (new_status, *where_params))
        return (cur.rowcount or 0) > 0


def schedule_retry_attempt(
    item_id: int,
    retry_count: int,
    wait_seconds: int,
    now: Optional[int] = None,
    *,
    expected_status: Optional[str] = None,
    expected_retry_count: Optional[int] = None,
) -> bool:
    """记录一次重新提交：更新尝试次数、本轮等待时长与下次检查时间（支持条件乐观锁校验）。"""
    now_ts = int(now or time.time())
    where_parts = ["id = ?"]
    params: list = [int(retry_count), int(wait_seconds), now_ts, now_ts + int(wait_seconds), int(item_id)]
    if expected_status is not None:
        where_parts.append("status = ?")
        params.append(expected_status)
    if expected_retry_count is not None:
        where_parts.append("COALESCE(retry_count, 0) = ?")
        params.append(int(expected_retry_count))
    sql = f"""
    UPDATE batch_task_item
    SET status = 'failed', retry_count = ?, current_wait = ?, last_retry_at = ?, next_retry_at = ?
    WHERE {' AND '.join(where_parts)}
    """
    with SqlLiteLib() as sqlite:
        cur = sqlite.execute_strict(sql, tuple(params))
        return (cur.rowcount or 0) > 0


def defer_retry_attempt(
    item_id: int,
    delay_seconds: int,
    *,
    expected_status: Optional[str] = None,
    expected_retry_count: Optional[int] = None,
) -> bool:
    """推迟下次检查（不计入尝试次数；支持条件乐观锁校验）。"""
    where_parts = ["id = ?"]
    params: list = [int(time.time()) + int(delay_seconds), int(item_id)]
    if expected_status is not None:
        where_parts.append("status = ?")
        params.append(expected_status)
    if expected_retry_count is not None:
        where_parts.append("COALESCE(retry_count, 0) = ?")
        params.append(int(expected_retry_count))
    sql = f"UPDATE batch_task_item SET next_retry_at = ? WHERE {' AND '.join(where_parts)}"
    with SqlLiteLib() as sqlite:
        cur = sqlite.execute_strict(sql, tuple(params))
        return (cur.rowcount or 0) > 0


def mark_group_items_path_unconfirmed(group_id: str, error_msg: str = "") -> int:
    """
    将目标目录尚未确认（例如建子目录失败回退父目录时持久化目标路径失败）的任务组及其未完成子项
    原子标记为不可自动重试状态 'path_unconfirmed'：
    - 后台自动重试、外层 finally 收尾与孤立 pending 恢复均严禁将其转入重试或盲目提交至旧目录；
    - 仅在通过 update_group_target_path(..., restore_path_unconfirmed=True) 修复并确认目标目录后才允许恢复。
    """
    gid = str(group_id or "").strip()
    if not gid:
        return 0
    now_ts = int(time.time())
    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            cur = sqlite.execute_strict(
                """
                UPDATE batch_task_item
                SET status = ?, next_retry_at = NULL
                WHERE group_id = ? AND status IN ('pending', 'failed')
                """,
                (PATH_UNCONFIRMED_STATUS, gid),
            )
            affected = int(cur.rowcount or 0)
            sqlite.execute_strict(
                """
                UPDATE batch_task_group
                SET status = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (PATH_UNCONFIRMED_STATUS, now_ts, gid),
            )
    if getattr(init, "logger", None):
        hint = f": {error_msg}" if error_msg else ""
        init.logger.warn(
            f"⚠️ 已将任务组 {gid} ({affected} 项) 标记为不可自动重试状态 '{PATH_UNCONFIRMED_STATUS}'{hint}"
        )
    return affected


def mark_pending_items_failed(group_id: str, defer_seconds: int = 0) -> int:
    """
    对话内跟踪结束后仍处于 pending 的项（提交失败/查询异常）转入待重试；
    若该任务组已被标记为 'path_unconfirmed'，严禁将任何子项转为 'failed' 进入自动重试！
    """
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS
    with SqlLiteLib() as sqlite:
        grp_status = sqlite.query_one(
            "SELECT status FROM batch_task_group WHERE group_id = ?",
            (group_id,),
        )
        if str(grp_status or "").strip() not in ("pending", "partial", "completed", "failed"):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"⏭ 任务组 {group_id} 处于未确认状态 ({grp_status!r})，跳过 mark_pending_items_failed 以防投递到未确认目录"
                )
            return 0
        count = sqlite.query_one(
            "SELECT COUNT(*) FROM batch_task_item WHERE group_id = ? AND status = 'pending'",
            (group_id,),
        ) or 0
        if count:
            next_at = int(time.time()) + max(0, int(defer_seconds or 0))
            sqlite.execute_sql(
                """
                UPDATE batch_task_item
                SET status = 'failed', current_wait = COALESCE(current_wait, ?), next_retry_at = ?
                WHERE group_id = ? AND status = 'pending'
                """,
                (BASE_RETRY_WAIT_SECONDS, next_at, group_id),
            )
    if count:
        update_task_group_counts(group_id)
    return int(count)


def update_retry_attempt(task_id: int, retry_count: int) -> None:
    """兼容旧接口：按 2 倍退避规则更新重试尝试信息"""
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS, get_retry_max_wait_seconds
    wait = min(BASE_RETRY_WAIT_SECONDS * (2 ** max(1, int(retry_count))), get_retry_max_wait_seconds())
    schedule_retry_attempt(task_id, retry_count, wait)


def mark_task_as_dead(
    task_id: int,
    *,
    expected_status: Optional[str] = None,
    expected_retry_count: Optional[int] = None,
    retry_count: Optional[int] = None,
    cap_seconds: Optional[int] = None,
) -> bool:
    """
    标记任务为死任务（达到重试等待上限仍未完成；支持乐观锁条件更新，记录真实重试次数与阈值）。
    """
    where_parts = ["id = ?"]
    params: list = [int(task_id)]
    if expected_status is not None:
        where_parts.append("status = ?")
        params.append(expected_status)
    if expected_retry_count is not None:
        where_parts.append("COALESCE(retry_count, 0) = ?")
        params.append(int(expected_retry_count))

    with SqlLiteLib() as sqlite:
        sql = f"UPDATE batch_task_item SET status = 'dead' WHERE {' AND '.join(where_parts)}"
        cur = sqlite.execute_strict(sql, tuple(params))
        updated = (cur.rowcount or 0) > 0

    if updated and getattr(init, "logger", None):
        from app.utils.bot_settings import format_wait_duration, get_retry_max_wait_seconds
        eff_cap = int(cap_seconds) if cap_seconds is not None else get_retry_max_wait_seconds()
        eff_rc = retry_count if retry_count is not None else expected_retry_count
        rc_hint = f"已重试 {int(eff_rc)} 次，" if eff_rc is not None else ""
        init.logger.warn(
            f"☠️ 任务 {task_id} 已标记为死任务（{rc_hint}已达等待上限 {format_wait_duration(eff_cap)} 仍未完成）"
        )
    return updated


def generate_magnet_txt_file(group_id: str, folder_path: str, folder_name: str) -> bool:
    """
    生成磁力链接TXT文件

    Args:
        group_id: 任务组ID
        folder_path: 文件夹路径（115云盘路径）
        folder_name: 文件夹名称

    Returns:
        是否成功生成
    """
    import os
    from app.core.open_115 import file_sha1

    temp_txt_path = None
    try:
        # 从数据库获取所有任务的磁力链接
        with SqlLiteLib() as sqlite:
            sql = """
            SELECT magnet, resource_name, status
            FROM batch_task_item
            WHERE group_id = ?
            ORDER BY id ASC
            """
            tasks = sqlite.query_all(sql, (group_id,))

        if not tasks:
            init.logger.warn(f"任务组 {group_id} 没有找到任务项")
            return False

        # 构建TXT内容
        txt_content_lines = []
        txt_content_lines.append(f"批量任务组: {group_id}")
        txt_content_lines.append(f"文件夹: {folder_name}")
        txt_content_lines.append(f"总任务数: {len(tasks)}")
        txt_content_lines.append(f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        txt_content_lines.append("=" * 80)
        txt_content_lines.append("")

        for idx, task in enumerate(tasks, 1):
            status_emoji = "✅" if task['status'] == 'success' else "❌"
            resource_name = task.get('resource_name') or '未知资源'
            txt_content_lines.append(f"{idx}. {status_emoji} {resource_name}")
            txt_content_lines.append(f"   {task['magnet']}")
            txt_content_lines.append("")

        txt_content = "\n".join(txt_content_lines)

        # 使用115 API上传TXT文件
        safe_folder_name = (folder_name or f"batch_{group_id}").replace("/", "-").replace("\\", "-").strip()
        if not safe_folder_name:
            safe_folder_name = f"batch_{group_id}"
        txt_filename = f"{safe_folder_name}.txt"

        # 确保临时目录存在后再写入本地临时文件
        temp_dir = getattr(init, "TEMP", None) or "/tmp"
        os.makedirs(temp_dir, exist_ok=True)
        temp_txt_path = os.path.join(temp_dir, f"{group_id}_{txt_filename}")
        with open(temp_txt_path, 'w', encoding='utf-8') as f:
            f.write(txt_content)

        file_size = os.path.getsize(temp_txt_path)
        sha1_value = file_sha1(temp_txt_path)

        # 上传到115云盘（OpenAPI_115.upload_file 仅接受关键字参数并返回 (is_upload, bingo)）
        upload_result = init.openapi_115.upload_file(
            target=folder_path,
            file_name=txt_filename,
            file_size=file_size,
            fileid=sha1_value,
            file_path=temp_txt_path,
            request_times=1,
        )
        is_uploaded = bool(upload_result[0]) if isinstance(upload_result, tuple) else bool(upload_result)

        if is_uploaded:
            init.logger.info(f"📄 已生成磁力链接TXT文件: {folder_path}/{txt_filename}")
            return True
        else:
            init.logger.error(f"❌ 上传TXT文件失败: {txt_filename}")
            return False

    except Exception as e:
        init.logger.error(f"生成磁力链接TXT文件失败: {e}")
        return False
    finally:
        if temp_txt_path and os.path.exists(temp_txt_path):
            try:
                os.remove(temp_txt_path)
            except Exception as rm_err:
                init.logger.warn(f"清理临时TXT文件失败: {rm_err}")


def get_batch_task_group_info(group_id: str) -> Optional[Dict]:
    """
    获取批量任务组信息

    Args:
        group_id: 任务组ID

    Returns:
        任务组信息字典，如果不存在返回None
    """
    with SqlLiteLib() as sqlite:
        sql = "SELECT * FROM batch_task_group WHERE group_id = ?"
        result = sqlite.query_all(sql, (group_id,))
        return result[0] if result else None


def get_dead_task_groups() -> List[Dict]:
    """
    获取包含死任务的任务组

    Returns:
        包含死任务的任务组列表
    """
    with SqlLiteLib() as sqlite:
        sql = """
        SELECT DISTINCT btg.*
        FROM batch_task_group btg
        INNER JOIN batch_task_item bti ON btg.group_id = bti.group_id
        WHERE bti.status = 'dead'
        """
        return sqlite.query_all(sql)


def get_recent_batch_task_groups(limit: int = 8) -> List[Dict]:
    """获取最近的批量任务组（供对话任务队列持久化展示，重启后仍可点开明细）"""
    with SqlLiteLib() as sqlite:
        sql = """
        SELECT * FROM batch_task_group
        ORDER BY created_at DESC
        LIMIT ?
        """
        rows = sqlite.query_all(sql, (limit,))
        return rows if rows else []


def get_batch_task_items(group_id: str) -> List[Dict]:
    """获取指定批量任务组下的全部磁力任务项"""
    with SqlLiteLib() as sqlite:
        sql = """
        SELECT * FROM batch_task_item
        WHERE group_id = ?
        ORDER BY id ASC
        """
        rows = sqlite.query_all(sql, (group_id,))
        return rows if rows else []


def delete_batch_task_group(group_id: str) -> bool:
    """删除指定批量任务组及其任务项记录（单连接单事务原子删除，不删除已下载网盘文件）"""
    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            sqlite.execute_strict("DELETE FROM batch_task_item WHERE group_id = ?", (group_id,))
            sqlite.execute_strict("DELETE FROM batch_task_group WHERE group_id = ?", (group_id,))
    if getattr(init, "logger", None):
        init.logger.info(f"🗑 已删除批量任务组记录: {group_id}")
    return True


def confirm_group_effective_target_path(
    group_id: str,
    effective_target_path: str,
    *,
    save_path: Optional[str] = None,
    folder_name: Optional[str] = None,
    target_cid: Optional[str] = None,
) -> bool:
    """
    单事务原子确认任务组的实际生效目标目录并将隔离态 'path_unconfirmed' 转为允许执行的 'pending'：
    - 在同一个 SQLite 事务内更新 batch_task_group（写定 effective_target_path，按需更新 save_path /
      folder_name / target_cid，并将组 status 从 'path_unconfirmed' 转为 'pending'）
      同时将 batch_task_item 中 status = 'path_unconfirmed' 的任务项转为 'pending'；
    - 任一步写库失败整笔回滚，组与任务项保持在隔离态 'path_unconfirmed' 绝不泄漏至后台重试或孤儿恢复！
    """
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS

    gid = str(group_id or "").strip()
    norm_eff = normalize_cloud_path(effective_target_path)
    if not gid or not norm_eff:
        return False

    now_ts = int(time.time())
    set_clauses = [
        "effective_target_path = ?",
        "status = CASE WHEN status = ? THEN 'pending' ELSE status END",
        "updated_at = ?",
    ]
    params: list = [norm_eff, PATH_UNCONFIRMED_STATUS, now_ts]

    if save_path is not None:
        set_clauses.append("save_path = ?")
        params.append(normalize_cloud_path(save_path))
    if folder_name is not None:
        set_clauses.append("folder_name = ?")
        params.append(str(folder_name or "").strip().replace("\\", "/").strip("/"))
    if target_cid is not None:
        set_clauses.append("target_cid = ?")
        params.append(str(target_cid or "").strip())

    params.append(gid)
    group_sql = f"UPDATE batch_task_group SET {', '.join(set_clauses)} WHERE group_id = ?"

    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            cur = sqlite.execute_strict(group_sql, tuple(params))
            if (cur.rowcount or 0) <= 0:
                return False
            sqlite.execute_strict(
                """
                UPDATE batch_task_item
                SET status = 'pending',
                    current_wait = COALESCE(current_wait, ?),
                    next_retry_at = COALESCE(next_retry_at, ?)
                WHERE group_id = ? AND status = ?
                """,
                (BASE_RETRY_WAIT_SECONDS, now_ts, gid, PATH_UNCONFIRMED_STATUS),
            )
    if getattr(init, "logger", None):
        init.logger.info(f"✅ 已原子确认任务组 {gid} 目标路径 -> {norm_eff}")
    return True


def update_group_target_path(
    group_id: str,
    save_path: str,
    target_folder_name: str = "",
    target_cid: str = "",
    *,
    effective_target_path: str = "",
    strict: bool = False,
    restore_path_unconfirmed: bool = False,
) -> bool:
    """
    持久化任务组实际生效的目标目录路径、子目录名与目录 CID：
    - 严格区分语义：`save_path` 永远存基础父目录，`folder_name` 存子目录名（回退父目录时置 ""），
      `effective_target_path` 存明确拼接或精确传入的实际完整目标路径，严禁使用 endswith() 猜测目录！
    - 数据库异常向上抛出绝不吞错；group_id 不存在时返回 False（strict=True 时抛出 RuntimeError）；
    - 当 restore_path_unconfirmed=True 时，在同一事务中将已修复目录的 'path_unconfirmed' 组与子项恢复为可重试 'failed'。
    """
    gid = str(group_id or "").strip()
    if not gid:
        if strict:
            raise ValueError("group_id 不能为空")
        return False
    norm_save = normalize_cloud_path(save_path)
    norm_folder = str(target_folder_name or "").strip().replace("\\", "/").strip("/")
    norm_cid = str(target_cid or "").strip()
    norm_eff = (
        normalize_cloud_path(effective_target_path)
        if str(effective_target_path or "").strip()
        else join_cloud_path(norm_save, norm_folder)
    )

    now_ts = int(time.time())
    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            cur = sqlite.execute_strict(
                """
                UPDATE batch_task_group
                SET save_path = ?, folder_name = ?, effective_target_path = ?, target_cid = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (norm_save, norm_folder, norm_eff, norm_cid, now_ts, gid),
            )
            updated = (cur.rowcount or 0) > 0
            if updated and restore_path_unconfirmed:
                from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS
                sqlite.execute_strict(
                    """
                    UPDATE batch_task_item
                    SET status = 'failed', current_wait = COALESCE(current_wait, ?), next_retry_at = ?
                    WHERE group_id = ? AND status = ?
                    """,
                    (BASE_RETRY_WAIT_SECONDS, now_ts, gid, PATH_UNCONFIRMED_STATUS),
                )
                sqlite.execute_strict(
                    """
                    UPDATE batch_task_group
                    SET status = 'partial', updated_at = ?
                    WHERE group_id = ? AND status = ?
                    """,
                    (now_ts, gid, PATH_UNCONFIRMED_STATUS),
                )

    if not updated:
        if strict:
            raise RuntimeError(f"更新任务组目标目录失败：未找到任务组 {gid}")
        return False

    if getattr(init, "logger", None):
        init.logger.info(
            f"📁 已同步更新任务组 {gid} 实际目标路径: path={norm_eff!r}, target_cid={norm_cid!r}"
        )
    return True


def get_group_actual_path(group_info: Optional[Dict]) -> str:
    """
    任务组实际保存目录：
    优先返回显式持久化的 effective_target_path；否则严格按 `save_path`（父目录）+ `folder_name`（子目录）拼接，
    绝不使用 endswith() 猜测（例如父目录 '/a/demo' + 子目录 'demo' 必须准确返回 '/a/demo/demo'）。
    """
    if not group_info:
        return ""
    explicit_eff = normalize_cloud_path(group_info.get("effective_target_path"))
    if explicit_eff:
        return explicit_eff
    return join_cloud_path(group_info.get("save_path"), group_info.get("folder_name"))


def get_group_display_name(group_info: Optional[Dict], items: Optional[List[Dict]] = None) -> str:
    """任务组展示名：优先文件夹名/提取到的文件名，否则使用 yyyyMMDDHHmmss-磁力链接[等]。"""
    from app.utils.task_tracker import format_retry_task_name
    group_info = group_info or {}
    items = items or []
    magnets = [it.get("magnet", "") for it in items if it.get("magnet")]
    extracted = group_info.get("folder_name") or (items[0].get("resource_name") if len(items) == 1 else None)
    return format_retry_task_name(
        extracted,
        magnets,
        created_at=group_info.get("created_at"),
        link_count=len(magnets) or int(group_info.get("total_count") or 1),
    )


def summarize_group_items(items: List[Dict]) -> Dict:
    """汇总任务组各状态数量、当前尝试次数、下次检查时间与本轮等待时长。"""
    items = items or []
    success = sum(1 for it in items if it.get("status") == "success")
    failed = sum(1 for it in items if it.get("status") == "failed")
    dead = sum(1 for it in items if it.get("status") == "dead")
    pending = sum(1 for it in items if it.get("status") == "pending")
    path_unconfirmed = sum(1 for it in items if it.get("status") == PATH_UNCONFIRMED_STATUS)
    unfinished = [it for it in items if it.get("status") in ("failed", "dead", "pending", PATH_UNCONFIRMED_STATUS)]
    basis = unfinished or items
    attempt = max((int(it.get("retry_count") or 0) for it in basis), default=0) + 1
    failed_items = [it for it in items if it.get("status") == "failed"]
    next_retry_at = min((int(it["next_retry_at"]) for it in failed_items if it.get("next_retry_at")), default=None)
    current_wait = max((int(it["current_wait"]) for it in failed_items if it.get("current_wait")), default=None)
    if failed:
        category = "retry"
    elif pending:
        category = "run"
    elif dead or path_unconfirmed:
        category = "fail"
    else:
        category = "done"
    return {
        "success": success,
        "failed": failed,
        "dead": dead,
        "pending": pending,
        "path_unconfirmed": path_unconfirmed,
        "attempt": attempt,
        "next_retry_at": next_retry_at,
        "current_wait": current_wait,
        "category": category,
    }


def _create_single_retry_group_in_tx(
    sqlite: SqlLiteLib,
    *,
    title: str,
    magnet: str,
    save_path: str,
    chat_id: Optional[int] = None,
    origin_message_id: Optional[int] = None,
    created_at: Optional[int] = None,
    target_cid: str = "",
) -> Optional[str]:
    """
    在既有连接和显式事务内原子创建单链接重试组及子项（不吞异常，失败自动回滚）：
    去重复用必须严格比对（规范化链接 + 规范化完整实际目标路径 effective_target_path / 可信 target_cid），
    严禁仅比对父目录 save_path 而忽略 folder_name 导致不同下载目录被错误合并！
    """
    from app.utils.bot_settings import BASE_RETRY_WAIT_SECONDS
    from app.utils.task_tracker import is_valid_extracted_filename, is_fallback_retry_name

    clean_magnet = str(magnet or "").strip()
    if not clean_magnet:
        return None

    norm_target_path = normalize_cloud_path(save_path)
    norm_target_cid = str(target_cid or "").strip()
    target_canon = canonicalize_download_link(clean_magnet) or clean_magnet

    candidates = sqlite.query_all_strict(
        """
        SELECT bti.group_id, bti.magnet, btg.save_path, btg.folder_name,
               btg.effective_target_path, btg.target_cid
        FROM batch_task_item bti
        INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
        WHERE bti.status IN ('failed', 'pending')
          AND (bti.magnet = ? OR btg.effective_target_path = ? OR btg.save_path = ?)
        """,
        (clean_magnet, norm_target_path, norm_target_path),
    )
    for cand in (candidates or []):
        cand_magnet = str(cand.get("magnet") or "").strip()
        cand_canon = canonicalize_download_link(cand_magnet) or cand_magnet
        if cand_canon != target_canon:
            continue
        cand_actual_path = get_group_actual_path(cand)
        cand_cid = str(cand.get("target_cid") or "").strip()
        if norm_target_cid and cand_cid:
            if cand_cid == norm_target_cid and cand_actual_path == norm_target_path:
                return str(cand["group_id"])
            continue
        if cand_actual_path == norm_target_path:
            return str(cand["group_id"])

    if chat_id is None:
        try:
            chat_id = init.get_primary_user()
        except Exception:
            chat_id = None

    now_ts = int(time.time())
    created_ts = int(created_at) if created_at else now_ts
    group_id = ""
    for attempt in range(5):
        candidate_id = uuid.uuid4().hex[:12]
        try:
            sqlite.execute_strict(
                """
                INSERT INTO batch_task_group
                (group_id, folder_name, save_path, effective_target_path, target_cid, total_count, success_count, failed_count, status, chat_id, origin_message_id, created_at, updated_at)
                VALUES (?, '', ?, ?, ?, 1, 0, 1, 'partial', ?, ?, ?, ?)
                """,
                (candidate_id, norm_target_path, norm_target_path, norm_target_cid, chat_id, origin_message_id, created_ts, now_ts),
            )
            group_id = candidate_id
            break
        except sqlite3.IntegrityError:
            if attempt >= 4:
                raise

    resource_name = title if (is_valid_extracted_filename(title) and not is_fallback_retry_name(title)) else ""
    sqlite.execute_strict(
        """
        INSERT INTO batch_task_item
        (group_id, magnet, resource_name, status, retry_count, current_wait, next_retry_at, created_at)
        VALUES (?, ?, ?, 'failed', 0, ?, ?, ?)
        """,
        (group_id, clean_magnet, resource_name, BASE_RETRY_WAIT_SECONDS, now_ts, created_ts),
    )

    # 显式验证子项与目标路径确已落库
    item_cnt = sqlite.query_one_strict(
        "SELECT COUNT(*) FROM batch_task_item WHERE group_id = ? AND magnet = ?",
        (group_id, clean_magnet),
    )
    if int(item_cnt or 0) < 1:
        raise RuntimeError(f"事务校验失败：任务组 {group_id} 中未找到已插入的子项")

    return group_id


def create_single_retry_group(
    title: str,
    magnet: str,
    save_path: str,
    chat_id: Optional[int] = None,
    origin_message_id: Optional[int] = None,
    created_at: Optional[int] = None,
) -> Optional[str]:
    """把单条失败链接作为「1 条链接的任务组」在单连接单事务内原子写入统一任务队列。"""
    if not str(magnet or "").strip():
        return None

    with SqlLiteLib() as sqlite:
        with sqlite.transaction():
            group_id = _create_single_retry_group_in_tx(
                sqlite,
                title=title,
                magnet=magnet,
                save_path=save_path,
                chat_id=chat_id,
                origin_message_id=origin_message_id,
                created_at=created_at,
            )

    if group_id and getattr(init, "logger", None):
        init.logger.info(f"[{title or magnet[:60]}] 已加入统一任务队列等待自动重试（group={group_id}）")
    return group_id


def _parse_sqlite_utc_ts(value) -> Optional[int]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    from datetime import timezone as _tz
    raw = str(value).strip()
    if raw.isdigit():
        return int(raw)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(raw[:19], fmt).replace(tzinfo=_tz.utc).timestamp())
        except ValueError:
            continue
    return None


def migrate_legacy_offline_tasks() -> int:
    """
    把旧版 offline_task（/rl 列表）中未完成的记录原子迁移为统一任务组：
    单连接单事务内建组/按完整实际目标路径去重、插子项、核验子项链接与目标路径均严格匹配后再将旧行标 is_download=2；
    任一步失败整笔回滚，绝不产生空组或错误合并不同目录任务！
    """
    with SqlLiteLib() as sqlite:
        exists = sqlite.query_one(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'offline_task'"
        )
        if not exists:
            return 0
        rows = sqlite.query_all("SELECT * FROM offline_task WHERE is_download = 0 ORDER BY id ASC") or []

        migrated = 0
        for row in rows:
            row_id = row.get("id")
            magnet = str(row.get("magnet") or "").strip()
            raw_save_path = str(row.get("save_path") or "").strip()
            norm_target_path = normalize_cloud_path(raw_save_path)
            target_canon = canonicalize_download_link(magnet) or magnet
            if not magnet:
                if getattr(init, "logger", None):
                    init.logger.warn(f"跳过缺少磁力链接的旧版 offline_task 记录 (id={row_id})，保持原状态不误标")
                continue

            try:
                with sqlite.transaction():
                    group_id = _create_single_retry_group_in_tx(
                        sqlite,
                        title=row.get("title") or "",
                        magnet=magnet,
                        save_path=norm_target_path,
                        created_at=_parse_sqlite_utc_ts(row.get("created_at")),
                    )
                    if not group_id:
                        raise RuntimeError(f"旧任务 (id={row_id}) 未能生成有效目标任务组")

                    grp_rows = sqlite.query_all_strict(
                        "SELECT save_path, folder_name, effective_target_path FROM batch_task_group WHERE group_id = ?",
                        (group_id,),
                    )
                    if not grp_rows or get_group_actual_path(grp_rows[0]) != norm_target_path:
                        raise RuntimeError(
                            f"旧任务 (id={row_id}) 迁移核验失败：目标组 {group_id} 实际路径"
                            f"({get_group_actual_path(grp_rows[0]) if grp_rows else ''!r}) != {norm_target_path!r}"
                        )

                    item_rows = sqlite.query_all_strict(
                        "SELECT magnet FROM batch_task_item WHERE group_id = ?",
                        (group_id,),
                    )
                    has_matching_item = any(
                        (canonicalize_download_link(str(it.get("magnet") or "").strip()) or str(it.get("magnet") or "").strip())
                        == target_canon
                        for it in (item_rows or [])
                    )
                    if not has_matching_item:
                        raise RuntimeError(f"旧任务 (id={row_id}) 迁移核验失败：目标组 {group_id} 缺少对应链接子项")

                    sqlite.execute_strict(
                        "UPDATE offline_task SET is_download = 2 WHERE id = ? AND is_download = 0",
                        (row_id,),
                    )
                migrated += 1
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.error(f"原子迁移旧版 offline_task (id={row_id}) 失败并已回滚: {e}")
        return migrated


# ── Single-Source Full-Database Queue Aggregation, Pagination, Search & Clear ──

_QUEUE_GROUPS_BASE_CTE = """
WITH group_agg AS (
    SELECT g.id AS row_id,
           g.group_id,
           g.folder_name,
           g.save_path,
           g.effective_target_path,
           g.total_count,
           g.created_at,
           g.status AS group_status,
           SUM(CASE WHEN i.status = 'success' THEN 1 ELSE 0 END) AS s_cnt,
           SUM(CASE WHEN i.status = 'failed' THEN 1 ELSE 0 END) AS f_cnt,
           SUM(CASE WHEN i.status = 'dead' THEN 1 ELSE 0 END) AS d_cnt,
           SUM(CASE WHEN i.status = 'pending' THEN 1 ELSE 0 END) AS p_cnt,
           SUM(CASE WHEN i.status = 'path_unconfirmed' THEN 1 ELSE 0 END) AS u_cnt,
           COUNT(i.id) AS item_cnt,
           MAX(COALESCE(i.retry_count, 0)) AS max_rc,
           MAX(CASE WHEN i.status IN ('failed', 'dead', 'pending', 'path_unconfirmed') THEN COALESCE(i.retry_count, 0) END) AS max_rc_unfinished,
           MIN(CASE WHEN i.status = 'failed' THEN i.next_retry_at END) AS next_at,
           MAX(CASE WHEN i.status = 'failed' THEN i.current_wait END) AS cur_wait,
           SUM(CASE WHEN LOWER(i.magnet) LIKE 'magnet:%' THEN 1 ELSE 0 END) AS k_magnet,
           SUM(CASE WHEN LOWER(i.magnet) LIKE 'ed2k://%' THEN 1 ELSE 0 END) AS k_ed2k,
           SUM(CASE WHEN LOWER(i.magnet) LIKE 'thunder://%' THEN 1 ELSE 0 END) AS k_thunder,
           SUM(CASE WHEN LOWER(i.magnet) LIKE 'http%.torrent%' THEN 1 ELSE 0 END) AS k_torrent
    FROM batch_task_group g
    LEFT JOIN batch_task_item i ON g.group_id = i.group_id
    GROUP BY g.group_id
),
classified AS (
    SELECT *,
           CASE
               WHEN u_cnt > 0 OR COALESCE(group_status, '') = 'path_unconfirmed' THEN 'fail'
               WHEN f_cnt > 0 THEN 'retry'
               WHEN p_cnt > 0 OR (item_cnt = 0 AND COALESCE(group_status, '') = 'pending') THEN 'run'
               WHEN d_cnt > 0 THEN 'fail'
               ELSE 'done'
           END AS category
    FROM group_agg
)
"""


def _escape_sql_like(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_exclude_group_ids(exclude_group_ids: Optional[set]) -> List[str]:
    if not exclude_group_ids:
        return []
    return sorted({str(g).strip() for g in exclude_group_ids if str(g or "").strip()})


def _batch_tables_exist(sqlite: SqlLiteLib) -> bool:
    cnt = sqlite.query_one(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('batch_task_group', 'batch_task_item')"
    )
    return int(cnt or 0) >= 2


def _build_exclude_clause(col_expr: str, excluded: List[str]) -> tuple:
    if not excluded:
        return "", []
    # Bound list safely (running_gids is always tiny: active concurrent downloads)
    placeholders = ",".join("?" for _ in excluded)
    return f" AND {col_expr} NOT IN ({placeholders})", list(excluded)


def _format_queue_group_row(row: Dict, first_info: Optional[Dict] = None) -> Dict:
    from app.utils.task_tracker import format_retry_task_name

    s_cnt = int(row.get("s_cnt") or 0)
    f_cnt = int(row.get("f_cnt") or 0)
    d_cnt = int(row.get("d_cnt") or 0)
    p_cnt = int(row.get("p_cnt") or 0)
    u_cnt = int(row.get("u_cnt") or 0)
    item_cnt = int(row.get("item_cnt") or 0)
    group_status = str(row.get("group_status") or "").strip()
    total_val = max(int(row.get("total_count") or 0), item_cnt) or 1
    is_path_unconfirmed = (u_cnt > 0 or group_status == "path_unconfirmed")
    if is_path_unconfirmed:
        category = "fail"
        stage_override = "目标目录待确认"
    elif f_cnt:
        category = "retry"
        stage_override = ""
    elif p_cnt or (item_cnt == 0 and group_status == "pending"):
        category = "run"
        stage_override = ""
    elif d_cnt:
        category = "fail"
        stage_override = ""
    else:
        category = "done"
        stage_override = ""
    rc = row.get("max_rc_unfinished")
    if rc is None:
        rc = row.get("max_rc") or 0
    first_magnet = (first_info or {}).get("magnet") or row.get("first_magnet")
    first_name = (first_info or {}).get("resource_name") or row.get("first_name")
    extracted = row.get("folder_name") or (first_name if item_cnt == 1 else None)
    link_kinds = [
        kind for kind, col in (("magnet", "k_magnet"), ("ed2k", "k_ed2k"), ("thunder", "k_thunder"), ("torrent", "k_torrent"))
        if int(row.get(col) or 0) > 0
    ]
    if item_cnt > sum(int(row.get(c) or 0) for c in ("k_magnet", "k_ed2k", "k_thunder", "k_torrent")):
        link_kinds.append("other")
    display_name = format_retry_task_name(
        extracted,
        [first_magnet] if first_magnet else [],
        created_at=row.get("created_at"),
        link_count=item_cnt or int(row.get("total_count") or 1),
        link_kinds=link_kinds,
    )
    actual_save_path = get_group_actual_path(row)
    return {
        "group_id": row.get("group_id"),
        "display_name": display_name,
        "category": category,
        "stage_override": stage_override,
        "group_status": group_status,
        "save_path": actual_save_path,
        "s": s_cnt,
        "f": f_cnt,
        "d": d_cnt,
        "p": p_cnt,
        "u": u_cnt if u_cnt > 0 else (total_val if group_status == "path_unconfirmed" else 0),
        "total": total_val,
        "attempt": int(rc) + 1,
        "next_at": row.get("next_at"),
        "cur_wait": row.get("cur_wait"),
        "created_at": row.get("created_at"),
    }


def _fetch_first_items_map(sqlite: SqlLiteLib, group_ids: List[str]) -> Dict[str, Dict]:
    if not group_ids:
        return {}
    result: Dict[str, Dict] = {}
    chunk_size = 400
    for start in range(0, len(group_ids), chunk_size):
        chunk = group_ids[start:start + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = sqlite.query_all(
            f"""
            SELECT i.group_id, i.magnet, i.resource_name
            FROM batch_task_item i
            INNER JOIN (
                SELECT group_id, MIN(id) AS first_id
                FROM batch_task_item
                WHERE group_id IN ({placeholders})
                GROUP BY group_id
            ) first_row ON i.id = first_row.first_id
            """,
            tuple(chunk),
        ) or []
        for r in rows:
            gid = r.get("group_id")
            if gid:
                result[str(gid)] = r
    return result


def get_queue_groups_summary(
    *,
    exclude_group_ids: Optional[set] = None,
    now: Optional[int] = None,
) -> Dict:
    """
    Single-source full-database summary of ALL persisted task groups (zero LIMIT truncation).
    Returns exact group counts per category plus total & due failed retry link item counts.
    """
    counts = {"all": 0, "run": 0, "retry": 0, "done": 0, "fail": 0}
    failed_items = 0
    due_retry_items = 0
    now_ts = int(time.time()) if now is None else int(now)
    excluded = _normalize_exclude_group_ids(exclude_group_ids)

    try:
        with SqlLiteLib() as sqlite:
            if not _batch_tables_exist(sqlite):
                return {
                    "counts": counts,
                    "failed_items": 0,
                    "due_retry_items": 0,
                }
            ex_sql, ex_params = _build_exclude_clause("group_id", excluded)
            rows = sqlite.query_all(
                f"""
                {_QUEUE_GROUPS_BASE_CTE}
                SELECT category, COUNT(*) AS cnt
                FROM classified
                WHERE 1=1 {ex_sql}
                GROUP BY category
                """,
                tuple(ex_params),
            ) or []
            for r in rows:
                cat = str(r.get("category") or "")
                c = int(r.get("cnt") or 0)
                if cat in counts:
                    counts[cat] = c
            counts["all"] = counts["run"] + counts["retry"] + counts["done"] + counts["fail"]

            ex_item_sql, ex_item_params = _build_exclude_clause("bti.group_id", excluded)
            item_rows = sqlite.query_all(
                f"""
                SELECT COUNT(*) AS failed_cnt,
                       SUM(CASE WHEN COALESCE(bti.next_retry_at, 0) <= ? THEN 1 ELSE 0 END) AS due_cnt
                FROM batch_task_item bti
                INNER JOIN batch_task_group btg ON btg.group_id = bti.group_id
                WHERE bti.status = 'failed'
                AND btg.status IN {_CONFIRMED_GROUP_STATUSES_SQL}
                {ex_item_sql}
                """,
                tuple([now_ts, *ex_item_params]),
            ) or []
            if item_rows:
                failed_items = int(item_rows[0].get("failed_cnt") or 0)
                due_retry_items = int(item_rows[0].get("due_cnt") or 0)
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.debug(f"统计任务队列全量汇总失败: {e}")

    return {
        "counts": counts,
        "failed_items": failed_items,
        "due_retry_items": due_retry_items,
    }


def query_queue_groups_page(
    *,
    category: str = "all",
    query: str = "",
    page: int = 1,
    page_size: Optional[int] = 200,
    offset: Optional[int] = None,
    exclude_group_ids: Optional[set] = None,
) -> tuple:
    """
    Single-source full-database task group query with category filter, server-side search,
    and deterministic priority + recency pagination. Returns `(groups_list, total_matched)`.
    """
    cat = str(category or "all").strip().lower()
    if cat not in ("all", "run", "retry", "done", "fail"):
        cat = "all"
    q_clean = str(query or "").strip().lower()
    excluded = _normalize_exclude_group_ids(exclude_group_ids)

    where_clauses = ["1=1"]
    params: list = []
    if excluded:
        ex_sql, ex_params = _build_exclude_clause("classified.group_id", excluded)
        where_clauses.append(ex_sql.lstrip(" AND "))
        params.extend(ex_params)
    if cat != "all":
        where_clauses.append("classified.category = ?")
        params.append(cat)
    if q_clean:
        like_pat = f"%{_escape_sql_like(q_clean)}%"
        where_clauses.append(
            "("
            "LOWER(COALESCE(classified.folder_name, '')) LIKE ? ESCAPE '\\' "
            "OR LOWER(COALESCE(classified.group_id, '')) LIKE ? ESCAPE '\\' "
            "OR LOWER(COALESCE(classified.save_path, '')) LIKE ? ESCAPE '\\' "
            "OR LOWER(COALESCE(classified.effective_target_path, '')) LIKE ? ESCAPE '\\' "
            "OR EXISTS ("
            "    SELECT 1 FROM batch_task_item bi "
            "    WHERE bi.group_id = classified.group_id "
            "      AND (LOWER(COALESCE(bi.resource_name, '')) LIKE ? ESCAPE '\\' "
            "           OR LOWER(COALESCE(bi.magnet, '')) LIKE ? ESCAPE '\\')"
            ")"
            ")"
        )
        params.extend([like_pat] * 6)

    where_sql = " AND ".join(where_clauses)
    order_sql = (
        "CASE classified.category WHEN 'run' THEN 0 WHEN 'retry' THEN 1 ELSE 2 END ASC, "
        "classified.created_at DESC, classified.row_id DESC"
    )

    try:
        with SqlLiteLib() as sqlite:
            if not _batch_tables_exist(sqlite):
                return [], 0
            total_matched = int(
                sqlite.query_one(
                    f"""
                    {_QUEUE_GROUPS_BASE_CTE}
                    SELECT COUNT(*) FROM classified
                    WHERE {where_sql}
                    """,
                    tuple(params),
                ) or 0
            )
            if total_matched == 0:
                return [], 0

            data_sql = f"""
            {_QUEUE_GROUPS_BASE_CTE}
            SELECT * FROM classified
            WHERE {where_sql}
            ORDER BY {order_sql}
            """
            data_params = list(params)
            if page_size is not None:
                safe_size = max(1, int(page_size))
                eff_offset = max(0, int(offset)) if offset is not None else max(0, (max(1, int(page or 1)) - 1) * safe_size)
                data_sql += " LIMIT ? OFFSET ?"
                data_params.extend([safe_size, eff_offset])
            elif offset is not None and int(offset) > 0:
                data_sql += " LIMIT -1 OFFSET ?"
                data_params.append(int(offset))

            rows = sqlite.query_all(data_sql, tuple(data_params)) or []
            gids = [str(r.get("group_id")) for r in rows if r.get("group_id")]
            first_map = _fetch_first_items_map(sqlite, gids)
            groups = [_format_queue_group_row(r, first_map.get(str(r.get("group_id")))) for r in rows]
            return groups, total_matched
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.debug(f"分页查询任务队列记录失败: {e}")
        return [], 0


def preview_clear_task_groups(
    category: str,
    *,
    exclude_group_ids: Optional[set] = None,
) -> Dict:
    """Read-only preview of exact full-database impact for clearing 'done' or 'fail' task groups."""
    if category not in ("done", "fail"):
        raise ValueError("category 必须为 done 或 fail")
    excluded = _normalize_exclude_group_ids(exclude_group_ids)
    ex_sql, ex_params = _build_exclude_clause("group_id", excluded)

    with SqlLiteLib() as sqlite:
        if not _batch_tables_exist(sqlite):
            return {
                "category": category,
                "group_count": 0,
                "item_count": 0,
                "oldest_created_at": None,
                "newest_created_at": None,
            }
        rows = sqlite.query_all(
            f"""
            {_QUEUE_GROUPS_BASE_CTE}
            SELECT COUNT(*) AS group_cnt,
                   COALESCE(SUM(item_cnt), 0) AS item_cnt,
                   MIN(created_at) AS oldest_ts,
                   MAX(created_at) AS newest_ts
            FROM classified
            WHERE category = ? {ex_sql}
            """,
            tuple([category, *ex_params]),
        ) or []
        row = rows[0] if rows else {}
        return {
            "category": category,
            "group_count": int(row.get("group_cnt") or 0),
            "item_count": int(row.get("item_cnt") or 0),
            "oldest_created_at": row.get("oldest_ts"),
            "newest_created_at": row.get("newest_ts"),
        }


def clear_task_groups_by_category(
    category: str,
    *,
    exclude_group_ids: Optional[set] = None,
) -> Dict[str, int]:
    """
    Atomically delete ALL persisted task groups matching `category` ('done' | 'fail') across the
    entire database (no 200/1000 cap). Never touches 115 cloud files or global quarantine sentinel.
    """
    if category not in ("done", "fail"):
        raise ValueError("category 必须为 done 或 fail")
    excluded = _normalize_exclude_group_ids(exclude_group_ids)
    ex_sql, ex_params = _build_exclude_clause("group_id", excluded)

    removed_groups = 0
    removed_items = 0
    with SqlLiteLib() as sqlite:
        if not _batch_tables_exist(sqlite):
            return {"removed": 0, "removed_items": 0}
        has_quarantine = bool(
            sqlite.query_one(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'ownership_quarantine'"
            )
        )
        with sqlite.transaction():
            rows = sqlite.query_all_strict(
                f"""
                {_QUEUE_GROUPS_BASE_CTE}
                SELECT group_id, item_cnt
                FROM classified
                WHERE category = ? {ex_sql}
                """,
                tuple([category, *ex_params]),
            ) or []
            target_gids = [str(r.get("group_id")) for r in rows if r.get("group_id")]
            removed_items = sum(int(r.get("item_cnt") or 0) for r in rows)
            removed_groups = len(target_gids)

            chunk_size = 400
            for start in range(0, len(target_gids), chunk_size):
                chunk = target_gids[start:start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                sqlite.execute_strict(
                    f"DELETE FROM batch_task_item WHERE group_id IN ({placeholders})",
                    tuple(chunk),
                )
                sqlite.execute_strict(
                    f"DELETE FROM batch_task_group WHERE group_id IN ({placeholders})",
                    tuple(chunk),
                )
                if has_quarantine:
                    sqlite.execute_strict(
                        f"DELETE FROM ownership_quarantine WHERE item_id != 0 AND group_id IN ({placeholders})",
                        tuple(chunk),
                    )

    if removed_groups and getattr(init, "logger", None):
        init.logger.info(
            f"🗑 已全量清空 {removed_groups} 个「{category}」任务组记录（含 {removed_items} 条本地磁力记录，不影响网盘文件）"
        )
    return {"removed": removed_groups, "removed_items": removed_items}
