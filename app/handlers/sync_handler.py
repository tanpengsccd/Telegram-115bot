# -*- coding: utf-8 -*-

import asyncio
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple
from warnings import filterwarnings

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)
from telegram.warnings import PTBUserWarning

import init
from app.core import open_115_files as _open_115_files_mod
from app.core.open_115 import RateLimitAPIError
from app.handlers.download_helpers import STRM_TREE_LOCK_MANAGER
from app.utils.strm_path import (
    safe_path_component,
    safe_relative_path,
    write_strm_atomically,
)
from app.utils.tg_ui import BTN_DANGER, styled_button

filterwarnings(action="ignore", message=r".*CallbackQueryHandler", category=PTBUserWarning)


SELECT_MAIN_CATEGORY_SYNC, SELECT_SUB_CATEGORY_SYNC = range(30, 32)

_SYNC_BACKUP_DIR_NAME = ".tg115_sync_backups"
_SYNC_BACKUP_MANIFEST_NAME = "manifest.json"
_MANIFEST_LOCK = threading.Lock()


class _SyncTargetBusyError(RuntimeError):
    """目标同步目录或其父/子目录树正被另一任务占用。"""


class _SyncEmptyLocalNonEmptyError(ValueError):
    """远端返回空视频列表但本地目录非空，拒绝误清空。"""


class _SyncRollbackFailedError(RuntimeError):
    """原目录已移入备份区，但在失败后未能确认自动恢复成功，必须暴露确切备份路径与恢复状态。"""

    def __init__(self, message: str, *, backup_path: str, target_dir: str, restore_status: str = "rollback_failed"):
        super().__init__(message)
        self.backup_path = backup_path
        self.target_dir = target_dir
        self.restore_status = restore_status


def _raise_walk_error(err: OSError) -> None:
    """os.walk onerror 回调：遇到任何权限或 I/O 遍历错误立即抛出并中止同步。"""
    raise err


def _get_sync_dir_fetch_error_cls():
    return getattr(_open_115_files_mod, "SyncDirFetchError", RuntimeError)


def _dir_has_any_files(target_dir: Path) -> bool:
    """Return True if `target_dir` exists and contains at least one file (strm or non-strm)."""
    if not target_dir.exists() or not target_dir.is_dir():
        return False
    for _, _, filenames in os.walk(str(target_dir), onerror=_raise_walk_error):
        if filenames:
            return True
    return False


def _copy_non_strm_files(src_dir: Path, dst_dir: Path) -> int:
    """Preserve all pre-existing non-.strm regular files from `src_dir` into `dst_dir`; fail closed on walk/IO errors."""
    if not src_dir.exists() or not src_dir.is_dir():
        return 0
    src_resolved = src_dir.resolve()
    dst_resolved = dst_dir.resolve()
    preserved = 0
    for root, _, filenames in os.walk(str(src_resolved), onerror=_raise_walk_error):
        root_path = Path(root)
        rel_dir = root_path.relative_to(src_resolved)
        for fname in filenames:
            if fname.lower().endswith(".strm"):
                continue
            src_file = root_path / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue
            dst_file = (dst_resolved / rel_dir / fname).resolve()
            if not dst_file.is_relative_to(dst_resolved):
                raise ValueError(f"非 .strm 文件保留路径越界: {src_file}")
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src_file), str(dst_file))
            preserved += 1
    return preserved


def _get_backup_area(strm_root_resolved: Path) -> Path:
    backup_root = (strm_root_resolved / _SYNC_BACKUP_DIR_NAME).resolve()
    if not backup_root.is_relative_to(strm_root_resolved):
        raise ValueError("备份目录越界")
    backup_root.mkdir(parents=True, exist_ok=True)
    return backup_root


def _load_backup_manifest_locked(manifest_path: Path) -> Tuple[Dict[str, List[Dict[str, object]]], bool]:
    """Return `(backups_dict, is_valid)`. Corrupt/unreadable manifest returns `({}, False)` so pruning aborts fail-closed."""
    if not manifest_path.exists():
        return {}, True
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("manifest root is not dict")
        backups = raw.get("backups")
        if not isinstance(backups, dict):
            raise ValueError("manifest backups field is not dict")
        cleaned: Dict[str, List[Dict[str, object]]] = {}
        for k, v in backups.items():
            if not isinstance(k, str) or not isinstance(v, list):
                raise ValueError(f"invalid manifest entry for key={k!r}")
            cleaned[k] = [item for item in v if isinstance(item, dict)]
        return cleaned, True
    except Exception as e:
        init.logger.warn(f"读取同步备份清单失败，已中止旧备份清理（保留现场，绝不盲删未知目录）: {e}")
        return {}, False


