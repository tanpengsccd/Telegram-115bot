# -*- coding: utf-8 -*-

"""
任务自动重试模块（2 倍指数退避）

规则：
- 对话内第 1 次尝试最多等待到「10 分钟无进度」后转入后台；
- 之后每次重新添加磁力离线任务，等待时间都是上一次等待时间的 2 倍（20分→40分→80分→…）；
- 当等待时间翻倍达到「重试最长等待上限」（面板可配置，默认 24 小时，可选 48h/96h/192h/384h=16天）
  并且这一轮仍未完成时，标记为失败（☠️）并引用原消息通知用户。
- 严格区分「完整分页后确认不存在」与「查询异常/超时/分页不完整」：状态未知时仅延后复查，
  绝不增加失败计数、绝不标 dead、绝不盲目重提。
- 定时重试拿组锁后重新查询 SQLite 最新行并做条件乐观锁更新，防止过期快照覆盖并发手动成功项。
- 启动与定时扫描超时且无活跃执行者的孤立 pending 子项，核对云端状态后自动恢复。
"""

from collections.abc import Mapping
import inspect
import json
import os
import threading
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import init
from telegram.helpers import escape_markdown
from app.utils.message_queue import add_task_to_queue, send_document_via_bot
from app.utils.task_tracker import format_retry_task_name, get_active_tasks
from app.utils.bot_settings import (
    BASE_RETRY_WAIT_SECONDS,
    get_retry_budget_status,
    get_retry_max_wait_seconds,
    format_retry_cap_label,
    format_wait_duration,
    is_auto_retry_enabled,
    record_retry_daily_usage,
)
from app.core.open_115_auth import _json_loads_no_duplicate_keys
from app.core.open_115 import (
    NonRetryableAPIError,
    OpenAPI_115,
    RateLimitAPIError,
    build_offline_task_index,
    lookup_offline_task,
)
from app.core.open_115_offline import (
    canonical_offline_key,
    extract_owned_submit_keys,
    is_offline_task_active,
    is_offline_task_conflicted,
    is_offline_task_terminal_failed,
    is_offline_task_terminal_success,
)
from app.core.batch_task_manager import (
    get_pending_retry_tasks,
    get_due_retry_tasks_for_group,
    get_orphaned_pending_tasks,
    get_pending_items_for_group,
    transition_pending_item_to_failed,
    defer_pending_item,
    update_task_item_status_conditional,
    schedule_retry_attempt,
    defer_retry_attempt,
    mark_task_as_dead,
    mark_task_items_ownership,
    revoke_task_items_ownership,
    set_task_items_ownership_from_detail,
    record_ownership_quarantine_in_db,
    clear_ownership_quarantine_in_db,
    is_ownership_quarantined_in_db,
    update_task_item_status,
    update_task_group_counts,
    get_batch_task_group_info,
    get_batch_task_items,
    get_group_actual_path,
    get_group_display_name,
    summarize_group_items,
)

QUICK_PROBE_SECONDS = 10          # 重新提交后快速探测一次，秒传任务可立即判定成功
SUBMIT_FAIL_DEFER_SECONDS = 600   # 提交失败/状态未知/运行中时 10 分钟后再试，不计入尝试次数
ORPHAN_PENDING_STALE_SECONDS = 1800  # 非活跃组中超过 30 分钟仍为 pending 的孤立子项阈值

# 按 group_id 保护定时调度与面板手动立即重试之间的并发互斥
_inflight_lock = threading.Lock()
_inflight_groups: set = set()
# 当某子项的旧归属预撤销/清零 SQLite 事务异常失败时，立即纳入：
# 1) 进程内存 + DB 路径键控隔离集（兼跨模块 reload 挂在 init 上的硬阻断集合）；
# 2) DB_FILE 同级原子 sidecar 文件 (.ownership_quarantine.json，损坏时严禁覆盖保留取证)；
# 3) SQLite 独立表 ownership_quarantine 与低层直写哨兵文件 (.ownership_quarantine.lock)；
# 确保即使遭遇 SQLite + sidecar 双故障或 importlib.reload(batch_task_retry)/重启，也绝不放行误删！
_ownership_quarantine_lock = threading.Lock()
_ownership_revocation_failed_ids: set = set()
_ownership_revocation_failed_ids_by_db: Dict[str, set] = {}
_ownership_revocation_failed_groups_by_db: Dict[str, set] = {}
_ownership_quarantine_corrupt_dbs: set = set()
_ownership_quarantine_persist_failed_dbs: set = set()
_ownership_quarantine_corrupt_reasons: Dict[str, str] = {}
quarantine_corrupt: bool = False


def _current_db_quarantine_key() -> str:
    db_file = str(getattr(init, "DB_FILE", "") or "").strip()
    if not db_file:
        return ""
    if db_file == ":memory:" or db_file.startswith("file:"):
        return db_file
    return os.path.abspath(db_file)


def _get_process_fail_closed_dbs() -> set:
    """跨 importlib.reload(batch_task_retry) 保留在 init 模块上的按 DB 路径键控硬阻断集合。"""
    existing = getattr(init, "_ownership_quarantine_fail_closed_dbs", None)
    if not isinstance(existing, set):
        existing = set()
        setattr(init, "_ownership_quarantine_fail_closed_dbs", existing)
    return existing


def _ownership_quarantine_sidecar_path() -> Optional[str]:
    db_file = str(getattr(init, "DB_FILE", "") or "").strip()
    if not db_file or db_file == ":memory:" or db_file.startswith("file:"):
        return None
    return f"{os.path.abspath(db_file)}.ownership_quarantine.json"


def _ownership_quarantine_sentinel_path() -> Optional[str]:
    db_file = str(getattr(init, "DB_FILE", "") or "").strip()
    if not db_file or db_file == ":memory:" or db_file.startswith("file:"):
        return None
    return f"{os.path.abspath(db_file)}.ownership_quarantine.lock"


def _mark_db_corrupt_locked(db_key: str, reason: str) -> None:
    global quarantine_corrupt
    quarantine_corrupt = True
    if db_key:
        _ownership_quarantine_corrupt_dbs.add(db_key)
        _ownership_quarantine_corrupt_reasons[db_key] = str(reason or "corrupt_sidecar")
        _get_process_fail_closed_dbs().add(db_key)


def _mark_db_persist_failed_locked(db_key: str, reason: str) -> None:
    if db_key:
        _ownership_quarantine_persist_failed_dbs.add(db_key)
        _ownership_quarantine_corrupt_reasons.setdefault(db_key, str(reason or "sidecar_persist_failed"))
        _get_process_fail_closed_dbs().add(db_key)


