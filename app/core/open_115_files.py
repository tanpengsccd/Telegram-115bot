# -*- coding: utf-8 -*-
"""115 OpenAPI file/directory CRUD, OSS upload, media URLs, and SHA1/path helpers."""

import base64
import hashlib
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

import init
from app.core.open_115_auth import (
    NonRetryableAPIError,
    RateLimitAPIError,
    _get_facade_attr,
    _raise_if_rate_limited,
    handle_token_expiry,
)
from app.utils.alioss import upload_file_to_oss


class SyncDirFetchError(RuntimeError):
    """获取 /sync 同步目录文件清单或父目录元数据失败/分页不完整时抛出，绝不返回空列表误删本地 STRM。"""
    pass


class FileInfoFetchError(RuntimeError):
    """严格查询 115 文件/目录元数据失败（网络、鉴权、上游异常等，非明确不存在）时抛出。"""
    pass


_FILE_NOT_FOUND_CODES = frozenset({20003, 50001, 50003, 70005, 404})
_FILE_AUTH_OR_SERVER_CODES = frozenset({
    401, 403, 429, 500, 502, 503, 504,
    40140108, 40140109, 40140110, 40140116, 40140118, 40140119, 40140125,
    770004,
})
_FILE_NOT_FOUND_HINTS = (
    "不存在",
    "not exist",
    "not found",
    "找不到",
    "已删除",
    "no such file",
    "folder does not exist",
)


_POSITIVE_RESOURCE_ID_RE = re.compile(r"\A[1-9][0-9]*\Z", re.ASCII)
_NONNEG_RESOURCE_ID_RE = re.compile(r"\A(?:0|[1-9][0-9]*)\Z", re.ASCII)
_MAX_RESOURCE_ID_DIGITS = 64


def _validate_explicit_path_and_paths_match(info_obj: Any, expected_path: str) -> Optional[str]:
    """
    R14 P0-07: Shared strict validator for explicit `path` AND `paths` fields on 115 folder/file info dicts.
    Returns None if valid (or absent), or an error code string if conflicting/malformed/mismatched.
    """
    if not isinstance(info_obj, dict):
        return "non_dict"
    norm_exp = "/" + "/".join(seg for seg in str(expected_path or "").strip().split("/") if seg)
    exp_segs = [s for s in norm_exp.split("/") if s]
    exp_name = exp_segs[-1] if exp_segs else ""
    fid = str(info_obj.get("file_id") or info_obj.get("fid") or "").strip()

    if "path" in info_obj and info_obj.get("path") is not None:
        raw_p = info_obj.get("path")
        if not isinstance(raw_p, str):
            return "invalid_path_type"
        if raw_p.strip():
            if "\\" in raw_p or "\x00" in raw_p or "\r" in raw_p or "\n" in raw_p or any(s in (".", "..") for s in raw_p.split("/")):
                return "unsafe_path"
            norm_rp = "/" + "/".join(seg for seg in raw_p.strip().split("/") if seg)
            if norm_rp != norm_exp:
                return "path_mismatch"

    if "paths" in info_obj and info_obj.get("paths") is not None:
        raw_paths = info_obj.get("paths")
        if not isinstance(raw_paths, list):
            return "invalid_paths_type"
        # R16 P0-07: Extract and validate outer `parent_id`/`pid` BEFORE walking `paths` so leaf entries
        # are ALWAYS cross-checked against outer `exp_parent_id` even when an ancestor entry omitted `file_id`!
        exp_parent_ids: List[str] = []
        for pk in ("parent_id", "pid"):
            if pk in info_obj and info_obj.get(pk) is not None and info_obj.get(pk) != "":
                np_outer = validate_nonneg_resource_id(info_obj.get(pk))
                if np_outer is None:
                    return "invalid_outer_parent_id"
                exp_parent_ids.append(np_outer)
        if len(set(exp_parent_ids)) > 1:
            return "outer_parent_id_conflict"
        exp_parent_id = exp_parent_ids[0] if exp_parent_ids else ""

        if raw_paths:
            segs: List[str] = []
            last_anc_id = "0"
            for idx, entry in enumerate(raw_paths):
                if not isinstance(entry, dict):
                    return "invalid_paths_entry"
                pe_ids: List[str] = []
                for idk in ("file_id", "fid", "cid", "category_id"):
                    if idk in entry and entry.get(idk) is not None and entry.get(idk) != "":
                        np = validate_nonneg_resource_id(entry.get(idk))
                        if np is None:
                            return "invalid_paths_entry_id"
                        pe_ids.append(np)
                if len(set(pe_ids)) > 1:
                    return "paths_entry_id_conflict"
                pe_id = pe_ids[0] if pe_ids else ""

                pe_names: List[str] = []
                for nk in ("file_name", "fn", "name", "n"):
                    if nk in entry and entry.get(nk) is not None:
                        if not isinstance(entry.get(nk), str):
                            return "invalid_paths_entry_name"
                        if entry[nk].strip():
                            pe_names.append(entry[nk])
                if len(set(pe_names)) > 1:
                    return "paths_entry_name_conflict"
                pe_name = pe_names[0] if pe_names else ""
                if pe_name and ("/" in pe_name or "\\" in pe_name or pe_name in (".", "..") or "\x00" in pe_name):
                    return "unsafe_paths_entry_name"

                if pe_id == "0":
                    if segs:
                        return "misplaced_root_in_paths"
                    for pk in ("parent_id", "pid"):
                        if pk in entry and entry.get(pk) is not None and entry.get(pk) != "":
                            rp = validate_nonneg_resource_id(entry.get(pk))
                            if rp is None or rp != "0":
                                return "invalid_root_parent_in_paths"
                    last_anc_id = "0"
                    continue

                # R15/R16 P0-07: Validate explicit `parent_id`/`pid` on EVERY non-root entry in `paths`
                # (BOTH ancestors AND the leaf self-entry!) against the running ancestor chain ID!
                pe_pids: List[str] = []
                for pk in ("parent_id", "pid"):
                    if pk in entry and entry.get(pk) is not None and entry.get(pk) != "":
                        np_pid = validate_nonneg_resource_id(entry.get(pk))
                        if np_pid is None:
                            return "invalid_paths_entry_parent_id"
                        pe_pids.append(np_pid)
                if len(set(pe_pids)) > 1:
                    return "paths_entry_parent_id_conflict"
                if pe_pids and last_anc_id and pe_pids[0] != last_anc_id:
                    return "paths_entry_parent_id_mismatch"
                if pe_pids and len(segs) >= 1 and pe_pids[0] == "0":
                    return "nonroot_ancestor_zero_parent"

                if fid and pe_id == fid:
                    if idx != len(raw_paths) - 1:
                        return "self_not_leaf_in_paths"
                    if pe_name and exp_name and pe_name != exp_name:
                        return "leaf_name_mismatch_in_paths"
                    # R16 P0-07: Independently cross-check leaf entry's explicit `parent_id`/`pid` against
                    # outer `info_obj.parent_id`/`pid` AND expected path depth even when preceding ancestor omitted ID!
                    if pe_pids:
                        if exp_parent_id and pe_pids[0] != exp_parent_id:
                            return "leaf_parent_id_mismatch"
                        if len(exp_segs) == 1 and pe_pids[0] != "0":
                            return "leaf_root_parent_mismatch"
                        if len(exp_segs) > 1 and pe_pids[0] == "0":
                            return "leaf_nonzero_parent_required"
                    break
                if pe_name:
                    segs.append(pe_name)
                last_anc_id = pe_id if pe_id else ""

            if exp_parent_id and last_anc_id and exp_parent_id != last_anc_id:
                return "paths_parent_id_conflict"
            derived = "/" + "/".join(segs + ([exp_name] if exp_name else []))
            if derived != norm_exp:
                return "paths_chain_mismatch"
    return None


def validate_positive_resource_id(value: Any) -> Optional[str]:
    """
    严格校验 115 单条正整数资源 ID（fid / file_id / 非根 cid）：
    - 在 str() 强转前明确拒绝 None、bool、float、bytes、dict/list/tuple/set 等容器类型；
    - 仅接受严格 ASCII 正整数 int (> 0) 或严格 ASCII 正十进制数字字符串 ^[1-9][0-9]*$
      （拒绝 '37,99' 复合 ID、'-1' 负数、'0'、''、含空白/换行、前导零及非 ASCII 数字）。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (dict, list, tuple, set, float, bytes, bytearray)):
        return None
    if type(value) is int:
        if value <= 0:
            return None
        s = str(value)
        return s if len(s) <= _MAX_RESOURCE_ID_DIGITS else None
    if isinstance(value, str):
        if len(value) <= _MAX_RESOURCE_ID_DIGITS and _POSITIVE_RESOURCE_ID_RE.fullmatch(value):
            return value
        return None
    return None


def _is_strict_single_positive_id(value: Any) -> bool:
    """严格判定给定值是否为合法单一正整数 ASCII 文件/目录 ID（仅接受 ^[1-9][0-9]*$）。"""
    return validate_positive_resource_id(value) is not None


is_strict_single_positive_id = _is_strict_single_positive_id


def validate_nonneg_resource_id(value: Any) -> Optional[str]:
    """严格校验 115 非负整数资源 ID（允许根目录 '0'/0 或严格正整数 ID，拒绝 bool/容器/复合 ID/负数/空白/非 ASCII）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (dict, list, tuple, set, float, bytes, bytearray)):
        return None
    if type(value) is int:
        if value < 0:
            return None
        s = str(value)
        return s if len(s) <= _MAX_RESOURCE_ID_DIGITS else None
    if isinstance(value, str):
        if len(value) <= _MAX_RESOURCE_ID_DIGITS and _NONNEG_RESOURCE_ID_RE.fullmatch(value):
            return value
        return None
    return None


def _validate_info_response_ids(data: Any, *, allow_root_zero: bool = False) -> bool:
    """
    严格校验 /open/folder/get_info 返回的 data 字典中所有显式存在的资源 ID 别名（file_id / fid / cid / category_id）：
    - 任一显式存在的 ID 非法（如 '37,99'、'-1'、'0' 非根、空白、非 ASCII、bool/容器）-> False；
    - 多个同时存在的别名规范化后不一致（如 fid='37', file_id='99'）-> False。
    """
    if not isinstance(data, dict):
        return False
    validator = validate_nonneg_resource_id if allow_root_zero else validate_positive_resource_id
    normalized: List[str] = []
    for key in ("file_id", "fid", "cid", "category_id"):
        if key in data and data[key] is not None:
            valid_id = validator(data[key])
            if valid_id is None:
                return False
            normalized.append(valid_id)
    if len(set(normalized)) > 1:
        return False
    return True


def _extract_raw_item_id(item: Dict[str, Any]) -> Tuple[Any, bool]:
    """
    提取并一致性核验条目中全部显式存在的资源 ID 别名（fid / file_id / cid / category_id）：
    - 若任一显式存在的别名值非法，或多个同时存在的别名规范化后不一致（如 fid="37", file_id="99"），
      返回 (None, True) 令上层立即判定非法，绝不悄悄忽略冲突别名！
    """
    id_keys = ("fid", "file_id", "cid", "category_id")
    present = []
    for key in id_keys:
        if key in item and item[key] is not None:
            present.append((key, item[key]))
    if not present:
        return None, False
    if len(present) == 1:
        return present[0][1], True

    normalized = []
    for _key, raw_val in present:
        valid_id = validate_positive_resource_id(raw_val)
        if valid_id is None:
            return None, True
        normalized.append(valid_id)
    if len(set(normalized)) != 1:
        return None, True
    return normalized[0], True