def _save_backup_manifest_locked(manifest_path: Path, backups: Dict[str, List[Dict[str, object]]]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"version": 1, "backups": backups}, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(manifest_path.parent), prefix=".manifest_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(manifest_path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _record_sync_backup(
    strm_root_resolved: Path,
    sync_path: Path,
    backup_dir: Path,
    *,
    pending_manual_recovery: bool = True,
) -> None:
    """
    Record a newly created backup directory into `manifest.json` with `st_dev`/`st_ino`.
    R5 R3-P1-01: Defaults to `pending_manual_recovery=True` (protected at registration time!)
    and is ONLY cleared to `False` AFTER the staging directory successfully replaces `sync_path`.
    """
    backup_root = _get_backup_area(strm_root_resolved)
    manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
    key = str(sync_path.resolve())
    st = os.lstat(str(backup_dir))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"备份目录身份非法（非真实目录或为符号链接）: {backup_dir}")
    entry = {
        "backup_name": backup_dir.name,
        "target_dir": key,
        "backup_path": str(backup_dir),
        "st_dev": int(st.st_dev),
        "st_ino": int(st.st_ino),
        "created_at": time.time(),
        "pending_manual_recovery": bool(pending_manual_recovery),
    }
    with _MANIFEST_LOCK:
        backups, valid = _load_backup_manifest_locked(manifest_path)
        if not valid:
            raise RuntimeError(f"同步备份清单损坏，无法安全登记新备份 ({manifest_path})")
        items = list(backups.get(key) or [])
        items.append(entry)
        backups[key] = items
        _save_backup_manifest_locked(manifest_path, backups)


def _clear_sync_backup_protection(
    strm_root_resolved: Path,
    sync_path: Path,
    backup_dir: Path,
) -> bool:
    """Clear `pending_manual_recovery` to False ONLY AFTER `stage_dir -> sync_path` swap succeeded."""
    try:
        backup_root = _get_backup_area(strm_root_resolved)
        manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
        key = str(sync_path.resolve())
        with _MANIFEST_LOCK:
            backups, valid = _load_backup_manifest_locked(manifest_path)
            if not valid or key not in backups:
                return False
            updated = False
            for item in backups[key]:
                if (
                    str(item.get("backup_name") or "") == backup_dir.name
                    or str(item.get("backup_path") or "") == str(backup_dir)
                ):
                    item["pending_manual_recovery"] = False
                    item.pop("recovery_reason", None)
                    updated = True
            if updated:
                _save_backup_manifest_locked(manifest_path, backups)
            return updated
    except Exception as clr_err:
        if init.logger:
            init.logger.warn(f"同步成功后解除备份保护标记失败（已保守维持受保护态防误删）({backup_dir}): {clr_err}")
        return False


def _mark_sync_backup_protected(
    strm_root_resolved: Path,
    sync_path: Path,
    backup_dir: Path,
    *,
    reason: str = "",
) -> bool:
    """
    Mark an unrecovered backup entry with `pending_manual_recovery=True` so future rotations NEVER prune it.
    Updates existing manifest records even if `backup_dir` is temporarily inaccessible (does not require re-lstat!).
    """
    try:
        backup_root = _get_backup_area(strm_root_resolved)
        manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
        key = str(sync_path.resolve())
        with _MANIFEST_LOCK:
            backups, valid = _load_backup_manifest_locked(manifest_path)
            if not valid:
                return False
            items = list(backups.get(key) or [])
            updated = False
            for item in items:
                if (
                    str(item.get("backup_name") or "") == backup_dir.name
                    or str(item.get("backup_path") or "") == str(backup_dir)
                ):
                    item["pending_manual_recovery"] = True
                    item["recovery_reason"] = str(reason or "unrecovered_sync_rollback")
                    updated = True
            if not updated:
                st = os.lstat(str(backup_dir))
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    return False
                items.append({
                    "backup_name": backup_dir.name,
                    "target_dir": key,
                    "backup_path": str(backup_dir),
                    "st_dev": int(st.st_dev),
                    "st_ino": int(st.st_ino),
                    "created_at": time.time(),
                    "pending_manual_recovery": True,
                    "recovery_reason": str(reason or "unrecovered_sync_rollback"),
                })
            backups[key] = items
            _save_backup_manifest_locked(manifest_path, backups)
        return True
    except Exception as mark_err:
        if init.logger:
            init.logger.warn(f"为未恢复同步备份写入保护标记失败 ({backup_dir}): {mark_err}")
        return False