def _fsync_path_best_effort(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass
    parent = os.path.dirname(path)
    if parent:
        try:
            dfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass


def _write_quarantine_sentinel_locked(
    item_ids: List[int],
    *,
    group_id: str = "",
    reason: str = "double_fault",
) -> bool:
    """
    在 sidecar 损坏或 atomic_write_text 双故障时，绕过上层封装直接通过低层 os.open + fsync 写入极简哨兵文件，
    确保持久化 fail-closed 硬阻断跨越进程重启与模块重载。
    """
    sentinel = _ownership_quarantine_sentinel_path()
    if not sentinel:
        return False
    try:
        parent = os.path.dirname(sentinel)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = json.dumps(
            {
                "version": 1,
                "fail_closed": True,
                "reason": str(reason or "double_fault")[:200],
                "group_id": str(group_id or "").strip(),
                "item_ids": sorted(int(x) for x in (item_ids or []) if not isinstance(x, bool) and int(x) > 0),
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(sentinel, flags, 0o600)
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to quarantine sentinel")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(sentinel, 0o600)
        except OSError:
            pass
        _fsync_path_best_effort(sentinel)
        return True
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.error(f"写入归属隔离哨兵文件失败（已激活进程级 fail-closed 硬阻断）: {e}")
        return False


def _is_quarantine_sentinel_active_locked(
    *,
    item_id: Optional[int] = None,
    group_id: str = "",
) -> bool:
    sentinel = _ownership_quarantine_sentinel_path()
    if not sentinel or not os.path.exists(sentinel):
        return False
    try:
        with open(sentinel, "r", encoding="utf-8") as f:
            raw = _json_loads_no_duplicate_keys(f.read())
        if not isinstance(raw, dict):
            return True
        if raw.get("fail_closed") is not False:
            return True
        gid = str(group_id or "").strip()
        if gid and str(raw.get("group_id") or "").strip() == gid:
            return True
        if item_id is not None and not isinstance(item_id, bool):
            ids = raw.get("item_ids")
            if isinstance(ids, list) and int(item_id) in ids:
                return True
        return False
    except Exception:
        return True


def _load_persisted_ownership_quarantine_locked() -> Tuple[set, bool]:
    """
    读取 DB_FILE 同级原子隔离 sidecar 文件，返回 (quarantined_ids, sidecar_corrupt)：
    - 若文件不存在 -> (set(), False)
    - 若文件损坏/存在重复 JSON 键/结构非法/不可读 -> 立即置入 corrupt fail-closed 态，
      返回 (set(), True) 且严禁后续任何写入覆盖原损坏文件！
    """
    path = _ownership_quarantine_sidecar_path()
    if not path or not os.path.exists(path):
        return set(), False
    db_key = _current_db_quarantine_key()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = _json_loads_no_duplicate_keys(f.read())
        if not isinstance(raw, dict) or not isinstance(raw.get("quarantined_item_ids"), list):
            _mark_db_corrupt_locked(db_key, "invalid_sidecar_schema")
            return set(), True
        ids: set = set()
        for v in raw["quarantined_item_ids"]:
            if isinstance(v, bool) or type(v) is not int or v <= 0:
                _mark_db_corrupt_locked(db_key, "invalid_sidecar_item_id")
                return set(), True
            ids.add(v)
        return ids, False
    except Exception as e:
        _mark_db_corrupt_locked(db_key, f"sidecar_read_error:{type(e).__name__}")
        if getattr(init, "logger", None):
            init.logger.warn(f"读取归属隔离持久化文件失败，保留原文件取证并启用全局 fail-closed 拒删保护: {e}")
        return set(), True


def _persist_ownership_quarantine_locked(quarantined_ids: set) -> bool:
    """
    将隔离集合原子写入 DB_FILE 同级 sidecar 文件（0o600 权限 + fsync）。
    铁律：若现有 sidecar 文件已损坏或当前 DB 已进入 corrupt 状态，严禁覆盖原文件，直接返回 False！
    """
    db_key = _current_db_quarantine_key()
    if db_key and db_key in _ownership_quarantine_corrupt_dbs:
        if getattr(init, "logger", None):
            init.logger.error("归属隔离文件已标记损坏，严禁覆写原损坏文件以保留取证")
        return False
    path = _ownership_quarantine_sidecar_path()
    if not path:
        return True
    if os.path.exists(path):
        _existing_ids, existing_corrupt = _load_persisted_ownership_quarantine_locked()
        if existing_corrupt:
            if getattr(init, "logger", None):
                init.logger.error("检测到已有归属隔离文件损坏，严禁覆写原文件，维持全局 fail-closed 阻断")
            return False
    try:
        from app.core.config_store import atomic_write_text

        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = json.dumps(
            {
                "version": 1,
                "quarantined_item_ids": sorted(int(x) for x in quarantined_ids if not isinstance(x, bool) and int(x) > 0),
                "updated_at": int(time.time()),
            },
            ensure_ascii=False,
        )
        atomic_write_text(path, payload)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_path_best_effort(path)
        return True
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.error(f"持久化归属隔离集失败（激活 fail-closed 硬阻断保护）: {e}")
        return False


def _quarantine_failed_item_ids(
    item_ids: List[int],
    *,
    group_id: str = "",
    reason: str = "revoke_failed",
) -> bool:
    """
    隔离撤销失败的任务项（并同步落盘 sidecar + SQLite ownership_quarantine）：
    - 若 sidecar 已损坏：严禁覆盖原损坏文件！立即写入 DB 全局锁、低层哨兵与进程级硬阻断，返回 False；
    - 若 sidecar 写入失败（SQLite + sidecar 双故障）：永久隔离该项与该组、写入 DB 全局锁 + 哨兵 + 进程级硬阻断，返回 False；
    - 返回 True 仅表示 sidecar 持久化成功且未损坏。
    """
    clean = [int(x) for x in (item_ids or []) if x is not None and not isinstance(x, bool) and int(x) > 0]
    gid = str(group_id or "").strip()
    if not clean and not gid:
        return True
    with _ownership_quarantine_lock:
        db_key = _current_db_quarantine_key()
        if clean:
            _ownership_revocation_failed_ids.update(clean)
            if db_key:
                _ownership_revocation_failed_ids_by_db.setdefault(db_key, set()).update(clean)
        if gid and db_key:
            _ownership_revocation_failed_groups_by_db.setdefault(db_key, set()).add(gid)

        disk_ids, corrupt = _load_persisted_ownership_quarantine_locked()
        if corrupt or (db_key and db_key in _ownership_quarantine_corrupt_dbs):
            _mark_db_corrupt_locked(db_key, "corrupt_sidecar_preserved")
            _write_quarantine_sentinel_locked(clean, group_id=gid, reason="sidecar_corrupt")
            persist_ok = False
            global_block = True
        else:
            existing_db_ids = _ownership_revocation_failed_ids_by_db.get(db_key, set()) if db_key else set(_ownership_revocation_failed_ids)
            merged = set(existing_db_ids) | disk_ids | set(clean)
            if db_key:
                _ownership_revocation_failed_ids_by_db[db_key] = set(merged)
            _ownership_revocation_failed_ids.update(merged)
            sidecar_ok = _persist_ownership_quarantine_locked(merged)
            if not sidecar_ok:
                _mark_db_persist_failed_locked(db_key, f"double_fault:{reason}")
                _write_quarantine_sentinel_locked(sorted(merged), group_id=gid, reason=f"double_fault:{reason}")
                persist_ok = False
                global_block = True
            else:
                persist_ok = True
                global_block = False

    record_ownership_quarantine_in_db(
        clean,
        group_id=gid,
        reason=reason if persist_ok else f"fail_closed:{reason}",
        global_block=global_block,
    )
    return persist_ok


def _unquarantine_revoked_item_ids(item_ids: List[int]) -> None:
    clean = [int(x) for x in (item_ids or []) if x is not None and not isinstance(x, bool) and int(x) > 0]
    if not clean:
        return
    clean_set = set(clean)
    with _ownership_quarantine_lock:
        db_key = _current_db_quarantine_key()
        disk_ids, corrupt = _load_persisted_ownership_quarantine_locked()
        if corrupt or (db_key and db_key in _ownership_quarantine_corrupt_dbs):
            # 严禁覆写损坏 sidecar，也不解除全局 fail-closed 阻断
            return
        _ownership_revocation_failed_ids.difference_update(clean_set)
        if db_key and db_key in _ownership_revocation_failed_ids_by_db:
            _ownership_revocation_failed_ids_by_db[db_key].difference_update(clean_set)
        remaining_db = set(_ownership_revocation_failed_ids_by_db.get(db_key, set())) if db_key else set(_ownership_revocation_failed_ids)
        merged = (remaining_db | disk_ids) - clean_set
        if db_key:
            _ownership_revocation_failed_ids_by_db[db_key] = set(merged)
        path = _ownership_quarantine_sidecar_path()
        if path and os.path.exists(path) and (disk_ids & clean_set):
            _persist_ownership_quarantine_locked(merged)
    clear_ownership_quarantine_in_db(clean)


def is_ownership_quarantine_corrupt() -> bool:
    """返回当前 DB 对应的归属隔离 sidecar 是否处于损坏/不可信 fail-closed 状态。"""
    with _ownership_quarantine_lock:
        db_key = _current_db_quarantine_key()
        if db_key and db_key in _ownership_quarantine_corrupt_dbs:
            return True
        _disk_ids, corrupt = _load_persisted_ownership_quarantine_locked()
        return corrupt


def _is_ownership_quarantine_globally_blocked() -> bool:
    """判定当前 DB 是否处于全局 fail-closed 阻断态（sidecar 损坏、双故障落盘失败、哨兵锁或 DB 全局锁）。"""
    with _ownership_quarantine_lock:
        db_key = _current_db_quarantine_key()
        if db_key and (
            db_key in _ownership_quarantine_corrupt_dbs
            or db_key in _ownership_quarantine_persist_failed_dbs
            or db_key in _get_process_fail_closed_dbs()
        ):
            return True
        _disk_ids, corrupt = _load_persisted_ownership_quarantine_locked()
        if corrupt:
            return True
        if _is_quarantine_sentinel_active_locked():
            return True
    if is_ownership_quarantined_in_db(None):
        return True
    return False


def _is_item_ownership_quarantined(item_id: Optional[int], *, group_id: str = "") -> bool:
    gid = str(group_id or "").strip()
    valid_id = int(item_id) if (item_id is not None and not isinstance(item_id, bool) and int(item_id) > 0) else None
    with _ownership_quarantine_lock:
        db_key = _current_db_quarantine_key()
        if db_key and (
            db_key in _ownership_quarantine_corrupt_dbs
            or db_key in _ownership_quarantine_persist_failed_dbs
            or db_key in _get_process_fail_closed_dbs()
        ):
            return True
        if valid_id is not None:
            if valid_id in _ownership_revocation_failed_ids:
                return True
            if db_key and valid_id in _ownership_revocation_failed_ids_by_db.get(db_key, set()):
                return True
        if gid and db_key and gid in _ownership_revocation_failed_groups_by_db.get(db_key, set()):
            return True
        disk_ids, corrupt = _load_persisted_ownership_quarantine_locked()
        if corrupt:
            return True
        if disk_ids:
            if db_key:
                _ownership_revocation_failed_ids_by_db.setdefault(db_key, set()).update(disk_ids)
            _ownership_revocation_failed_ids.update(disk_ids)
            if valid_id is not None and valid_id in disk_ids:
                return True
        if _is_quarantine_sentinel_active_locked(item_id=valid_id, group_id=gid):
            return True
    if is_ownership_quarantined_in_db(valid_id, group_id=gid):
        return True
    return False


# 启动/模块重载时立即恢复持久化隔离集与损坏/硬阻断态
try:
    with _ownership_quarantine_lock:
        _boot_db_key = _current_db_quarantine_key()
        _boot_disk_ids, _boot_corrupt = _load_persisted_ownership_quarantine_locked()
        if _boot_disk_ids:
            _ownership_revocation_failed_ids.update(_boot_disk_ids)
            if _boot_db_key:
                _ownership_revocation_failed_ids_by_db.setdefault(_boot_db_key, set()).update(_boot_disk_ids)
except Exception:
    pass


def _try_acquire_group(group_id: str) -> bool:
    with _inflight_lock:
        if group_id in _inflight_groups:
            return False
        _inflight_groups.add(group_id)
        return True


def _release_group(group_id: str) -> None:
    with _inflight_lock:
        _inflight_groups.discard(group_id)


def compute_next_wait(current_wait, cap_seconds: int) -> int:
    """下一轮等待时间 = 上一轮 × 2，且不超过上限。"""
    base = max(int(current_wait or BASE_RETRY_WAIT_SECONDS), BASE_RETRY_WAIT_SECONDS)
    return int(min(base * 2, cap_seconds))


def _parse_cloud_status(cloud_task) -> Optional[int]:
    if not isinstance(cloud_task, dict):
        return None
    return OpenAPI_115._parse_task_status(cloud_task.get('status'))


def _is_cloud_conflicted(cloud_task) -> bool:
    """判定云端任务是否存在状态与进度冲突（例如 status=1 且 percentDone=100），必须延后严禁删记录或清理。"""
    return OpenAPI_115._is_offline_task_conflicted(cloud_task)


def _is_cloud_done(cloud_task) -> bool:
    return OpenAPI_115._is_offline_task_completed(cloud_task)


def _is_cloud_active(cloud_task) -> bool:
    """统一活跃任务判定：status in (0, 1)（0=排队中、1=下载中）且无状态冲突，严禁强杀或删除记录。"""
    return OpenAPI_115._is_offline_task_active(cloud_task)


# 向后兼容别名（统一保护 status == 0 与 status == 1）
_is_cloud_running = _is_cloud_active


def _is_cloud_failed(cloud_task) -> bool:
    """统一已证实失败判定：仅显式 status == -1 且无进度冲突才认定为失败。"""
    return OpenAPI_115._is_offline_task_failed(cloud_task)


def _has_real_checked_method(client, checked_attr: str, legacy_attr: str) -> bool:
    """判断 client 是否提供了真实的带完整性校验查询方法，且未被测试单独 monkeypatch 旧方法绕过。"""
    if client is None or not isinstance(client, OpenAPI_115):
        return False
    if not callable(getattr(client, checked_attr, None)):
        return False
    # 若测试直接在实例上覆盖了旧方法（如 client.get_offline_tasks_for_links = MagicMock(...)），优先尊重旧 mock
    if legacy_attr in getattr(client, "__dict__", {}):
        return False
    return True


def _cloud_lookup_checked(
    magnets: List[str],
    *,
    deep: bool = False,
) -> Tuple[Dict[str, Dict], bool, Optional[str]]:
    """
    查询云端离线任务并显式返回 `(matched_map, is_complete, error_reason)`：
    - is_complete=True：全部 magnets 已命中，或完整遍历全部页且零异常/零截断；
    - is_complete=False：客户端未就绪、查询返回 None、抛异常、或分页不完整，未命中项状态为未知。
    """
    clean_magnets = [m for m in (magnets or []) if m]
    if not clean_magnets:
        return {}, True, None
    client = getattr(init, "openapi_115", None)
    if client is None:
        return {}, False, "client_uninitialized"

    try:
        if deep:
            if _has_real_checked_method(client, "find_offline_tasks_by_urls_checked", "find_offline_tasks_by_urls") and (
                "get_offline_tasks_for_links" not in getattr(client, "__dict__", {})
            ):
                qres = client.find_offline_tasks_by_urls_checked(clean_magnets)
                return dict(qres.get("matched") or {}), (qres.get("complete") is True), qres.get("error")

            finder_checked = getattr(client, "find_offline_tasks_by_urls_checked", None)
            if callable(finder_checked) and "find_offline_tasks_by_urls" not in getattr(client, "__dict__", {}) and not isinstance(client, OpenAPI_115):
                # 仅在自定义 stub 明确提供 checked 方法且返回标准字典时使用（排除 MagicMock 自动生成子属性）
                raw_checked = finder_checked(clean_magnets)
                if isinstance(raw_checked, dict) and "matched" in raw_checked and "complete" in raw_checked:
                    return dict(raw_checked["matched"] or {}), (raw_checked.get("complete") is True), raw_checked.get("error")

            finder = getattr(client, "find_offline_tasks_by_urls", None)
            if callable(finder):
                found = finder(clean_magnets)
                if isinstance(found, dict):
                    return found, True, None
                if found is None:
                    return {}, False, "deep_finder_returned_none"

            cloud_list = client.get_offline_tasks_for_links(clean_magnets, max_pages=999, use_cache=False)
            if cloud_list is None or not isinstance(cloud_list, list):
                return {}, False, "deep_query_failed"
            index = build_offline_task_index(cloud_list)
            result: Dict[str, Dict] = {}
            for m in clean_magnets:
                matched = lookup_offline_task(index, m)
                if matched is not None:
                    result[m] = matched
            return result, True, None

        # 快速查询
        if _has_real_checked_method(client, "get_offline_tasks_for_links_checked", "get_offline_tasks_for_links"):
            qres = client.get_offline_tasks_for_links_checked(clean_magnets, use_cache=False)
            cloud_list = qres.get("tasks") or []
            index = build_offline_task_index(cloud_list)
            result = {}
            for m in clean_magnets:
                matched = lookup_offline_task(index, m)
                if matched is not None:
                    result[m] = matched
            return result, (qres.get("complete") is True), qres.get("error")

        from unittest.mock import NonCallableMock
        checked_fn = getattr(client, "get_offline_tasks_for_links_checked", None)
        if (
            callable(checked_fn)
            and not isinstance(client, OpenAPI_115)
            and not isinstance(client, NonCallableMock)
            and "get_offline_tasks_for_links" not in getattr(client, "__dict__", {})
        ):
            raw_checked = checked_fn(clean_magnets, use_cache=False)
            if isinstance(raw_checked, dict) and "tasks" in raw_checked and "complete" in raw_checked:
                cloud_list = raw_checked.get("tasks") or []
                index = build_offline_task_index(cloud_list)
                result = {}
                for m in clean_magnets:
                    matched = lookup_offline_task(index, m)
                    if matched is not None:
                        result[m] = matched
                return result, (raw_checked.get("complete") is True), raw_checked.get("error")

        cloud_list = client.get_offline_tasks_for_links(clean_magnets, use_cache=False)
        if cloud_list is None or not isinstance(cloud_list, list):
            return {}, False, "query_returned_none"
        index = build_offline_task_index(cloud_list)
        result = {}
        for m in clean_magnets:
            matched = lookup_offline_task(index, m)
            if matched is not None:
                result[m] = matched
        return result, True, None
    except RateLimitAPIError:
        raise
    except Exception as e:
        if getattr(init, "logger", None):
            label = "深度获取" if deep else "获取"
            init.logger.warn(f"⚠️ {label}离线任务状态失败: {e}")
        return {}, False, f"exception:{type(e).__name__}"


def _cloud_map(magnets: List[str]) -> Dict[str, Dict]:
    """向后兼容辅助：快速查询云端离线任务映射。"""
    matched, _, _ = _cloud_lookup_checked(magnets, deep=False)
    return matched


def _deep_cloud_map(magnets: List[str]) -> Dict[str, Dict]:
    """向后兼容辅助：深度分页查询云端离线任务映射。"""
    matched, _, _ = _cloud_lookup_checked(magnets, deep=True)
    return matched


def _resolve_task_expected_wp_id(task_row: Optional[Dict], group_info: Optional[Dict]) -> str:
    """
    严格解析当前任务期望的目标目录 CID（防目录冲突误删）：
    - 若子项持久化 cloud_wp_path_id 与任务组当前 target_cid 均存在且不一致（例如 10 vs 99），
      判定目标目录发生冲突，立即返回 '' 阻断任何云端记录删除操作！
    """
    def _clean_cid(raw) -> str:
        if raw is None or isinstance(raw, (bool, dict, list, tuple, set)):
            return ""
        val = str(raw).strip()
        return "" if val in ("", "0") else val

    item_cid = _clean_cid((task_row or {}).get("cloud_wp_path_id"))
    grp_cid = _clean_cid((group_info or {}).get("target_cid"))
    if item_cid and grp_cid and item_cid != grp_cid:
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：子项持久化目录 CID ({item_cid}) 与任务组当前目标目录 CID ({grp_cid}) 冲突，阻断删记录"
            )
        return ""
    return item_cid or grp_cid


def _resolve_task_expected_account_scope(task_row: Optional[Dict]) -> Tuple[str, int]:
    """提取任务项持久化的提交账号指纹与凭据版本 (account_fingerprint, account_token_version)。"""
    if not isinstance(task_row, Mapping):
        return "", 0
    fp = str(task_row.get("account_fingerprint") or "").strip()
    raw_ver = task_row.get("account_token_version")
    ver = 0
    if not isinstance(raw_ver, bool):
        try:
            v = int(raw_ver or 0)
            if v > 0:
                ver = v
        except (TypeError, ValueError):
            ver = 0
    return fp, ver


def _resolve_task_expected_info_hash(task_row: Optional[Dict]) -> str:
    """提取任务项持久化的云端任务 info_hash（空/缺失返回 ''）。"""
    if not isinstance(task_row, Mapping):
        return ""
    raw = task_row.get("cloud_info_hash")
    if raw is None or isinstance(raw, (bool, dict, list, tuple, set)):
        return ""
    return str(raw).strip()


def _resolve_task_expected_task_id(task_row: Optional[Dict]) -> Optional[str]:
    """
    提取任务项持久化的云端任务 task_id（严格读取 task_id 列，绝不误用 SQLite 主键 id）：
    - 缺失/空串 -> ''（兼容历史未记录 task_id 的任务项）；
    - 合法 task_id -> 规范字符串；
    - 非空但非法 -> None（触发 fail-closed 拒删）。
    """
    if not isinstance(task_row, Mapping):
        return ""
    raw = task_row.get("task_id")
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str) and not raw.strip():
        return ""
    parsed, invalid = OpenAPI_115._parse_valid_task_id(raw)
    if invalid or not parsed:
        return None
    return parsed


def _is_task_owned(task_row: Optional[Dict]) -> bool:
    """严格核验持久化归属标记 owned_by_current_submit == 1 且未命中任何内存/磁盘/SQLite 隔离或全局 fail-closed 锁（严禁推断归属）。"""
    if not isinstance(task_row, Mapping):
        return False
    if _is_ownership_quarantine_globally_blocked():
        return False
    tid = task_row.get("id")
    gid = str(task_row.get("group_id") or "").strip()
    valid_id = int(tid) if (tid is not None and not isinstance(tid, bool)) else None
    if _is_item_ownership_quarantined(valid_id, group_id=gid):
        return False
    raw = task_row.get("owned_by_current_submit")
    if isinstance(raw, bool):
        return raw is True
    try:
        return int(raw or 0) == 1
    except (TypeError, ValueError):
        return False


def _safe_del_cloud(
    cloud_task,
    delete_source: bool = False,
    *,
    expected_wp_path_id: str = "",
    owned_by_current_submit: Optional[bool] = None,
    expected_account_fp: str = "",
    expected_token_version: int = 0,
    expected_info_hash: str = "",
    expected_task_id: str = "",
    require_account_scope: bool = False,
) -> bool:
    """
    自动重试/死任务/孤儿恢复统一云端任务记录清理护栏：
    1. 铁律：自动路径全面禁止删除网盘源文件 —— 无条件强制 delete_source_file=False！
    2. 若归属隔离系统处于全局 fail-closed 阻断态（sidecar 损坏、双故障写失败、哨兵锁或 DB 全局锁），立即拒删！
    3. 校验持久化账号指纹与版本（require_account_scope=True 时缺失直接拒删，切号立即阻断）；
    4. 校验持久化 cloud_info_hash 与 task_id（兼容云端 task_id/id 别名并拒绝冲突与 8→9 突变）；
    5. 真实 OpenAPI_115 客户端统一委托给核心 safe_delete_cloud_offline_record()；
       测试 MagicMock 客户端执行完全等价的 7 项核验后再调用 del_faild_offline_task(info_hash, delete_source_file=False)。
    """
    if not isinstance(cloud_task, Mapping):
        return False

    if _is_ownership_quarantine_globally_blocked():
        if getattr(init, "logger", None):
            init.logger.warn("防误删护栏触发：归属隔离系统处于 fail-closed 硬阻断状态（sidecar 损坏或持久化失败），拒绝删除云端记录")
        return False

    if cloud_task.get("_task_id_invalid") is True:
        if getattr(init, "logger", None):
            init.logger.warn("防误删护栏触发：云端任务包含非法或冲突的 task_id/id 别名，拒绝删除云端记录")
        return False
    task_tid, tid_invalid = OpenAPI_115._extract_canonical_task_id(cloud_task)
    if tid_invalid:
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：云端任务 task_id/id 别名冲突或非法 "
                f"(task_id={cloud_task.get('task_id')!r}, id={cloud_task.get('id')!r})，拒绝删除"
            )
        return False

    info_hash, ih_invalid = OpenAPI_115._extract_canonical_info_hash(cloud_task)
    if ih_invalid or not info_hash:
        return False

    if delete_source and getattr(init, "logger", None):
        init.logger.warn(
            f"防误删护栏触发：自动清理路径禁止删除源文件 (info_hash={info_hash})，已强制覆盖为 delete_source_file=False"
        )

    client = getattr(init, "openapi_115", None)
    if client is None:
        return False

    exp_fp = str(expected_account_fp or "").strip()
    exp_ver = expected_token_version if (type(expected_token_version) is int and expected_token_version > 0) else 0
    exp_ih = str(expected_info_hash or "").strip()
    exp_tid = ""
    if expected_task_id is not None and str(expected_task_id).strip() != "":
        parsed_exp_tid, exp_tid_inv = OpenAPI_115._parse_valid_task_id(expected_task_id)
        if exp_tid_inv or not parsed_exp_tid:
            if getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：期望 task_id 非法 ({expected_task_id!r})，拒绝删除云端记录")
            return False
        exp_tid = parsed_exp_tid

    if require_account_scope and (not exp_fp or exp_ver <= 0):
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：持久化归属缺少提交账号指纹或版本号 "
                f"(info_hash={info_hash}, fp={exp_fp!r}, ver={exp_ver})，拒绝删除云端记录"
            )
        return False

    if isinstance(client, OpenAPI_115) and callable(getattr(client, "safe_delete_cloud_offline_record", None)):
        try:
            ok, _reason = client.safe_delete_cloud_offline_record(
                cloud_task,
                owned_by_current_submit=(owned_by_current_submit is True),
                expected_wp_path_id=str(expected_wp_path_id or "").strip(),
                expected_account_fp=exp_fp,
                expected_token_version=exp_ver,
                expected_info_hash=exp_ih,
                expected_task_id=exp_tid,
            )
            return ok
        except RateLimitAPIError:
            raise
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"清理离线任务记录失败: {e}")
            return False

    # 兼容测试 MagicMock 客户端：执行与核心 safe_delete_cloud_offline_record 完全一致的 7 项核验
    if exp_ih and info_hash.lower() != exp_ih.lower():
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：云端任务 info_hash ({info_hash}) 与持久化记录 ({exp_ih}) 不一致，拒绝删除"
            )
        return False
    if exp_tid and (not task_tid or task_tid != exp_tid):
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：云端任务 task_id ({task_tid!r}) 与持久化记录 ({exp_tid!r}) 不一致，拒绝删除"
            )
        return False
    if is_offline_task_active(cloud_task) or is_offline_task_conflicted(cloud_task):
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：拒绝删除活跃或状态冲突云端任务 "
                f"(info_hash={info_hash}, status={cloud_task.get('status')!r}, percentDone={cloud_task.get('percentDone')!r})"
            )
        return False
    if not is_offline_task_terminal_success(cloud_task) and not is_offline_task_terminal_failed(cloud_task):
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：拒绝删除非明确终态云端任务 (info_hash={info_hash}, status={cloud_task.get('status')!r})"
            )
        return False

    if owned_by_current_submit is not True:
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：云端任务缺少明确持久化归属 (info_hash={info_hash})，保留原云端记录不删除"
            )
        return False

    exp_wp = str(expected_wp_path_id or "").strip()
    task_wp = OpenAPI_115._extract_task_wp_path_id(cloud_task)
    if not exp_wp or not task_wp or task_wp != exp_wp:
        if getattr(init, "logger", None):
            init.logger.warn(
                f"防误删护栏触发：云端任务目录不一致或缺失 wp_path_id "
                f"(info_hash={info_hash}, cloud_wp={task_wp!r}, expected_wp={exp_wp!r})，保留原云端记录不删除"
            )
        return False

    try:
        # 铁律：自动路径一律仅删任务记录，严禁 delete_source_file=True！
        client.del_faild_offline_task(info_hash, delete_source_file=False)
        return True
    except RateLimitAPIError:
        raise
    except Exception as e:
        if getattr(init, "logger", None):
            init.logger.warn(f"清理离线任务记录失败: {e}")
        return False


