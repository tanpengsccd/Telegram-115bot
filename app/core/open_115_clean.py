# -*- coding: utf-8 -*-
"""115 OpenAPI clean-policy parsing, anti-misdelete guardrails, and junk file cleanup mixin."""

import re
import time
from typing import Iterable, List, Optional, Set, Tuple

import init
from app.core.open_115_files import (
    OpenAPI115FilesMixin,
    validate_nonneg_resource_id,
    validate_positive_resource_id,
)


class OpenAPI115CleanMixin:
    """115 OpenAPI 下载目录垃圾文件清理（含根目录、自身 CID 严格匹配、新增文件 ID 归属、账号快照绑定与严格分页防误删护栏）Mixin。"""

    def _lock_clean_account_scope(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Tuple[bool, str, int, bool]:
        """
        锁定本次清理流程绑定的账号指纹与凭据版本，返回 (valid_now, bound_fp, bound_ver, enforce_zero_ver)：
        - 若调用方显式传入 expected_account_fp 或 expected_token_version > 0，则立即校验当前账号与版本是否匹配；
        - 若调用方未显式传入，则锁定清理入口快照 (start_ver, start_fp)，防止清理分页期间切号到 B 后继续删 B 的文件！
        """
        if isinstance(expected_token_version, bool):
            return False, "", 0, False
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        start_ver, start_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        exp_fp = str(expected_account_fp or "").strip()
        exp_ver = int(expected_token_version) if (isinstance(expected_token_version, int) and expected_token_version > 0) else 0
        has_explicit = bool(exp_fp or exp_ver > 0)

        bound_fp = exp_fp or start_fp
        bound_ver = exp_ver if exp_ver > 0 else start_ver
        enforce_zero = not has_explicit

        ok_now = self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero)
        return ok_now, bound_fp, bound_ver, enforce_zero

    def _clean_scope_unchanged(
        self,
        bound_fp: str,
        bound_ver: int,
        *,
        enforce_zero_version: bool = False,
    ) -> bool:
        checker = getattr(self, "_assert_account_scope_unchanged", None)
        if callable(checker):
            ok_s, _ = checker(
                expected_account_fp=bound_fp,
                expected_token_version=bound_ver,
                enforce_zero_version=enforce_zero_version,
            )
            return ok_s
        return True

    def _call_batch_delete_bound(
        self,
        fid_list: List[str],
        *,
        batch_size: Optional[int] = None,
        bound_fp: str = "",
        bound_ver: int = 0,
        enforce_zero_version: bool = False,
    ):
        """在真正执行批量删除前最后一次核验账号范围，并将账号与版本绑定传递到底层 _batch_delete_files/delet_file。"""
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero_version):
            if getattr(init, "logger", None):
                init.logger.warn("防跨账号误删护栏触发：清理删除发包前检测到账号切换或凭据版本变更，立即中止删除")
            return None
        is_default_batch = (
            "_batch_delete_files" not in getattr(self, "__dict__", {})
            and getattr(type(self), "_batch_delete_files", None) is OpenAPI115FilesMixin._batch_delete_files
        )
        if is_default_batch:
            kwargs = {
                "expected_account_fp": bound_fp,
                "expected_token_version": bound_ver if (isinstance(bound_ver, int) and bound_ver > 0) else 0,
            }
            if batch_size is not None:
                kwargs["batch_size"] = batch_size
            return self._batch_delete_files(fid_list, **kwargs)
        if batch_size is not None:
            return self._batch_delete_files(fid_list, batch_size=batch_size)
        return self._batch_delete_files(fid_list)

    @staticmethod
    def _is_clean_policy_enabled(clean_policy) -> bool:
        """
        严格白名单校验 clean_policy.switch：
        - 仅接受真实布尔 True/False 或明确字面值 "on"/"off"/"true"/"false"（不区分大小写）；
        - 任意未知字符串（如 "yes"/"1"/"invalid"）、数字或其他非法类型一律默认关闭 False。
        """
        if not isinstance(clean_policy, dict):
            return False
        switch_val = clean_policy.get("switch", "off")
        if isinstance(switch_val, bool):
            return switch_val
        if isinstance(switch_val, str):
            norm = switch_val.strip().lower()
            if norm in ("on", "true"):
                return True
            if norm in ("off", "false"):
                return False
        return False

    @staticmethod
    def _is_root_or_unsafe_clean_path(path) -> bool:
        raw = str(path or "").strip()
        if not raw:
            return True
        normalized = re.sub(r"/+", "/", raw.replace("\\", "/")).rstrip("/")
        return normalized == ""

    @staticmethod
    def _is_root_cid(cid) -> bool:
        """任何非正整数资源 ID（包括 None、空串、0、'0'、bool、容器等）均视为不安全/根 CID 并拒绝清理。"""
        return validate_positive_resource_id(cid) is None

    @staticmethod
    def _normalize_verified_file_ids(verified_new_file_ids: Optional[Iterable]) -> Optional[Set[str]]:
        """
        严格校验 verified_new_file_ids：
        - None 返回 None（调用方据此拦截）；
        - 集合内全部元素必须为合法正整数资源 ID；任一元素非法或集合为空一律返回空集合（fail-closed）。
        """
        if verified_new_file_ids is None:
            return None
        normalized: Set[str] = set()
        for raw_fid in verified_new_file_ids:
            valid = validate_positive_resource_id(raw_fid)
            if valid is None:
                return set()
            normalized.add(valid)
        return normalized

    @staticmethod
    def _entry_parent_matches(entry: dict, expected_cid: str) -> bool:
        """若条目包含 pid/parent_id 字段，则必须与预期目录 CID 严格匹配（拒绝非法非整数 pid）。"""
        if not isinstance(entry, dict):
            return False
        exp = validate_positive_resource_id(expected_cid)
        if not exp:
            return False
        raw_pid = entry.get("pid")
        if raw_pid is None or raw_pid == "":
            raw_pid = entry.get("parent_id")
        if raw_pid is None or raw_pid == "":
            return True
        actual_pid = validate_nonneg_resource_id(raw_pid)
        if actual_pid is None:
            return False
        return actual_pid == exp

    @staticmethod
    def _target_matches_expected_parent(file_info: dict, expected_parent_cid: str) -> bool:
        """
        严格校验目标目录的父目录 ID（parent_id/pid）是否与 expected_parent_cid 一致：
        - 仅接受正整数 parent_id/pid 精确匹配；严禁把目标目录自身 CID 与父目录 CID 混为一谈！
        """
        exp = validate_positive_resource_id(expected_parent_cid)
        if not exp:
            return False
        if not isinstance(file_info, dict):
            return False
        raw_pid = file_info.get("parent_id")
        if raw_pid is None or raw_pid == "":
            raw_pid = file_info.get("pid")
        actual_pid = validate_nonneg_resource_id(raw_pid)
        return bool(actual_pid and actual_pid == exp)

    @staticmethod
    def _target_matches_expected_dir_cid(actual_cid, expected_dir_cid) -> bool:
        """
        严格校验目标目录自身 CID 是否与 expected_dir_cid 精确相等：
        - 必须显式提供合法正整数 expected_dir_cid（为空、缺失或非法一律返回 False）；
        - 仅比较目录自身 file_id，绝不接受 parent_id == expected_dir_cid 放行子目录！
        """
        exp = validate_positive_resource_id(expected_dir_cid)
        actual = validate_positive_resource_id(actual_cid)
        if not exp or not actual:
            return False
        return actual == exp

    def _fetch_all_dir_entries_strict(
        self,
        cid: str,
        *,
        show_dir: int = 1,
        limit: int = 1000,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        enforce_zero_version: bool = False,
    ):
        """
        完整严格分页拉取目标目录全部条目，返回 (items, complete_bool)。
        强制开启 strict=True（校验每页 count、跨页一致性、文件名/父目录元数据、正整数资源 ID 与全程账号范围未切号），
        任一分页返回 None / 异常 / 漂移 / 非法 ID / 切号立即返回 (None, False)，严禁基于残缺或跨账号快照执行删除！
        """
        if not self._clean_scope_unchanged(
            expected_account_fp,
            expected_token_version,
            enforce_zero_version=enforce_zero_version,
        ):
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号误删护栏触发：列目录 cid={cid!r} 前检测到账号切换，中止清理")
            return None, False

        valid_cid = validate_positive_resource_id(cid)
        if not valid_cid:
            if getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：目录 cid={cid!r} 非合法正整数资源 ID，中止清理操作")
            return None, False

        all_pages_fn = getattr(self, "get_file_list_all_pages", None)
        if callable(all_pages_fn):
            is_default_all_pages = (
                "get_file_list_all_pages" not in getattr(self, "__dict__", {})
                and getattr(type(self), "get_file_list_all_pages", None) is OpenAPI115FilesMixin.get_file_list_all_pages
            )
            if is_default_all_pages:
                items, complete = all_pages_fn(
                    valid_cid,
                    show_dir=show_dir,
                    limit=limit,
                    strict=True,
                    _allow_bare_list_mock=False,
                    expected_account_fp=expected_account_fp,
                    expected_token_version=expected_token_version if (isinstance(expected_token_version, int) and expected_token_version > 0) else 0,
                )
            else:
                items, complete = all_pages_fn(
                    valid_cid,
                    show_dir=show_dir,
                    limit=limit,
                    strict=True,
                    _allow_bare_list_mock=False,
                )
            if not self._clean_scope_unchanged(
                expected_account_fp,
                expected_token_version,
                enforce_zero_version=enforce_zero_version,
            ):
                if getattr(init, "logger", None):
                    init.logger.warn(f"防跨账号误删护栏触发：目录 cid={valid_cid} 分页返回后检测到账号切换，丢弃结果并中止清理")
                return None, False
            if not complete or not isinstance(items, list):
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防误删护栏触发：目录 cid={valid_cid} 严格分页列表不完整，中止清理操作"
                    )
                return None, False
            return items, True

        if getattr(init, "logger", None):
            init.logger.warn(f"防误删护栏触发：客户端缺少严格分页接口 get_file_list_all_pages，中止清理目录 cid={valid_cid}")
        return None, False

    def _collect_junk_in_verified_subdir_strict(
        self,
        dir_id: str,
        byte_size: int,
        excluded_lower: Set[str],
        *,
        max_depth: int = 16,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        enforce_zero_version: bool = False,
    ) -> Tuple[Optional[List[str]], bool]:
        """
        在已核实归属本次新建的子目录内递归严格分页收集待清理垃圾文件 ID：
        - 任意层级严格分页失败/不完整或检测到账号切换立即返回 (None, False)，由调用方整体中止删除（绝不删部分页或跨账号删除）。
        """
        valid_root = validate_positive_resource_id(dir_id)
        if not valid_root:
            return None, False

        collected: List[str] = []
        visited_dirs: Set[str] = set()
        stack: List[Tuple[str, int]] = [(valid_root, 0)]

        while stack:
            if not self._clean_scope_unchanged(
                expected_account_fp,
                expected_token_version,
                enforce_zero_version=enforce_zero_version,
            ):
                return None, False
            cur_dir, depth = stack.pop()
            if cur_dir in visited_dirs:
                continue
            if depth > max_depth:
                return None, False
            visited_dirs.add(cur_dir)

            entries, complete = self._fetch_all_dir_entries_strict(
                cur_dir,
                show_dir=1,
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
                enforce_zero_version=enforce_zero_version,
            )
            if not complete or entries is None:
                return None, False

            for entry in entries:
                if not isinstance(entry, dict):
                    return None, False
                if not self._entry_parent_matches(entry, cur_dir):
                    continue
                fid = validate_positive_resource_id(entry.get("fid"))
                if not fid:
                    return None, False
                fc = str(entry.get("fc"))
                fn = str(entry.get("fn") or "")
                if fc == "0":
                    if fid not in visited_dirs:
                        stack.append((fid, depth + 1))
                elif fc == "1":
                    if excluded_lower and fn.lower() in excluded_lower:
                        if getattr(init, "logger", None):
                            init.logger.debug(f"[{fn}]在排除列表中，跳过清理")
                        continue
                    fs = self._extract_valid_file_size(entry)
                    if fs is not None and fs < byte_size:
                        collected.append(fid)
                        if getattr(init, "logger", None):
                            init.logger.info(f"[{fn}]已添加到清理列表")
        if not self._clean_scope_unchanged(
            expected_account_fp,
            expected_token_version,
            enforce_zero_version=enforce_zero_version,
        ):
            return None, False
        return collected, True

    @staticmethod
    def _extract_valid_file_size(file_obj) -> Optional[int]:
        """仅接受显式非负整数 fs（排除 None、缺省、bool、负数、字符串），绝不将缺失 fs 当 0 字节误删。"""
        if not isinstance(file_obj, dict):
            return None
        fs = file_obj.get("fs")
        if fs is None or isinstance(fs, bool) or not isinstance(fs, int):
            return None
        return fs if fs >= 0 else None

    @staticmethod
    def _parse_clean_policy_byte_size(clean_policy) -> int:
        """安全解析 clean_policy.less_than（支持小数与 K/M/G/KB/MB/GB，不区分大小写）"""
        if not isinstance(clean_policy, dict):
            return 0
        less_than = clean_policy.get("less_than")
        if less_than is None or isinstance(less_than, bool):
            return 0
        raw = str(less_than).strip().upper()
        if not raw:
            return 0
        try:
            if raw.endswith("GB"):
                val = int(float(raw[:-2]) * 1024 * 1024 * 1024)
            elif raw.endswith("G"):
                val = int(float(raw[:-1]) * 1024 * 1024 * 1024)
            elif raw.endswith("MB"):
                val = int(float(raw[:-2]) * 1024 * 1024)
            elif raw.endswith("M"):
                val = int(float(raw[:-1]) * 1024 * 1024)
            elif raw.endswith("KB"):
                val = int(float(raw[:-2]) * 1024)
            elif raw.endswith("K"):
                val = int(float(raw[:-1]) * 1024)
            elif raw.endswith("B") and raw[:-1].strip():
                val = int(float(raw[:-1]))
            else:
                val = int(float(raw))
            return val if val > 0 else 0
        except (TypeError, ValueError):
            if getattr(init, "logger", None):
                init.logger.warn(f"无效的 clean_policy.less_than 配置: {less_than}")
        return 0

    def _is_valid_junk_entry(self, f, byte_size: int) -> bool:
        if not isinstance(f, dict):
            return False
        if str(f.get("fc", "1")) == "0":
            return False
        fs = self._extract_valid_file_size(f)
        if fs is None:
            return False
        return fs < byte_size

    def _log_clean_result(self, label: str, candidate_count: int, del_res) -> None:
        if not getattr(init, "logger", None):
            return
        if isinstance(del_res, dict):
            deleted_cnt = int(del_res.get("deleted_count") or 0)
            failed_cnt = int(del_res.get("failed_count") or 0)
            if failed_cnt > 0 and deleted_cnt == 0:
                init.logger.error(f"{label}失败：全部 {failed_cnt} 个候选文件删除失败")
            elif failed_cnt > 0:
                init.logger.warn(f"{label}部分完成：成功删除 {deleted_cnt} 个，失败 {failed_cnt} 个")
            else:
                init.logger.info(f"{label}完成，共删除 {deleted_cnt} 个垃圾文件")
        else:
            init.logger.info(f"{label}完成，提交删除 {candidate_count} 个垃圾文件")

    def auto_clean(
        self,
        path,
        *,
        expected_parent_cid: str = "",
        expected_dir_cid: str = "",
        verified_new_file_ids: Optional[set] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        ok_scope, bound_fp, bound_ver, enforce_zero = self._lock_clean_account_scope(
            expected_account_fp, expected_token_version
        )
        if not ok_scope:
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean [{path!r}] 入口账号与提交快照不一致，拒绝清理")
            return
        if self._is_root_or_unsafe_clean_path(path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 auto_clean ({path!r})")
            return

        exp_dir = validate_positive_resource_id(expected_dir_cid)
        if not exp_dir:
            init.logger.warn(f"防误删护栏触发：缺少合法 expected_dir_cid ({expected_dir_cid!r})，拒绝执行 auto_clean ({path!r})")
            return

        verified_ids = self._normalize_verified_file_ids(verified_new_file_ids)
        if not verified_ids:
            init.logger.warn(f"防误删护栏触发：缺少非空合法 verified_new_file_ids，拒绝执行 auto_clean ({path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        file_info = self.get_file_info(path)
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean [{path!r}] 查询目录后检测到切号，中止清理")
            return
        if not isinstance(file_info, dict) or self._is_root_cid(file_info.get("file_id")):
            init.logger.warn(f"获取目录信息失败或命中根目录，拒绝清理: {file_info}")
            return

        target_cid = validate_positive_resource_id(file_info.get("file_id"))
        if not target_cid or not self._target_matches_expected_dir_cid(target_cid, exp_dir):
            init.logger.warn(
                f"防误删护栏触发：目录 [{path}] 实际 CID ({target_cid!r}) 与预期目录自身 CID ({exp_dir}) 不一致，拒绝清理"
            )
            return

        exp_parent = str(expected_parent_cid or "").strip()
        if exp_parent and exp_parent != exp_dir:
            if not self._target_matches_expected_parent(file_info, exp_parent):
                init.logger.warn(
                    f"防误删护栏触发：目录 [{path}] 的父目录 CID 与预期 ({exp_parent}) 不一致，拒绝清理"
                )
                return

        target_dir_verified_new = target_cid in verified_ids
        file_list, list_complete = self._fetch_all_dir_entries_strict(
            target_cid,
            show_dir=1,
            expected_account_fp=bound_fp,
            expected_token_version=bound_ver,
            enforce_zero_version=enforce_zero,
        )
        if not list_complete or not file_list:
            return

        fid_list = []
        for file in file_list:
            if not isinstance(file, dict) or str(file.get("fc")) != "1":
                continue
            if not self._entry_parent_matches(file, target_cid):
                continue
            fid = validate_positive_resource_id(file.get("fid"))
            if not fid:
                continue
            if not target_dir_verified_new and fid not in verified_ids:
                continue
            fs = self._extract_valid_file_size(file)
            if fs is not None and fs < byte_size:
                fid_list.append(fid)
                init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            del_res = self._call_batch_delete_bound(
                fid_list,
                bound_fp=bound_fp,
                bound_ver=bound_ver,
                enforce_zero_version=enforce_zero,
            )
            if del_res is not None:
                self._log_clean_result("自动清理", len(fid_list), del_res)

    def auto_clean_by_id(
        self,
        file_id,
        *,
        expected_parent_cid: str = "",
        expected_dir_cid: str = "",
        verified_new_file_ids: Optional[set] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        ok_scope, bound_fp, bound_ver, enforce_zero = self._lock_clean_account_scope(
            expected_account_fp, expected_token_version
        )
        if not ok_scope:
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean_by_id ({file_id!r}) 入口账号与提交快照不一致，拒绝清理")
            return
        target_cid = validate_positive_resource_id(file_id)
        if not target_cid:
            init.logger.warn(f"防误删护栏触发：拒绝在根目录/非法 file_id 执行 auto_clean_by_id ({file_id!r})")
            return

        exp_dir = validate_positive_resource_id(expected_dir_cid)
        if not exp_dir or not self._target_matches_expected_dir_cid(target_cid, exp_dir):
            init.logger.warn(
                f"防误删护栏触发：目标目录 ID ({target_cid}) 与预期目录自身 ID ({expected_dir_cid!r}) 不一致或缺失，拒绝清理"
            )
            return

        verified_ids = self._normalize_verified_file_ids(verified_new_file_ids)
        if not verified_ids:
            init.logger.warn(f"防误删护栏触发：缺少非空合法 verified_new_file_ids，拒绝执行 auto_clean_by_id ({file_id!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        exp_parent = str(expected_parent_cid or "").strip()
        if exp_parent and exp_parent != exp_dir:
            meta = self.get_file_info_by_id(target_cid)
            if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
                init.logger.warn(f"防跨账号误删护栏触发：auto_clean_by_id ({target_cid}) 查元数据后检测到切号，中止清理")
                return
            if not isinstance(meta, dict) or not self._target_matches_expected_parent(meta, exp_parent):
                init.logger.warn(
                    f"防误删护栏触发：目录 ID ({target_cid}) 父目录与预期 ({exp_parent}) 不一致，拒绝清理"
                )
                return

        target_dir_verified_new = target_cid in verified_ids
        file_list, list_complete = self._fetch_all_dir_entries_strict(
            target_cid,
            show_dir=1,
            expected_account_fp=bound_fp,
            expected_token_version=bound_ver,
            enforce_zero_version=enforce_zero,
        )
        if not list_complete or not file_list:
            return

        fid_list = []
        for file in file_list:
            if not isinstance(file, dict) or str(file.get("fc")) != "1":
                continue
            if not self._entry_parent_matches(file, target_cid):
                continue
            fid = validate_positive_resource_id(file.get("fid"))
            if not fid:
                continue
            if not target_dir_verified_new and fid not in verified_ids:
                continue
            fs = self._extract_valid_file_size(file)
            if fs is not None and fs < byte_size:
                fid_list.append(fid)
                init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            del_res = self._call_batch_delete_bound(
                fid_list,
                bound_fp=bound_fp,
                bound_ver=bound_ver,
                enforce_zero_version=enforce_zero,
            )
            if del_res is not None:
                self._log_clean_result("按 ID 自动清理", len(fid_list), del_res)

    def auto_clean_all(
        self,
        path,
        *,
        expected_parent_cid: str = "",
        expected_dir_cid: str = "",
        verified_new_file_ids: Optional[set] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        ok_scope, bound_fp, bound_ver, enforce_zero = self._lock_clean_account_scope(
            expected_account_fp, expected_token_version
        )
        if not ok_scope:
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean_all [{path!r}] 入口账号与提交快照不一致，拒绝清理")
            return
        if self._is_root_or_unsafe_clean_path(path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 auto_clean_all ({path!r})")
            return

        exp_dir = validate_positive_resource_id(expected_dir_cid)
        if not exp_dir:
            init.logger.warn(f"防误删护栏触发：缺少合法 expected_dir_cid ({expected_dir_cid!r})，拒绝执行 auto_clean_all ({path!r})")
            return

        verified_ids = self._normalize_verified_file_ids(verified_new_file_ids)
        if not verified_ids:
            init.logger.warn(f"防误删护栏触发：缺少非空合法 verified_new_file_ids，拒绝执行 auto_clean_all ({path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        file_info = self.get_file_info(path)
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean_all [{path!r}] 查目录后检测到切号，中止清理")
            return
        if not isinstance(file_info, dict) or self._is_root_cid(file_info.get("file_id")):
            init.logger.warn(f"获取目录信息失败或命中根目录，拒绝清理: {file_info}")
            return

        target_cid = validate_positive_resource_id(file_info.get("file_id"))
        if not target_cid or not self._target_matches_expected_dir_cid(target_cid, exp_dir):
            init.logger.warn(
                f"防误删护栏触发：目录 [{path}] 实际 CID ({target_cid!r}) 与预期目录自身 CID ({exp_dir}) 不一致，拒绝清理"
            )
            return

        exp_parent = str(expected_parent_cid or "").strip()
        if exp_parent and exp_parent != exp_dir:
            if not self._target_matches_expected_parent(file_info, exp_parent):
                init.logger.warn(
                    f"防误删护栏触发：目录 [{path}] 的父目录 CID 与预期 ({exp_parent}) 不一致，拒绝清理"
                )
                return

        target_dir_verified_new = target_cid in verified_ids
        junk_file_list = self.find_all_junk_files(
            target_cid,
            0,
            byte_size,
            expected_account_fp=bound_fp,
            expected_token_version=bound_ver if (isinstance(bound_ver, int) and bound_ver > 0) else 0,
        )
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
            init.logger.warn(f"防跨账号误删护栏触发：auto_clean_all [{path!r}] 分页后检测到切号，中止清理")
            return
        if junk_file_list is None:
            init.logger.warn(f"防误删护栏触发：[{path}] 严格分页扫描不完整，中止全目录自动清理")
            return
        if not junk_file_list:
            init.logger.info(f"[{path}]下没有找到需要清理的垃圾文件！")
            return

        fid_list = []
        for file in junk_file_list:
            if not isinstance(file, dict):
                continue
            fid = validate_positive_resource_id(file.get("fid"))
            if not fid:
                continue
            if not target_dir_verified_new and fid not in verified_ids:
                continue
            fid_list.append(fid)
            init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            del_res = self._call_batch_delete_bound(
                fid_list,
                bound_fp=bound_fp,
                bound_ver=bound_ver,
                enforce_zero_version=enforce_zero,
            )
            if del_res is not None:
                self._log_clean_result("全目录自动清理", len(fid_list), del_res)

    def batch_auto_clean(
        self,
        download_path,
        resource_names,
        *,
        is_dedicated_folder=False,
        exclude_filenames=None,
        expected_parent_cid: str = "",
        expected_dir_cid: str = "",
        verified_new_file_ids: Optional[set] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """
        批量清理多个下载资源的垃圾文件（专用目录与共享目录统一执行严格归属、账号快照绑定与严格分页防误删护栏）：
        1. 全程绑定提交账号指纹与凭据版本（未显式传入则锁定入口快照），目录查询、每页分页返回后及删除发包前均复核，
           切号立即中止，绝不向新账号发出删除请求！
        2. 必须提供合法正整数 expected_dir_cid，且与目标目录实际自身 file_id 严格相等；
        3. 必须提供非空且全部为合法正整数 ID 的 verified_new_file_ids；
        4. 仅允许清理归属于 verified_new_file_ids 的本次新建顶级文件或新建子目录内部垃圾文件，
           所有目录遍历走严格分页，任一分页失败/截断/漂移/非法 ID 立即中止整次清理（零删除）。
        """
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return

        ok_scope, bound_fp, bound_ver, enforce_zero = self._lock_clean_account_scope(
            expected_account_fp, expected_token_version
        )
        if not ok_scope:
            init.logger.warn(f"防跨账号误删护栏触发：batch_auto_clean [{download_path!r}] 入口账号与提交快照不一致，拒绝清理")
            return

        if self._is_root_or_unsafe_clean_path(download_path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 batch_auto_clean ({download_path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        exp_dir_cid = validate_positive_resource_id(expected_dir_cid)
        if not exp_dir_cid:
            init.logger.warn(
                f"防误删护栏触发：batch_auto_clean [{download_path}] 缺少合法正整数 expected_dir_cid "
                f"({expected_dir_cid!r})，拒绝执行清理"
            )
            return

        verified_ids = self._normalize_verified_file_ids(verified_new_file_ids)
        if not verified_ids:
            mode_label = "专用目录" if is_dedicated_folder else "共享/既有目录"
            init.logger.warn(
                f"防误删护栏触发：{mode_label} [{download_path}] 缺少非空合法 verified_new_file_ids，"
                "禁止执行无归属核验的自动清理以防删除复用任务或旧目录已有文件"
            )
            return

        parent_info = self.get_file_info(download_path)
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
            init.logger.warn(f"防跨账号误删护栏触发：batch_auto_clean [{download_path!r}] 查目录后检测到切号，中止清理")
            return
        if not isinstance(parent_info, dict) or self._is_root_cid(parent_info.get("file_id")):
            init.logger.warn(f"获取下载目录信息失败或命中根目录，拒绝清理: {download_path}")
            return

        actual_dir_cid = validate_positive_resource_id(parent_info.get("file_id"))
        if not actual_dir_cid or not self._target_matches_expected_dir_cid(actual_dir_cid, exp_dir_cid):
            init.logger.warn(
                f"防误删护栏触发：目录 [{download_path}] 实际自身 CID ({actual_dir_cid!r}) "
                f"与预期目录 CID ({exp_dir_cid}) 不一致（绝不接受父目录匹配放行），已中止清理"
            )
            return

        exp_parent = str(expected_parent_cid or "").strip()
        if exp_parent and exp_parent != exp_dir_cid:
            if not self._target_matches_expected_parent(parent_info, exp_parent):
                init.logger.warn(
                    f"防误删护栏触发：目录 [{download_path}] 父目录 CID 与预期 ({exp_parent}) 不一致，跳过清理"
                )
                return

        excluded_lower = {str(name).strip().lower() for name in (exclude_filenames or []) if name}

        all_items, list_complete = self._fetch_all_dir_entries_strict(
            actual_dir_cid,
            show_dir=1,
            expected_account_fp=bound_fp,
            expected_token_version=bound_ver,
            enforce_zero_version=enforce_zero,
        )
        if not list_complete or all_items is None:
            return
        if not all_items:
            init.logger.info(f"[{download_path}]下没有找到需要清理的垃圾文件")
            return

        resource_name_set = {str(n) for n in (resource_names or []) if n}
        all_fid_to_delete: List[str] = []
        verified_new_dir_ids: List[str] = []
        existing_named_dir_ids: List[str] = []
        matched_top_ids: Set[str] = set()

        for item in all_items:
            if not isinstance(item, dict):
                return
            if not self._entry_parent_matches(item, actual_dir_cid):
                continue
            item_fid = validate_positive_resource_id(item.get("fid"))
            if not item_fid:
                return
            fc = str(item.get("fc"))
            fn = str(item.get("fn") or "")

            if fc == "1":
                if item_fid in verified_ids:
                    matched_top_ids.add(item_fid)
                    if excluded_lower and fn.lower() in excluded_lower:
                        continue
                    fs = self._extract_valid_file_size(item)
                    if fs is not None and fs < byte_size:
                        all_fid_to_delete.append(item_fid)
                        init.logger.info(f"[{fn}]已添加到清理列表")
            elif fc == "0":
                if item_fid in verified_ids:
                    matched_top_ids.add(item_fid)
                    verified_new_dir_ids.append(item_fid)
                elif fn in resource_name_set:
                    existing_named_dir_ids.append(item_fid)

        # 1. 本次新建并经 ID 核实的子目录：递归严格分页扫描其内部垃圾文件；任一子页失败或切号立即整体中止（零删除）
        for dir_id in verified_new_dir_ids:
            sub_fids, sub_complete = self._collect_junk_in_verified_subdir_strict(
                dir_id,
                byte_size,
                excluded_lower,
                expected_account_fp=bound_fp,
                expected_token_version=bound_ver,
                enforce_zero_version=enforce_zero,
            )
            if not sub_complete or sub_fids is None:
                init.logger.warn(
                    f"防误删护栏触发：已核实子目录 cid={dir_id} 严格分页扫描不完整或切号，整体中止批量清理"
                )
                return
            all_fid_to_delete.extend(sub_fids)

        # 2. 已存在的同名旧目录：绝不删旧文件，仅当 verified_ids 显式点名其内部新增子文件 ID 时才删该子文件
        remaining_verified_ids = verified_ids - matched_top_ids
        if remaining_verified_ids and existing_named_dir_ids:
            for dir_id in existing_named_dir_ids:
                file_list, sub_complete = self._fetch_all_dir_entries_strict(
                    dir_id,
                    show_dir=1,
                    expected_account_fp=bound_fp,
                    expected_token_version=bound_ver,
                    enforce_zero_version=enforce_zero,
                )
                if not sub_complete or file_list is None:
                    init.logger.warn(
                        f"防误删护栏触发：同名子目录 cid={dir_id} 严格分页扫描不完整或切号，整体中止批量清理"
                    )
                    return
                for file in file_list:
                    if not isinstance(file, dict) or str(file.get("fc")) != "1":
                        continue
                    if not self._entry_parent_matches(file, dir_id):
                        continue
                    fid = validate_positive_resource_id(file.get("fid"))
                    if not fid or fid not in remaining_verified_ids:
                        continue
                    fn = str(file.get("fn") or "")
                    if excluded_lower and fn.lower() in excluded_lower:
                        continue
                    fs = self._extract_valid_file_size(file)
                    if fs is not None and fs < byte_size:
                        all_fid_to_delete.append(fid)
                        init.logger.info(f"[{fn}]已添加到清理列表")

        if all_fid_to_delete:
            del_res = self._call_batch_delete_bound(
                all_fid_to_delete,
                batch_size=100,
                bound_fp=bound_fp,
                bound_ver=bound_ver,
                enforce_zero_version=enforce_zero,
            )
            if del_res is not None:
                self._log_clean_result("批量清理", len(all_fid_to_delete), del_res)

    def find_all_junk_files(
        self,
        cid,
        offset,
        byte_size,
        file_list=None,
        limit=1150,
        *,
        raise_on_incomplete: bool = False,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """
        通过严格分页接口查找所有显式小于指定大小的垃圾文件（防根目录、非法 ID、切号与残缺分页误删）：
        - 任一分页返回 None、异常、切号、count 缺失/漂移、重复页或非法资源 ID 时，
          当 raise_on_incomplete=True 抛出 SyncDirFetchError，否则返回 None（绝不返回第 1 页残缺数据！）。
        """
        ok_scope, bound_fp, bound_ver, enforce_zero = self._lock_clean_account_scope(
            expected_account_fp, expected_token_version
        )
        if not ok_scope:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号误删护栏触发：find_all_junk_files(cid={cid!r}) 入口账号不匹配，中止扫描")
            return None

        valid_cid = validate_positive_resource_id(cid)
        if not valid_cid or byte_size <= 0:
            if not valid_cid and getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：拒绝在根目录/非法 cid 执行 find_all_junk_files ({cid!r})")
            return []

        all_pages_fn = getattr(self, "get_file_list_all_pages", None)
        if not callable(all_pages_fn):
            if getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：缺少严格分页接口 get_file_list_all_pages (cid={valid_cid})")
            return None

        eff_limit = max(1, int(limit or 1150))
        is_default_all_pages = (
            "get_file_list_all_pages" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_list_all_pages", None) is OpenAPI115FilesMixin.get_file_list_all_pages
        )
        if is_default_all_pages:
            items, complete = all_pages_fn(
                valid_cid,
                show_dir=0,
                limit=eff_limit,
                raise_on_incomplete=raise_on_incomplete,
                strict=True,
                _allow_bare_list_mock=False,
                expected_account_fp=bound_fp,
                expected_token_version=bound_ver if (isinstance(bound_ver, int) and bound_ver > 0) else 0,
            )
        else:
            items, complete = all_pages_fn(
                valid_cid,
                show_dir=0,
                limit=eff_limit,
                raise_on_incomplete=raise_on_incomplete,
                strict=True,
                _allow_bare_list_mock=False,
            )
        if not self._clean_scope_unchanged(bound_fp, bound_ver, enforce_zero_version=enforce_zero):
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号误删护栏触发：find_all_junk_files(cid={valid_cid}) 分页后检测到切号，丢弃全部结果")
            return None
        if not complete or not isinstance(items, list):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：find_all_junk_files(cid={valid_cid}) 严格分页失败或不完整，丢弃已累计条目"
                )
            return None

        junk = []
        for entry in items:
            if not isinstance(entry, dict):
                return None
            if not self._entry_parent_matches(entry, valid_cid):
                continue
            if validate_positive_resource_id(entry.get("fid")) is None:
                return None
            if self._is_valid_junk_entry(entry, byte_size):
                junk.append(entry)
        return junk