def _unrecord_sync_backup(strm_root_resolved: Path, sync_path: Path, backup_dir: Path) -> None:
    backup_root = _get_backup_area(strm_root_resolved)
    manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
    key = str(sync_path.resolve())
    target_str = str(backup_dir)
    with _MANIFEST_LOCK:
        backups, valid = _load_backup_manifest_locked(manifest_path)
        if not valid or key not in backups:
            return
        backups[key] = [
            item for item in backups[key]
            if str(item.get("backup_path") or "") != target_str
            and str(item.get("backup_name") or "") != backup_dir.name
        ]
        _save_backup_manifest_locked(manifest_path, backups)


def _prune_recorded_sync_backups(
    strm_root_resolved: Path,
    sync_path: Path,
    *,
    keep_backup: Optional[Path] = None,
) -> None:
    """
    Strictly prune ONLY backup directories explicitly created by this program and recorded in
    `.tg115_sync_backups/manifest.json`.
    - Inspects raw path via `os.lstat()` BEFORE any symlink resolution (rejects all symlinks);
    - Verifies `backup_name`, `target_dir`, exact parent dir (`backup_root`), `st_dev`, and `st_ino`
      ALL match the manifest entry before invoking `shutil.rmtree`;
    - Any mismatch or corrupt manifest skips deletion and preserves the directory with a warning.
    """
    backup_root = _get_backup_area(strm_root_resolved)
    manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
    key = str(sync_path.resolve())

    keep_identity: Optional[Tuple[int, int]] = None
    keep_name: Optional[str] = None
    if keep_backup is not None:
        keep_name = keep_backup.name
        try:
            kst = os.lstat(str(keep_backup))
            if not stat.S_ISLNK(kst.st_mode) and stat.S_ISDIR(kst.st_mode):
                keep_identity = (int(kst.st_dev), int(kst.st_ino))
        except OSError:
            pass

    with _MANIFEST_LOCK:
        backups, valid = _load_backup_manifest_locked(manifest_path)
        if not valid:
            return
        items = list(backups.get(key) or [])
        if not items:
            return

        retained: List[Dict[str, object]] = []
        for item in items:
            if item.get("pending_manual_recovery") is True:
                init.logger.warn(
                    f"保留待人工恢复的受保护同步备份，跳过轮换清理: {item.get('backup_path')!r}"
                )
                retained.append(item)
                continue
            raw_path = str(item.get("backup_path") or "").strip()
            rec_name = str(item.get("backup_name") or "").strip()
            rec_target = str(item.get("target_dir") or "").strip()
            rec_dev = item.get("st_dev")
            rec_ino = item.get("st_ino")

            # Strict schema & identity completeness check
            if (
                not raw_path
                or not rec_name
                or "/" in rec_name
                or "\\" in rec_name
                or rec_name in (".", "..")
                or rec_target != key
                or isinstance(rec_dev, bool)
                or not isinstance(rec_dev, int)
                or isinstance(rec_ino, bool)
                or not isinstance(rec_ino, int)
            ):
                init.logger.warn(f"跳过清理身份不完整或归属不匹配的备份清单项（保留现场）: {item!r}")
                retained.append(item)
                continue

            # Structural parent check WITHOUT calling .resolve() (never follow symlinks!)
            expected_path = backup_root / rec_name
            if os.path.normpath(raw_path) != os.path.normpath(str(expected_path)):
                init.logger.warn(
                    f"跳过清理路径与清单名/备份区不一致的备份项（raw={raw_path!r}, expected={expected_path}）"
                )
                retained.append(item)
                continue

            # Reject symlinks & verify real directory inode identity via lstat() BEFORE any deletion!
            try:
                st = os.lstat(str(expected_path))
            except FileNotFoundError:
                continue
            except OSError as st_err:
                init.logger.warn(f"读取历史同步备份 lstat 失败，跳过清理 ({expected_path}): {st_err}")
                retained.append(item)
                continue

            if stat.S_ISLNK(st.st_mode):
                init.logger.warn(
                    f"防误删拦截：备份清单路径为符号链接，已拒绝删除并保留现场 ({expected_path})"
                )
                retained.append(item)
                continue

            if not stat.S_ISDIR(st.st_mode):
                init.logger.warn(
                    f"防误删拦截：备份清单路径不是真实目录，已拒绝删除 ({expected_path})"
                )
                retained.append(item)
                continue

            cur_identity = (int(st.st_dev), int(st.st_ino))
            if cur_identity != (rec_dev, rec_ino):
                init.logger.warn(
                    f"防误删拦截：备份目录设备/inode 身份发生变化（期望 {(rec_dev, rec_ino)}，实际 {cur_identity}），"
                    f"已拒绝删除并保留现场 ({expected_path})"
                )
                retained.append(item)
                continue

            if (keep_name is not None and rec_name == keep_name) or (
                keep_identity is not None and cur_identity == keep_identity
            ):
                retained.append(item)
                continue

            try:
                shutil.rmtree(str(expected_path))
            except Exception as rm_err:
                init.logger.warn(f"清理历史同步备份失败 ({expected_path}): {rm_err}")
                retained.append(item)

        backups[key] = retained
        try:
            _save_backup_manifest_locked(manifest_path, backups)
        except Exception as e:
            init.logger.warn(f"更新同步备份清单失败: {e}")