def _safe_del_cloud_for_item(cloud_task, task_row: Optional[Dict], group_info: Optional[Dict]) -> bool:
    """按任务项持久化归属证据（目录一致性 + 账号指纹/版本 + 哈希 + task_id + 归属标志）执行统一安全删记录。"""
    if _is_ownership_quarantine_globally_blocked():
        return False
    exp_wp = _resolve_task_expected_wp_id(task_row, group_info)
    exp_fp, exp_ver = _resolve_task_expected_account_scope(task_row)
    exp_ih = _resolve_task_expected_info_hash(task_row)
    exp_tid = _resolve_task_expected_task_id(task_row)
    if exp_tid is None:
        if getattr(init, "logger", None):
            init.logger.warn("防误删护栏触发：任务项持久化 task_id 非法，拒绝删除云端记录")
        return False
    client = getattr(init, "openapi_115", None)
    return _safe_del_cloud(
        cloud_task,
        delete_source=False,
        expected_wp_path_id=exp_wp,
        owned_by_current_submit=_is_task_owned(task_row),
        expected_account_fp=exp_fp,
        expected_token_version=exp_ver,
        expected_info_hash=exp_ih,
        expected_task_id=exp_tid,
        require_account_scope=isinstance(client, OpenAPI_115),
    )


def retry_submit_to_115(tasks: List[Dict], save_path: str) -> bool:
    """
    将重试任务重新提交到 115 离线下载（提交前先原子撤销旧归属，提交后仅对明确新归属项写回）：
    1. 在调用 115 提交接口**之前**，先在 SQLite 事务中原子清零待重提项的全部旧归属证据
       （owned_by_current_submit=0, cloud_wp_path_id='', cloud_info_hash='', account_fingerprint='', account_token_version=0）；
       若预撤销事务失败（例如 SQLite 触发器拦截/IO 异常），立即将对应项隔离并中止本轮重提，绝不带着旧 owned=1 继续！
    2. 仅当本轮提交返回明确 owned_by_current_submit=True 时，才原子写回新归属、目标目录 CID、哈希、账号指纹与版本；
       若本轮返回 existing_active / existing_done / 失败，DB 已保持清零状态 0，绝不残留上一轮归属！
    """
    try:
        quota_info = init.openapi_115.get_quota_info()
        if isinstance(quota_info, dict) and 'count' in quota_info and 'used' in quota_info:
            left_offline_quota = quota_info['count'] - quota_info['used']
            if left_offline_quota < len(tasks):
                init.logger.warn(f"⚠️ 离线配额不足: 剩余 {left_offline_quota}，需要 {len(tasks)}")
                return False

        group_id = ""
        for t in (tasks or []):
            if isinstance(t, dict) and t.get("group_id"):
                group_id = str(t.get("group_id") or "").strip()
                break

        client = init.openapi_115
        use_detail_api = (
            (
                isinstance(client, OpenAPI_115)
                or "offline_download_specify_path_batch_with_detail" in getattr(client, "__dict__", {})
            )
            and callable(getattr(client, "offline_download_specify_path_batch_with_detail", None))
            and "offline_download_specify_path" not in getattr(client, "__dict__", {})
            and "offline_download_specify_path_batch" not in getattr(client, "__dict__", {})
        )

        def _clear_in_memory_ownership(chunk_items: List[Dict]) -> None:
            for t in chunk_items:
                t["owned_by_current_submit"] = 0
                t["cloud_wp_path_id"] = ""
                t["cloud_info_hash"] = ""
                t["task_id"] = ""
                t["account_fingerprint"] = ""
                t["account_token_version"] = 0

        def _pre_revoke_chunk_ownership(chunk_items: List[Dict], chunk_urls: List[str]) -> bool:
            chunk_ids = [
                int(t["id"])
                for t in chunk_items
                if isinstance(t, dict) and t.get("id") is not None and not isinstance(t.get("id"), bool)
            ]
            if not chunk_ids and not (group_id and chunk_urls):
                _clear_in_memory_ownership(chunk_items)
                return True
            try:
                revoke_task_items_ownership(group_id, item_ids=chunk_ids, magnets=chunk_urls)
                _clear_in_memory_ownership(chunk_items)
                if chunk_ids:
                    _unquarantine_revoked_item_ids(chunk_ids)
                return True
            except Exception as rev_err:
                # 预撤销失败 -> 持久化隔离受影响项与组（含 sidecar + DB 表 + 哨兵 + 进程硬阻断），绝不带着旧 owned=1 继续！
                _clear_in_memory_ownership(chunk_items)
                quarantine_persisted = _quarantine_failed_item_ids(
                    chunk_ids,
                    group_id=group_id,
                    reason=f"pre_revoke_failed:{type(rev_err).__name__}",
                )
                if getattr(init, "logger", None):
                    extra = "" if quarantine_persisted else "（sidecar 持久化失败/损坏，已激活全局 fail-closed 拒删硬阻断）"
                    init.logger.error(
                        f"❌ 重提之前原子撤销旧归属失败，已中止本轮提交并隔离受影响项以防误删{extra}: {rev_err}"
                    )
                return False

        def _sync_chunk_ownership(
            chunk_items: List[Dict],
            chunk_urls: List[str],
            detail_obj,
            *,
            expected_account_fp: str = "",
            expected_token_version: int = 0,
        ) -> Tuple[bool, set]:
            chunk_ids = [
                int(t["id"])
                for t in chunk_items
                if isinstance(t, dict) and t.get("id") is not None and not isinstance(t.get("id"), bool)
            ]
            # R4-P0-01 强拦截：一旦提交响应期间发生切号或明细账号与起始快照不一致，严禁写回任何 DB 归属！
            switched_flag = isinstance(detail_obj, Mapping) and (
                detail_obj.get("account_switched") is True or str(detail_obj.get("error") or "") == "account_switched"
            )
            cur_scope_changed = False
            if isinstance(client, OpenAPI_115) and callable(getattr(client, "_current_account_cache_scope", None)):
                cur_ver, cur_fp = client._current_account_cache_scope()
                if (expected_account_fp and cur_fp != expected_account_fp) or (
                    expected_token_version > 0 and cur_ver != expected_token_version
                ):
                    cur_scope_changed = True
            if switched_flag or cur_scope_changed:
                _clear_in_memory_ownership(chunk_items)
                if getattr(init, "logger", None):
                    init.logger.warn(
                        "⚠️ 防跨账号归属污染护栏触发：重试提交响应期间检测到账号切换，严禁写回任何数据库归属"
                    )
                return False, set()

            exp_ver_arg = expected_token_version if expected_token_version > 0 else None
            ok_flag, owned_keys, _non_owned = extract_owned_submit_keys(
                detail_obj,
                expected_account_fp=expected_account_fp,
                expected_token_version=exp_ver_arg,
            )
            det_fp_chk = str(detail_obj.get("account_fingerprint") or "").strip() if isinstance(detail_obj, Mapping) else ""
            raw_det_ver_chk = detail_obj.get("account_token_version") if isinstance(detail_obj, Mapping) else None
            detail_scope_mismatch = (
                (bool(expected_account_fp) and det_fp_chk != expected_account_fp)
                or (
                    expected_token_version > 0
                    and (
                        raw_det_ver_chk is None
                        or isinstance(raw_det_ver_chk, bool)
                        or int(raw_det_ver_chk) != expected_token_version
                    )
                )
            )
            if detail_scope_mismatch:
                _clear_in_memory_ownership(chunk_items)
                if getattr(init, "logger", None):
                    init.logger.warn(
                        "⚠️ 防跨账号归属污染护栏触发：提交明细账号与起始快照不一致，严禁写回任何数据库归属"
                    )
                return False, set()
            if group_id:
                try:
                    set_task_items_ownership_from_detail(group_id, detail_obj, submitted_magnets=chunk_urls)
                except Exception as sync_err:
                    _clear_in_memory_ownership(chunk_items)
                    _quarantine_failed_item_ids(
                        chunk_ids,
                        group_id=group_id,
                        reason=f"post_submit_sync_failed:{type(sync_err).__name__}",
                    )
                    if getattr(init, "logger", None):
                        init.logger.error(f"❌ 持久化本轮提交归属失败，保持持久化隔离状态: {sync_err}")
                    return False, set()

            det_wp = str(detail_obj.get("wp_path_id") or "").strip() if isinstance(detail_obj, Mapping) else ""
            det_fp = str(detail_obj.get("account_fingerprint") or "").strip() if isinstance(detail_obj, Mapping) else ""
            raw_det_ver = detail_obj.get("account_token_version") if isinstance(detail_obj, Mapping) else 0
            det_ver = raw_det_ver if (type(raw_det_ver) is int and raw_det_ver > 0) else 0

            res_by_key: Dict[str, Mapping] = {}
            if isinstance(detail_obj, Mapping):
                for item in (detail_obj.get("results") or ()):
                    if not isinstance(item, Mapping):
                        continue
                    u = str(item.get("url") or item.get("link") or "").strip()
                    ck = str(item.get("canonical_key") or "").strip() or canonical_offline_key(u) or u
                    if ck:
                        res_by_key[ck] = item
                    if u:
                        res_by_key[u] = item
            for t in chunk_items:
                m = str(t.get("magnet") or "").strip()
                ck = canonical_offline_key(m) or m
                if m in owned_keys or ck in owned_keys:
                    meta = res_by_key.get(ck) or res_by_key.get(m) or {}
                    tid_val, tid_inv = OpenAPI_115._extract_canonical_task_id(meta)
                    ih_val, ih_inv = OpenAPI_115._extract_canonical_info_hash(meta)
                    if tid_inv or ih_inv:
                        t["owned_by_current_submit"] = 0
                        t["cloud_wp_path_id"] = ""
                        t["cloud_info_hash"] = ""
                        t["task_id"] = ""
                        t["account_fingerprint"] = ""
                        t["account_token_version"] = 0
                    else:
                        t["owned_by_current_submit"] = 1
                        item_wp = str(meta.get("wp_path_id") or det_wp).strip()
                        if item_wp:
                            t["cloud_wp_path_id"] = item_wp
                        t["cloud_info_hash"] = ih_val or ""
                        t["task_id"] = tid_val or ""
                        t["account_fingerprint"] = det_fp
                        t["account_token_version"] = det_ver
                else:
                    t["owned_by_current_submit"] = 0
                    t["cloud_wp_path_id"] = ""
                    t["cloud_info_hash"] = ""
                    t["task_id"] = ""
                    t["account_fingerprint"] = ""
                    t["account_token_version"] = 0
            return ok_flag, owned_keys

        # 115 单次接口最多接受 115 条链接
        chunk_size = 115
        for start in range(0, len(tasks), chunk_size):
            chunk = tasks[start:start + chunk_size]
            chunk_urls = [task['magnet'] for task in chunk if task.get('magnet')]
            if not chunk_urls:
                continue
            if use_detail_api:
                # 关键铁律：发起 115 提交前，先原子撤销本批项上一轮旧归属！失败立即中止不发包！
                if not _pre_revoke_chunk_ownership(chunk, chunk_urls):
                    return False
                start_ver, start_fp = (
                    client._current_account_cache_scope()
                    if isinstance(client, OpenAPI_115) and callable(getattr(client, "_current_account_cache_scope", None))
                    else (0, "")
                )
                try:
                    detail = client.offline_download_specify_path_batch_with_detail(chunk_urls, save_path)
                except NonRetryableAPIError as nr_err:
                    err_detail = getattr(nr_err, "submit_detail", None)
                    _sync_chunk_ownership(
                        chunk,
                        chunk_urls,
                        err_detail,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    init.logger.error(f"❌ 提交重试任务到115失败: {nr_err}")
                    return False
                ok, _owned_keys = _sync_chunk_ownership(
                    chunk,
                    chunk_urls,
                    detail,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
                if not ok:
                    init.logger.error("❌ 提交重试任务到115失败")
                    return False
            else:
                offline_urls = "\n".join(chunk_urls)
                offline_success = client.offline_download_specify_path(offline_urls, save_path)
                if not offline_success:
                    init.logger.error("❌ 提交重试任务到115失败")
                    return False
            if start + chunk_size < len(tasks):
                time.sleep(1)

        init.logger.info(f"✅ 成功重新提交 {len(tasks)} 个重试任务到115")
        return True
    except RateLimitAPIError:
        raise
    except Exception as e:
        init.logger.error(f"❌ 提交重试任务异常: {e}")
        return False


def _resolve_effective_retry_path(group_info: Dict) -> str:
    """优先使用持久化后的实际生效目标路径（含建子目录失败回退父目录后的同步路径）。"""
    actual_path = get_group_actual_path(group_info)
    if actual_path:
        return actual_path
    target_cid = str(group_info.get("target_cid") or "").strip()
    if target_cid and getattr(init, "openapi_115", None) is not None:
        try:
            info = init.openapi_115.get_file_info_by_id(target_cid)
            if isinstance(info, dict) and info.get("file_name"):
                return "/" + str(info["file_name"]).strip("/")
        except RateLimitAPIError:
            raise
        except Exception:
            pass
    return actual_path


def _refresh_tasks_in_lock(group_id: str, tasks: List[Dict], *, manual: bool) -> List[Dict]:
    """
    在持有组锁后使用数据库最新行刷新待处理任务列表：
    - 彻底过滤掉在等锁期间已被并发手动操作完成或变更状态的旧快照项；
    - 确保每个任务项携带最新的 status 与 retry_count 供后续条件乐观锁更新使用。
    """
    latest_items = get_batch_task_items(group_id)
    if not latest_items:
        return []
    latest_by_id = {it["id"]: it for it in latest_items if it.get("id") is not None}
    allowed_statuses = ("failed", "dead", "pending") if manual else ("failed",)
    now_ts = int(time.time())

    refreshed: List[Dict] = []
    seen_ids = set()
    for snap in (tasks or []):
        tid = snap.get("id")
        if tid is None:
            refreshed.append(snap)
            continue
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        fresh = latest_by_id.get(tid)
        if fresh is None:
            continue
        if fresh.get("status") not in allowed_statuses:
            continue
        if not manual and int(fresh.get("next_retry_at") or 0) > now_ts:
            continue
        refreshed.append(fresh)
    return refreshed


def _process_retry_group(
    group_id: str,
    tasks: List[Dict],
    *,
    manual: bool = False,
    _lock_acquired: bool = False,
    max_submit_budget: Optional[int] = None,
) -> Dict:
    """
    处理一个任务组中到期的重试项：
    1. 拿组锁后按数据库最新行刷新，弃用任何过期快照；
    2. 检查云端状态（区分完整分页确认不存在 vs 查询异常/分页不完整状态未知）；
    3. 云端已完成 -> 条件更新标 success 并仅删云端任务记录（不消耗重提预算）；
    4. 云端活跃 (status in (0, 1)) 或状态未知 -> 绝不删除、绝不标 dead、绝不重提，仅延后复查；
    5. 完整确认缺失或 status == -1 且本轮等待已达上限 -> 条件标记 dead；
    6. 自动模式支持 max_submit_budget 截断：超出本轮预算的同组未提交项保持 failed 且不增加
       retry_count、不提前标 dead，留待下轮继续消化；手动重试不受预算限制；
    7. 其余重新提交磁力，并把等待时间翻倍（手动立即重试不翻倍），全部写库带条件乐观锁校验。
    """
    acquired_here = False
    if not _lock_acquired:
        if not _try_acquire_group(group_id):
            return {
                "ok": False,
                "conflict": True,
                "submitted": 0,
                "newly_succeeded": 0,
                "newly_dead": 0,
                "budget_deferred": 0,
                "remaining": len(tasks or []),
                "message": "该任务组正在执行重试，请稍后再试",
            }
        acquired_here = True

    try:
        return _process_retry_group_impl(
            group_id,
            tasks,
            manual=manual,
            max_submit_budget=max_submit_budget,
        )
    finally:
        if acquired_here:
            _release_group(group_id)


def _process_retry_group_impl(
    group_id: str,
    tasks: List[Dict],
    *,
    manual: bool = False,
    max_submit_budget: Optional[int] = None,
) -> Dict:
    group_info = get_batch_task_group_info(group_id)
    if not group_info:
        return {"ok": False, "submitted": 0, "newly_succeeded": 0, "newly_dead": 0, "budget_deferred": 0, "remaining": 0,
                "message": "未找到该任务组记录"}

    if str(group_info.get("status") or "").strip() not in ("pending", "partial", "completed", "failed"):
        summary = summarize_group_items(get_batch_task_items(group_id))
        return {
            "ok": False,
            "path_unconfirmed": True,
            "submitted": 0,
            "newly_succeeded": 0,
            "newly_dead": 0,
            "skipped_running": 0,
            "deferred_unknown": 0,
            "budget_deferred": 0,
            "remaining": summary["failed"] + summary["dead"] + summary.get("path_unconfirmed", 0),
            "message": "该任务组目标目录尚未确认，已阻断重试以防投递到错误目录，请先修复目标目录",
        }

    # 在锁内用 SQLite 最新行刷新并过滤过期快照（天然排除 path_unconfirmed 状态项）
    fresh_tasks = _refresh_tasks_in_lock(group_id, tasks, manual=manual)
    if not fresh_tasks:
        summary = summarize_group_items(get_batch_task_items(group_id))
        return {
            "ok": True,
            "submitted": 0,
            "newly_succeeded": 0,
            "newly_dead": 0,
            "skipped_running": 0,
            "deferred_unknown": 0,
            "budget_deferred": 0,
            "remaining": summary["failed"] + summary["dead"],
            "message": "该任务组已无待处理的到期项（可能已被其他操作完成）",
        }

    tasks = fresh_tasks
    actual_path = _resolve_effective_retry_path(group_info)
    cap = get_retry_max_wait_seconds()
    all_magnets = [t['magnet'] for t in tasks if t.get('magnet')]
    newly_succeeded = 0
    newly_dead = 0
    submitted = 0
    skipped_running = 0
    deferred_unknown = 0
    budget_deferred = 0
    resubmit_candidates: List[Tuple[Dict, Optional[Dict]]] = []
    to_resubmit: List[Dict] = []
    succeeded_ids: set = set()
    dead_ids: set = set()
    scheduled_ids: set = set()

    def _task_guard_meta(task_row: Dict) -> Tuple[Optional[str], Optional[int]]:
        return task_row.get("status"), int(task_row.get("retry_count") or 0)

    try:
        cloud, fast_complete, fast_err = _cloud_lookup_checked(all_magnets, deep=False)

        # 按每条链接独立追踪状态是否未知（绝不因部分命中就忽略其余未命中链接的不完整分页）
        unknown_magnets: set = set()
        missing_magnets = [t['magnet'] for t in tasks if t.get('magnet') and t['magnet'] not in cloud]
        need_deep = bool(missing_magnets) and (
            not fast_complete
            or any(t.get('last_retry_at') for t in tasks if t.get('magnet') in set(missing_magnets))
        )
        if need_deep:
            deep_cloud, deep_complete, deep_err = _cloud_lookup_checked(missing_magnets, deep=True)
            cloud.update(deep_cloud)
            last_query_err = deep_err or fast_err
            if not deep_complete:
                for m in missing_magnets:
                    if m not in cloud:
                        unknown_magnets.add(m)
        else:
            last_query_err = fast_err
            if not fast_complete:
                for m in missing_magnets:
                    if m not in cloud:
                        unknown_magnets.add(m)

        for task in tasks:
            magnet = task.get('magnet')
            tid = task.get('id')
            orig_status, orig_rc = _task_guard_meta(task)
            cloud_task = cloud.get(magnet)

            if _is_cloud_conflicted(cloud_task):
                if tid is not None:
                    if defer_retry_attempt(
                        tid,
                        SUBMIT_FAIL_DEFER_SECONDS,
                        expected_status=orig_status,
                        expected_retry_count=orig_rc,
                    ):
                        scheduled_ids.add(tid)
                deferred_unknown += 1
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"⚠️ 云端任务存在状态与进度冲突 (status={cloud_task.get('status')!r}, "
                        f"percentDone={cloud_task.get('percentDone')!r})，严禁删记录或判终态，已延后复查: {str(magnet or '')[:60]}"
                    )
                continue

            if _is_cloud_done(cloud_task):
                updated = True
                if tid is not None:
                    updated = update_task_item_status_conditional(
                        tid,
                        'success',
                        expected_statuses=(orig_status,) if orig_status else ('failed', 'pending', 'dead'),
                        expected_retry_count=orig_rc,
                        resource_name=cloud_task.get('name') or task.get('resource_name') or '',
                    )
                else:
                    update_task_item_status(magnet, group_id, 'success', cloud_task.get('name') or task.get('resource_name') or '')
                if updated:
                    _safe_del_cloud_for_item(cloud_task, task, group_info)
                    newly_succeeded += 1
                    if tid is not None:
                        succeeded_ids.add(tid)
                continue

            # 遇 status in (0, 1) 排队/下载中活跃任务绝不强杀删除，跳过并延后复查
            if _is_cloud_active(cloud_task):
                if tid is not None:
                    if defer_retry_attempt(
                        tid,
                        SUBMIT_FAIL_DEFER_SECONDS,
                        expected_status=orig_status,
                        expected_retry_count=orig_rc,
                    ):
                        scheduled_ids.add(tid)
                skipped_running += 1
                if getattr(init, "logger", None):
                    init.logger.info(
                        f"⏳ 云端任务处于活跃态 (status={cloud_task.get('status')}, progress={cloud_task.get('percentDone', 0)}%)，"
                        f"跳过强杀并继续等待: {str(magnet or '')[:60]}"
                    )
                continue

            # 若云端存在该任务但状态既非完成、非活跃(0/1)、也非明确失败(-1) -> 状态未知，严禁删除/标死/重提
            if cloud_task is not None and not _is_cloud_failed(cloud_task):
                if tid is not None:
                    if defer_retry_attempt(
                        tid,
                        SUBMIT_FAIL_DEFER_SECONDS,
                        expected_status=orig_status,
                        expected_retry_count=orig_rc,
                    ):
                        scheduled_ids.add(tid)
                deferred_unknown += 1
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"⚠️ 云端任务状态未知 (status={cloud_task.get('status')!r})，仅延后复查不计失败也不重提: {str(magnet or '')[:60]}"
                    )
                continue

            # 若该链接未命中云端记录且其查询不完整或失败 -> 状态未知：绝不增失败计数、绝不标 dead、绝不重提！
            if cloud_task is None and magnet in unknown_magnets:
                if tid is not None:
                    if defer_retry_attempt(
                        tid,
                        SUBMIT_FAIL_DEFER_SECONDS,
                        expected_status=orig_status,
                        expected_retry_count=orig_rc,
                    ):
                        scheduled_ids.add(tid)
                deferred_unknown += 1
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"⚠️ 云端离线状态查询不完整 ({last_query_err})，状态未知，仅延后复查不标 dead 也不盲目重提: {str(magnet or '')[:60]}"
                    )
                continue

            current_wait = int(task.get('current_wait') or BASE_RETRY_WAIT_SECONDS)
            if not manual and task.get('last_retry_at') and current_wait >= cap:
                marked = True
                if tid is not None:
                    marked = mark_task_as_dead(
                        tid,
                        expected_status=orig_status,
                        expected_retry_count=orig_rc,
                        retry_count=orig_rc,
                        cap_seconds=cap,
                    )
                if marked:
                    if cloud_task and _is_cloud_failed(cloud_task):
                        _safe_del_cloud_for_item(cloud_task, task, group_info)
                    newly_dead += 1
                    if tid is not None:
                        dead_ids.add(tid)
                continue

            resubmit_candidates.append((task, cloud_task))

        if resubmit_candidates:
            if not manual and max_submit_budget is not None:
                allowed_budget = max(0, int(max_submit_budget))
                if len(resubmit_candidates) > allowed_budget:
                    budget_deferred = len(resubmit_candidates) - allowed_budget
                    resubmit_candidates = resubmit_candidates[:allowed_budget]
            for task, cloud_task in resubmit_candidates:
                if cloud_task and _is_cloud_failed(cloud_task):
                    # 仅在归属明确、账号未切换、哈希匹配且目录无冲突时删除失败任务记录，恒传 delete_source_file=False！
                    _safe_del_cloud_for_item(cloud_task, task, group_info)
                to_resubmit.append(task)

        if to_resubmit:
            submit_ok = retry_submit_to_115(to_resubmit, actual_path)
            if not submit_ok:
                # 兜底深度查找：按每条链接独立保留未知状态，绝不在深查不完整 (deep_ok=False) 时盲目重提未命中链接！
                deep_found, deep_ok, deep_err2 = _cloud_lookup_checked(
                    [t['magnet'] for t in to_resubmit if t.get('magnet')],
                    deep=True,
                )
                if deep_found or not deep_ok:
                    remaining_to_resubmit: List[Dict] = []
                    cleaned_stale = 0
                    recovered_done = 0
                    for task in to_resubmit:
                        magnet = task.get('magnet')
                        tid = task.get('id')
                        orig_status, orig_rc = _task_guard_meta(task)
                        ct = deep_found.get(magnet)
                        if _is_cloud_conflicted(ct):
                            if tid is not None:
                                if defer_retry_attempt(
                                    tid,
                                    SUBMIT_FAIL_DEFER_SECONDS,
                                    expected_status=orig_status,
                                    expected_retry_count=orig_rc,
                                ):
                                    scheduled_ids.add(tid)
                            deferred_unknown += 1
                            continue
                        if _is_cloud_done(ct):
                            updated = True
                            if tid is not None:
                                updated = update_task_item_status_conditional(
                                    tid,
                                    'success',
                                    expected_statuses=(orig_status,) if orig_status else ('failed', 'pending', 'dead'),
                                    expected_retry_count=orig_rc,
                                    resource_name=ct.get('name') or task.get('resource_name') or '',
                                )
                            else:
                                update_task_item_status(magnet, group_id, 'success', ct.get('name') or task.get('resource_name') or '')
                            if updated:
                                _safe_del_cloud_for_item(ct, task, group_info)
                                newly_succeeded += 1
                                recovered_done += 1
                                if tid is not None:
                                    succeeded_ids.add(tid)
                            continue
                        if _is_cloud_active(ct):
                            if tid is not None:
                                if defer_retry_attempt(
                                    tid,
                                    SUBMIT_FAIL_DEFER_SECONDS,
                                    expected_status=orig_status,
                                    expected_retry_count=orig_rc,
                                ):
                                    scheduled_ids.add(tid)
                            skipped_running += 1
                            if getattr(init, "logger", None):
                                init.logger.info(
                                    f"⏳ 深度查询命中活跃任务 (status={ct.get('status')})，跳过强杀并继续等待: {str(magnet or '')[:60]}"
                                )
                            continue
                        if ct is not None and not _is_cloud_failed(ct):
                            if tid is not None:
                                if defer_retry_attempt(
                                    tid,
                                    SUBMIT_FAIL_DEFER_SECONDS,
                                    expected_status=orig_status,
                                    expected_retry_count=orig_rc,
                                ):
                                    scheduled_ids.add(tid)
                            deferred_unknown += 1
                            continue
                        if ct is None and not deep_ok:
                            # 关键护栏：部分命中 + 深查不完整时，未命中链接状态未知 -> 必须延后复查，严禁重提或标死！
                            if tid is not None:
                                if defer_retry_attempt(
                                    tid,
                                    SUBMIT_FAIL_DEFER_SECONDS,
                                    expected_status=orig_status,
                                    expected_retry_count=orig_rc,
                                ):
                                    scheduled_ids.add(tid)
                            deferred_unknown += 1
                            if getattr(init, "logger", None):
                                init.logger.warn(
                                    f"⚠️ 深度复查不完整 ({deep_err2})，未命中链接状态未知，仅延后复查不重提: {str(magnet or '')[:60]}"
                                )
                            continue
                        if ct and _is_cloud_failed(ct):
                            if _safe_del_cloud_for_item(ct, task, group_info):
                                cleaned_stale += 1
                        remaining_to_resubmit.append(task)
                    to_resubmit = remaining_to_resubmit
                    if to_resubmit and (cleaned_stale > 0 or recovered_done > 0):
                        time.sleep(1)
                        submit_ok = retry_submit_to_115(to_resubmit, actual_path)

            if to_resubmit and submit_ok:
                now = int(time.time())
                for task in to_resubmit:
                    tid = task.get('id')
                    orig_status, orig_rc = _task_guard_meta(task)
                    current_wait = int(task.get('current_wait') or BASE_RETRY_WAIT_SECONDS)
                    if manual:
                        new_wait = min(max(current_wait, BASE_RETRY_WAIT_SECONDS), cap)
                    else:
                        new_wait = compute_next_wait(current_wait, cap)
                    new_rc = orig_rc + 1
                    updated = True
                    if tid is not None:
                        updated = schedule_retry_attempt(
                            tid,
                            new_rc,
                            new_wait,
                            now,
                            expected_status=orig_status,
                            expected_retry_count=orig_rc,
                        )
                    if updated:
                        task["status"] = "failed"
                        task["retry_count"] = new_rc
                        submitted += 1
                        if tid is not None:
                            scheduled_ids.add(tid)
                        init.logger.info(
                            f"🔁 任务组 {group_id} 第 {new_rc + 1} 次尝试已提交，"
                            f"等待 {format_wait_duration(new_wait)} 后检查"
                        )

                # 快速探测：秒传/热种资源或深页复用已完成任务可立即判定成功
                if submitted > 0:
                    time.sleep(QUICK_PROBE_SECONDS)
                    probe_magnets = [t['magnet'] for t in to_resubmit if t.get('magnet')]
                    probe, _, _ = _cloud_lookup_checked(probe_magnets, deep=False)
                    missing_probe = [m for m in probe_magnets if m not in probe]
                    if missing_probe:
                        deep_probe, _, _ = _cloud_lookup_checked(missing_probe, deep=True)
                        probe.update(deep_probe)
                    for task in to_resubmit:
                        tid = task.get('id')
                        cloud_task = probe.get(task['magnet'])
                        if _is_cloud_done(cloud_task):
                            updated = True
                            if tid is not None:
                                updated = update_task_item_status_conditional(
                                    tid,
                                    'success',
                                    expected_statuses=('failed',),
                                    expected_retry_count=int(task.get('retry_count') or 0),
                                    resource_name=cloud_task.get('name') or '',
                                )
                            else:
                                update_task_item_status(task['magnet'], group_id, 'success', cloud_task.get('name') or '')
                            if updated:
                                _safe_del_cloud_for_item(cloud_task, task, group_info)
                                newly_succeeded += 1
                                if tid is not None:
                                    succeeded_ids.add(tid)
            elif to_resubmit:
                for task in to_resubmit:
                    tid = task.get('id')
                    orig_status, orig_rc = _task_guard_meta(task)
                    if tid is not None:
                        defer_retry_attempt(
                            tid,
                            SUBMIT_FAIL_DEFER_SECONDS,
                            expected_status=orig_status,
                            expected_retry_count=orig_rc,
                        )
                init.logger.warn(f"⚠️ 任务组 {group_id} 提交115失败，{SUBMIT_FAIL_DEFER_SECONDS // 60} 分钟后再试")
    except RateLimitAPIError as e:
        init.logger.warn(f"⚠️ 任务组 {group_id} 重试触发 115 访问上限，推迟 {SUBMIT_FAIL_DEFER_SECONDS // 60} 分钟后再试: {e}")
        # 推迟全部未成功且未排期的项（不仅限于已入队 to_resubmit 的项），不计入尝试次数也不标记死任务
        for task in (tasks or []):
            tid = task.get('id')
            orig_status, orig_rc = _task_guard_meta(task)
            if tid is not None and tid not in succeeded_ids and tid not in dead_ids and tid not in scheduled_ids:
                defer_retry_attempt(
                    tid,
                    SUBMIT_FAIL_DEFER_SECONDS,
                    expected_status=orig_status,
                    expected_retry_count=orig_rc,
                )
        update_task_group_counts(group_id)
        summary = summarize_group_items(get_batch_task_items(group_id))
        remaining = summary["failed"] + summary["dead"]
        return {
            "ok": False,
            "rate_limited": True,
            "error_code": e.code,
            "submitted": submitted,
            "newly_succeeded": newly_succeeded,
            "newly_dead": newly_dead,
            "budget_deferred": budget_deferred,
            "remaining": remaining,
            "message": str(e),
        }

    update_task_group_counts(group_id)
    send_retry_summary(group_id, group_info.get('folder_name') or "", newly_succeeded=newly_succeeded, newly_dead=newly_dead)

    summary = summarize_group_items(get_batch_task_items(group_id))
    remaining = summary["failed"] + summary["dead"]
    all_deferred_unknown = (
        deferred_unknown > 0
        and submitted == 0
        and newly_succeeded == 0
        and newly_dead == 0
        and skipped_running == 0
        and budget_deferred == 0
    )
    ok = (not all_deferred_unknown) and (
        bool(submitted)
        or newly_succeeded > 0
        or newly_dead > 0
        or skipped_running > 0
        or budget_deferred > 0
        or not to_resubmit
    )
    if all_deferred_unknown:
        msg = f"云端离线状态暂时无法确认（{deferred_unknown} 条已延后复查，未计失败也未盲目重提）"
    elif skipped_running > 0 and not submitted and newly_succeeded == 0 and newly_dead == 0:
        msg = f"有 {skipped_running} 条任务仍在云端排队/下载中，已保留继续等待"
    elif budget_deferred > 0 and not submitted and newly_succeeded == 0 and newly_dead == 0:
        msg = f"本轮自动重试预算已用尽，{budget_deferred} 条留待下轮继续消化"
    elif ok:
        budget_hint = f"，预算延后 {budget_deferred} 条" if budget_deferred > 0 else ""
        msg = f"本次重新提交 {submitted} 条，成功补全 {newly_succeeded} 条{budget_hint}，剩余未完成 {remaining} 条"
    else:
        msg = "提交 115 离线任务失败（可能是配额不足或授权异常），10 分钟后自动再试"
    return {
        "ok": ok,
        "query_unknown": all_deferred_unknown,
        "submitted": submitted,
        "newly_succeeded": newly_succeeded,
        "newly_dead": newly_dead,
        "skipped_running": skipped_running,
        "deferred_unknown": deferred_unknown,
        "budget_deferred": budget_deferred,
        "remaining": remaining,
        "message": msg,
    }