def _validate_item_id_aliases(item: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    严格校验条目全部资源 ID 别名（fid / file_id / cid / category_id）：
    - 无 ID 键 -> (None, 'invalid_item_id')
    - 任意显式存在的 ID 别名值非法 -> (None, 'invalid_item_id')
    - 多个同时存在的 ID 别名值不等（如 fid='37' 与 file_id='99'）-> (None, 'id_alias_conflict')
    """
    id_keys = ("fid", "file_id", "cid", "category_id")
    present = [(k, item[k]) for k in id_keys if k in item and item[k] is not None]
    if not present:
        return None, "invalid_item_id"

    normalized_ids = []
    for _k, raw_val in present:
        valid_id = validate_positive_resource_id(raw_val)
        if valid_id is None:
            return None, "invalid_item_id"
        normalized_ids.append(valid_id)

    if len(set(normalized_ids)) > 1:
        return None, "id_alias_conflict"
    return normalized_ids[0], None


def _parse_category_is_dir(raw_val: Any) -> Tuple[Optional[bool], bool]:
    """严格解析 115 条目类型字段 fc / file_category（'0'/0 -> dir=True, '1'/1 -> dir=False）。"""
    if isinstance(raw_val, bool):
        return None, False
    if type(raw_val) is int:
        if raw_val == 0:
            return True, True
        if raw_val == 1:
            return False, True
        return None, False
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if s == "0":
            return True, True
        if s == "1":
            return False, True
        return None, False
    return None, False


def _validate_item_type_aliases(item: Dict[str, Any]) -> Optional[str]:
    """
    严格校验条目中所有同时存在的类型别名（fc / file_category / is_dir）：
    - 任一显式提供但值非法 -> 返回 'invalid_item_type_field'；
    - 任意两个同时存在的别名语义矛盾（如 fc='1' 与 file_category='0'，或 fc='0' 与 is_dir=False）->
      立即返回 'type_alias_conflict'！
    """
    resolved_dirs = []
    for key in ("fc", "file_category"):
        if key in item and item[key] is not None and item[key] != "":
            is_dir_val, ok = _parse_category_is_dir(item[key])
            if not ok or is_dir_val is None:
                return "invalid_item_type_field"
            resolved_dirs.append(is_dir_val)

    if "is_dir" in item and item["is_dir"] is not None:
        raw_is_dir = item["is_dir"]
        if not isinstance(raw_is_dir, bool):
            return "invalid_item_type_field"
        resolved_dirs.append(raw_is_dir)

    if len(set(resolved_dirs)) > 1:
        return "type_alias_conflict"
    return None


def _parse_optional_nonneg_int(value: Any) -> Tuple[Optional[int], bool]:
    """严格解析可选非负整数（拒绝 bool、负数及非法非数字值）。返回 (parsed_or_none, is_valid)。"""
    if value is None or value == "":
        return None, True
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return (value, True) if value >= 0 else (None, False)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None, True
        if s.isascii() and s.isdigit() and len(s) <= _MAX_RESOURCE_ID_DIGITS:
            return int(s), True
        return None, False
    return None, False


def file_sha1(file_path):
    h = hashlib.sha1()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha1_digest(file_path):
    h = hashlib.sha1()
    with Path(file_path).open("rb") as f:
        for chunk in iter(lambda: f.read(128), b""):
            h.update(chunk)
            break
    return h.hexdigest()


def calculate_sha1(file_path):
    """计算文件的SHA1哈希值"""
    sha1 = hashlib.sha1()
    try:
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                sha1.update(chunk)
        return sha1.hexdigest()
    except FileNotFoundError:
        init.logger.error(f"错误：文件未找到 -> {file_path}")
        return None


def file_sha1_by_range(file_path, start, end):
    """计算文件从start到end（含end）的SHA1"""
    size = end - start + 1
    sha1 = hashlib.sha1()
    with open(file_path, "rb") as f:
        f.seek(start)
        data = f.read(size)
        sha1.update(data)
    return sha1.hexdigest()


def get_parent_paths(path):
    """
    获取路径的所有父级路径列表
    :param path: 输入路径，如 "/AV/rigeng/111/222"
    :return: 父级路径列表，如 ["/AV", "/AV/rigeng", "/AV/rigeng/111", "/AV/rigeng/111/222"]
    """
    normalized_path = os.path.normpath(path)
    parts = normalized_path.split(os.sep)
    if parts[0] == "":
        parts[0] = os.sep

    result = []
    current_path = parts[0] if parts[0] == os.sep else ""
    for part in parts[1:]:
        current_path = os.path.join(current_path, part)
        result.append(current_path)
    return result


class OpenAPI115FilesMixin:
    """115 OpenAPI 文件/目录管理、上传与媒体链接 Mixin。"""

    @handle_token_expiry
    def get_file_info(
        self,
        path: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        url = f"{self.base_url}/open/folder/get_info"
        params = {"path": path}
        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        if has_scope:
            bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
            if bound_headers is None:
                if getattr(init, "logger", None):
                    init.logger.warn(f"防跨账号护栏触发：get_file_info 发包前检测到账号变更 ({scope_reason})，path={path}")
                return None
            response = self._make_api_request("GET", url, params=params, headers=bound_headers)
        else:
            response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)
        if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
            return None

        from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if (
            isinstance(response, dict)
            and response.get("code") == 0
            and not is_explicit_api_error_or_truncated_deep(response)[0]
        ):
            data = response.get("data")
            allow_root = str(path or "").strip() == "/"
            if isinstance(data, dict) and not _validate_info_response_ids(data, allow_root_zero=allow_root):
                if getattr(init, "logger", None):
                    init.logger.warn(f"防异常文件 ID 护栏触发：get_file_info 返回非法或冲突资源 ID (path={path})")
                return None
            init.logger.debug(f"获取文件信息成功: {response}")
            return data
        else:
            init.logger.warn(f"获取文件信息失败: {response}")
            return None

    @handle_token_expiry
    def get_file_info_by_id(
        self,
        file_id: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        valid_fid = validate_nonneg_resource_id(file_id)
        if valid_fid is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"防异常文件 ID 护栏触发：get_file_info_by_id 拒绝非法 file_id={file_id!r}")
            return None
        url = f"{self.base_url}/open/folder/get_info"
        params = {"file_id": valid_fid}
        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        if has_scope:
            bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
            if bound_headers is None:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防跨账号护栏触发：get_file_info_by_id 发包前检测到账号变更 ({scope_reason})，file_id={valid_fid}"
                    )
                return None
            response = self._make_api_request("GET", url, params=params, headers=bound_headers)
        else:
            response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)
        if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
            return None

        from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if (
            isinstance(response, dict)
            and response.get("code") == 0
            and not is_explicit_api_error_or_truncated_deep(response)[0]
        ):
            data = response.get("data")
            if isinstance(data, dict) and not _validate_info_response_ids(data, allow_root_zero=(valid_fid == "0")):
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防异常文件 ID 护栏触发：get_file_info_by_id 返回非法或冲突资源 ID (file_id={valid_fid})"
                    )
                return None
            init.logger.debug(f"获取文件信息成功: {response}")
            return data
        else:
            init.logger.warn(f"获取文件信息失败: {response}")
            return None

    @handle_token_expiry
    def _get_file_info_strict_raw(
        self,
        params: Dict[str, Any],
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        url = f"{self.base_url}/open/folder/get_info"
        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        if has_scope:
            bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
            if bound_headers is None:
                return {"code": -1, "account_switched": True, "message": f"account_switched:{scope_reason}"}
            response = self._make_api_request("GET", url, params=params, headers=bound_headers)
        else:
            response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)
        if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
            return {"code": -1, "account_switched": True, "message": "account_switched"}
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        return response

    def get_file_info_strict(
        self,
        path_or_cid: str = "",
        *,
        path: Optional[str] = None,
        file_id: Optional[str] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Dict[str, Any]:
        """
        严格查询 115 文件/目录元数据，明确区分：
        - 明确存在 -> {'exists': True, 'not_found': False, 'data': <dict>, 'code': 0, 'message': ''}
        - 明确不存在 -> {'exists': False, 'not_found': True, 'data': None, 'code': <code>, 'message': <msg>}
        - 上游限流 -> 透传 RateLimitAPIError
        - 其他接口/网络/鉴权/格式异常 -> 抛出 FileInfoFetchError（绝不返回 None 混淆“不存在”与“查询失败”）
        """
        if path is not None:
            params: Dict[str, Any] = {"path": str(path).strip()}
        elif file_id is not None:
            valid_fid = validate_nonneg_resource_id(file_id)
            if valid_fid is None:
                raise ValueError(f"非法 file_id: {file_id!r}")
            params = {"file_id": valid_fid}
        else:
            raw = str(path_or_cid or "").strip()
            if not raw:
                raise ValueError("path_or_cid 不能为空")
            if raw.startswith("/"):
                params = {"path": raw}
            else:
                valid_fid = validate_nonneg_resource_id(path_or_cid)
                if valid_fid is None:
                    raise ValueError(f"非法 file_id: {path_or_cid!r}")
                params = {"file_id": valid_fid}

        try:
            has_scope = bool(str(expected_account_fp or "").strip()) or (
                isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
            )
            if has_scope:
                response = self._get_file_info_strict_raw(
                    params,
                    expected_account_fp=expected_account_fp,
                    expected_token_version=expected_token_version,
                )
            else:
                response = self._get_file_info_strict_raw(params)
        except RateLimitAPIError:
            raise
        except Exception as e:
            # R15 P1-07: Log raw exception privately; NEVER leak upstream filenames/pick_codes/messages/params!
            if getattr(init, "logger", None):
                init.logger.warn(f"查询 115 元数据异常 ({params}): {e}")
            raise FileInfoFetchError("查询 115 元数据发生网络或客户端异常") from e

        if not isinstance(response, dict):
            raise FileInfoFetchError("查询 115 元数据失败（上游响应为空或非字典）")
        if response.get("account_switched") is True:
            raise FileInfoFetchError("查询 115 元数据中断：账号已切换")

        from app.core.open_115_auth import (
            _API_ERROR_CODE_KEYS,
            _is_positive_api_flag,
            _is_truthy_truncation_flag,
            _parse_api_code,
            is_explicit_api_error_or_truncated_deep,
            is_explicit_truncated_response,
        )

        # R14/R15 P0-06 + P1-08: Parse EVERY present code alias in `_API_ERROR_CODE_KEYS` using length-guarded
        # `_parse_api_code` so unparseable codes (`code="!"`, 5000-digit strings), conflicting aliases
        # (`code=20003, errno=500`), or unknown alias codes (`errcode=12345`) NEVER fall through to `not_found`!
        parsed_codes: List[int] = []
        has_invalid_code_alias = False
        raw_code = None
        for ck in _API_ERROR_CODE_KEYS:
            if ck in response and response.get(ck) is not None and response.get(ck) != "":
                if raw_code is None:
                    raw_code = response.get(ck)
                pc = _parse_api_code(response.get(ck))
                if pc is None:
                    has_invalid_code_alias = True
                else:
                    parsed_codes.append(pc)

        distinct_nonzero_codes = {c for c in parsed_codes if c != 0}
        has_code_conflict = len(distinct_nonzero_codes) > 1 or (bool(distinct_nonzero_codes) and 0 in parsed_codes)
        if has_invalid_code_alias or has_code_conflict:
            code_int: Optional[int] = None
        elif len(distinct_nonzero_codes) == 1:
            code_int = next(iter(distinct_nonzero_codes))
        elif parsed_codes:
            code_int = 0
        else:
            code_int = None

        msg = str(response.get("message") or response.get("error") or "").strip()

        resp_is_bad, _resp_bad_reason = is_explicit_api_error_or_truncated_deep(response)
        if code_int == 0 and not has_invalid_code_alias and not has_code_conflict and not resp_is_bad:
            data = response.get("data")
            allow_root = params.get("path") == "/" or params.get("file_id") == "0"
            if (
                isinstance(data, dict)
                and not is_explicit_api_error_or_truncated_deep(data)[0]
                and (data.get("file_id") is not None or data.get("fid") is not None)
                and _validate_info_response_ids(data, allow_root_zero=allow_root)
            ):
                return {
                    "status": "ok",
                    "exists": True,
                    "not_found": False,
                    "data": data,
                    "code": 0,
                    "message": "",
                }
            # R13 P1-07: Never echo raw upstream `data` dict (which may contain file_name/pick_code) into FileInfoFetchError!
            raise FileInfoFetchError("查询 115 元数据返回不完整、截断或含非法资源 ID")
        if is_explicit_truncated_response(response)[0] or (
            isinstance(response.get("data"), dict) and is_explicit_truncated_response(response["data"])[0]
        ):
            # R15 P1-07: Never echo `_resp_bad_reason` (may carry upstream `message`/`error` dict with fn/pc)!
            if getattr(init, "logger", None):
                init.logger.warn(f"查询 115 元数据返回截断状态 ({_resp_bad_reason[:160]})")
            raise FileInfoFetchError("查询 115 元数据返回截断或不完整状态")

        # R14/R15/R16 P0-06: Recursively verify the ENTIRE response tree before classifying `not_found`:
        # Reject immediately if ANY top-level or nested dict/list carries:
        # 1) any resource identity (`file_id`/`fid`/`cid`/`category_id`/`pick_code`/`pc`/`sha1`);
        # 2) any positive existence flag (`state=True/1`, `ok=True/1`, `exists=True/1`, or `not_found` present & not True);
        # 3) any truncation/incomplete flag or container nesting depth > 8;
        # 4) any invalid, conflicting, or non-not-found error code alias (`errno=500`, `err_code=12345`, `code="!"`).
        def _has_not_found_contradiction_deep(root_obj: Any, *, max_depth: int = 8) -> bool:
            seen_nf_codes: set = set()

            def _walk_nf(node: Any, depth: int) -> bool:
                if depth < 0:
                    return True
                if isinstance(node, dict):
                    if is_explicit_truncated_response(node)[0]:
                        return True
                    for ik in ("file_id", "fid", "cid", "category_id", "id", "pick_code", "pc", "sha1"):
                        if ik in node and node.get(ik) not in (None, ""):
                            return True
                    if "state" in node and _is_positive_api_flag(node.get("state")):
                        return True
                    if "ok" in node and _is_positive_api_flag(node.get("ok")):
                        return True
                    if "exists" in node and _is_truthy_truncation_flag(node.get("exists")):
                        return True
                    if "not_found" in node and node.get("not_found") is not True:
                        return True
                    if isinstance(node.get("status"), str) and node["status"].strip().lower() in ("ok", "exists", "found", "success"):
                        return True
                    for ck in _API_ERROR_CODE_KEYS:
                        if ck in node and node.get(ck) is not None and node.get(ck) != "":
                            pc = _parse_api_code(node.get(ck))
                            if pc is None or pc not in _FILE_NOT_FOUND_CODES:
                                return True
                            seen_nf_codes.add(pc)
                    if len(seen_nf_codes) > 1:
                        return True
                    for v in node.values():
                        if isinstance(v, (dict, list, tuple)):
                            if _walk_nf(v, depth - 1):
                                return True
                    return False
                if isinstance(node, (list, tuple)):
                    for item in node:
                        if isinstance(item, (dict, list, tuple)):
                            if _walk_nf(item, depth - 1):
                                return True
                    return False
                return False

            return _walk_nf(root_obj, max_depth)

        _STRICT_MSG_NOT_FOUND_HINTS = ("不存在", "找不到", "已删除", "no such file", "folder does not exist", "file not found")
        if (
            not has_invalid_code_alias
            and not has_code_conflict
            and code_int not in _FILE_AUTH_OR_SERVER_CODES
            and not _has_not_found_contradiction_deep(response)
        ):
            msg_low = msg.lower()
            is_known_nf = (code_int in _FILE_NOT_FOUND_CODES) or (
                not parsed_codes and any(h in msg_low for h in _STRICT_MSG_NOT_FOUND_HINTS)
            )
            if is_known_nf:
                return {
                    "status": "not_found",
                    "exists": False,
                    "not_found": True,
                    "data": None,
                    "code": code_int if code_int is not None else raw_code,
                    "message": "",
                }

        # R14 P1-07: Log raw upstream error privately, NEVER leak upstream `message`/`error` dict (`fn`/`pc`) into exception text!
        if getattr(init, "logger", None):
            init.logger.warn(f"查询 115 元数据失败 (code={code_int!r}, message={msg[:160]!r})")
        raise FileInfoFetchError(
            f"查询 115 元数据失败（code={code_int if code_int is not None else 'invalid'}）"
        )

    get_file_info_checked = get_file_info_strict

    @staticmethod
    def _normalize_file_ids_csv(file_ids: Union[str, int, Iterable[Any]]) -> str:
        """
        严格校验并规范化单条或批量 file_ids 为去重后的逗号分隔正整数 CSV：
        - 单条标量 (str/int) 必须为纯 ASCII 单一正整数 ^[1-9][0-9]*$（拒绝 '37,99' 复合 ID、'-1'、'0'、空白、非 ASCII）；
        - 可迭代集合中的每一项均须独立通过 ^[1-9][0-9]*$ 校验，任一项非法即整批原子拒绝返回 ''！
        """
        if file_ids is None or isinstance(file_ids, (bool, float, dict, bytes, bytearray)):
            return ""
        if isinstance(file_ids, (str, int)):
            valid = validate_positive_resource_id(file_ids)
            return valid if valid is not None else ""
        try:
            raw_items = list(file_ids)
        except TypeError:
            return ""
        if not raw_items:
            return ""
        seen = set()
        cleaned: List[str] = []
        for item in raw_items:
            valid = validate_positive_resource_id(item)
            if valid is None:
                return ""
            if valid not in seen:
                seen.add(valid)
                cleaned.append(valid)
        return ",".join(cleaned)

    @staticmethod
    def _is_openapi_state_ok(response: Any) -> bool:
        """R12/R13 P1-04/P1-05: Fail-first recursive check rejecting ANY outer OR nested `data` dict/list error or truncation flag."""
        from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

        if not isinstance(response, dict):
            return False
        if is_explicit_api_error_or_truncated_deep(response)[0]:
            return False
        if response.get("state") is True:
            return True
        return response.get("code") == 0

    @staticmethod
    def _extract_openapi_error(response: Any, default_msg: str = "115 API 调用失败") -> str:
        if isinstance(response, dict):
            msg = str(response.get("message") or response.get("error") or "").strip()
            code = response.get("code")
            if msg and code not in (None, 0, "0"):
                return f"{msg} (code={code})"
            if msg:
                return msg
            if code not in (None, 0, "0"):
                return f"{default_msg} (code={code})"
        return default_msg

    @handle_token_expiry
    def _move_files_by_ids_raw(
        self,
        ids_csv: str,
        to_cid_str: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：按 ID 移动文件发包前检测到账号变更 ({scope_reason})，file_ids={ids_csv}"
                )
            return False, f"账号已切换，中止移动 ({scope_reason})"
        url = f"{self.base_url}/open/ufile/move"
        data = {
            "file_ids": ids_csv,
            "to_cid": to_cid_str,
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 移动文件成功: file_ids={ids_csv} -> to_cid={to_cid_str}")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "移动文件失败")
        init.logger.warn(f"按 ID 移动文件失败: file_ids={ids_csv} -> to_cid={to_cid_str}, err={err_msg}")
        return False, err_msg

    def move_files_by_ids(
        self,
        file_ids: Union[str, int, Iterable[Any]],
        to_cid: Union[str, int],
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Tuple[bool, str]:
        """按严格校验后的单条或批量 file_ids 移动到目标目录 to_cid，支持账号指纹与版本绑定，返回 (ok, err_msg)。"""
        ids_csv = self._normalize_file_ids_csv(file_ids)
        if not ids_csv:
            return False, "file_ids 非法或为空（仅允许严格 ASCII 正整数 ID）"
        to_cid_str = validate_nonneg_resource_id(to_cid)
        if to_cid_str is None:
            return False, "to_cid 非法或为空（仅允许 '0' 或严格 ASCII 正整数 ID）"
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            return False, f"账号已切换，中止移动 ({scope_reason})"
        res = self._move_files_by_ids_raw(
            ids_csv,
            to_cid_str,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    move_files = move_files_by_ids

    @handle_token_expiry
    def move_file(self, source_path, target_path):
        """移动文件或目录"""
        src_file_info = self.get_file_info(source_path)
        if not isinstance(src_file_info, dict) or not _validate_info_response_ids(src_file_info, allow_root_zero=False):
            init.logger.warn(f"获取源文件信息失败或包含非法 ID: {src_file_info}")
            return False
        file_id = validate_positive_resource_id(src_file_info.get("file_id"))
        if not file_id:
            init.logger.warn(f"获取源文件有效 file_id 失败: {src_file_info}")
            return False

        dst_file_info = self.get_file_info(target_path)
        allow_dst_root = str(target_path or "").strip() == "/"
        if not isinstance(dst_file_info, dict) or not _validate_info_response_ids(dst_file_info, allow_root_zero=allow_dst_root):
            init.logger.warn(f"获取目标文件信息失败或包含非法 ID: {dst_file_info}")
            return False
        to_cid = validate_nonneg_resource_id(dst_file_info.get("file_id")) if allow_dst_root else validate_positive_resource_id(dst_file_info.get("file_id"))
        if to_cid is None:
            init.logger.warn(f"获取目标目录有效 file_id 失败: {dst_file_info}")
            return False

        url = f"{self.base_url}/open/ufile/move"
        data = {
            "file_ids": file_id,
            "to_cid": to_cid,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response) and response.get("state") is True:
            init.logger.info(f"文件移动成功: [{source_path}] -> [{target_path}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件移动失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    def _bind_file_op_headers(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        *,
        enforce_zero_version: bool = False,
    ) -> Tuple[Optional[Dict[str, str]], str]:
        """在执行重命名/删除/建目录等高危文件写操作前原子核验账号指纹与版本并获取绑定请求头。"""
        resolver = getattr(self, "_resolve_bound_headers", None)
        if callable(resolver):
            return resolver(
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
                enforce_zero_version=enforce_zero_version,
            )
        return self._get_headers(), "ok"

    def _file_op_scope_ok(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        *,
        enforce_zero_version: bool = False,
    ) -> Tuple[bool, str]:
        checker = getattr(self, "_assert_account_scope_unchanged", None)
        if callable(checker):
            return checker(
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
                enforce_zero_version=enforce_zero_version,
            )
        return True, "ok"

    def _resolve_dir_op_scope(
        self,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Tuple[str, int, bool, Optional[str]]:
        """
        统一解析目录创建链路（单层与递归）的账号范围快照，返回 (eff_fp, eff_ver, enforce_zero, err_reason)：
        - 若调用方显式传入 expected_account_fp 或 expected_token_version（不为 None）：
          * 显式传入空 fp（"" / 空白 / 非 str）或非正整数 ver（<=0 / bool）-> 立即 fail-closed 拒绝！
          * 立即校验与当前账号及任何外层线程局部绑定作用域完全一致！
        - 若调用方未显式传入（两者均为 None）：
          * 若当前线程已存在绑定作用域，沿用并核验该作用域；
          * 否则锁定入口快照 (cur_fp, cur_ver, enforce_zero=True)——有有效凭据时锁定当前账号，
            空凭据时亦锁定 ("", 0) 防止中途授权 B 越权建目录！
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        cur_ver, cur_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        explicit_fp = expected_account_fp is not None
        explicit_ver = expected_token_version is not None

        if explicit_fp or explicit_ver:
            if explicit_fp:
                if type(expected_account_fp) is not str or not expected_account_fp.strip():
                    return "", 0, True, "empty_account_credentials"
                eff_fp = expected_account_fp.strip()
            else:
                eff_fp = cur_fp
                if not eff_fp:
                    return "", 0, True, "empty_account_credentials"

            if explicit_ver:
                if isinstance(expected_token_version, bool) or type(expected_token_version) is not int or expected_token_version <= 0:
                    return "", 0, True, "invalid_token_version"
                eff_ver = expected_token_version
                enforce_zero = False
            else:
                eff_ver = cur_ver
                enforce_zero = True

            ok_s, s_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            if not ok_s:
                return "", 0, True, s_reason
            return eff_fp, eff_ver, enforce_zero, None

        active_fn = getattr(self, "_active_bound_scope", None)
        active = active_fn() if callable(active_fn) else None
        if active is not None:
            eff_fp = str(active.get("fp") or "")
            eff_ver = int(active.get("ver", 0))
            enforce_zero = bool(active.get("enforce_zero", True))
            ok_s, s_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            if not ok_s:
                return "", 0, True, s_reason
            return eff_fp, eff_ver, enforce_zero, None

        return cur_fp, cur_ver, True, None

    @handle_token_expiry
    def rename(
        self,
        old_name,
        new_name,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """重命名文件或目录（支持账号指纹与版本绑定，切号立即中止发包）。"""
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：rename 前检测到账号变更 ({scope_reason})，拒绝重命名 [{old_name}]")
            return False

        file_info = self.get_file_info(old_name)
        if not isinstance(file_info, dict) or not _validate_info_response_ids(file_info, allow_root_zero=False):
            init.logger.warn(f"获取文件信息失败或包含非法 ID: {file_info}")
            return False
        file_id = validate_positive_resource_id(file_info.get("file_id"))
        if not file_id:
            init.logger.warn(f"获取文件有效 file_id 失败: {file_info}")
            return False

        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：rename 发包前检测到账号变更 ({scope_reason})，中止重命名")
            return False

        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": file_id,
            "file_name": new_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response) and response.get("state") is True:
            init.logger.info(f"文件重命名成功: [{old_name}] -> [{new_name}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件重命名失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return False

    @handle_token_expiry
    def _rename_file_by_id_raw(
        self,
        file_id_str: str,
        new_name_str: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        valid_fid = validate_positive_resource_id(file_id_str)
        if valid_fid is None:
            return False, f"非法 file_id: {file_id_str!r}"
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：按 ID 重命名发包前检测到账号变更 ({scope_reason})，file_id={valid_fid}"
                )
            return False, f"账号已切换，中止重命名 ({scope_reason})"
        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": valid_fid,
            "file_name": new_name_str,
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 重命名成功: file_id={valid_fid} -> [{new_name_str}]")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "重命名失败")
        init.logger.warn(f"按 ID 重命名失败: file_id={valid_fid} -> [{new_name_str}], err={err_msg}")
        return False, err_msg

    def rename_file_by_id_with_detail(
        self,
        file_id: Union[str, int],
        new_name: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Tuple[bool, str]:
        """按严格校验的单一正整数 file_id 重命名文件或目录，支持账号指纹与版本绑定，返回清晰的 (ok, err_msg)。"""
        fid_str = validate_positive_resource_id(file_id)
        name_str = str(new_name or "").strip()
        if fid_str is None:
            return False, "file_id 非法或为空（仅允许单一正整数 ID）"
        if not name_str:
            return False, "new_name 不能为空"
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            return False, f"账号已切换，中止重命名 ({scope_reason})"
        res = self._rename_file_by_id_raw(
            fid_str,
            name_str,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    @handle_token_expiry
    def rename_by_id(
        self,
        file_id,
        old_name,
        new_name,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """重命名文件或目录（严格校验单一正整数 file_id 并支持账号指纹与版本绑定）"""
        valid_fid = validate_positive_resource_id(file_id)
        if valid_fid is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"防异常文件 ID 护栏触发：rename_by_id 拒绝非法 file_id={file_id!r}")
            return False
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：rename_by_id 发包前检测到账号变更 ({scope_reason})，中止重命名")
            return False
        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": valid_fid,
            "file_name": new_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response) and response.get("state") is True:
            init.logger.info(f"文件重命名成功: [{old_name}] -> [{new_name}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件重命名失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return False

    @handle_token_expiry
    def get_file_list(self, params):
        """获取指定目录下的所有文件"""
        from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response

        url = f"{self.base_url}/open/ufile/files"
        response = self._make_api_request("GET", url, params=params, headers=self._get_headers())
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if (
            isinstance(response, dict)
            and response.get("code") == 0
            and not is_explicit_api_error_response(response)[0]
            and not is_explicit_truncated_response(response)[0]
        ):
            init.logger.debug(f"获取文件列表成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取文件列表失败: {response}")
            return None

    @handle_token_expiry
    def _get_file_list_raw_response(self, params):
        """底层获取文件列表完整响应（保留 count 等分页元数据），统一严查全部上游显式错误与截断标志（R12 P1-04/P1-07）。"""
        from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response

        url = f"{self.base_url}/open/ufile/files"
        response = self._make_api_request("GET", url, params=params, headers=self._get_headers())
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if (
            isinstance(response, dict)
            and response.get("code") == 0
            and not is_explicit_api_error_response(response)[0]
            and not is_explicit_truncated_response(response)[0]
        ):
            return response
        init.logger.warn(f"获取文件列表失败: {response}")
        return None

    def _fetch_file_list_page_with_meta(
        self, params: Dict[str, Any]
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[int], Optional[str], bool]:
        """
        拉取单页文件列表并返回 (items, declared_count, error_reason, from_dict)：
        - 若测试在实例或子类上显式覆盖了 get_file_list，则兼容 list 或 {'count': N, 'data': [...]} 返回；
        - 常规路径调用 _get_file_list_raw_response 完整保留上游 count 元数据并严查响应外层显式错误、截断与 data 为 list。
        """
        from app.core.open_115_auth import is_explicit_api_error_response, is_explicit_truncated_response

        custom_list = (
            "get_file_list" in getattr(self, "__dict__", {})
            or getattr(type(self), "get_file_list", None) is not OpenAPI115FilesMixin.get_file_list
        )
        if custom_list:
            raw = self.get_file_list(params)
            if isinstance(raw, dict):
                raw_err, raw_err_reason = is_explicit_api_error_response(raw)
                if raw_err:
                    return None, None, raw_err_reason or "api_list_error", True
                raw_trunc, raw_trunc_reason = is_explicit_truncated_response(raw)
                if raw_trunc:
                    return None, None, raw_trunc_reason or "api_list_truncated", True
                items = raw.get("data")
                if not isinstance(items, list):
                    return None, None, "invalid_data_type", True
                cnt, cnt_ok = _parse_optional_nonneg_int(raw.get("count"))
                if not cnt_ok:
                    return None, None, "invalid_count", True
                return items, cnt, None, True
            if isinstance(raw, list):
                return raw, None, None, False
            return None, None, "get_file_list_failed", False

        resp = self._get_file_list_raw_response(params)
        if not isinstance(resp, dict) or resp.get("code") != 0:
            return None, None, "api_list_failed", True
        resp_err, resp_err_reason = is_explicit_api_error_response(resp)
        if resp_err:
            return None, None, resp_err_reason or "api_list_error", True
        resp_trunc, resp_trunc_reason = is_explicit_truncated_response(resp)
        if resp_trunc:
            return None, None, resp_trunc_reason or "api_list_truncated", True
        items = resp.get("data")
        if not isinstance(items, list):
            return None, None, "invalid_data_type", True
        cnt, cnt_ok = _parse_optional_nonneg_int(resp.get("count"))
        if not cnt_ok:
            return None, None, "invalid_count", True
        return items, cnt, None, True

    @staticmethod
    def _validate_strict_dir_item_metadata(
        item: Any,
        *,
        expected_parent_cid: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        严格校验目录列表单条记录元数据（R12 P1-04 + P1-01），返回 (valid_fid, error_code_or_None)：
        0. 拒绝非 dict 及携带条目级显式错误字段（ok=False, state=False/0/0.0, err_code=1, error=... 等）；
        1. 必须为 dict 且全部同时存在的资源 ID 别名（fid / file_id / cid / category_id）均合法且一致，
           出现冲突（如 fid="37", file_id="99"）立即返回 id_alias_conflict；
        2. 全部同时存在的类型别名（fc / file_category / is_dir）若合法性异常或语义矛盾
           （如 fc="1", file_category="0"），立即返回 type_alias_conflict；
        3. 必须具备非空字符串文件名（fn / file_name）；若 fn 与 file_name 同时存在且不相等，
           直接返回 conflicting_filename_alias；
        4. 若携带 pid / parent_id，必须为合法非负整数且两别名一致；
           当 expected_parent_cid 非空（直接列目录模式）时，若条目 pid 与查询目录 cid 不一致，
           立即返回 parent_cid_mismatch！
        """
        from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

        if not isinstance(item, dict):
            return None, "invalid_item_type"
        item_bad, item_bad_reason = is_explicit_api_error_or_truncated_deep(item)
        if item_bad:
            return None, item_bad_reason or "item_explicit_error"

        fid, id_err = _validate_item_id_aliases(item)
        if id_err or not fid:
            return None, id_err or "invalid_item_id"

        type_err = _validate_item_type_aliases(item)
        if type_err:
            return None, type_err

        present_names: List[str] = []
        for nk in ("fn", "file_name", "name", "n"):
            if nk in item and item[nk] is not None:
                if not isinstance(item[nk], str):
                    return None, "invalid_filename"
                if item[nk].strip():
                    present_names.append(item[nk])
        if not present_names:
            return None, "missing_filename"
        if len(set(present_names)) > 1:
            return None, "conflicting_filename_alias"

        pid_val: Optional[str] = None
        parent_val: Optional[str] = None
        if "pid" in item and item["pid"] is not None and item["pid"] != "":
            pid_val = validate_nonneg_resource_id(item["pid"])
            if pid_val is None:
                return None, "invalid_item_pid"
        if "parent_id" in item and item["parent_id"] is not None and item["parent_id"] != "":
            parent_val = validate_nonneg_resource_id(item["parent_id"])
            if parent_val is None:
                return None, "invalid_item_pid"
        if pid_val is not None and parent_val is not None and pid_val != parent_val:
            return None, "conflicting_parent_cid"

        eff_pid = pid_val if pid_val is not None else parent_val
        if expected_parent_cid is not None and eff_pid is not None and eff_pid != expected_parent_cid:
            return None, "parent_cid_mismatch"

        return fid, None

    def get_file_list_page_checked(
        self,
        cid: Union[str, int] = "0",
        *,
        offset: int = 0,
        limit: int = 1150,
        file_type: Optional[int] = None,
        show_dir: Optional[int] = 1,
        enforce_parent_cid: bool = True,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Dict[str, Any]:
        """
        严格单页目录条目查询（保留上游 count 分页总数 + 严格条目元数据校验 + 全程账号范围复核）：
        - 校验 cid（非负整数）、offset（>=0）、limit（>=1）；
        - 校验上游响应包含合法非负整数 count，且 data 为 list；
        - 校验每条记录具备合法正整数资源 ID、非空文件名（且 fn/file_name 别名无矛盾）、
          合法且与查询目录 cid 匹配的 pid（enforce_parent_cid=True 时）；
        - 检测短页截断与中途切号，任何异常一律 fail-closed 返回 ok=False, items=[]！
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        start_ver, start_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        eff_fp = str(expected_account_fp or "").strip() or start_fp
        eff_ver = int(expected_token_version) if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0) else start_ver
        enforce_zero = not (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0) and not str(expected_account_fp or "").strip()

        def _scope_still_valid() -> bool:
            ok_s, _ = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            return ok_s

        if not _scope_still_valid():
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "account_switched": True,
                "error": "account_switched",
            }

        cid_valid = validate_nonneg_resource_id(cid)
        if cid_valid is None:
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "error": f"invalid_cid:{cid!r}",
            }
        try:
            if isinstance(offset, bool) or isinstance(limit, bool):
                raise ValueError("bool pagination arg")
            off = int(offset)
            lim = int(limit)
            if off < 0 or lim <= 0:
                raise ValueError("negative/zero pagination arg")
        except (TypeError, ValueError):
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "error": "invalid_pagination_args",
            }

        params: Dict[str, Any] = {
            "cid": cid_valid,
            "offset": off,
            "limit": lim,
        }
        if file_type is not None:
            params["type"] = file_type
        if show_dir is not None:
            params["show_dir"] = show_dir

        try:
            page_items, declared_count, err, _from_dict = self._fetch_file_list_page_with_meta(params)
        except RateLimitAPIError:
            raise
        except Exception as e:
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "error": f"exception:{type(e).__name__}",
            }

        if not _scope_still_valid():
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "account_switched": True,
                "error": "account_switched",
            }

        if err or page_items is None:
            return {
                "ok": False,
                "items": [],
                "count": declared_count,
                "has_more": False,
                "truncated": False,
                "error": err or "list_failed",
            }

        if declared_count is None:
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": True,
                "error": "missing_count",
            }

        validated_items: List[Dict[str, Any]] = []
        seen_ids = set()
        exp_parent = cid_valid if enforce_parent_cid else None
        for item in page_items:
            fid, item_err = self._validate_strict_dir_item_metadata(
                item,
                expected_parent_cid=exp_parent,
            )
            if item_err or not fid:
                return {
                    "ok": False,
                    "items": [],
                    "count": declared_count,
                    "has_more": False,
                    "truncated": False,
                    "error": item_err or "invalid_item",
                }
            if fid in seen_ids:
                return {
                    "ok": False,
                    "items": [],
                    "count": declared_count,
                    "has_more": False,
                    "truncated": True,
                    "error": "duplicate_item_id_in_page",
                }
            seen_ids.add(fid)
            validated_items.append(item)

        returned_n = len(validated_items)
        if off + returned_n > declared_count:
            return {
                "ok": False,
                "items": [],
                "count": declared_count,
                "has_more": False,
                "truncated": True,
                "error": "returned_exceeds_count",
            }

        has_more = (off + returned_n) < declared_count
        if has_more and (returned_n == 0 or returned_n < lim):
            return {
                "ok": False,
                "items": [],
                "count": declared_count,
                "has_more": True,
                "truncated": True,
                "error": "short_page_truncated",
            }

        if not _scope_still_valid():
            return {
                "ok": False,
                "items": [],
                "count": None,
                "has_more": False,
                "truncated": False,
                "account_switched": True,
                "error": "account_switched",
            }

        return {
            "ok": True,
            "items": validated_items,
            "count": declared_count,
            "has_more": has_more,
            "truncated": False,
            "error": "",
        }

    def get_file_list_all_pages(
        self,
        cid: Union[str, int],
        *,
        file_type: Optional[int] = None,
        show_dir: Optional[int] = 1,
        page_limit: int = 1000,
        limit: Optional[int] = None,
        max_pages: int = 500,
        raise_on_incomplete: bool = False,
        strict: bool = True,
        _allow_bare_list_mock: bool = False,
        enforce_parent_cid: Optional[bool] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        完整分页拉取指定目录的全部条目，校验上游 count、跨页漂移、条目元数据（文件名/别名/父目录）、
        稳定条目 ID、游标推进与全程账号范围未切换：
        - strict=True（默认，同步与清理强制开启）：
          1) 每一页均必须包含合法非负整数 count（缺失立即判定不完整）；
          2) 后续页 count 若与首页不一致（例如 3→4 漂移）立即判定不完整；
          3) 每条记录校验合法正整数 ID、非空文件名（fn/file_name 无矛盾）、合法 pid（直接列目录时 pid==cid）；
          4) 分页前、每页返回后与最终返回前复核账号指纹与版本，中途切号立即清空累计结果返回 ([], False)；
          5) 最终去重条目总数必须严格等于稳定声明的 count 才返回 complete=True；
        - 任何不完整情况在 raise_on_incomplete=True 时抛出 SyncDirFetchError，否则返回 (all_items, False)。
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        start_ver, start_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        has_explicit_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        eff_fp = str(expected_account_fp or "").strip() or start_fp
        eff_ver = (
            int(expected_token_version)
            if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)
            else start_ver
        )
        enforce_zero = not has_explicit_scope

        def _scope_still_valid() -> bool:
            ok_s, _ = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            return ok_s

        cid_valid = validate_nonneg_resource_id(cid)
        cid_str = cid_valid if cid_valid is not None else str(cid if cid is not None else "").strip()
        eff_limit = max(1, int(limit if limit is not None else page_limit))
        eff_max_pages = max(1, int(max_pages))
        eff_enforce_parent = (
            bool(enforce_parent_cid)
            if enforce_parent_cid is not None
            else (show_dir == 1 and file_type is None)
        )
        offset = 0
        all_items: List[Dict[str, Any]] = []
        seen_fids = set()
        declared_count: Optional[int] = None
        saw_dict_page = False

        def _fail(reason: str, *, clear_items: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
            if clear_items:
                all_items.clear()
            if raise_on_incomplete:
                raise SyncDirFetchError(reason)
            if getattr(init, "logger", None):
                init.logger.warn(f"目录全量分页拉取不完整 (cid={cid_str}): {reason}")
            return all_items, False

        if not _scope_still_valid():
            return _fail("account_switched", clear_items=True)

        if strict and cid_valid is None:
            return _fail(f"目录 CID 非法 (cid={cid!r})", clear_items=True)

        exp_parent = cid_valid if (strict and eff_enforce_parent) else None

        for page_idx in range(1, eff_max_pages + 1):
            if not _scope_still_valid():
                return _fail("account_switched", clear_items=True)
            params: Dict[str, Any] = {
                "cid": cid_str,
                "limit": eff_limit,
                "offset": offset,
            }
            if file_type is not None:
                params["type"] = file_type
            if show_dir is not None:
                params["show_dir"] = show_dir

            try:
                page_items, page_count, err, from_dict = self._fetch_file_list_page_with_meta(params)
            except RateLimitAPIError:
                raise
            except Exception as e:
                return _fail(f"获取目录 cid={cid_str} 第 {page_idx} 页文件列表异常: {e}")

            if not _scope_still_valid():
                return _fail("account_switched", clear_items=True)

            if err or page_items is None:
                return _fail(f"获取目录 cid={cid_str} 第 {page_idx} 页文件列表失败 ({err})")

            if from_dict:
                saw_dict_page = True
            require_count = strict and (from_dict or not _allow_bare_list_mock)
            if require_count and page_count is None:
                return _fail(f"目录 cid={cid_str} 第 {page_idx} 页缺少上游 count 分页总数元数据")

            if page_count is not None:
                if declared_count is None:
                    declared_count = page_count
                elif page_count != declared_count:
                    return _fail(
                        f"目录 cid={cid_str} 第 {page_idx} 页声明总数发生漂移 ({declared_count} -> {page_count})"
                    )

            new_in_page = 0
            for item in page_items:
                if not isinstance(item, dict):
                    return _fail(f"目录 cid={cid_str} 第 {page_idx} 页包含非法非字典条目", clear_items=True)
                if strict:
                    fid, item_err = self._validate_strict_dir_item_metadata(
                        item,
                        expected_parent_cid=exp_parent,
                    )
                    if item_err or not fid:
                        return _fail(
                            f"目录 cid={cid_str} 第 {page_idx} 页条目元数据校验失败 ({item_err})",
                            clear_items=True,
                        )
                else:
                    raw_id, has_id_key = _extract_raw_item_id(item)
                    fid = validate_positive_resource_id(raw_id) if has_id_key else None
                    if not fid and has_id_key and not isinstance(raw_id, (bool, dict, list, tuple, set)):
                        fid = str(raw_id).strip()
                if fid:
                    if fid in seen_fids:
                        continue
                    seen_fids.add(fid)
                all_items.append(item)
                new_in_page += 1

            if len(page_items) > 0 and new_in_page == 0:
                return _fail(f"目录 cid={cid_str} 第 {page_idx} 页全部为重复条目或分页游标停滞（offset={offset}）")

            if len(page_items) == 0 or len(page_items) < eff_limit:
                if not _scope_still_valid():
                    return _fail("account_switched", clear_items=True)
                if strict and (saw_dict_page or not _allow_bare_list_mock) and declared_count is None:
                    return _fail(f"目录 cid={cid_str} 缺少上游声明 count，无法确认列表完整性")
                if declared_count is not None and len(all_items) != declared_count:
                    return _fail(
                        f"目录 cid={cid_str} 去重后条目数 ({len(all_items)}) 与上游声明 count ({declared_count}) 不一致"
                    )
                return all_items, True

            if declared_count is not None:
                if len(all_items) > declared_count:
                    return _fail(
                        f"目录 cid={cid_str} 累计去重条目数 ({len(all_items)}) 超出上游声明 count ({declared_count})"
                    )
                if len(all_items) == declared_count:
                    if not _scope_still_valid():
                        return _fail("account_switched", clear_items=True)
                    return all_items, True

            if page_idx >= eff_max_pages:
                return _fail(f"目录 cid={cid_str} 分页数量超过安全上限（{eff_max_pages} 页），清单被截断")

            offset += len(page_items)

        if not _scope_still_valid():
            return _fail("account_switched", clear_items=True)
        if strict and (saw_dict_page or not _allow_bare_list_mock) and declared_count is None:
            return _fail(f"目录 cid={cid_str} 缺少上游声明 count，无法确认列表完整性")
        if declared_count is not None and len(all_items) != declared_count:
            return _fail(
                f"目录 cid={cid_str} 去重后条目数 ({len(all_items)}) 与上游声明 count ({declared_count}) 不一致"
            )
        return all_items, True

    @staticmethod
    def _extract_created_dir_cid_checked(response: Any) -> Tuple[str, bool]:
        """
        R14 P0-08: Extract created directory CID from `/open/folder/add` response, returning
        `(cid_str, had_invalid_or_conflict)`. Any conflicting alias (e.g. `file_id="61", cid="63"`)
        or invalid ID MUST set `had_invalid_or_conflict=True` so callers fail closed!
        """
        if not isinstance(response, dict):
            return "", True
        # R15 P0-08: Unify ALL ID aliases across BOTH top-level `response` AND nested `data`
        # (including `category_id`) so split conflicts (`top.cid="63"` vs `data.file_id="61"`)
        # and category conflicts (`data.file_id="61"` vs `data.category_id="63"`) ALWAYS fail closed!
        all_raw: List[Any] = []
        data = response.get("data")
        if isinstance(data, dict):
            for key in ("file_id", "cid", "fid", "id", "category_id"):
                if key in data and data.get(key) is not None and data.get(key) != "":
                    all_raw.append(data.get(key))
        for key in ("file_id", "cid", "fid", "category_id"):
            if key in response and response.get(key) is not None and response.get(key) != "":
                all_raw.append(response.get(key))
        if all_raw:
            normalized: List[str] = []
            for raw in all_raw:
                val = validate_positive_resource_id(raw)
                if val is None:
                    return "", True
                normalized.append(val)
            if len(set(normalized)) != 1:
                return "", True
            return normalized[0], False
        return "", False

    @classmethod
    def _extract_created_dir_cid(cls, response: Any) -> str:
        cid, bad = cls._extract_created_dir_cid_checked(response)
        return "" if bad else cid

    @staticmethod
    def _is_valid_create_dir_pid(pid: Any) -> bool:
        """校验创建目录父级 pid：拒绝 bool/容器/空/复合 ID（含逗号）/负数/空白/非 ASCII。"""
        if pid is None or isinstance(pid, (bool, float, dict, list, tuple, set, bytes, bytearray)):
            return False
        if type(pid) is int:
            return pid >= 0 and len(str(pid)) <= _MAX_RESOURCE_ID_DIGITS
        if isinstance(pid, str):
            if not pid or len(pid) > _MAX_RESOURCE_ID_DIGITS:
                return False
            if "," in pid or pid.startswith("-") or any(ch.isspace() for ch in pid):
                return False
            if not pid.isascii():
                return False
            return True
        return False

    @handle_token_expiry
    def _create_directory_raw(
        self,
        pid,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ):
        """底层创建目录接口（全程绑定账号快照与锁内请求头），返回 (ok, created_new, dir_cid) 或 40140125 响应供装饰器刷新重试。"""
        if not self._is_valid_create_dir_pid(pid):
            if getattr(init, "logger", None):
                init.logger.warn(f"防异常目录 ID 护栏触发：_create_directory_raw 拒绝非法 pid={pid!r}")
            return False, False, ""

        eff_fp, eff_ver, enforce_zero, scope_err = self._resolve_dir_op_scope(
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if scope_err:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：_create_directory_raw 发包前检测到账号异常/变更 ({scope_err})，file_name={file_name}"
                )
            return False, False, ""

        bound_headers, bind_reason = self._bind_file_op_headers(
            expected_account_fp=eff_fp,
            expected_token_version=eff_ver,
            enforce_zero_version=enforce_zero,
        )
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：_create_directory_raw 构建请求头前检测到账号变更 ({bind_reason})，file_name={file_name}"
                )
            return False, False, ""

        url = f"{self.base_url}/open/folder/add"
        data = {
            "pid": pid,
            "file_name": file_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if not self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)[0]:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：_create_directory_raw 响应后检测到账号变更，file_name={file_name}")
            return False, False, ""

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if isinstance(response, dict) and response.get("code") == 20004:
            from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep
            resp_data = response.get("data")
            if isinstance(resp_data, dict) and is_explicit_api_error_or_truncated_deep(resp_data)[0]:
                init.logger.warn(f"目录已存在响应含 data 错误标志: {response}")
                return False, False, ""
            dir_cid, cid_bad = self._extract_created_dir_cid_checked(response)
            if cid_bad:
                init.logger.warn(f"目录已存在响应含非法或冲突 file_id/cid: {response}")
                return False, False, ""
            init.logger.info(f"目录已存在: {file_name}")
            return True, False, dir_cid
        if isinstance(response, dict) and response.get("code") == 0 and self._is_openapi_state_ok(response):
            dir_cid, cid_bad = self._extract_created_dir_cid_checked(response)
            if cid_bad:
                init.logger.warn(f"目录创建响应含非法或冲突 file_id/cid，fail-closed 拒认: {response}")
                return False, False, ""
            init.logger.info(f"目录创建成功: {file_name}" + (f" (cid={dir_cid})" if dir_cid else ""))
            return True, True, dir_cid
        else:
            init.logger.warn(f"目录创建失败: {response}")
            return False, False, ""

    def create_directory_with_id(
        self,
        pid,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Tuple[bool, bool, str]:
        """创建目录并返回 (ok, created_new, dir_cid)：仅 code==0 新建时 created_new=True（支持账号范围绑定）。"""
        eff_fp, eff_ver, enforce_zero, scope_err = self._resolve_dir_op_scope(
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if scope_err:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：create_directory_with_id 拒绝执行 ({scope_err})")
            return False, False, ""
        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        pass_fp = expected_account_fp if expected_account_fp is not None else (eff_fp if eff_fp else None)
        pass_ver = expected_token_version if expected_token_version is not None else (eff_ver if eff_ver > 0 else None)
        if callable(scope_ctx_fn):
            try:
                with scope_ctx_fn(eff_fp, eff_ver, enforce_zero_version=enforce_zero):
                    res = self._create_directory_raw(
                        pid,
                        file_name,
                        expected_account_fp=pass_fp,
                        expected_token_version=pass_ver,
                    )
            except NonRetryableAPIError as err:
                if getattr(err, "code", None) == "account_switched":
                    return False, False, ""
                raise
        else:
            res = self._create_directory_raw(
                pid,
                file_name,
                expected_account_fp=pass_fp,
                expected_token_version=pass_ver,
            )
        if isinstance(res, tuple):
            if len(res) >= 3:
                ok, created_new, dir_cid = bool(res[0]), bool(res[1]), str(res[2] or "").strip()
                self.last_created_dir_cid = dir_cid if created_new else ""
                return ok, created_new, dir_cid
            if len(res) == 2:
                return bool(res[0]), bool(res[1]), ""
        return False, False, ""

    def create_directory_with_status(
        self,
        pid,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Tuple[bool, bool]:
        """创建目录并返回 (ok, created_new)：仅 code==0 新建时为 (True, True)，code==20004 已存在时为 (True, False)。"""
        ok, created_new, _ = self.create_directory_with_id(
            pid,
            file_name,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        return ok, created_new

    def create_directory(
        self,
        pid,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> bool:
        """创建目录（向后兼容返回 bool，支持账号范围绑定）"""
        ok, _ = self.create_directory_with_status(
            pid,
            file_name,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        return bool(ok)

    def create_dir_for_file_with_id(
        self,
        download_path,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Tuple[bool, bool, str]:
        """
        在 download_path 下创建目录并直接返回底层新建响应中的 (ok, created_new, dir_cid)：
        - 全程锁定入口账号快照（支持显式传入 expected_account_fp/expected_token_version，空凭据立即 fail-closed）；
        - 若 /open/folder/add 响应未提供有效 dir_cid，则如实返回 ""，绝不按路径二次查询冒充创建 CID。
        """
        eff_fp, eff_ver, enforce_zero, scope_err = self._resolve_dir_op_scope(
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if scope_err:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：create_dir_for_file_with_id 拒绝执行 ({scope_err})")
            return False, False, ""

        is_default_get_info = (
            "get_file_info" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_info", None) is OpenAPI115FilesMixin.get_file_info
        )
        is_default_create_id = (
            "create_directory_with_id" not in getattr(self, "__dict__", {})
            and getattr(type(self), "create_directory_with_id", None) is OpenAPI115FilesMixin.create_directory_with_id
        )
        pass_fp = expected_account_fp if expected_account_fp is not None else (eff_fp if eff_fp else None)
        pass_ver = expected_token_version if expected_token_version is not None else (eff_ver if eff_ver > 0 else None)

        def _exec() -> Tuple[bool, bool, str]:
            if not self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)[0]:
                return False, False, ""
            if is_default_get_info and (eff_fp or eff_ver > 0):
                file_info = self.get_file_info(
                    download_path,
                    expected_account_fp=eff_fp,
                    expected_token_version=eff_ver if eff_ver > 0 else 0,
                )
            else:
                file_info = self.get_file_info(download_path)
            if not self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)[0]:
                return False, False, ""
            if not isinstance(file_info, dict) or not file_info.get("file_id"):
                init.logger.warn(f"获取目录信息失败: {file_info}")
                return False, False, ""
            if is_default_get_info and not _validate_info_response_ids(
                file_info,
                allow_root_zero=(str(download_path or "").strip() == "/"),
            ):
                init.logger.warn(f"获取父目录信息返回非法 ID: {file_info}")
                return False, False, ""
            parent_cid = str(file_info["file_id"]).strip()
            if not self._is_valid_create_dir_pid(parent_cid):
                init.logger.warn(f"获取父目录信息返回非法 pid: {parent_cid!r}")
                return False, False, ""
            if is_default_create_id:
                return self.create_directory_with_id(
                    parent_cid,
                    file_name,
                    expected_account_fp=pass_fp,
                    expected_token_version=pass_ver,
                )
            return self.create_directory_with_id(parent_cid, file_name)

        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        if callable(scope_ctx_fn):
            try:
                with scope_ctx_fn(eff_fp, eff_ver, enforce_zero_version=enforce_zero):
                    return _exec()
            except NonRetryableAPIError as err:
                if getattr(err, "code", None) == "account_switched":
                    return False, False, ""
                raise
        return _exec()

    def create_dir_for_file_with_status(
        self,
        download_path,
        file_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Tuple[bool, bool]:
        """在 download_path 下创建目录并返回 (ok, created_new)（支持账号范围绑定）。"""
        ok, created_new, _ = self.create_dir_for_file_with_id(
            download_path,
            file_name,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        return ok, created_new

    def create_dir_for_file(
        self,
        path,
        floder_name,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> bool:
        """创建子目录（向后兼容返回 bool，支持账号范围绑定）"""
        ok, _ = self.create_dir_for_file_with_status(
            path,
            floder_name,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        return bool(ok)

    def create_dir_recursive_with_proof(
        self,
        path,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        R13 P0-07 / P0-08: 递归创建目录并返回请求级创建证明 `{"path", "cid", "parent_cid", "existed"}`（零并发共享属性串扰）：
        - 仅在明确确认目标/父目录不存在（`not_found=True`）时触发 mkdir，上游 HTTP 500/接口错误立即 fail-closed 拒建；
        - 每层父目录复查均校验完整父链 `expected_parent_fid`、目录类型、名称与深度，严防 `parent_id` 漂移挂到异目录！
        """
        eff_fp, eff_ver, enforce_zero, scope_err = self._resolve_dir_op_scope(
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if scope_err:
            raise NonRetryableAPIError(
                f"防跨账号护栏触发：递归创建目录前账号状态异常 ({scope_err})",
                code="account_switched" if scope_err in ("account_switched", "token_version_changed") else scope_err,
            )

        is_default_get_info = (
            "get_file_info" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_info", None) is OpenAPI115FilesMixin.get_file_info
        )
        is_default_create_dir = (
            "create_directory" not in getattr(self, "__dict__", {})
            and getattr(type(self), "create_directory", None) is OpenAPI115FilesMixin.create_directory
        )
        pass_fp = expected_account_fp if expected_account_fp is not None else (eff_fp if eff_fp else None)
        pass_ver = expected_token_version if expected_token_version is not None else (eff_ver if eff_ver > 0 else None)

        def _assert_scope(stage: str) -> None:
            ok_s, s_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            if not ok_s:
                if getattr(init, "logger", None):
                    init.logger.warn(f"防跨账号护栏触发：create_dir_recursive ({stage}) 检测到账号切换 ({s_reason})，中止建目录")
                raise NonRetryableAPIError(
                    f"检测到账号已切换，中止递归创建目录 ({s_reason})",
                    code="account_switched",
                )

        def _get_info_layer(target_p: str):
            _assert_scope(f"before_get_info:{target_p}")
            if is_default_get_info:
                try:
                    strict_res = self.get_file_info_strict(
                        path=target_p,
                        expected_account_fp=eff_fp if (eff_fp or eff_ver > 0) else "",
                        expected_token_version=(eff_ver if eff_ver > 0 else 0),
                    )
                except FileInfoFetchError as fe:
                    _assert_scope(f"after_get_info_err:{target_p}")
                    raise NonRetryableAPIError(f"查询目录状态失败，拒绝触发建目录: {target_p}") from fe
                _assert_scope(f"after_get_info:{target_p}")
                if strict_res.get("exists") is True:
                    return strict_res.get("data")
                return None
            info = self.get_file_info(target_p)
            _assert_scope(f"after_get_info:{target_p}")
            return info

        def _validate_ancestor_info(
            info_obj: Any,
            expected_seg_path: str,
            *,
            expected_parent_fid: Optional[str] = None,
        ) -> str:
            """R13 P0-07: 递归建目录每层父目录均校验上游状态、名称、ID、类型、父链与深度一致，防止挂到异目录！"""
            from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

            if not isinstance(info_obj, dict) or not info_obj.get("file_id"):
                raise NonRetryableAPIError(f"获取父目录信息失败，无法创建子目录: {expected_seg_path}")
            if is_explicit_api_error_or_truncated_deep(info_obj)[0]:
                raise NonRetryableAPIError(f"父目录信息返回异常或截断状态，拒绝创建子目录: {expected_seg_path}")
            if is_default_get_info and not _validate_info_response_ids(
                info_obj,
                allow_root_zero=(str(expected_seg_path or "").strip() == "/"),
            ):
                raise NonRetryableAPIError(f"父目录返回非法 ID，无法创建子目录: {expected_seg_path}")
            exp_seg = os.path.basename(expected_seg_path.rstrip("/"))
            if exp_seg:
                seg_names = []
                for nk in ("file_name", "fn", "name", "n"):
                    if nk in info_obj and info_obj.get(nk) is not None:
                        if not isinstance(info_obj.get(nk), str):
                            raise NonRetryableAPIError(f"父目录名称类型非法，拒绝创建子目录: {expected_seg_path}")
                        if info_obj[nk].strip():
                            seg_names.append(info_obj[nk])
                if len(set(seg_names)) > 1:
                    raise NonRetryableAPIError(f"父目录名称别名冲突，拒绝创建子目录: {expected_seg_path}")
                if seg_names and seg_names[0] != exp_seg:
                    raise NonRetryableAPIError(f"父目录名称与请求路径不匹配，拒绝创建子目录: {expected_seg_path}")
            type_err = _validate_item_type_aliases(info_obj)
            if type_err:
                raise NonRetryableAPIError(f"父目录类型字段冲突，拒绝创建子目录: {expected_seg_path}")
            raw_fcs = [
                str(info_obj.get(k)).strip()
                for k in ("fc", "file_category")
                if info_obj.get(k) not in (None, "") and not isinstance(info_obj.get(k), bool)
            ]
            if any(v == "1" for v in raw_fcs) or info_obj.get("is_dir") is False:
                raise NonRetryableAPIError(f"父路径是文件而非目录，拒绝创建子目录: {expected_seg_path}")
            # 校验显式 parent_id/pid 一致性与路径深度 + 期望父链 ID
            explicit_pids = []
            for pk in ("parent_id", "pid"):
                if pk in info_obj and info_obj.get(pk) is not None and info_obj.get(pk) != "":
                    norm_pid = validate_nonneg_resource_id(info_obj.get(pk))
                    if norm_pid is None:
                        raise NonRetryableAPIError(f"父目录 parent_id 字段非法，拒绝创建子目录: {expected_seg_path}")
                    explicit_pids.append(norm_pid)
            if len(set(explicit_pids)) > 1:
                raise NonRetryableAPIError(f"父目录 parent_id/pid 别名冲突，拒绝创建子目录: {expected_seg_path}")
            if explicit_pids:
                seg_depth = len([s for s in str(expected_seg_path or "").split("/") if s])
                if seg_depth == 1 and explicit_pids[0] != "0":
                    raise NonRetryableAPIError(f"一级父目录返回非根 parent_id，拒绝创建子目录: {expected_seg_path}")
                if seg_depth > 1 and explicit_pids[0] == "0":
                    raise NonRetryableAPIError(f"多级父目录返回根 parent_id=0，拒绝创建子目录: {expected_seg_path}")
                if expected_parent_fid is not None and explicit_pids[0] != str(expected_parent_fid).strip():
                    raise NonRetryableAPIError(f"父目录 parent_id 与上层目录链不一致，拒绝创建子目录: {expected_seg_path}")
            # R14 P0-07: Validate explicit `path` AND `paths` chain on every ancestor segment!
            anc_path_err = _validate_explicit_path_and_paths_match(info_obj, expected_seg_path)
            if anc_path_err:
                raise NonRetryableAPIError(f"父目录路径链校验失败 ({anc_path_err})，拒绝创建子目录: {expected_seg_path}")
            parent_fid = str(info_obj["file_id"]).strip()
            if not self._is_valid_create_dir_pid(parent_fid):
                raise NonRetryableAPIError(f"父目录 ID 非法，无法创建子目录: {expected_seg_path}")
            return parent_fid

        def _create_layer_with_id(parent_pid, dir_name: str, full_item: str) -> Tuple[bool, bool, str]:
            _assert_scope(f"before_create:{full_item}")
            if is_default_create_dir:
                ok_c, new_c, cid_c = self.create_directory_with_id(
                    parent_pid,
                    dir_name,
                    expected_account_fp=pass_fp,
                    expected_token_version=pass_ver,
                )
            else:
                ok_c = bool(self.create_directory(parent_pid, dir_name))
                new_c = False
                cid_c = ""
            _assert_scope(f"after_create:{full_item}")
            return bool(ok_c), bool(new_c), str(cid_c or "")

        created_leaf_info: Dict[str, Any] = {"path": str(path or ""), "cid": "", "parent_cid": "", "existed": False}

        def _exec_recursive() -> None:
            res = _get_info_layer(path)
            if res:
                existing_fid = _validate_ancestor_info(res, path)
                created_leaf_info["cid"] = existing_fid
                created_leaf_info["parent_cid"] = str(res.get("parent_id") or res.get("pid") or "").strip()
                created_leaf_info["existed"] = True
                init.logger.info(f"[{path}]目录已存在！")
                return
            path_list = get_parent_paths(path)
            last_path = ""
            last_fid: Optional[str] = None
            ancestor_fids: Dict[str, str] = {"": "0"}
            parent_of_path: Dict[str, str] = {}
            for index, item in enumerate(path_list):
                parent_of_path[item] = "" if index == 0 else path_list[index - 1]
                expected_parent_for_item = "0" if index == 0 else ancestor_fids.get(parent_of_path[item])
                res = _get_info_layer(item)
                if res:
                    last_fid = _validate_ancestor_info(
                        res,
                        item,
                        expected_parent_fid=expected_parent_for_item,
                    )
                    ancestor_fids[item] = last_fid
                    last_path = item
                else:
                    if index == 0:
                        root_name = item[1:] if item.startswith("/") else item
                        created, created_new, new_cid = _create_layer_with_id(0, root_name, item)
                        if not created:
                            raise NonRetryableAPIError(f"创建目录失败: {item}")
                        # R15 P0-08: Every newly created ancestor/leaf layer MUST carry an explicit CID proof!
                        if is_default_create_dir and created_new and not new_cid:
                            raise NonRetryableAPIError(f"创建目录响应缺少有效 file_id 证明，拒绝继续创建子目录: {item}")
                        created_leaf_info["cid"] = new_cid
                        created_leaf_info["parent_cid"] = "0"
                        last_fid = new_cid or None
                        if new_cid:
                            ancestor_fids[item] = new_cid
                        time.sleep(1)
                        _assert_scope(f"after_sleep:{item}")
                        last_path = item
                    else:
                        file_info = _get_info_layer(last_path)
                        expected_grandparent_fid = ancestor_fids.get(parent_of_path.get(last_path, ""))
                        parent_fid = _validate_ancestor_info(
                            file_info,
                            last_path,
                            expected_parent_fid=expected_grandparent_fid,
                        )
                        if last_fid and parent_fid != last_fid:
                            raise NonRetryableAPIError(f"父目录重新查询 ID 漂移，拒绝创建子目录: {item}")
                        ancestor_fids[last_path] = parent_fid
                        created, created_new, new_cid = _create_layer_with_id(parent_fid, os.path.basename(item), item)
                        if not created:
                            raise NonRetryableAPIError(f"创建目录失败: {item}")
                        if is_default_create_dir and created_new and not new_cid:
                            raise NonRetryableAPIError(f"创建目录响应缺少有效 file_id 证明: {item}")
                        created_leaf_info["cid"] = new_cid
                        created_leaf_info["parent_cid"] = parent_fid
                        last_fid = new_cid or None
                        if new_cid:
                            ancestor_fids[item] = new_cid
                        time.sleep(1)
                        _assert_scope(f"after_sleep:{item}")
                        last_path = item

            init.logger.info(f"目录[{path}]创建成功！")

        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        if callable(scope_ctx_fn):
            with scope_ctx_fn(eff_fp, eff_ver, enforce_zero_version=enforce_zero):
                _exec_recursive()
        else:
            _exec_recursive()
        proof = dict(created_leaf_info)
        self._last_created_recursive_dir_info = proof
        return proof

    def create_dir_recursive(
        self,
        path,
        *,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ):
        """
        递归创建目录（委托 `create_dir_recursive_with_proof` 执行，保持向后兼容无返回值语义）。
        """
        self.create_dir_recursive_with_proof(
            path,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )

    @handle_token_expiry
    def _delete_files_by_ids_raw(
        self,
        ids_csv: str,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：删除文件发包前检测到账号变更 ({scope_reason})，file_ids={ids_csv}"
                )
            return False, f"账号已切换，中止删除 ({scope_reason})"
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": ids_csv}
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 删除文件或目录至回收站成功: file_ids={ids_csv}")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "删除文件或目录失败")
        init.logger.warn(f"按 ID 删除文件或目录失败: file_ids={ids_csv}, err={err_msg}")
        return False, err_msg

    def delete_files_by_ids(
        self,
        file_ids: Union[str, int, Iterable[Any]],
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Tuple[bool, str]:
        """按严格校验后的单条或批量 file_ids 删除文件或目录至 115 回收站，支持账号指纹与版本绑定，返回 (ok, err_msg)。"""
        ids_csv = self._normalize_file_ids_csv(file_ids)
        if not ids_csv:
            return False, "file_ids 非法或为空（仅允许严格 ASCII 正整数 ID）"
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            return False, f"账号已切换，中止删除 ({scope_reason})"
        res = self._delete_files_by_ids_raw(
            ids_csv,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    delete_files = delete_files_by_ids

    @handle_token_expiry
    def delet_file(
        self,
        file_ids,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """删除文件或目录（严格校验单一或列表正整数 file_ids，发包前在 _token_lock 内核验账号指纹与版本，切号立即中止发包）。"""
        ids_csv = self._normalize_file_ids_csv(file_ids)
        if not ids_csv:
            if getattr(init, "logger", None):
                init.logger.warn(f"防异常文件 ID 护栏触发：delet_file 拒绝非法 file_ids={file_ids!r}")
            return False
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：delet_file 发包前检测到账号变更 ({scope_reason})，拒绝删除 file_ids={ids_csv}"
                )
            return False
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": ids_csv}
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件或目录删除成功: {ids_csv}")
            return True
        else:
            init.logger.warn(f"文件或目录删除失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return False

    def _batch_delete_files(
        self,
        fid_list,
        batch_size=100,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """
        分批删除文件（全程绑定账号指纹与版本）：
        - 每批及每次重试发包前均原子复核账号范围，一旦检测到切号立即中止剩余所有批次，绝不向新账号发删文件请求！
        """
        if not fid_list:
            return {"deleted_ids": [], "failed_ids": [], "deleted_count": 0, "failed_count": 0}

        scope_fn = getattr(self, "_current_account_cache_scope", None)
        start_ver, start_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        has_explicit = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        eff_fp = str(expected_account_fp or "").strip() or start_fp
        eff_ver = (
            int(expected_token_version)
            if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)
            else start_ver
        )
        enforce_zero = not has_explicit

        is_default_delet = (
            "delet_file" not in getattr(self, "__dict__", {})
            and getattr(type(self), "delet_file", None) is OpenAPI115FilesMixin.delet_file
        )

        raw_fids = list(fid_list)
        if is_default_delet:
            validated_fids: List[str] = []
            seen_v = set()
            for raw_fid in raw_fids:
                valid = validate_positive_resource_id(raw_fid)
                if valid is None:
                    if getattr(init, "logger", None):
                        init.logger.warn(f"防异常文件 ID 护栏触发：_batch_delete_files 拒绝非法 fid={raw_fid!r}")
                    return {
                        "deleted_ids": [],
                        "failed_ids": [str(x) for x in raw_fids],
                        "deleted_count": 0,
                        "failed_count": len(raw_fids),
                    }
                if valid not in seen_v:
                    seen_v.add(valid)
                    validated_fids.append(valid)
            fid_list = validated_fids
        else:
            cleaned_fids: List[str] = []
            seen_c = set()
            for raw_fid in raw_fids:
                if raw_fid is None or isinstance(raw_fid, (bool, float, dict, list, tuple, set)):
                    return {
                        "deleted_ids": [],
                        "failed_ids": [str(x) for x in raw_fids],
                        "deleted_count": 0,
                        "failed_count": len(raw_fids),
                    }
                s = str(raw_fid)
                if not s or "," in s or s.startswith("-") or any(ch.isspace() for ch in s):
                    return {
                        "deleted_ids": [],
                        "failed_ids": [str(x) for x in raw_fids],
                        "deleted_count": 0,
                        "failed_count": len(raw_fids),
                    }
                if s not in seen_c:
                    seen_c.add(s)
                    cleaned_fids.append(s)
            fid_list = cleaned_fids

        total_files = len(fid_list)

        ok_init_scope, init_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
        if not ok_init_scope:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：_batch_delete_files 入口检测到账号变更 ({init_reason})，中止全部删除")
            return {
                "deleted_ids": [],
                "failed_ids": list(fid_list),
                "deleted_count": 0,
                "failed_count": len(fid_list),
                "account_switched": True,
            }

        init.logger.info(f"准备分批删除 {total_files} 个文件，每批 {batch_size} 个")

        pass_ver = eff_ver if (isinstance(eff_ver, int) and eff_ver > 0) else 0

        deleted_ids = []
        failed_ids = []
        switched_abort = False

        for i in range(0, total_files, batch_size):
            batch = fid_list[i : i + batch_size]
            batch_num = (i // batch_size) + 1
            total_batches = (total_files + batch_size - 1) // batch_size

            ok_batch_scope, batch_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
            if not ok_batch_scope:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防跨账号护栏触发：第 {batch_num}/{total_batches} 批删除前检测到账号变更 ({batch_reason})，立即中止剩余批次"
                    )
                failed_ids.extend(fid_list[i:])
                switched_abort = True
                break

            init.logger.info(f"正在执行第 {batch_num}/{total_batches} 批删除操作，共 {len(batch)} 个文件")
            file_ids = ",".join(batch)

            max_retries = 5
            batch_ok = False
            for attempt in range(max_retries):
                ok_att_scope, att_reason = self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)
                if not ok_att_scope:
                    if getattr(init, "logger", None):
                        init.logger.warn(
                            f"防跨账号护栏触发：第 {batch_num} 批重试前检测到账号变更 ({att_reason})，中止重试"
                        )
                    switched_abort = True
                    break
                if is_default_delet:
                    result = self.delet_file(
                        batch,
                        expected_account_fp=eff_fp,
                        expected_token_version=pass_ver,
                    )
                else:
                    result = self.delet_file(file_ids)
                if result is True:
                    init.logger.info(f"第 {batch_num} 批删除成功")
                    batch_ok = True
                    break
                if not self._file_op_scope_ok(eff_fp, eff_ver, enforce_zero_version=enforce_zero)[0]:
                    switched_abort = True
                    break
                if attempt < max_retries - 1:
                    sleep_time = (attempt + 1) * 3
                    init.logger.warn(f"第 {batch_num} 批删除失败，{sleep_time}秒后进行第 {attempt + 2} 次重试...")
                    time.sleep(sleep_time)
                else:
                    init.logger.error(f"第 {batch_num} 批删除在 {max_retries} 次尝试后最终失败: {result}")

            if batch_ok:
                deleted_ids.extend(batch)
            elif switched_abort:
                failed_ids.extend(fid_list[i:])
                break
            else:
                failed_ids.extend(batch)

            if i + batch_size < total_files:
                time.sleep(2)

        res = {
            "deleted_ids": deleted_ids,
            "failed_ids": failed_ids,
            "deleted_count": len(deleted_ids),
            "failed_count": len(failed_ids),
        }
        if switched_abort:
            res["account_switched"] = True
        return res

    @handle_token_expiry
    def delete_single_file(
        self,
        path,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """删除单个文件（严格校验单一正整数 file_id 并支持账号指纹与版本绑定）"""
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：delete_single_file 前检测到账号变更 ({scope_reason})，中止删除")
            return None
        is_default_get_info = (
            "get_file_info" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_info", None) is OpenAPI115FilesMixin.get_file_info
        )
        if is_default_get_info and (expected_account_fp or (isinstance(expected_token_version, int) and expected_token_version > 0)):
            file_info = self.get_file_info(
                path,
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
            )
        else:
            file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or not _validate_info_response_ids(file_info, allow_root_zero=False):
            return None
        valid_fid = validate_positive_resource_id(file_info.get("file_id"))
        if not valid_fid:
            if getattr(init, "logger", None):
                init.logger.warn(f"防异常文件 ID 护栏触发：delete_single_file 拒绝非法 file_id={file_info.get('file_id')!r}")
            return None
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"防跨账号护栏触发：delete_single_file 发包前检测到账号变更 ({scope_reason})，中止删除")
            return None
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": [valid_fid]}
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件(夹)删除成功: {path}")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件(夹)删除失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def _upload_file_raw(self, **kwargs):
        """底层上传实现，返回 (is_upload, bingo) 或 40140125 响应供装饰器刷新重试。"""
        target = kwargs.get("target")
        is_default_get_info = (
            "get_file_info" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_info", None) is OpenAPI115FilesMixin.get_file_info
        )
        file_info = self.get_file_info(target)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取目标目录信息失败: {file_info}")
            return False, False
        raw_cid = file_info.get("file_id")
        if is_default_get_info:
            valid_target_cid = validate_nonneg_resource_id(raw_cid)
            if valid_target_cid is None:
                init.logger.warn(f"获取目标目录信息返回非法 ID: {file_info}")
                return False, False
        else:
            if not self._is_valid_create_dir_pid(raw_cid):
                init.logger.warn(f"获取目标目录信息返回非法 ID: {file_info}")
                return False, False
            valid_target_cid = str(raw_cid)
        target = f"U_1_{valid_target_cid}"
        url = f"{self.base_url}/open/upload/init"
        if not kwargs.get("sign_key") and not kwargs.get("sign_val"):
            data = {
                "file_name": kwargs.get("file_name", ""),
                "file_size": kwargs.get("file_size", 0),
                "target": target,
                "fileid": kwargs.get("fileid", ""),
            }
        else:
            data = {
                "file_name": kwargs.get("file_name", ""),
                "file_size": kwargs.get("file_size", 0),
                "target": target,
                "fileid": kwargs.get("fileid", ""),
                "sign_key": kwargs.get("sign_key"),
                "sign_val": kwargs.get("sign_val"),
            }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        from app.core.open_115_auth import is_explicit_api_error_response

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        up_is_err, up_err_reason = is_explicit_api_error_response(response)
        if isinstance(response, dict) and response.get("code") == 0 and not up_is_err:
            resp_data = response.get("data") or {}
            if not isinstance(resp_data, dict) or is_explicit_api_error_response(resp_data)[0]:
                init.logger.warn(f"上传初始化返回异常数据结构: {resp_data!r}")
                return False, False
            init.logger.info(resp_data)
            if resp_data.get("sign_key") and resp_data.get("sign_check") and kwargs.get("request_times") == 1:
                sign_check = resp_data["sign_check"].split("-")
                sign_val = file_sha1_by_range(
                    kwargs.get("file_path", ""),
                    int(sign_check[0]),
                    int(sign_check[1]),
                ).upper()
                return self._upload_file_raw(
                    file_name=kwargs.get("file_name", ""),
                    file_size=kwargs.get("file_size", 0),
                    target=kwargs.get("target"),
                    fileid=kwargs.get("fileid", ""),
                    file_path=kwargs.get("file_path", ""),
                    sign_key=resp_data["sign_key"],
                    sign_val=sign_val,
                    request_times=2,
                )
            if resp_data.get("status") != 2:
                callback_params = resp_data.get("callback", {})
                if callback_params:
                    token_info = self.get_upload_token()
                    if not token_info:
                        init.logger.warn("获取上传token失败")
                        return False, False
                    access_key_id = token_info["AccessKeyId"]
                    access_key_secret = token_info["AccessKeySecret"]
                    security_token = token_info["SecurityToken"]
                    endpoint = token_info["endpoint"]
                    bucket = resp_data["bucket"]
                    object_key = resp_data["object"]
                    region = "cn-shenzhen"
                    callback_body_str = callback_params.get("callback", "{}")
                    callback_vars_str = callback_params.get("callback_var", "{}")

                    callback = base64.b64encode(callback_body_str.encode()).decode()
                    callback_var = base64.b64encode(callback_vars_str.encode()).decode()

                    try:
                        init.logger.info(f"开始上传文件: {kwargs.get('file_name', '')}")
                        oss_uploader = _get_facade_attr("upload_file_to_oss", upload_file_to_oss)
                        upload_result = oss_uploader(
                            access_key_id=access_key_id,
                            access_key_secret=access_key_secret,
                            security_token=security_token,
                            endpoint=endpoint,
                            bucket=bucket,
                            file_path=kwargs.get("file_path", ""),
                            key=object_key,
                            region=region,
                            callback=callback,
                            callback_var=callback_var,
                        )
                        if upload_result:
                            init.logger.info(f"[{kwargs.get('file_name', '')}]上传成功！")
                            return True, False
                        else:
                            init.logger.warn(f"[{kwargs.get('file_name', '')}]上传失败!")
                            return False, False
                    except Exception as e:
                        init.logger.warn(f"上传文件到OSS时出错: {e}")
                        return False, False
                return False, False
            else:
                init.logger.info(f"[{kwargs.get('file_name', '')}]秒传成功！")
                return True, True
        else:
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件上传初始化失败: {err_msg}")
            return False, False

    @handle_token_expiry
    def _upload_file_to_cid_raw(
        self,
        *,
        file_path: str,
        file_name: str,
        to_cid: str,
        file_size: int,
        fileid: str,
        sign_key: str = "",
        sign_val: str = "",
        request_times: int = 1,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """按目标目录 cid 直传或秒传文件，支持二次区间校验与账号快照绑定，绝不记录 OSS STS 密钥。"""
        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
        if bound_headers is None:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号护栏触发：upload_file_to_cid 发包前检测到账号变更 ({scope_reason})，file={file_name}"
                )
            return {
                "ok": False,
                "instant_upload": False,
                "file_id": "",
                "account_switched": True,
                "error": f"账号已切换，中止上传 ({scope_reason})",
            }

        target = f"U_1_{to_cid}"
        url = f"{self.base_url}/open/upload/init"
        data = {
            "file_name": file_name,
            "file_size": int(file_size),
            "target": target,
            "fileid": fileid,
        }
        if sign_key and sign_val:
            data["sign_key"] = sign_key
            data["sign_val"] = sign_val

        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
            return {
                "ok": False,
                "instant_upload": False,
                "file_id": "",
                "account_switched": True,
                "error": "账号已切换，中止上传 (account_switched)",
            }
        from app.core.open_115_auth import is_explicit_api_error_or_truncated_deep

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if (
            isinstance(response, dict)
            and response.get("code") == 0
            and not is_explicit_api_error_or_truncated_deep(response)[0]
        ):
            resp_data = response.get("data") or {}
            if not isinstance(resp_data, dict) or is_explicit_api_error_or_truncated_deep(resp_data)[0]:
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": "上传初始化返回异常或截断数据结构",
                }
            if resp_data.get("sign_key") and resp_data.get("sign_check") and request_times == 1:
                try:
                    start_str, end_str = str(resp_data["sign_check"]).split("-", 1)
                    sign_val_calc = file_sha1_by_range(file_path, int(start_str), int(end_str)).upper()
                except Exception as e:
                    init.logger.warn(f"计算上传二次区间校验 SHA1 失败: {e}")
                    return {
                        "ok": False,
                        "instant_upload": False,
                        "file_id": "",
                        "error": f"计算二次区间校验失败: {e}",
                    }
                return self._upload_file_to_cid_raw(
                    file_path=file_path,
                    file_name=file_name,
                    to_cid=to_cid,
                    file_size=file_size,
                    fileid=fileid,
                    sign_key=str(resp_data["sign_key"]),
                    sign_val=sign_val_calc,
                    request_times=2,
                    expected_account_fp=expected_account_fp,
                    expected_token_version=expected_token_version,
                )

            if resp_data.get("status") == 2:
                raw_fid = resp_data.get("file_id") if resp_data.get("file_id") is not None else resp_data.get("fid")
                if raw_fid not in (None, "") and (
                    not _validate_info_response_ids(resp_data, allow_root_zero=False)
                    or validate_positive_resource_id(raw_fid) is None
                ):
                    init.logger.warn(f"[{file_name}]秒传响应返回非法 file_id={raw_fid!r}，fail-closed 拒认")
                    return {
                        "ok": False,
                        "instant_upload": False,
                        "file_id": "",
                        "error": f"秒传响应返回非法文件 ID: {raw_fid!r}",
                    }
                # R13: 若秒传初始化响应显式携带 pid/parent_id、file_name/fn/name/n 或类型字段，必须与目标目录/文件名/普通文件严格一致！
                norm_to_cid = str(to_cid).strip()
                resp_pids = []
                for pk in ("pid", "parent_id"):
                    if pk in resp_data and resp_data.get(pk) is not None and resp_data.get(pk) != "":
                        norm_p = validate_nonneg_resource_id(resp_data.get(pk))
                        if norm_p is None:
                            return {
                                "ok": False,
                                "instant_upload": False,
                                "file_id": "",
                                "error": f"秒传响应返回非法父目录字段 {pk}={resp_data.get(pk)!r}",
                            }
                        resp_pids.append(norm_p)
                if len(set(resp_pids)) > 1 or (resp_pids and resp_pids[0] != norm_to_cid):
                    return {
                        "ok": False,
                        "instant_upload": False,
                        "file_id": "",
                        "error": f"秒传响应父目录与目标目录不一致 (expected={norm_to_cid}, got={resp_pids!r})",
                    }
                resp_names = []
                for nk in ("file_name", "fn", "name", "n"):
                    if nk in resp_data and resp_data.get(nk) is not None:
                        rv = resp_data.get(nk)
                        if not isinstance(rv, str) or not rv.strip():
                            return {
                                "ok": False,
                                "instant_upload": False,
                                "file_id": "",
                                "error": f"秒传响应文件名字段 {nk} 非法",
                            }
                        resp_names.append(rv)
                if len(set(resp_names)) > 1 or (resp_names and resp_names[0] != file_name):
                    return {
                        "ok": False,
                        "instant_upload": False,
                        "file_id": "",
                        "error": "秒传响应返回的文件名与请求上传文件名不一致",
                    }
                init_type_err = _validate_item_type_aliases(resp_data)
                norm_init_fcs = [
                    str(resp_data.get(fk)).strip()
                    for fk in ("fc", "file_category")
                    if resp_data.get(fk) not in (None, "") and not isinstance(resp_data.get(fk), bool)
                ]
                if init_type_err or any(v == "0" for v in norm_init_fcs) or resp_data.get("is_dir") is True:
                    return {
                        "ok": False,
                        "instant_upload": False,
                        "file_id": "",
                        "error": f"秒传响应返回目录或冲突类型字段 ({init_type_err or 'is_dir'})",
                    }
                uploaded_fid = validate_positive_resource_id(raw_fid) or ""
                init.logger.info(f"[{file_name}]秒传成功 (to_cid={to_cid})！")
                return {
                    "ok": True,
                    "instant_upload": True,
                    "file_id": uploaded_fid,
                    "error": "",
                }

            callback_params = resp_data.get("callback") or {}
            bucket = resp_data.get("bucket")
            object_key = resp_data.get("object")
            if not callback_params or not bucket or not object_key:
                init.logger.warn(f"[{file_name}]上传初始化缺少 OSS 回调或目标桶参数")
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": "上传初始化返回缺少 OSS 参数",
                }

            if has_scope:
                token_info = self.get_upload_token(
                    expected_account_fp=expected_account_fp,
                    expected_token_version=expected_token_version,
                )
            else:
                token_info = self.get_upload_token()
            if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "account_switched": True,
                    "error": "账号已切换，中止上传 (account_switched)",
                }
            if isinstance(token_info, list) and token_info:
                token_info = token_info[0]
            if not isinstance(token_info, dict):
                init.logger.warn("获取上传 OSS token 失败")
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": "获取 115 上传 OSS Token 失败",
                }

            access_key_id = token_info.get("AccessKeyId", "")
            access_key_secret = token_info.get("AccessKeySecret", "")
            security_token = token_info.get("SecurityToken", "")
            endpoint = token_info.get("endpoint", "")
            if not (access_key_id and access_key_secret and security_token and endpoint):
                init.logger.warn("获取上传 OSS token 缺少必要 STS 字段")
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": "115 上传 OSS STS 凭据不完整",
                }

            region = "cn-shenzhen"
            callback_body_str = callback_params.get("callback", "{}")
            callback_vars_str = callback_params.get("callback_var", "{}")
            callback_b64 = base64.b64encode(str(callback_body_str).encode("utf-8")).decode("ascii")
            callback_var_b64 = base64.b64encode(str(callback_vars_str).encode("utf-8")).decode("ascii")

            try:
                init.logger.info(f"开始直传文件到 OSS: {file_name} (to_cid={to_cid})")
                oss_uploader = _get_facade_attr("upload_file_to_oss", upload_file_to_oss)
                upload_result = oss_uploader(
                    access_key_id=access_key_id,
                    access_key_secret=access_key_secret,
                    security_token=security_token,
                    endpoint=endpoint,
                    bucket=bucket,
                    file_path=file_path,
                    key=object_key,
                    region=region,
                    callback=callback_b64,
                    callback_var=callback_var_b64,
                )
                if upload_result:
                    raw_fid = None
                    if isinstance(upload_result, dict):
                        if not _validate_info_response_ids(upload_result, allow_root_zero=False):
                            return {
                                "ok": False,
                                "instant_upload": False,
                                "file_id": "",
                                "error": "直传回调返回非法或冲突文件 ID",
                            }
                        raw_fid = upload_result.get("file_id") if upload_result.get("file_id") is not None else upload_result.get("fid")
                    if raw_fid in (None, ""):
                        if isinstance(resp_data, dict) and not _validate_info_response_ids(resp_data, allow_root_zero=False):
                            return {
                                "ok": False,
                                "instant_upload": False,
                                "file_id": "",
                                "error": "上传初始化响应返回非法或冲突文件 ID",
                            }
                        raw_fid = resp_data.get("file_id") if resp_data.get("file_id") is not None else resp_data.get("fid")
                    if raw_fid not in (None, "") and validate_positive_resource_id(raw_fid) is None:
                        return {
                            "ok": False,
                            "instant_upload": False,
                            "file_id": "",
                            "error": f"直传返回非法文件 ID: {raw_fid!r}",
                        }
                    uploaded_fid = validate_positive_resource_id(raw_fid) or ""
                    init.logger.info(f"[{file_name}]直传 OSS 成功 (to_cid={to_cid})！")
                    return {
                        "ok": True,
                        "instant_upload": False,
                        "file_id": uploaded_fid,
                        "error": "",
                    }
                init.logger.warn(f"[{file_name}]直传 OSS 失败 (to_cid={to_cid})")
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": "上传文件到阿里云 OSS 失败",
                }
            except Exception as e:
                init.logger.warn(f"直传文件到 OSS 异常 ({file_name}): {type(e).__name__}")
                return {
                    "ok": False,
                    "instant_upload": False,
                    "file_id": "",
                    "error": f"上传文件到 OSS 时发生异常: {type(e).__name__}",
                }

        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "文件上传初始化失败")
        init.logger.warn(f"文件上传初始化失败 ({file_name}): {err_msg}")
        return {
            "ok": False,
            "instant_upload": False,
            "file_id": "",
            "error": err_msg,
        }

    def upload_file_to_cid(
        self,
        *,
        file_path: str,
        file_name: str,
        to_cid: str,
        file_size: Optional[int] = None,
        fileid: Optional[str] = None,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ) -> Dict[str, Any]:
        """直接上传本地文件到指定目录 cid（支持 SHA1 秒传、二次区间校验、OSS 直传及账号快照绑定）。"""
        ok_scope, scope_reason = self._file_op_scope_ok(expected_account_fp, expected_token_version)
        if not ok_scope:
            return {
                "ok": False,
                "instant_upload": False,
                "file_id": "",
                "account_switched": True,
                "error": f"账号已切换，中止上传 ({scope_reason})",
            }
        to_cid_str = validate_nonneg_resource_id(to_cid)
        if to_cid_str is None:
            return {"ok": False, "instant_upload": False, "file_id": "", "error": f"非法目标目录 to_cid: {to_cid!r}"}
        if not file_path or not os.path.isfile(file_path):
            return {"ok": False, "instant_upload": False, "file_id": "", "error": "本地待上传文件不存在"}
        actual_size = int(os.path.getsize(file_path)) if file_size is None else int(file_size)
        if actual_size <= 0:
            return {"ok": False, "instant_upload": False, "file_id": "", "error": "不允许上传 0 字节空文件"}
        sha1_hex = str(fileid or "").strip().upper()
        if not sha1_hex:
            sha1_hex = file_sha1(file_path).upper()

        try:
            res = self._upload_file_to_cid_raw(
                file_path=file_path,
                file_name=str(file_name or os.path.basename(file_path)),
                to_cid=to_cid_str,
                file_size=actual_size,
                fileid=sha1_hex,
                request_times=1,
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
            )
        except RateLimitAPIError:
            raise
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"上传文件到指定目录异常: {type(e).__name__}")
            return {
                "ok": False,
                "instant_upload": False,
                "file_id": "",
                "error": f"上传文件发生异常: {type(e).__name__}",
            }

        if isinstance(res, dict) and "ok" in res:
            out = {
                "ok": bool(res.get("ok")),
                "instant_upload": bool(res.get("instant_upload")),
                "file_id": str(res.get("file_id") or ""),
                "error": str(res.get("error") or ""),
            }
            if res.get("account_switched") is True:
                out["account_switched"] = True
            return out
        return {
            "ok": False,
            "instant_upload": False,
            "file_id": "",
            "error": "115 Access Token 已过期或刷新失败，请重新扫码授权",
        }

    def upload_file(self, **kwargs) -> Tuple[bool, bool]:
        """上传文件；异常或 Token 刷新失败时统一返回 (False, False)（RateLimitAPIError 仍上抛）。"""
        try:
            res = self._upload_file_raw(**kwargs)
        except RateLimitAPIError:
            raise
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"上传文件异常: {e}")
            return False, False
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), bool(res[1])
        return False, False

    @handle_token_expiry
    def get_upload_token(
        self,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """获取上传文件的token（严禁在日志中打印 OSS STS 密钥，支持账号快照绑定）"""
        url = f"{self.base_url}/open/upload/get_token"
        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        if has_scope:
            bound_headers, scope_reason = self._bind_file_op_headers(expected_account_fp, expected_token_version)
            if bound_headers is None:
                init.logger.warn(f"防跨账号护栏触发：get_upload_token 发包前检测到账号变更 ({scope_reason})")
                return None
            response = self._make_api_request("GET", url, headers=bound_headers)
        else:
            response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)
        if has_scope and not self._file_op_scope_ok(expected_account_fp, expected_token_version)[0]:
            return None

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info("获取上传token成功")
            return response["data"]
        else:
            err_code = response.get("code") if isinstance(response, dict) else None
            err_msg = response.get("message", "") if isinstance(response, dict) else ""
            init.logger.warn(f"获取上传token失败: code={err_code}, message={err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
        return None

    @handle_token_expiry
    def get_file_play_url(self, file_path):
        file_info = self.get_file_info(file_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            return None
        params = {
            "cid": file_info["file_id"],
            "type": 4,
            "limit": 1000,
        }
        file_list = self.get_file_list(params)
        if not file_list:
            return None
        video_name = file_list[0]["fn"]
        video_info = self.get_file_info(f"{file_path}/{video_name}")
        if not isinstance(video_info, dict):
            return None
        pick_code = video_info.get("pick_code", "")
        url = f"{self.base_url}/open/video/play"
        params = {"pick_code": pick_code}
        response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info(f"获取视频播放链接成功: {response}")
            return response["data"]["video_url"][0]["url"]
        else:
            init.logger.warn(f"获取视频播放链接失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
        return None

    @handle_token_expiry
    def get_file_download_url(self, file_path):
        """获取文件下载链接（修复多视频遍历时按 videos[i] 各自取 pick_code）"""
        file_info = self.get_file_info(file_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取下载目录信息失败: {file_path}")
            return []
        file_id = file_info["file_id"]
        videos = self.get_file_list({
            "cid": file_id,
            "type": 4,
            "limit": 1,
            "asc": 0,
            "o": "file_size",
            "custom_order": 1,
        })
        if not videos:
            return []
        url = f"{self.base_url}/open/ufile/downurl"
        download_urls = []
        for i, video in enumerate(videos):
            if not isinstance(video, dict) or not video.get("pc"):
                continue
            data = {"pick_code": video["pc"]}
            response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
            _raise_if_rate_limited(response)
            if isinstance(response, dict) and response.get("state") == True:
                init.logger.info(f"获取文件下载链接成功: {response}")
                fid = video.get("fid")
                entry = (response.get("data") or {}).get(fid) if isinstance(response.get("data"), dict) else None
                url_obj = entry.get("url") if isinstance(entry, dict) else None
                dl_url = url_obj.get("url") if isinstance(url_obj, dict) else None
                if dl_url:
                    download_urls.append(dl_url)
                if i < len(videos) - 1:
                    time.sleep(3)
            else:
                init.logger.warn(f"获取文件下载链接失败: {response}")
                if isinstance(response, dict) and response.get("code") == 40140125:
                    return response
        return download_urls

    def get_files_from_dir(self, path, file_type=4):
        """获取指定目录下的所有文件（落实 file_type 过滤与 file_list 判空）"""
        file_names = []
        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取目录信息失败: {file_info}")
            return file_names

        # 文件类型；1.文档；2.图片；3.音乐；4.视频；5.压缩；6.应用；7.书籍
        params = {
            "cid": file_info["file_id"],
            "limit": 1000,
        }
        if file_type is not None:
            params["type"] = file_type

        file_list = self.get_file_list(params)
        if not file_list:
            return file_names

        for file in file_list:
            if isinstance(file, dict) and file.get("fn"):
                file_names.append(file["fn"])
        return file_names

    @staticmethod
    def _validate_sync_segment(name: str, *, kind: str, path: str) -> str:
        clean = str(name or "").strip()
        if not clean or clean in (".", "..") or "/" in clean or "\\" in clean or "\x00" in clean:
            raise SyncDirFetchError(f"目录 {path} 包含非法{kind}名称: {name!r}")
        return clean

    @staticmethod
    def _extract_parent_cid_from_info(parent_info: Dict[str, Any], cur_pid: str) -> str:
        """从 /open/folder/get_info 元数据提取直接父目录 CID（严格非负整数 ID，支持 parent_id/pid 及 paths 祖先链）。"""
        for key in ("parent_id", "pid"):
            if key in parent_info and parent_info[key] is not None:
                direct = validate_nonneg_resource_id(parent_info[key])
                return direct if direct is not None else ""
        raw_paths = parent_info.get("paths")
        if isinstance(raw_paths, list) and raw_paths:
            chain_ids: List[str] = []
            for entry in raw_paths:
                if not isinstance(entry, dict):
                    continue
                raw_eid = entry.get("file_id") if entry.get("file_id") is not None else entry.get("cid")
                eid = validate_nonneg_resource_id(raw_eid)
                if eid is not None:
                    chain_ids.append(eid)
            if chain_ids and chain_ids[-1] == cur_pid:
                chain_ids.pop()
            if chain_ids:
                return chain_ids[-1]
        return ""

    def get_sync_dir(self, path, file_type=4):
        """
        完整分页获取指定同步目录下的全部文件及相对路径；
        严格校验分页 count 总数、游标推进、父目录链回溯至 root_cid 的完整性、条目合法性与目标 STRM 路径唯一性；
        任何异常、短页截断、断链或冲突一律抛出 SyncDirFetchError，绝不返回残缺清单！
        """
        try:
            file_info = self.get_file_info(path)
        except RateLimitAPIError:
            raise
        except Exception as e:
            raise SyncDirFetchError(f"查询同步目录信息异常 ({path}): {e}") from e

        if not isinstance(file_info, dict) or file_info.get("file_id") is None:
            if getattr(init, "logger", None):
                init.logger.warn(f"获取目录信息失败: {file_info}")
            raise SyncDirFetchError(f"获取同步目录信息失败: {path}")

        root_cid = validate_nonneg_resource_id(file_info.get("file_id"))
        if not root_cid or (root_cid == "0" and str(path or "").strip() != "/"):
            raise SyncDirFetchError(f"同步目录缺少合法正整数 CID: path={path}, file_id={file_info.get('file_id')!r}")

        all_files, complete = self.get_file_list_all_pages(
            root_cid,
            file_type=file_type,
            show_dir=None,
            page_limit=1000,
            max_pages=500,
            raise_on_incomplete=True,
            strict=True,
        )
        if not complete:
            raise SyncDirFetchError(f"获取目录 {path} 文件列表不完整")

        if not all_files:
            if getattr(init, "logger", None):
                init.logger.info(f"目录 {path} 完整查询确认无匹配文件")
            return []

        folder_cache: Dict[str, Tuple[str, str]] = {}
        video_list: List[str] = []
        seen_strm_targets: Dict[str, str] = {}

        for file in all_files:
            if not isinstance(file, dict):
                raise SyncDirFetchError(f"目录 {path} 包含非法非字典文件条目: {file!r}")
            raw_id, has_id_key = _extract_raw_item_id(file)
            if not has_id_key or validate_positive_resource_id(raw_id) is None:
                raise SyncDirFetchError(f"目录 {path} 文件条目缺少合法正整数资源 ID: {file!r}")
            fn_raw = file.get("fn")
            pid_raw = file.get("pid")
            cur_pid = validate_nonneg_resource_id(pid_raw)
            if fn_raw is None or cur_pid is None:
                raise SyncDirFetchError(f"目录 {path} 文件条目缺少合法 fn 或 pid 字段: {file!r}")
            fn = self._validate_sync_segment(str(fn_raw), kind="文件", path=path)
            stem = Path(fn).stem
            if not stem or stem in (".", ".."):
                raise SyncDirFetchError(f"目录 {path} 文件名无法生成合法 STRM: {fn!r}")

            rel_parts: List[str] = []
            visited_pids = set()
            reached_root = cur_pid == root_cid

            while cur_pid != root_cid:
                if not cur_pid or cur_pid in visited_pids or len(rel_parts) >= 64:
                    raise SyncDirFetchError(f"解析目录层级出现循环、空 CID 或超深路径: path={path}, pid={cur_pid}")
                visited_pids.add(cur_pid)

                cached = folder_cache.get(cur_pid)
                if cached is None:
                    try:
                        parent_info = self.get_file_info_by_id(cur_pid)
                    except RateLimitAPIError:
                        raise
                    except Exception as e:
                        raise SyncDirFetchError(f"获取父目录元数据异常 (pid={cur_pid}, file={fn}): {e}") from e
                    if not isinstance(parent_info, dict) or not str(parent_info.get("file_name") or "").strip():
                        raise SyncDirFetchError(f"获取父目录元数据失败 (pid={cur_pid}, file={fn})")
                    p_name = self._validate_sync_segment(
                        str(parent_info["file_name"]),
                        kind="父目录",
                        path=path,
                    )
                    p_parent = self._extract_parent_cid_from_info(parent_info, cur_pid)
                    cached = (p_name, p_parent)
                    folder_cache[cur_pid] = cached

                folder_name, next_pid = cached
                rel_parts.append(folder_name)
                if not next_pid:
                    raise SyncDirFetchError(
                        f"父目录链断裂（缺少上级 parent_id/pid，无法验证归属根目录 {root_cid}）: "
                        f"path={path}, pid={cur_pid}, file={fn}"
                    )
                if next_pid == root_cid:
                    reached_root = True
                    break
                if next_pid == "0" and root_cid != "0":
                    raise SyncDirFetchError(
                        f"父目录链越界（回溯到达云盘根目录 0 但未经过目标根目录 {root_cid}）: "
                        f"path={path}, pid={cur_pid}, file={fn}"
                    )
                cur_pid = next_pid

            if not reached_root:
                raise SyncDirFetchError(
                    f"父目录链未能回溯至目标根目录 {root_cid}: path={path}, file={fn}"
                )

            rel_parts.reverse()
            strm_key = "/".join(rel_parts + [f"{stem}.strm"])
            rel_path = "/".join(rel_parts + [fn])
            if strm_key in seen_strm_targets:
                raise SyncDirFetchError(
                    f"同步目录 {path} 存在目标 STRM 路径冲突: {seen_strm_targets[strm_key]!r} 与 {rel_path!r}"
                )
            seen_strm_targets[strm_key] = rel_path
            video_list.append(rel_path)

        return video_list

    def is_directory(self, path):
        """检查路径是否为目录"""
        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict):
            init.logger.warn(f"获取文件信息失败: {file_info}")
            return False
        return file_info.get("file_category") == "0"

    def batch_process_downloads(self, download_path, resource_names):
        """批量处理下载完成的文件，优化API调用次数。"""
        result = {}
        parent_info = self.get_file_info(download_path)
        if not isinstance(parent_info, dict) or not parent_info.get("file_id"):
            init.logger.warn(f"获取下载目录信息失败: {download_path}")
            return result

        parent_cid = parent_info["file_id"]
        params = {
            "cid": parent_cid,
            "limit": 1000,
            "show_dir": 1,
        }
        all_items = self.get_file_list(params)
        if not all_items:
            init.logger.warn(f"获取目录列表失败: {download_path}")
            return result

        items_map = {}
        for item in all_items:
            item_name = item.get("fn", "")
            items_map[item_name] = {
                "is_directory": item.get("fc") == "0",
                "file_id": item.get("fid"),
                "size": item.get("fs", 0),
                "category": item.get("fc"),
            }

        for resource_name in resource_names:
            if resource_name not in items_map:
                init.logger.warn(f"资源不存在: {resource_name}")
                continue

            item_info = items_map[resource_name]
            resource_path = f"{download_path}/{resource_name}"

            result[resource_name] = {
                "is_directory": item_info["is_directory"],
                "files": [],
                "file_id": item_info["file_id"],
                "path": resource_path,
            }

            if item_info["is_directory"]:
                dir_params = {
                    "cid": item_info["file_id"],
                    "type": 4,
                    "limit": 1000,
                }
                file_list = self.get_file_list(dir_params)
                if file_list:
                    result[resource_name]["files"] = [f["fn"] for f in file_list]
            else:
                result[resource_name]["files"] = [resource_name]

        init.logger.info(f"批量处理完成，共处理 {len(result)} 个资源")
        return result