def _normalize_configured_path(raw: object) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text != "/":
        text = text.rstrip("/")
    return text


def _get_allowed_sync_paths() -> Set[str]:
    allowed: Set[str] = set()
    for cat in (init.bot_config or {}).get("category_folder") or []:
        if not isinstance(cat, dict):
            continue
        for pm in cat.get("path_map") or []:
            if not isinstance(pm, dict):
                continue
            norm = _normalize_configured_path(pm.get("path"))
            if norm and norm != "/":
                allowed.add(norm)
    return allowed


def _build_sync_main_keyboard() -> InlineKeyboardMarkup:
    categories = (init.bot_config or {}).get("category_folder") or []
    keyboard = [
        [styled_button(f"📁 {category['display_name']}", callback_data=f"sync:cat:{idx}")]
        for idx, category in enumerate(categories)
    ]
    keyboard.append([styled_button("退出", style=BTN_DANGER, callback_data="sync:quit")])
    return InlineKeyboardMarkup(keyboard)


def _build_sync_sub_keyboard(cat_idx: int, sub_categories: list) -> InlineKeyboardMarkup:
    keyboard = [
        [styled_button(f"📁 {category['name']}", callback_data=f"sync:sub:{cat_idx}:{sub_idx}")]
        for sub_idx, category in enumerate(sub_categories)
    ]
    keyboard.append([
        styled_button("返回", callback_data="sync:return"),
        styled_button("退出", style=BTN_DANGER, callback_data="sync:quit"),
    ])
    return InlineKeyboardMarkup(keyboard)


def _resolve_safe_sync_target(selected_path: str, strm_root: Path, mount_root: Path):
    """Validate selected_path against whitelist and strm_root confinement."""
    norm_selected = _normalize_configured_path(selected_path)
    allowed_paths = _get_allowed_sync_paths()
    if not norm_selected or norm_selected not in allowed_paths:
        raise ValueError(f"目标同步目录不在允许配置白名单内: {selected_path}")

    rel_str = norm_selected.lstrip("/")
    rel_selected = Path(rel_str)
    if not rel_str or rel_selected.is_absolute() or ".." in rel_selected.parts:
        raise ValueError(f"非法的同步目录路径: {selected_path}")

    strm_root_resolved = strm_root.resolve()
    mount_root_resolved = mount_root.resolve()
    sync_path = (strm_root_resolved / rel_selected).resolve()
    if not sync_path.is_relative_to(strm_root_resolved) or sync_path == strm_root_resolved:
        raise ValueError(f"目标路径越界或指向 strm_root 根目录: {sync_path}")
    backup_area = (strm_root_resolved / _SYNC_BACKUP_DIR_NAME).resolve()
    if sync_path == backup_area or sync_path.is_relative_to(backup_area):
        raise ValueError(f"目标路径不得指向内部同步备份区: {sync_path}")

    return norm_selected, rel_selected, strm_root_resolved, mount_root_resolved, sync_path