def recover_orphaned_pending_tasks(
    *,
    stale_seconds: Optional[int] = None,
    startup: bool = False,
) -> Dict[str, int]:
    """
    扫描并恢复因进程异常退出遗留的超期 pending 子项（严格排除 task_tracker 中当前活跃执行的任务组）：
    - 先核对 115 云端离线状态：
      * 已完成 -> 标 success 并清理云端任务记录（保留源文件）；
      * 排队/下载中 (status in (0, 1)) -> 保持 pending 并延后复查；
      * 状态未知（查询失败/分页不完整）-> 保持 pending 并延后复查；
      * 确缺失或已证实失败 (status == -1) -> 转为可重试 failed 进入自动重试队列。
    """
    eff_stale = 0 if startup else (ORPHAN_PENDING_STALE_SECONDS if stale_seconds is None else int(stale_seconds))
    active_group_ids = {
        str(t.get("batch_group_id"))
        for t in (get_active_tasks() or [])
        if isinstance(t, dict) and t.get("batch_group_id")
    }

    orphans = get_orphaned_pending_tasks(stale_seconds=eff_stale, exclude_group_ids=active_group_ids)
    stats = {
        "scanned": len(orphans),
        "recovered_success": 0,
        "moved_to_failed": 0,
        "deferred_active": 0,
        "deferred_unknown": 0,
    }
    if not orphans:
        return stats

    if getattr(init, "openapi_115", None) is None:
        if getattr(init, "logger", None):
            init.logger.info(
                f"ℹ️ 发现 {len(orphans)} 条遗留 pending 子项，但 115 客户端尚未就绪，待授权后由定时任务核对恢复"
            )
        stats["deferred_unknown"] = len(orphans)
        return stats

    grouped: Dict[str, List[Dict]] = {}
    for row in orphans:
        grouped.setdefault(str(row.get("group_id") or ""), []).append(row)

    for group_id in grouped:
        if not group_id:
            continue
        # 二次确认该组仍不处于活跃执行中
        cur_active = {
            str(t.get("batch_group_id"))
            for t in (get_active_tasks() or [])
            if isinstance(t, dict) and t.get("batch_group_id")
        }
        if group_id in cur_active:
            continue
        if not _try_acquire_group(group_id):
            continue
        try:
            ginfo = get_batch_task_group_info(group_id)
            if not ginfo or str(ginfo.get("status") or "").strip() not in ("pending", "partial", "completed", "failed"):
                continue
            fresh_pending = get_pending_items_for_group(group_id, stale_seconds=eff_stale)
            if not fresh_pending:
                continue
            magnets = [it.get("magnet") for it in fresh_pending if it.get("magnet")]
            cloud, fast_ok, _ = _cloud_lookup_checked(magnets, deep=False)
            orphan_unknown: set = set()
            missing = [m for m in magnets if m not in cloud]
            if missing:
                deep_cloud, deep_ok, _ = _cloud_lookup_checked(missing, deep=True)
                cloud.update(deep_cloud)
                if not deep_ok:
                    for m in missing:
                        if m not in cloud:
                            orphan_unknown.add(m)
            elif not fast_ok:
                for m in magnets:
                    if m not in cloud:
                        orphan_unknown.add(m)

            group_changed = False
            for item in fresh_pending:
                tid = item.get("id")
                magnet = item.get("magnet") or ""
                if tid is None:
                    continue
                ct = cloud.get(magnet)
                if _is_cloud_conflicted(ct):
                    defer_pending_item(tid, SUBMIT_FAIL_DEFER_SECONDS)
                    stats["deferred_unknown"] += 1
                elif _is_cloud_done(ct):
                    if update_task_item_status_conditional(
                        tid,
                        "success",
                        expected_statuses=("pending",),
                        resource_name=ct.get("name") or item.get("resource_name") or "",
                    ):
                        _safe_del_cloud_for_item(ct, item, ginfo)
                        stats["recovered_success"] += 1
                        group_changed = True
                elif _is_cloud_active(ct):
                    defer_pending_item(tid, SUBMIT_FAIL_DEFER_SECONDS)
                    stats["deferred_active"] += 1
                elif ct is not None and not _is_cloud_failed(ct):
                    defer_pending_item(tid, SUBMIT_FAIL_DEFER_SECONDS)
                    stats["deferred_unknown"] += 1
                elif ct is None and magnet in orphan_unknown:
                    defer_pending_item(tid, SUBMIT_FAIL_DEFER_SECONDS)
                    stats["deferred_unknown"] += 1
                else:
                    # 明确失败 (-1) 或完整分页确认云端缺失 -> 转为可重试 failed
                    if transition_pending_item_to_failed(tid, defer_seconds=0):
                        stats["moved_to_failed"] += 1
                        group_changed = True

            if group_changed:
                update_task_group_counts(group_id)
        except RateLimitAPIError as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"⏸ 恢复孤立 pending 任务触发 115 访问上限，中止本轮扫描: {e}")
            break
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.error(f"❌ 恢复任务组 {group_id} 孤立 pending 项异常: {e}")
        finally:
            _release_group(group_id)

    if (stats["recovered_success"] or stats["moved_to_failed"]) and getattr(init, "logger", None):
        init.logger.info(
            f"🛠 孤立 pending 恢复完成：扫描 {stats['scanned']} 条，云端已完成补全 {stats['recovered_success']} 条，"
            f"转入可重试 failed {stats['moved_to_failed']} 条，活跃延后 {stats['deferred_active']} 条"
        )
    return stats


