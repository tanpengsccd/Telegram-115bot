# -*- coding: utf-8 -*-
"""115 OpenAPI clean-policy parsing, anti-misdelete guardrails, and junk file cleanup mixin."""

import re
import time
from typing import Optional

import init


class OpenAPI115CleanMixin:
    """115 OpenAPI 下载目录垃圾文件清理（含根目录与缺失 fs 防误删护栏）Mixin。"""

    @staticmethod
    def _is_clean_policy_enabled(clean_policy) -> bool:
        if not isinstance(clean_policy, dict):
            return False
        switch_val = clean_policy.get("switch", "off")
        if switch_val is False or switch_val is None:
            return False
        if str(switch_val).strip().lower() in ("off", "false", "0", ""):
            return False
        return True

    @staticmethod
    def _is_root_or_unsafe_clean_path(path) -> bool:
        raw = str(path or "").strip()
        if not raw:
            return True
        normalized = re.sub(r"/+", "/", raw.replace("\\", "/")).rstrip("/")
        return normalized == ""

    @staticmethod
    def _is_root_cid(cid) -> bool:
        if cid is None:
            return True
        s = str(cid).strip()
        return s == "" or s == "0"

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

    def auto_clean(self, path):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        if self._is_root_or_unsafe_clean_path(path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 auto_clean ({path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or self._is_root_cid(file_info.get("file_id")):
            init.logger.warn(f"获取目录信息失败或命中根目录，拒绝清理: {file_info}")
            return
        params = {
            "cid": file_info["file_id"],
            "limit": 1000,
            "show_dir": 1,
        }
        file_list = self.get_file_list(params)
        if not file_list:
            return

        fid_list = []
        for file in file_list:
            if isinstance(file, dict) and str(file.get("fc")) == "1":
                fs = self._extract_valid_file_size(file)
                if fs is not None and fs < byte_size and file.get("fid"):
                    fid_list.append(file["fid"])
                    init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            self._batch_delete_files(fid_list)

    def auto_clean_by_id(self, file_id):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        if self._is_root_cid(file_id):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录/空 file_id 执行 auto_clean_by_id ({file_id!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        params = {
            "cid": file_id,
            "limit": 1000,
            "show_dir": 1,
        }
        file_list = self.get_file_list(params)
        if not file_list:
            return

        fid_list = []
        for file in file_list:
            if isinstance(file, dict) and str(file.get("fc")) == "1":
                fs = self._extract_valid_file_size(file)
                if fs is not None and fs < byte_size and file.get("fid"):
                    fid_list.append(file["fid"])
                    init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            self._batch_delete_files(fid_list)

    def auto_clean_all(self, path):
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return
        if self._is_root_or_unsafe_clean_path(path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 auto_clean_all ({path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or self._is_root_cid(file_info.get("file_id")):
            init.logger.warn(f"获取目录信息失败或命中根目录，拒绝清理: {file_info}")
            return

        junk_file_list = self.find_all_junk_files(file_info["file_id"], 0, byte_size)
        if not junk_file_list:
            init.logger.info(f"[{path}]下没有找到需要清理的垃圾文件！")
            return

        fid_list = []
        for file in junk_file_list:
            if isinstance(file, dict) and file.get("fid"):
                fid_list.append(file["fid"])
                init.logger.info(f"[{file.get('fn', '')}]已添加到清理列表")

        if fid_list:
            self._batch_delete_files(fid_list)

    def batch_auto_clean(self, download_path, resource_names, *, is_dedicated_folder=False, exclude_filenames=None):
        """批量清理多个下载资源的垃圾文件。"""
        clean_policy = (init.bot_config or {}).get("clean_policy") or {}
        if not self._is_clean_policy_enabled(clean_policy):
            return

        if self._is_root_or_unsafe_clean_path(download_path):
            init.logger.warn(f"防误删护栏触发：拒绝在根目录或空路径执行 batch_auto_clean ({download_path!r})")
            return

        byte_size = self._parse_clean_policy_byte_size(clean_policy)
        if byte_size <= 0:
            return

        excluded_lower = {str(name).strip().lower() for name in (exclude_filenames or []) if name}

        if is_dedicated_folder:
            parent_info = self.get_file_info(download_path)
            if not isinstance(parent_info, dict) or self._is_root_cid(parent_info.get("file_id")):
                init.logger.warn(f"获取下载目录信息失败或命中根目录，拒绝清理: {download_path}")
                return

            junk_files = self.find_all_junk_files(parent_info["file_id"], 0, byte_size, limit=1150)
            if not junk_files:
                init.logger.info(f"[{download_path}]下没有找到需要清理的垃圾文件")
                return

            all_fid_to_delete = []
            for file in junk_files:
                fn = str(file.get("fn") or "")
                if excluded_lower and fn.lower() in excluded_lower:
                    init.logger.debug(f"[{fn}]在排除列表中，跳过清理")
                    continue
                fid = file.get("fid")
                if fid:
                    all_fid_to_delete.append(fid)
                    init.logger.info(f"[{fn}]已添加到清理列表")

            if all_fid_to_delete:
                self._batch_delete_files(all_fid_to_delete, batch_size=100)
                init.logger.info(f"批量快速清理完成，共删除 {len(all_fid_to_delete)} 个垃圾文件")
            return

        if not resource_names:
            return

        parent_info = self.get_file_info(download_path)
        if not isinstance(parent_info, dict) or self._is_root_cid(parent_info.get("file_id")):
            init.logger.warn(f"获取下载目录信息失败或命中根目录，拒绝清理: {download_path}")
            return

        parent_cid = parent_info["file_id"]
        params = {
            "cid": parent_cid,
            "limit": 1000,
            "show_dir": 1,
        }
        all_items = self.get_file_list(params)
        if not all_items:
            return

        resource_name_set = set(resource_names)
        dir_ids = []
        for item in all_items:
            if isinstance(item, dict) and item.get("fn") in resource_name_set and str(item.get("fc")) == "0":
                if item.get("fid") and not self._is_root_cid(item.get("fid")):
                    dir_ids.append(item.get("fid"))

        if not dir_ids:
            return

        all_fid_to_delete = []
        for dir_id in dir_ids:
            dir_params = {
                "cid": dir_id,
                "limit": 1000,
                "show_dir": 1,
            }
            file_list = self.get_file_list(dir_params)
            if not file_list:
                continue

            for file in file_list:
                if isinstance(file, dict) and str(file.get("fc")) == "1":
                    fn = str(file.get("fn") or "")
                    if excluded_lower and fn.lower() in excluded_lower:
                        init.logger.debug(f"[{fn}]在排除列表中，跳过清理")
                        continue
                    fs = self._extract_valid_file_size(file)
                    if fs is not None and fs < byte_size and file.get("fid"):
                        all_fid_to_delete.append(file["fid"])
                        init.logger.info(f"[{fn}]已添加到清理列表")

        if all_fid_to_delete:
            self._batch_delete_files(all_fid_to_delete, batch_size=100)
            init.logger.info(f"批量清理完成，共删除 {len(all_fid_to_delete)} 个文件/目录")

    def find_all_junk_files(self, cid, offset, byte_size, file_list=None, limit=1150):
        """递归查找所有显式小于指定大小的垃圾文件（防根目录与缺失 fs 误删）。"""
        if file_list is None:
            file_list = []

        if self._is_root_cid(cid) or byte_size <= 0:
            if self._is_root_cid(cid) and getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：拒绝在根目录/空 cid 执行 find_all_junk_files ({cid!r})")
            return []

        params = {
            "cid": cid,
            "limit": limit,
            "show_dir": 0,
            "custom_order": 1,
            "asc": 1,
            "o": "file_size",
            "offset": offset,
        }
        current_files = self.get_file_list(params)
        if not current_files:
            return [f for f in file_list if self._is_valid_junk_entry(f, byte_size)]

        file_list.extend(current_files)
        last_file_size = self._extract_valid_file_size(current_files[-1])

        if len(current_files) >= limit and last_file_size is not None and last_file_size < byte_size:
            offset += limit
            time.sleep(1)
            return self.find_all_junk_files(cid, offset, byte_size, file_list, limit=limit)
        else:
            return [f for f in file_list if self._is_valid_junk_entry(f, byte_size)]