def _stage_and_swap_strm_files(
    strm_root_resolved: Path,
    mount_root_resolved: Path,
    sync_path: Path,
    rel_selected: Path,
    video_files: List[str],
    *,
    allow_empty_overwrite: bool = False,
    _lock_already_held: bool = False,
) -> int:
    """
    Write all .strm files into a sibling staging directory while preserving all existing non-.strm
    files, refusing any invalid/escaping/empty/conflicting entry, refusing empty-list wipe of a
    non-empty local directory, serializing overlapping directory trees inside the executing worker
    thread, auto-restoring from manifest-tracked backup on swap failure, and never deleting any
    directory by filename prefix.
    """
    if video_files is None or not isinstance(video_files, (list, tuple)):
        raise ValueError("远端文件列表无效（非列表），已中止同步且未修改本地目录")

    lock_token: Optional[str] = None
    if not _lock_already_held:
        lock_token = STRM_TREE_LOCK_MANAGER.acquire(sync_path, blocking=True)

    try:
        local_non_empty = _dir_has_any_files(sync_path)
        if len(video_files) == 0 and local_non_empty and not allow_empty_overwrite:
            raise _SyncEmptyLocalNonEmptyError(
                f"远端返回空视频列表，但本地同步目录（{sync_path}）当前非空；"
                "为防止接口异常误清空，已拒绝覆盖并中止同步"
            )

        sync_path.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(dir=str(sync_path.parent), prefix=f".{sync_path.name}_stage_"))
        stage_dir_resolved = stage_dir.resolve()
        if not stage_dir_resolved.is_relative_to(strm_root_resolved):
            shutil.rmtree(str(stage_dir), ignore_errors=True)
            raise ValueError("临时同步目录越界")

        created_count = 0
        backup_dir: Optional[Path] = None
        seen_strm_targets: Dict[Path, str] = {}
        try:
            for raw_file in video_files:
                if not isinstance(raw_file, str):
                    raise ValueError(f"远端文件清单包含非法非字符串条目: {raw_file!r}，已中止同步且未修改本地目录")
                rel_file_str = raw_file.strip().replace("\\", "/").lstrip("/")
                if not rel_file_str:
                    raise ValueError(f"远端文件清单包含空路径条目: {raw_file!r}，已中止同步且未修改本地目录")
                rel_file = Path(rel_file_str)
                if rel_file.is_absolute() or ".." in rel_file.parts or not rel_file.name:
                    raise ValueError(f"远端文件清单包含非法或路径穿越条目: {raw_file!r}，已中止同步且未修改本地目录")

                safe_rel_parent = safe_relative_path(rel_file.parent)
                target_parent = (stage_dir_resolved / safe_rel_parent).resolve()
                if not target_parent.is_relative_to(stage_dir_resolved):
                    raise ValueError(f"远端文件清单包含越界子目录: {raw_file!r}，已中止同步且未修改本地目录")

                stem = Path(rel_file.name).stem
                if not stem or stem in (".", ".."):
                    raise ValueError(f"远端文件清单包含无效文件名: {raw_file!r}，已中止同步且未修改本地目录")
                strm_name = safe_path_component(stem, suffix=".strm")
                strm_file = (target_parent / strm_name).resolve()
                if not strm_file.is_relative_to(stage_dir_resolved):
                    raise ValueError(f"目标 .strm 路径越界: {raw_file!r}，已中止同步且未修改本地目录")

                final_strm_file = (sync_path / safe_rel_parent / strm_name).resolve()
                if not final_strm_file.is_relative_to(sync_path) or not final_strm_file.is_relative_to(strm_root_resolved):
                    raise ValueError(f"最终 .strm 路径越界: {raw_file!r}，已中止同步且未修改本地目录")

                video_path = (mount_root_resolved / rel_selected / rel_file).resolve()
                if not video_path.is_relative_to(mount_root_resolved):
                    raise ValueError(f"mount_root 路径越界: {raw_file!r}，已中止同步且未修改本地目录")

                if strm_file in seen_strm_targets or strm_file.exists():
                    prev_src = seen_strm_targets.get(strm_file, "<existing>")
                    raise ValueError(
                        f"检测到目标 .strm 文件名冲突 ({strm_name}，来源 {prev_src!r} 与 {raw_file!r})，"
                        "已中止同步且未修改本地目录"
                    )

                write_strm_atomically(strm_file, str(video_path))
                seen_strm_targets[strm_file] = raw_file
                created_count += 1
                init.logger.info(f"成功创建 strm 文件: {final_strm_file}")

            if len(video_files) > 0 and created_count == 0 and local_non_empty and not allow_empty_overwrite:
                raise ValueError("远端返回的条目均无效，有效 .strm 数为 0，拒绝覆盖非空本地目录")

            # Preserve all pre-existing non-.strm files (e.g. .nfo, posters, subtitles) inside sync_path!
            # Any os.walk / permission / IO error propagates immediately and aborts swap.
            if sync_path.exists():
                preserved = _copy_non_strm_files(sync_path, stage_dir_resolved)
                if preserved > 0:
                    init.logger.info(f"已无损保留目标目录中 {preserved} 个原有非 .strm 文件")

            # Unified transactional rollback covering:
            # 0) pre-check backup manifest health BEFORE moving sync_path (fail fast if manifest corrupt!)
            # 1) moving existing sync_path -> backup_dir
            # 2) recording backup_dir (with st_dev/st_ino AND `pending_manual_recovery=True` by default!)
            # 3) moving stage_dir -> sync_path
            # 4) ONLY AFTER step 3 succeeds, clearing `pending_manual_recovery` to `False`!
            # Thus even if step 3 fails AND backup is temporarily inaccessible OR secondary mark write fails,
            # the backup is ALREADY protected in manifest.json and will NEVER be pruned by future rotations (R5 R3-P1-01)!
            moved_orig = False
            recorded_in_manifest = False
            restored_orig = False
            try:
                if sync_path.exists():
                    backup_root = _get_backup_area(strm_root_resolved)
                    manifest_path = backup_root / _SYNC_BACKUP_MANIFEST_NAME
                    with _MANIFEST_LOCK:
                        _, manifest_valid = _load_backup_manifest_locked(manifest_path)
                        if not manifest_valid:
                            raise RuntimeError(f"同步备份清单损坏，已中止替换且未移动原目录 ({manifest_path})")

                    path_digest = hashlib.sha256(str(sync_path.resolve()).encode("utf-8")).hexdigest()[:10]
                    backup_dir = backup_root / f"bak_{path_digest}_{uuid.uuid4().hex[:12]}"
                    if backup_dir.parent != backup_root:
                        raise ValueError("同步备份目标越界")
                    os.rename(str(sync_path), str(backup_dir))
                    moved_orig = True
                    _record_sync_backup(
                        strm_root_resolved, sync_path, backup_dir, pending_manual_recovery=True
                    )
                    recorded_in_manifest = True

                os.rename(str(stage_dir), str(sync_path))
            except Exception as swap_err:
                if moved_orig:
                    restore_status = "rollback_skipped"
                    rb_detail = ""
                    if backup_dir is not None and backup_dir.exists():
                        if not sync_path.exists():
                            try:
                                os.rename(str(backup_dir), str(sync_path))
                                restored_orig = True
                                restore_status = "restored"
                                if recorded_in_manifest:
                                    try:
                                        _unrecord_sync_backup(strm_root_resolved, sync_path, backup_dir)
                                    except Exception as unrec_err:
                                        init.logger.warn(f"回滚后清理备份清单项失败（原目录已恢复）: {unrec_err}")
                                init.logger.warn(f"同步目录替换/清单登记失败（{swap_err}），已从备份自动恢复原目录: {sync_path}")
                            except Exception as rb_err:
                                restore_status = "rollback_rename_failed"
                                rb_detail = str(rb_err)
                        else:
                            # 目标路径已并发重现：绝不覆盖新目标目录，但必须标记为未恢复并暴露备份位置！
                            restore_status = "target_reappeared"
                            rb_detail = f"目标目录 {sync_path} 在回滚前已重新出现，已跳过覆盖以保护并发数据"
                    else:
                        restore_status = "backup_unavailable"
                        rb_detail = f"备份目录暂不可访问（{backup_dir}）"

                    if not restored_orig:
                        if backup_dir is not None:
                            # Even if this secondary update fails (or backup_dir is inaccessible),
                            # any already-recorded manifest entry ALREADY has `pending_manual_recovery=True`!
                            _mark_sync_backup_protected(
                                strm_root_resolved,
                                sync_path,
                                backup_dir,
                                reason=f"{restore_status}: {swap_err}",
                            )
                        init.logger.error(
                            f"同步目录替换失败且原目录未能自动恢复 "
                            f"(status={restore_status}, backup_path={backup_dir}, target_dir={sync_path}): "
                            f"{swap_err} | {rb_detail}"
                        )
                        raise _SyncRollbackFailedError(
                            f"替换失败（{swap_err}）且原目录未完成自动恢复（状态：{restore_status}"
                            f"{'，' + rb_detail if rb_detail else ''}）；"
                            f"原目录备份位置：{backup_dir}（目标路径：{sync_path}），请核查并手动处理",
                            backup_path=str(backup_dir or ""),
                            target_dir=str(sync_path),
                            restore_status=restore_status,
                        ) from swap_err
                raise

            # Swap succeeded! ONLY NOW clear `pending_manual_recovery` on this completed backup and prune older unprotected backups.
            if backup_dir is not None and backup_dir.exists():
                if recorded_in_manifest:
                    _clear_sync_backup_protection(strm_root_resolved, sync_path, backup_dir)
                _prune_recorded_sync_backups(strm_root_resolved, sync_path, keep_backup=backup_dir)
                init.logger.info(f"同步完成，已保留最新可回滚备份目录: {backup_dir}")

            return created_count
        finally:
            if stage_dir.exists():
                shutil.rmtree(str(stage_dir), ignore_errors=True)
    finally:
        if lock_token is not None:
            STRM_TREE_LOCK_MANAGER.release(lock_token)