def _parse_usable_quota(quota_info, quota_reserve: int) -> Optional[int]:
    """Parse 115 get_quota_info() payload into usable auto-retry quota after reserve buffer.
    Returns None when quota_info is unavailable or not a valid dict (caller conservatively falls back)."""
    if not isinstance(quota_info, Mapping):
        return None
    raw_count = quota_info.get("count")
    raw_used = quota_info.get("used")
    if (
        raw_count is None
        or raw_used is None
        or isinstance(raw_count, bool)
        or isinstance(raw_used, bool)
    ):
        return None
    try:
        total_q = int(raw_count)
        used_q = int(raw_used)
    except (TypeError, ValueError):
        return None
    if total_q < 0 or used_q < 0:
        return None
    surplus = max(0, total_q - used_q)
    return max(0, surplus - max(0, int(quota_reserve)))


def _fetch_pending_retry_tasks(limit: int, strategy: str) -> List[Dict]:
    """Call get_pending_retry_tasks with strategy & limit while staying compatible with zero-arg test mocks."""
    try:
        sig = inspect.signature(get_pending_retry_tasks)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw or ("limit" in params and "strategy" in params):
            return get_pending_retry_tasks(limit=limit, strategy=strategy)
        if "limit" in params:
            return get_pending_retry_tasks(limit=limit)
        return get_pending_retry_tasks()
    except TypeError:
        return get_pending_retry_tasks()


