# -*- coding: utf-8 -*-
"""115 OpenAPI file/directory CRUD, OSS upload, media URLs, and SHA1/path helpers."""

import base64
import hashlib
import os
from pathlib import Path
import time
from typing import Any, Dict, Iterable, Optional, Tuple, Union

import init
from app.core.open_115_auth import (
    NonRetryableAPIError,
    RateLimitAPIError,
    _get_facade_attr,
    _raise_if_rate_limited,
    handle_token_expiry,
)
from app.utils.alioss import upload_file_to_oss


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
    def get_file_info(self, path: str):
        url = f"{self.base_url}/open/folder/get_info"
        params = {"path": path}
        response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.debug(f"获取文件信息成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取文件信息失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def get_file_info_by_id(self, file_id: str):
        url = f"{self.base_url}/open/folder/get_info"
        params = {"file_id": file_id}
        response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.debug(f"获取文件信息成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取文件信息失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @staticmethod
    def _normalize_file_ids_csv(file_ids: Union[str, int, Iterable[Any]]) -> str:
        """Normalize single or iterable file_ids into a deduplicated comma-separated string."""
        if file_ids is None:
            return ""
        if isinstance(file_ids, (str, int)):
            raw_items = str(file_ids).split(",")
        else:
            raw_items = [str(x) for x in file_ids]
        seen = set()
        cleaned = []
        for item in raw_items:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
        return ",".join(cleaned)

    @staticmethod
    def _is_openapi_state_ok(response: Any) -> bool:
        if not isinstance(response, dict):
            return False
        if response.get("state") is True:
            return True
        if response.get("state") is False:
            return False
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
    def _move_files_by_ids_raw(self, ids_csv: str, to_cid_str: str):
        url = f"{self.base_url}/open/ufile/move"
        data = {
            "file_ids": ids_csv,
            "to_cid": to_cid_str,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 移动文件成功: file_ids={ids_csv} -> to_cid={to_cid_str}")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "移动文件失败")
        init.logger.warn(f"按 ID 移动文件失败: file_ids={ids_csv} -> to_cid={to_cid_str}, err={err_msg}")
        return False, err_msg

    def move_files_by_ids(self, file_ids: Union[str, int, Iterable[Any]], to_cid: Union[str, int]) -> Tuple[bool, str]:
        """按 file_ids（逗号分隔或列表）直接移动到目标目录 to_cid，返回 (ok, err_msg)。"""
        ids_csv = self._normalize_file_ids_csv(file_ids)
        to_cid_str = str(to_cid if to_cid is not None else "").strip()
        if not ids_csv:
            return False, "file_ids 不能为空"
        if not to_cid_str:
            return False, "to_cid 不能为空"
        res = self._move_files_by_ids_raw(ids_csv, to_cid_str)
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    @handle_token_expiry
    def move_file(self, source_path, target_path):
        """移动文件或目录"""
        src_file_info = self.get_file_info(source_path)
        if not isinstance(src_file_info, dict) or not src_file_info.get("file_id"):
            init.logger.warn(f"获取源文件信息失败: {src_file_info}")
            return False

        dst_file_info = self.get_file_info(target_path)
        if not isinstance(dst_file_info, dict) or not dst_file_info.get("file_id"):
            init.logger.warn(f"获取目标文件信息失败: {dst_file_info}")
            return False

        file_id = src_file_info["file_id"]
        to_cid = dst_file_info["file_id"]
        url = f"{self.base_url}/open/ufile/move"
        data = {
            "file_ids": file_id,
            "to_cid": to_cid,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件移动成功: [{source_path}] -> [{target_path}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件移动失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def rename(self, old_name, new_name):
        """重命名文件或目录"""
        file_info = self.get_file_info(old_name)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取文件信息失败: {file_info}")
            return False

        file_id = file_info["file_id"]
        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": file_id,
            "file_name": new_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件重命名成功: [{old_name}] -> [{new_name}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件重命名失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def _rename_file_by_id_raw(self, file_id_str: str, new_name_str: str):
        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": file_id_str,
            "file_name": new_name_str,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 重命名成功: file_id={file_id_str} -> [{new_name_str}]")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "重命名失败")
        init.logger.warn(f"按 ID 重命名失败: file_id={file_id_str} -> [{new_name_str}], err={err_msg}")
        return False, err_msg

    def rename_file_by_id_with_detail(self, file_id: Union[str, int], new_name: str) -> Tuple[bool, str]:
        """按 file_id 重命名文件或目录，返回清晰的 (ok, err_msg)。"""
        fid_str = str(file_id if file_id is not None else "").strip()
        name_str = str(new_name or "").strip()
        if not fid_str:
            return False, "file_id 不能为空"
        if not name_str:
            return False, "new_name 不能为空"
        res = self._rename_file_by_id_raw(fid_str, name_str)
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    @handle_token_expiry
    def rename_by_id(self, file_id, old_name, new_name):
        """重命名文件或目录"""
        url = f"{self.base_url}/open/ufile/update"
        data = {
            "file_id": file_id,
            "file_name": new_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件重命名成功: [{old_name}] -> [{new_name}]")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"文件重命名失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def get_file_list(self, params):
        """获取指定目录下的所有文件"""
        url = f"{self.base_url}/open/ufile/files"
        response = self._make_api_request("GET", url, params=params, headers=self._get_headers())
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.debug(f"获取文件列表成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取文件列表失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def _create_directory_raw(self, pid, file_name):
        """底层创建目录接口，返回 (ok, created_new) 或 40140125 响应供装饰器刷新重试。"""
        url = f"{self.base_url}/open/folder/add"
        data = {
            "pid": pid,
            "file_name": file_name,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info(f"目录创建成功: {file_name}")
            return True, True
        elif isinstance(response, dict) and response.get("code") == 20004:
            init.logger.info(f"目录已存在: {file_name}")
            return True, False
        else:
            init.logger.warn(f"目录创建失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return False, False

    def create_directory_with_status(self, pid, file_name) -> Tuple[bool, bool]:
        """创建目录并返回 (ok, created_new)：仅 code==0 新建时为 (True, True)，code==20004 已存在时为 (True, False)。"""
        res = self._create_directory_raw(pid, file_name)
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), bool(res[1])
        return False, False

    def create_directory(self, pid, file_name) -> bool:
        """创建目录（向后兼容返回 bool）"""
        ok, _ = self.create_directory_with_status(pid, file_name)
        return bool(ok)

    def create_dir_for_file_with_status(self, download_path, file_name) -> Tuple[bool, bool]:
        """在 download_path 下创建目录并返回 (ok, created_new)。"""
        file_info = self.get_file_info(download_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取目录信息失败: {file_info}")
            return False, False
        return self.create_directory_with_status(file_info["file_id"], file_name)

    def create_dir_for_file(self, path, floder_name) -> bool:
        """创建子目录（向后兼容返回 bool）"""
        ok, _ = self.create_dir_for_file_with_status(path, floder_name)
        return bool(ok)

    def create_dir_recursive(self, path):
        """递归创建目录"""
        res = self.get_file_info(path)
        if res:
            init.logger.info(f"[{path}]目录已存在！")
            return
        path_list = get_parent_paths(path)
        last_path = ""
        for index, item in enumerate(path_list):
            res = self.get_file_info(item)
            if res:
                last_path = item
            else:
                if index == 0:
                    root_name = item[1:] if item.startswith("/") else item
                    created = self.create_directory(0, root_name)
                    if not created:
                        raise NonRetryableAPIError(f"创建目录失败: {item}")
                    time.sleep(1)
                    last_path = item
                else:
                    file_info = self.get_file_info(last_path)
                    if not isinstance(file_info, dict) or not file_info.get("file_id"):
                        raise NonRetryableAPIError(f"获取父目录信息失败，无法创建子目录: {last_path}")
                    created = self.create_directory(file_info["file_id"], os.path.basename(item))
                    if not created:
                        raise NonRetryableAPIError(f"创建目录失败: {item}")
                    time.sleep(1)
                    last_path = item

        init.logger.info(f"目录[{path}]创建成功！")

    @handle_token_expiry
    def _delete_files_by_ids_raw(self, ids_csv: str):
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": ids_csv}
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if self._is_openapi_state_ok(response):
            init.logger.info(f"按 ID 删除文件或目录至回收站成功: file_ids={ids_csv}")
            return True, ""
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        err_msg = self._extract_openapi_error(response, "删除文件或目录失败")
        init.logger.warn(f"按 ID 删除文件或目录失败: file_ids={ids_csv}, err={err_msg}")
        return False, err_msg

    def delete_files_by_ids(self, file_ids: Union[str, int, Iterable[Any]]) -> Tuple[bool, str]:
        """按 file_ids（逗号分隔或列表）删除文件或目录至 115 回收站，返回 (ok, err_msg)。"""
        ids_csv = self._normalize_file_ids_csv(file_ids)
        if not ids_csv:
            return False, "file_ids 不能为空"
        res = self._delete_files_by_ids_raw(ids_csv)
        if isinstance(res, tuple) and len(res) == 2:
            return bool(res[0]), str(res[1] or "")
        return False, "115 Access Token 已过期或刷新失败，请重新扫码授权"

    @handle_token_expiry
    def delet_file(self, file_ids):
        """删除文件或目录"""
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": file_ids}
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            init.logger.info(f"文件或目录删除成功: {file_ids}")
            return True
        else:
            init.logger.warn(f"文件或目录删除失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return False

    def _batch_delete_files(self, fid_list, batch_size=100):
        """分批删除文件，避免单次请求过长，支持失败重试"""
        if not fid_list:
            return

        fid_list = list(dict.fromkeys(str(fid) for fid in fid_list if fid))
        total_files = len(fid_list)
        init.logger.info(f"准备分批删除 {total_files} 个文件，每批 {batch_size} 个")

        for i in range(0, total_files, batch_size):
            batch = fid_list[i : i + batch_size]
            batch_num = (i // batch_size) + 1
            total_batches = (total_files + batch_size - 1) // batch_size

            init.logger.info(f"正在执行第 {batch_num}/{total_batches} 批删除操作，共 {len(batch)} 个文件")
            file_ids = ",".join(batch)

            max_retries = 5
            for attempt in range(max_retries):
                result = self.delet_file(file_ids)
                if result is True:
                    init.logger.info(f"第 {batch_num} 批删除成功")
                    break
                if attempt < max_retries - 1:
                    sleep_time = (attempt + 1) * 3
                    init.logger.warn(f"第 {batch_num} 批删除失败，{sleep_time}秒后进行第 {attempt + 2} 次重试...")
                    time.sleep(sleep_time)
                else:
                    init.logger.error(f"第 {batch_num} 批删除在 {max_retries} 次尝试后最终失败: {result}")

            if i + batch_size < total_files:
                time.sleep(2)

    @handle_token_expiry
    def delete_single_file(self, path):
        """删除单个文件"""
        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            return None
        url = f"{self.base_url}/open/ufile/delete"
        data = {"file_ids": [file_info["file_id"]]}
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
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
        file_info = self.get_file_info(target)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取目标目录信息失败: {file_info}")
            return False, False
        target = f"U_1_{file_info['file_id']}"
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
        if isinstance(response, dict) and response.get("code") == 0:
            resp_data = response.get("data") or {}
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
    ):
        """按目标目录 cid 直传或秒传文件，支持二次区间校验，绝不记录 OSS STS 密钥。"""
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

        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("code") == 0:
            resp_data = response.get("data") or {}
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
                )

            if resp_data.get("status") == 2:
                uploaded_fid = str(resp_data.get("file_id") or resp_data.get("fid") or "").strip()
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

            token_info = self.get_upload_token()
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
                    uploaded_fid = ""
                    if isinstance(upload_result, dict):
                        uploaded_fid = str(upload_result.get("file_id") or upload_result.get("fid") or "").strip()
                    if not uploaded_fid:
                        uploaded_fid = str(resp_data.get("file_id") or resp_data.get("fid") or "").strip()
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
    ) -> Dict[str, Any]:
        """直接上传本地文件到指定目录 cid（支持 SHA1 秒传、二次区间校验与 OSS 直传）。"""
        to_cid_str = str(to_cid if to_cid is not None else "0").strip() or "0"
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
            return {
                "ok": bool(res.get("ok")),
                "instant_upload": bool(res.get("instant_upload")),
                "file_id": str(res.get("file_id") or ""),
                "error": str(res.get("error") or ""),
            }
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
    def get_upload_token(self):
        """获取上传文件的token（严禁在日志中打印 OSS STS 密钥）"""
        url = f"{self.base_url}/open/upload/get_token"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)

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

    def get_sync_dir(self, path, file_type=4):
        """获取指定目录下的所有文件"""
        video_list = []
        file_info = self.get_file_info(path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取目录信息失败: {file_info}")
            return video_list

        params = {
            "cid": file_info["file_id"],
            "type": file_type,
            "limit": 1000,
        }
        file_list = self.get_file_list(params)
        if not file_list:
            init.logger.warn(f"目录 {path} 中没有找到视频文件")
            return video_list

        for file in file_list:
            parent_info = self.get_file_info_by_id(file["pid"])
            if not isinstance(parent_info, dict) or not parent_info.get("file_name"):
                continue
            folder_name = parent_info["file_name"]
            video_list.append(f"{folder_name}/{file['fn']}")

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