def _execute_sync_in_worker(
    norm_selected: str,
    rel_selected: Path,
    strm_root_resolved: Path,
    mount_root_resolved: Path,
    sync_path: Path,
) -> int:
    """
    Acquire and release the shared directory-tree mutex strictly inside the worker thread
    performing remote fetch + disk swap, so coroutine cancellation can never release a lock
    still in use by an active I/O thread.
    """
    lock_token = STRM_TREE_LOCK_MANAGER.acquire(sync_path, blocking=False)
    if lock_token is None:
        raise _SyncTargetBusyError(norm_selected)

    try:
        video_files = init.openapi_115.get_sync_dir(norm_selected, 4)
        if video_files is None or not isinstance(video_files, (list, tuple)):
            raise _get_sync_dir_fetch_error_cls()("远端返回无效文件列表")
        video_list = list(video_files)
        return _stage_and_swap_strm_files(
            strm_root_resolved,
            mount_root_resolved,
            sync_path,
            rel_selected,
            video_list,
            _lock_already_held=True,
        )
    finally:
        STRM_TREE_LOCK_MANAGER.release(lock_token)


async def sync_strm_files(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user or not update.effective_chat:
        return ConversationHandler.END
    usr_id = update.message.from_user.id
    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        return ConversationHandler.END

    reply_markup = _build_sync_main_keyboard()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="❓请选择要同步的分类：",
        reply_markup=reply_markup,
    )
    return SELECT_MAIN_CATEGORY_SYNC