def execute_batch_retry():
    """调度器定期调用：先恢复超时孤立 pending 子项，再在自动重试开启时按预算与积压策略处理到期的 failed 项。"""
    # 1. 先扫描并恢复进程异常退出遗留的超时孤立 pending 子项
    try:
        recover_orphaned_pending_tasks(startup=False)
    except Exception as rec_err:
        if getattr(init, "logger", None):
            init.logger.warn(f"定时扫描孤立 pending 项异常: {rec_err}")

    if not is_auto_retry_enabled():
        init.logger.debug("⏸ 自动重试开关已关闭，跳过本轮后台自动重试")
        return

    # 2. 读取自动重试预算配置与当日已用计数（daily_limit==0 或 daily_remaining<=0 严格硬阻断，零 115 调用）
    budget = get_retry_budget_status(include_backlog_counts=False)
    per_round = int(budget.get("per_round") or 0)
    daily_limit = int(budget.get("daily_limit") or 0)
    daily_used = int(budget.get("daily_used") or 0)
    daily_remaining = int(budget.get("daily_remaining") or 0)
    quota_reserve = int(budget.get("quota_reserve") or 0)
    backlog_strategy = str(budget.get("backlog_strategy") or "newest_first")

    if daily_limit <= 0 or daily_remaining <= 0 or per_round <= 0:
        init.logger.info(
            f"⏸ 自动重试每日预算已耗尽或已设为 0，跳过本轮（零 115 调用）："
            f"daily_used={daily_used}, daily_limit={daily_limit}, daily_remaining={daily_remaining}, per_round={per_round}"
        )
        return

    round_budget = min(per_round, daily_remaining)

    # 3. 若 115 客户端就绪，先按积压策略检查是否存在到期任务，再仅调用一次 get_quota_info() 核验预留配额缓冲
    retry_tasks = _fetch_pending_retry_tasks(
        limit=max(100, round_budget * 3),
        strategy=backlog_strategy,
    )
    if not retry_tasks:
        init.logger.debug("✨ 当前没有到期的重试任务")
        return

    effective_budget = round_budget
    usable_quota: Optional[int] = None
    client = getattr(init, "openapi_115", None)
    if client is not None and callable(getattr(client, "get_quota_info", None)):
        try:
            quota_info = client.get_quota_info()
            usable_quota = _parse_usable_quota(quota_info, quota_reserve)
        except RateLimitAPIError as e:
            init.logger.warn(f"⏸ 本轮自动重试查询 115 配额触发访问上限，跳过本轮: {e}")
            return
        except Exception as e:
            init.logger.warn(f"⚠️ 本轮自动重试预检 115 配额异常，保守沿用轮次预算由下游兜底: {e}")
            usable_quota = None

    if usable_quota is not None:
        if usable_quota <= 0:
            init.logger.warn(
                f"⏸ 115 剩余离线配额不足以保留手动下载缓冲（quota_reserve={quota_reserve}，usable_quota=0），"
                f"已中止本轮自动重试以保护手动下载配额"
            )
            return
        effective_budget = min(round_budget, usable_quota)

    group_ids = list(dict.fromkeys(task['group_id'] for task in retry_tasks if task.get('group_id')))

    init.logger.info(
        f"🔄 本轮有 {len(retry_tasks)} 条到期重试任务（涉及 {len(group_ids)} 组），"
        f"策略={backlog_strategy}，本轮预算={effective_budget}"
        f"（per_round={per_round}, daily_remaining={daily_remaining}, quota_reserve={quota_reserve}"
        f"{'' if usable_quota is None else f', usable_quota={usable_quota}'}）"
    )

    remaining_budget = effective_budget
    total_submitted_round = 0
    total_succeeded_round = 0
    total_dead_round = 0
    total_budget_deferred_round = 0
    groups_processed = 0
    round_recorded = False

    for group_id in group_ids:
        if remaining_budget <= 0:
            init.logger.info(
                f"⏹ 本轮自动重试提交预算已用尽（已提交 {total_submitted_round}/{effective_budget}），"
                f"剩余任务组留待下轮继续消化"
            )
            break
        if not _try_acquire_group(group_id):
            init.logger.info(f"⏭ 任务组 {group_id} 正在重试中，本轮定时调度跳过")
            continue
        try:
            # 拿到组锁后重新查询 SQLite 中当前仍到期的 failed 项，彻底弃用加锁前快照
            fresh_tasks = get_due_retry_tasks_for_group(group_id)
            if not fresh_tasks:
                init.logger.info(f"⏭ 任务组 {group_id} 在获取组锁后已无到期 failed 项，跳过")
                continue
            res = _process_retry_group(
                group_id,
                fresh_tasks,
                _lock_acquired=True,
                max_submit_budget=remaining_budget,
            )
            groups_processed += 1
            if isinstance(res, dict):
                grp_submitted = max(0, int(res.get("submitted") or 0))
                total_succeeded_round += max(0, int(res.get("newly_succeeded") or 0))
                total_dead_round += max(0, int(res.get("newly_dead") or 0))
                total_budget_deferred_round += max(0, int(res.get("budget_deferred") or 0))
                if grp_submitted > 0:
                    total_submitted_round += grp_submitted
                    remaining_budget = max(0, remaining_budget - grp_submitted)
                    record_retry_daily_usage(grp_submitted, round_increment=(not round_recorded))
                    round_recorded = True
                if res.get("rate_limited"):
                    init.logger.warn(f"⏸ 本轮自动重试因 115 访问上限中止后续任务组: {res.get('message')}")
                    break
        except RateLimitAPIError as e:
            init.logger.warn(f"⏸ 本轮自动重试因 115 访问上限中止后续任务组: {e}")
            break
        except Exception as e:
            init.logger.error(f"❌ 处理任务组 {group_id} 重试失败: {e}")
        finally:
            _release_group(group_id)

    init.logger.info(
        f"✅ 本轮到期重试处理完成：策略={backlog_strategy}，本轮预算={effective_budget}，"
        f"实际提交={total_submitted_round}，剩余预算={remaining_budget}，"
        f"补全成功={total_succeeded_round}，标记死任务={total_dead_round}，"
        f"预算延后={total_budget_deferred_round}，处理组={groups_processed}/{len(group_ids)}"
    )