async def select_main_category_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "sync:quit":
        return await quit_conversation(update, context)
    if data == "sync:return":
        reply_markup = _build_sync_main_keyboard()
        try:
            await query.edit_message_text("❓请选择要同步的分类：", reply_markup=reply_markup)
        except Exception:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="❓请选择要同步的分类：",
                reply_markup=reply_markup,
            )
        return SELECT_MAIN_CATEGORY_SYNC

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "sync" or parts[1] != "cat" or not parts[2].isdigit():
        await query.edit_message_text("❌ 分类按钮已失效，请重新发送 /sync。")
        return ConversationHandler.END

    cat_idx = int(parts[2])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /sync。")
        return ConversationHandler.END

    category = categories[cat_idx]
    context.user_data["selected_main_category"] = category.get("name", "")
    sub_categories = category.get("path_map") or []
    if not sub_categories:
        await query.edit_message_text("❌ 该分类下未配置目录。")
        return ConversationHandler.END

    reply_markup = _build_sync_sub_keyboard(cat_idx, sub_categories)
    await query.edit_message_text("❓请选择要同步的目录：", reply_markup=reply_markup)
    return SELECT_SUB_CATEGORY_SYNC


async def select_sub_category_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return ConversationHandler.END

    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        await query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    await query.answer()
    data = query.data or ""
    if data == "sync:quit":
        return await quit_conversation(update, context)
    if data == "sync:return":
        return await select_main_category_sync(update, context)

    parts = data.split(":")
    if (
        len(parts) != 4
        or parts[0] != "sync"
        or parts[1] != "sub"
        or not parts[2].isdigit()
        or not parts[3].isdigit()
    ):
        await query.edit_message_text("❌ 目录按钮已失效，请重新发送 /sync。")
        return ConversationHandler.END

    cat_idx, sub_idx = int(parts[2]), int(parts[3])
    categories = (init.bot_config or {}).get("category_folder") or []
    if not (0 <= cat_idx < len(categories)):
        await query.edit_message_text("❌ 分类配置已变更，请重新发送 /sync。")
        return ConversationHandler.END
    sub_categories = categories[cat_idx].get("path_map") or []
    if not (0 <= sub_idx < len(sub_categories)):
        await query.edit_message_text("❌ 子目录配置已变更，请重新发送 /sync。")
        return ConversationHandler.END

    selected_path = str(sub_categories[sub_idx].get("path") or "").strip()

    if init.openapi_115 is None:
        await query.edit_message_text("❌ 115 客户端尚未初始化，请先完成 /auth 授权。")
        return ConversationHandler.END

    cfg = init.bot_config or {}
    mount_root_raw = str(cfg.get("mount_root") or "").strip()
    strm_root_raw = str(cfg.get("strm_root") or "").strip()
    if not mount_root_raw or not strm_root_raw:
        await query.edit_message_text("❌ 未配置 mount_root 或 strm_root，无法同步 strm 文件。")
        return ConversationHandler.END

    try:
        norm_selected, rel_selected, strm_root_resolved, mount_root_resolved, sync_path = _resolve_safe_sync_target(
            selected_path,
            Path(strm_root_raw),
            Path(mount_root_raw),
        )
    except ValueError as ve:
        init.logger.warn(f"拒绝不安全的 /sync 路径请求: {ve}")
        await query.edit_message_text(f"❌ {ve}")
        return ConversationHandler.END

    init.logger.debug(f"selected_path: {norm_selected}")
    if STRM_TREE_LOCK_MANAGER.has_conflict(sync_path):
        init.logger.warn(f"目录 [{norm_selected}] 或其父/子目录树已有进行中的同步或写入任务，拒绝并发重复触发")
        await query.edit_message_text(
            text=f"⏳ [{norm_selected}] 正在同步或写入中，请勿重复点击（本地 strm 未受影响）。"
        )
        return ConversationHandler.END

    sync_fetch_err_cls = _get_sync_dir_fetch_error_cls()
    try:
        await query.edit_message_text(text=f"🔄 [{norm_selected}] 正在从 115 获取文件列表，请稍后...")
        created_count = await asyncio.to_thread(
            _execute_sync_in_worker,
            norm_selected,
            rel_selected,
            strm_root_resolved,
            mount_root_resolved,
            sync_path,
        )
        await query.edit_message_text(text=f"✅ [{norm_selected}] strm文件同步完成（共 {created_count} 个）！")
        return ConversationHandler.END
    except _SyncTargetBusyError:
        init.logger.warn(f"目录 [{norm_selected}] 或其父/子目录树已有进行中的同步或写入任务，拒绝并发重复触发")
        await query.edit_message_text(
            text=f"⏳ [{norm_selected}] 正在同步或写入中，请勿重复点击（本地 strm 未受影响）。"
        )
        return ConversationHandler.END
    except _SyncEmptyLocalNonEmptyError as e:
        init.logger.warn(f"远端目录 [{norm_selected}] 返回空列表，但本地同步目录 ({sync_path}) 非空，已拒绝清空: {e}")
        await query.edit_message_text(
            text=(
                f"⚠️ 远端目录 [{norm_selected}] 返回空视频列表，但本地目录当前非空；"
                "为防止异常误清空，已中止同步（本地文件未受任何影响）。"
            )
        )
        return ConversationHandler.END
    except RateLimitAPIError as e:
        init.logger.warn(f"同步 strm 触发 115 访问上限: {e}")
        await query.edit_message_text(text=f"⚠️ 同步触发 115 访问上限（本地 strm 未受影响）：{e}")
        return ConversationHandler.END
    except sync_fetch_err_cls as e:
        init.logger.error(f"获取 [{norm_selected}] 同步清单失败（已中止，本地目录未受影响）: {e}")
        await query.edit_message_text(
            text=f"❌ 获取 [{norm_selected}] 文件列表失败（本地 strm 未受影响）：{e}"
        )
        return ConversationHandler.END
    except _SyncRollbackFailedError as e:
        init.logger.error(
            f"同步 strm 目录失败且原目录未恢复（status={e.restore_status}, 备份位置 {e.backup_path}）: {e}",
            exc_info=True,
        )
        await query.edit_message_text(
            text=(
                f"⚠️ 同步 strm 失败且原目录未能自动恢复（状态：{e.restore_status}）！\n"
                f"原目录完整保留在备份路径：{e.backup_path}\n"
                f"目标目录路径：{e.target_dir}\n"
                f"已标记为受保护备份（不会被自动轮换清理），请核查后手动处理。"
            )
        )
        return ConversationHandler.END
    except Exception as e:
        init.logger.error(f"同步 strm 文件失败: {e}", exc_info=True)
        await query.edit_message_text(text=f"❌ 同步strm文件失败（本地 strm 未受影响）：{str(e)}！")
        return ConversationHandler.END


async def quit_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        if update.callback_query:
            await update.callback_query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END

    if update.callback_query:
        await update.callback_query.edit_message_text(text="🚪用户退出本次会话")
    else:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="🚪用户退出本次会话")
    return ConversationHandler.END


def register_sync_handlers(application):
    sync_handler = ConversationHandler(
        entry_points=[CommandHandler("sync", sync_strm_files)],
        states={
            SELECT_MAIN_CATEGORY_SYNC: [
                CallbackQueryHandler(select_main_category_sync, pattern=r"^sync:(cat:\d+|return|quit)$")
            ],
            SELECT_SUB_CATEGORY_SYNC: [
                CallbackQueryHandler(select_sub_category_sync, pattern=r"^sync:(sub:\d+:\d+|return|quit)$")
            ],
        },
        fallbacks=[CommandHandler("q", quit_conversation)],
        per_chat=True,
    )
    application.add_handler(sync_handler)
    init.logger.info("✅ Sync处理器已注册")