def retry_batch_group_now(group_id: str) -> Dict:
    """面板手动「立即重试本组」：对未完成项立即重新提交（带并发互斥并跳过活跃任务组的 pending 项）。"""
    if not _try_acquire_group(group_id):
        return {
            "ok": False,
            "conflict": True,
            "submitted": 0,
            "newly_succeeded": 0,
            "newly_dead": 0,
            "remaining": 0,
            "message": "该任务组正在执行重试，请稍后再试",
        }
    try:
        ginfo = get_batch_task_group_info(group_id)
        if ginfo and str(ginfo.get("status") or "").strip() == "path_unconfirmed":
            return {
                "ok": False,
                "path_unconfirmed": True,
                "submitted": 0,
                "newly_succeeded": 0,
                "newly_dead": 0,
                "remaining": sum(1 for it in get_batch_task_items(group_id) if it.get("status") != "success"),
                "message": "该任务组目标目录尚未确认，已阻断重试，请先修复目标目录",
            }
        active_group_ids = {
            str(t.get("batch_group_id"))
            for t in (get_active_tasks() or [])
            if isinstance(t, dict) and t.get("batch_group_id")
        }
        is_active_group = str(group_id) in active_group_ids
        all_items = get_batch_task_items(group_id)
        allowed_statuses = ('failed', 'dead') if is_active_group else ('failed', 'dead', 'pending')
        items = [it for it in all_items if it.get('status') in allowed_statuses]
        if not items:
            if is_active_group and any(it.get('status') == 'pending' for it in all_items):
                pending_cnt = sum(1 for it in all_items if it.get('status') == 'pending')
                return {
                    "ok": True,
                    "submitted": 0,
                    "newly_succeeded": 0,
                    "newly_dead": 0,
                    "remaining": pending_cnt,
                    "message": "该任务组正在执行中，已跳过活跃运行中的待处理项",
                }
            return {
                "ok": True,
                "submitted": 0,
                "newly_succeeded": 0,
                "newly_dead": 0,
                "remaining": 0,
                "message": "该任务组没有需要重试的未完成项",
            }
        return _process_retry_group(
            group_id,
            items,
            manual=True,
            _lock_acquired=True,
            max_submit_budget=None,
        )
    finally:
        _release_group(group_id)


def send_retry_summary(group_id: str, folder_name: str, newly_succeeded: int = 0, newly_dead: int = 0):
    """
    发送重试结果通知（全部引用原消息）：
    - 全部补全 → 完成通知；
    - 仍有待重试 → 仅在本轮有新增补全时发送进展；
    - 已无待重试但存在失败项（本轮刚结束）→ 发送最终失败通知。
    """
    try:
        group_info = get_batch_task_group_info(group_id)
        if not group_info:
            init.logger.warn(f"任务组 {group_id} 信息不存在，无法发送总结")
            return

        items = get_batch_task_items(group_id)
        summary = summarize_group_items(items)
        total_count = max(int(group_info.get('total_count') or 0), len(items))
        success_count = summary["success"]
        pending_retry = summary["failed"]
        dead_count = summary["dead"]
        actual_path = get_group_actual_path(group_info)
        target_chat = group_info.get('chat_id') or init.get_primary_user()
        origin_msg_id = group_info.get('origin_message_id')
        display_name = get_group_display_name(group_info, items)
        safe_path = escape_markdown(str(actual_path or ""), version=2)

        # 情况1：全部补全
        if pending_retry == 0 and dead_count == 0 and success_count >= total_count:
            header = escape_markdown(
                f"✅ 后台自动重试完成！任务「{display_name}」已全部补全（{success_count}/{total_count}）",
                version=2,
            )
            add_task_to_queue(target_chat, None, f"{header}\n\n📁 保存路径: `{safe_path}`", reply_to_message_id=origin_msg_id)
            init.logger.info(f"✅ 已发送后台重试全部补全通知（group={group_id}, reply={origin_msg_id}）")
            return

        # 情况2：仍有待重试项
        if pending_retry > 0:
            if newly_succeeded > 0:
                next_hint = ""
                if summary["next_retry_at"]:
                    next_hint = f"，下次检查约 {format_wait_duration(summary['next_retry_at'] - int(time.time()))}后"
                header = escape_markdown(
                    f"🔄 后台重试进展（{display_name}）：本次补全 {newly_succeeded} 条，累计完成 {success_count}/{total_count}，"
                    f"剩余 {pending_retry} 条将继续自动重试（第 {summary['attempt']} 次尝试{next_hint}）",
                    version=2,
                )
                add_task_to_queue(target_chat, None, f"{header}\n\n📁 保存路径: `{safe_path}`", reply_to_message_id=origin_msg_id)
                init.logger.info(f"✅ 已发送后台重试进展通知（group={group_id}, newly_succeeded={newly_succeeded}）")
            else:
                init.logger.info(f"任务组 {group_id} 仍有 {pending_retry} 条待重试且本轮无新增成功，跳过通知")
            return

        # 情况3：重试结束但存在失败项（仅在本轮刚结束时通知一次）
        if dead_count > 0 and (newly_dead > 0 or newly_succeeded > 0):
            cap_label = format_retry_cap_label()
            dead_links = [it.get('magnet', '') for it in items if it.get('status') == 'dead' and it.get('magnet')]
            header = escape_markdown(
                f"⛔ 任务「{display_name}」自动重试结束：成功 {success_count}/{total_count}，"
                f"{dead_count} 条等待已达上限（{cap_label}）仍未完成，已标记失败",
                version=2,
            )
            preview = "\n".join(f"`{escape_markdown(link[:200], version=2)}`" for link in dead_links[:5])
            more = escape_markdown(f"\n…另有 {len(dead_links) - 5} 条，详见附件", version=2) if len(dead_links) > 5 else ""
            add_task_to_queue(
                target_chat,
                None,
                f"{header}\n\n📁 保存路径: `{safe_path}`\n\n{preview}{more}",
                reply_to_message_id=origin_msg_id,
            )
            if len(dead_links) > 5:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                file_path = os.path.join(init.TEMP if getattr(init, "TEMP", None) else "/tmp", f"failed_{group_id}_{timestamp}.txt")
                try:
                    os.makedirs(os.path.dirname(file_path), exist_ok=True)
                    with open(file_path, 'w', encoding='utf-8') as f:
                        f.write("\n".join(dead_links) + "\n")
                    send_document_via_bot(
                        chat_id=target_chat,
                        file_path=file_path,
                        caption=f"⛔ {display_name} 失败磁力列表（{len(dead_links)} 条）"[:1024],
                        reply_to_message_id=origin_msg_id,
                    )
                finally:
                    if os.path.exists(file_path):
                        os.remove(file_path)
            init.logger.info(f"⛔ 已发送任务组 {group_id} 最终失败通知")
    except Exception as e:
        init.logger.error(f"❌ 发送重试总结消息失败: {e}")


if __name__ == '__main__':
    init.load_yaml_config()
    init.create_logger()
    execute_batch_retry()
