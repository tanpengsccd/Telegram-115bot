# -*- coding: utf-8 -*-
"""115 OpenAPI offline task canonical matching, submission, 10008 dedup, polling, and cleanup."""

import base64
import re
import time
from typing import Optional
from urllib.parse import unquote

import init
from app.core.open_115_auth import (
    NonRetryableAPIError,
    _raise_if_rate_limited,
    handle_token_expiry,
)

_MAGNET_BTIH_RE = re.compile(r"xt=urn:btih:([a-zA-Z0-9]+)", re.IGNORECASE)
_ED2K_RAW_RE = re.compile(r"^ed2k://\|file\|[^|]+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)
_ED2K_UNQUOTED_RE = re.compile(r"^ed2k://\|file\|.+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)

# 115 开放平台 /open/offline/clear_task 官方 flag 枚举
CLEAR_TASK_COMPLETED = 0              # 清空已完成（仅删任务记录，保留网盘源文件）
CLEAR_TASK_ALL = 1                    # 清空全部（仅删任务记录，保留网盘源文件）
CLEAR_TASK_FAILED = 2                 # 清空失败
CLEAR_TASK_RUNNING = 3                # 清空进行中
CLEAR_TASK_COMPLETED_WITH_SOURCE = 4  # 清空已完成任务并清空对应源文件（高危）
CLEAR_TASK_ALL_WITH_SOURCE = 5        # 清空全部任务并清空对应源文件（高危）

CLEAR_TASK_SAFE_FLAGS = (
    CLEAR_TASK_COMPLETED,
    CLEAR_TASK_ALL,
    CLEAR_TASK_FAILED,
    CLEAR_TASK_RUNNING,
)
CLEAR_TASK_DESTRUCTIVE_FLAGS = (
    CLEAR_TASK_COMPLETED_WITH_SOURCE,
    CLEAR_TASK_ALL_WITH_SOURCE,
)
CLEAR_TASK_VALID_FLAGS = CLEAR_TASK_SAFE_FLAGS + CLEAR_TASK_DESTRUCTIVE_FLAGS


def canonical_offline_key(url: str) -> str:
    """
    计算离线下载链接的规范化匹配键：
    - magnet: 提取 BTIH（32位 Base32 自动转为 40位小写十六进制）-> 'btih:<hash>'
    - ed2k: 提取 32位 MD4 哈希 -> 'ed2k:<md4>'
    - 其他链接: unquote(url).strip().lower()
    """
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""

    btih_match = _MAGNET_BTIH_RE.search(raw)
    if not btih_match:
        btih_match = _MAGNET_BTIH_RE.search(unquote(raw).strip())
    if btih_match:
        btih = btih_match.group(1).strip()
        if len(btih) == 32 and re.fullmatch(r"[A-Za-z2-7]{32}", btih):
            try:
                btih = base64.b32decode(btih.upper()).hex()
            except Exception:
                pass
        return f"btih:{btih.lower()}"

    ed2k_match = _ED2K_RAW_RE.match(raw)
    if not ed2k_match:
        ed2k_match = _ED2K_UNQUOTED_RE.match(unquote(raw).strip())
    if ed2k_match:
        return f"ed2k:{ed2k_match.group(1).lower()}"

    return unquote(raw).strip().lower()


_canonical_offline_key = canonical_offline_key


def build_offline_task_index(tasks) -> dict:
    """
    为云端离线任务列表建立多级查找索引（优先保留靠前/最新的任务）：
    exact -> unquoted -> canonical (btih / ed2k md4) -> info_hash (btih 兜底)
    """
    exact = {}
    unquoted = {}
    canonical = {}
    by_info_hash = {}
    for task in (tasks or []):
        if not isinstance(task, dict):
            continue
        url = task.get("url") or ""
        if url:
            exact.setdefault(url, task)
            uq = unquote(url).strip().lower()
            if uq:
                unquoted.setdefault(uq, task)
            ckey = canonical_offline_key(url)
            if ckey:
                canonical.setdefault(ckey, task)
        ih = (task.get("info_hash") or "").strip().lower()
        if ih:
            by_info_hash.setdefault(ih, task)
    return {
        "exact": exact,
        "unquoted": unquoted,
        "canonical": canonical,
        "info_hash": by_info_hash,
    }


def lookup_offline_task(index: dict, url: str):
    """按 exact -> unquoted -> canonical -> info_hash 顺序查找匹配的云端离线任务。"""
    if not index or not url or not isinstance(url, str):
        return None
    task = index["exact"].get(url)
    if task is not None:
        return task
    uq = unquote(url).strip().lower()
    if uq:
        task = index["unquoted"].get(uq)
        if task is not None:
            return task
    ckey = canonical_offline_key(url)
    if ckey:
        task = index["canonical"].get(ckey)
        if task is not None:
            return task
        if ckey.startswith("btih:"):
            task = index["info_hash"].get(ckey[5:])
            if task is not None:
                return task
    return None


class OpenAPI115OfflineMixin:
    """115 OpenAPI 离线下载任务提交、查重、轮询、配额与清理 Mixin。"""

    @handle_token_expiry
    def offline_download(self, download_url):
        """提交单条离线下载（offline_path 为空时回退 default_save_path，不再 KeyError）"""
        url = f"{self.base_url}/open/offline/add_task_urls"
        cfg = getattr(init, "bot_config", None) or {}
        target_path = str(cfg.get("offline_path") or "").strip() or str(cfg.get("default_save_path") or "").strip()
        if not target_path:
            init.logger.warn("未配置 offline_path 或 default_save_path，无法提交离线下载任务")
            return False

        file_info = self.get_file_info(target_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            init.logger.warn(f"获取离线下载目录信息失败: {file_info}")
            return False

        data = {
            "urls": download_url,
            "wp_path_id": file_info["file_id"],
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(f"离线下载任务添加成功: {response.get('message', '')}")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"离线下载任务添加失败: {err_msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @staticmethod
    def _dedupe_offline_urls(urls) -> list:
        """按规范化键去重离线链接（保序），避免单次批量请求内自身重复触发 10008。"""
        seen = set()
        result = []
        for raw in (urls or []):
            u = str(raw or "").strip()
            if not u:
                continue
            key = canonical_offline_key(u) or u
            if key in seen:
                continue
            seen.add(key)
            result.append(u)
        return result

    @staticmethod
    def _parse_task_status(raw_status) -> Optional[int]:
        if raw_status is None or isinstance(raw_status, bool):
            return None
        if isinstance(raw_status, int):
            return raw_status
        if isinstance(raw_status, str):
            s = raw_status.strip()
            if s and s.lstrip("-").isdigit():
                return int(s)
        return None

    @staticmethod
    def _is_offline_task_completed(task) -> bool:
        if not isinstance(task, dict):
            return False
        status = OpenAPI115OfflineMixin._parse_task_status(task.get("status"))
        raw_percent = task.get("percentDone")
        try:
            percent = float(raw_percent) if raw_percent not in (None, "") else 0.0
        except (TypeError, ValueError):
            percent = 0.0
        return status == 2 or percent >= 100

    @staticmethod
    def _is_offline_task_active(task) -> bool:
        if not isinstance(task, dict):
            return False
        if OpenAPI115OfflineMixin._is_offline_task_completed(task):
            return False
        status = OpenAPI115OfflineMixin._parse_task_status(task.get("status"))
        return status in (0, 1)

    @staticmethod
    def _extract_duplicate_info_hashes(response) -> list:
        """从 10008 响应体中提取直接返回的 (info_hash, url) 列表（如有）。"""
        entries = []
        if not isinstance(response, dict):
            return entries
        top_ih = (response.get("info_hash") or "").strip()
        if top_ih:
            entries.append((top_ih, response.get("url") or ""))
        data = response.get("data")
        if isinstance(data, dict):
            ih = (data.get("info_hash") or "").strip()
            if ih:
                entries.append((ih, data.get("url") or ""))
        elif isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                ih = (item.get("info_hash") or "").strip()
                if ih and (item.get("code") == 10008 or item.get("state") is False or not item.get("state")):
                    entries.append((ih, item.get("url") or ""))
        deduped = []
        seen_ih = set()
        for ih, u in entries:
            if ih not in seen_ih:
                seen_ih.add(ih)
                deduped.append((ih, u))
        return deduped

    def find_offline_tasks_by_urls(self, target_urls) -> dict:
        """深度分页查找指定链接在 115 云端离线列表中的对应任务（支持规范化 URL / BTIH / ed2k MD4 匹配）。"""
        urls = [str(u).strip() for u in (target_urls or []) if str(u or "").strip()]
        if not urls:
            return {}
        cloud_tasks = self.get_offline_tasks_for_links(urls, max_pages=999, use_cache=False) or []
        index = build_offline_task_index(cloud_tasks)
        matched = {}
        for u in urls:
            task = lookup_offline_task(index, u)
            if task is not None:
                matched[u] = task
        return matched

    def _handle_duplicate_offline_submit(self, submitted_urls, api_url, wp_path_id, response):
        """统一处理 115 添加离线任务返回的 code == 10008（任务已存在）错误。"""
        urls = [u for u in (submitted_urls or []) if u]
        data = {
            "urls": "\n".join(urls),
            "wp_path_id": wp_path_id,
        }

        direct_entries = self._extract_duplicate_info_hashes(response)
        if direct_entries:
            init.logger.warn(
                f"检测到重复任务（code: 10008），响应包含 {len(direct_entries)} 个 info_hash，清理记录后重新提交"
            )
            deleted_any = False
            for ih, dup_url in direct_entries:
                init.logger.info(f"删除重复任务记录（保留源文件）info_hash={ih}, url={dup_url[:80]}")
                if self.del_faild_offline_task(ih, delete_source_file=False):
                    deleted_any = True
            if not deleted_any:
                raise NonRetryableAPIError(
                    f"任务已存在且删除失败: {response.get('message', '任务已存在')}",
                    code=10008,
                    response=response,
                )
            time.sleep(1)
            retry_response = self._make_api_request("POST", api_url, data=data, headers=self._get_headers())
            _raise_if_rate_limited(retry_response)
            if isinstance(retry_response, dict) and retry_response.get("state") == True:
                self.invalidate_offline_page1_cache()
                init.logger.info(f"清理重复任务后重新提交成功（共 {len(urls)} 个）")
                return True
            if isinstance(retry_response, dict) and retry_response.get("code") == 40140125:
                return retry_response
            err_msg = retry_response.get("message", str(retry_response)) if isinstance(retry_response, dict) else str(retry_response)
            err_code = retry_response.get("code") if isinstance(retry_response, dict) else None
            init.logger.error(f"重新提交失败: {err_msg}")
            raise NonRetryableAPIError(f"重新提交失败: {err_msg}", code=err_code, response=retry_response)

        init.logger.warn(
            f"检测到重复任务（code: 10008）但响应无 info_hash，深度查找 {len(urls)} 个链接对应的云端任务..."
        )
        matched_map = self.find_offline_tasks_by_urls(urls)
        if not matched_map:
            init.logger.warn(f"code 10008 但未在云端离线列表中找到匹配任务: {response}")
            raise NonRetryableAPIError(
                response.get("message", "任务已存在"),
                code=10008,
                response=response,
            )

        completed_or_active = []
        failed_or_stalled = []
        unmatched = []
        for u in urls:
            task = matched_map.get(u)
            if task is None:
                unmatched.append(u)
            elif self._is_offline_task_completed(task) or self._is_offline_task_active(task):
                completed_or_active.append((u, task))
            else:
                failed_or_stalled.append((u, task))

        if not failed_or_stalled and not unmatched:
            init.logger.info(
                f"重复任务（共 {len(completed_or_active)} 个）在云端均已完成或正在下载，保留源文件并直接返回成功"
            )
            return True

        delete_plan = {}
        for _, task in completed_or_active:
            ih = (task.get("info_hash") or "").strip()
            if ih:
                delete_plan[ih] = False
        for _, task in failed_or_stalled:
            ih = (task.get("info_hash") or "").strip()
            if ih and ih not in delete_plan:
                delete_plan[ih] = (self._parse_task_status(task.get("status")) == -1)

        if not delete_plan:
            init.logger.warn(f"匹配到重复任务但均缺少 info_hash，无法清理重提: {response}")
            raise NonRetryableAPIError(
                response.get("message", "任务已存在"),
                code=10008,
                response=response,
            )

        deleted_any = False
        for ih, del_source in delete_plan.items():
            init.logger.info(f"清理云端重复离线任务 info_hash={ih}, delete_source_file={del_source}")
            if self.del_faild_offline_task(ih, delete_source_file=del_source):
                deleted_any = True

        if not deleted_any:
            init.logger.error("清理重复离线任务失败，放弃重新提交")
            raise NonRetryableAPIError(
                f"任务已存在且删除失败: {response.get('message', '任务已存在')}",
                code=10008,
                response=response,
            )

        init.logger.info("已清理重复离线任务，等待 1 秒后重新提交...")
        time.sleep(1)
        retry_response = self._make_api_request("POST", api_url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(retry_response)
        if isinstance(retry_response, dict) and retry_response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(f"清理重复任务后重新提交成功（共 {len(urls)} 个）")
            return True
        if isinstance(retry_response, dict) and retry_response.get("code") == 40140125:
            return retry_response

        err_msg = retry_response.get("message", str(retry_response)) if isinstance(retry_response, dict) else str(retry_response)
        err_code = retry_response.get("code") if isinstance(retry_response, dict) else None
        init.logger.error(f"清理重复任务后重新提交失败: {err_msg}")
        raise NonRetryableAPIError(f"重新提交失败: {err_msg}", code=err_code, response=retry_response)

    @handle_token_expiry
    def offline_download_specify_path(self, download_url, save_path):
        url = f"{self.base_url}/open/offline/add_task_urls"
        file_info = self.get_file_info(save_path)
        if not file_info:
            self.create_dir_recursive(save_path)
            file_info = self.get_file_info(save_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            raise NonRetryableAPIError(f"获取保存目录信息失败: {save_path}")

        raw_urls = [u.strip() for u in str(download_url or "").splitlines() if u.strip()]
        submitted_urls = self._dedupe_offline_urls(raw_urls)
        urls_string = "\n".join(submitted_urls) if submitted_urls else str(download_url or "")

        data = {
            "urls": urls_string,
            "wp_path_id": file_info["file_id"],
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(f"离线下载任务添加成功: {response}")
            return True
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if isinstance(response, dict) and response.get("code") == 10008:
            return self._handle_duplicate_offline_submit(
                submitted_urls or [str(download_url or "")],
                url,
                file_info["file_id"],
                response,
            )
        err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
        err_code = response.get("code") if isinstance(response, dict) else None
        init.logger.warn(f"离线下载任务添加失败: {err_msg}")
        raise NonRetryableAPIError(err_msg, code=err_code, response=response)

    @handle_token_expiry
    def offline_download_specify_path_batch(self, download_urls, save_path):
        """批量添加离线下载任务（使用换行符分割多个URL）。"""
        url = f"{self.base_url}/open/offline/add_task_urls"
        file_info = self.get_file_info(save_path)
        if not file_info:
            self.create_dir_recursive(save_path)
            file_info = self.get_file_info(save_path)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            raise NonRetryableAPIError(f"获取保存目录信息失败: {save_path}")

        submitted_urls = self._dedupe_offline_urls(download_urls)
        urls_string = "\n".join(submitted_urls)

        data = {
            "urls": urls_string,
            "wp_path_id": file_info["file_id"],
        }

        init.logger.info(f"批量提交 {len(submitted_urls)} 个离线下载任务")
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(f"批量离线下载任务添加成功: {response}")
            return True
        if isinstance(response, dict) and response.get("code") == 40140125:
            return response
        if isinstance(response, dict) and response.get("code") == 10008:
            return self._handle_duplicate_offline_submit(
                submitted_urls,
                url,
                file_info["file_id"],
                response,
            )
        err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
        err_code = response.get("code") if isinstance(response, dict) else None
        init.logger.warn(f"批量离线下载任务添加失败: {err_msg}")
        raise NonRetryableAPIError(err_msg, code=err_code, response=response)

    def invalidate_offline_page1_cache(self):
        """主动失效第1页离线任务缓存（提交/删除/清理后调用）"""
        lock = getattr(self, "_offline_page1_cache_lock", None)
        if lock is not None:
            with lock:
                self._offline_page1_cache_ts = 0.0
                self._offline_page1_cache_data = None
        else:
            self._offline_page1_cache_ts = 0.0
            self._offline_page1_cache_data = None

    @staticmethod
    def _normalize_offline_task(task: dict) -> dict:
        return {
            "name": task.get("name", ""),
            "url": task.get("url", ""),
            "status": task.get("status"),
            "percentDone": task.get("percentDone", 0),
            "info_hash": task.get("info_hash", ""),
            "file_id": task.get("file_id", ""),
            "wp_path_id": task.get("wp_path_id", ""),
            "delete_file_id": task.get("delete_file_id", ""),
        }

    def get_offline_tasks_for_links(self, target_urls, max_pages=None, use_cache=True):
        """按需分页获取离线任务状态，配合 3 秒第 1 页共享缓存与规范化键提前终止翻页。"""
        remaining = {canonical_offline_key(u) for u in (target_urls or []) if u}
        remaining.discard("")
        page1_data = None

        lock = getattr(self, "_offline_page1_cache_lock", None)
        ttl = getattr(self, "_offline_page1_cache_ttl", 3.0)
        if use_cache and lock is not None:
            with lock:
                if (
                    self._offline_page1_cache_data is not None
                    and (time.monotonic() - self._offline_page1_cache_ts) < ttl
                ):
                    page1_data = self._offline_page1_cache_data

        if page1_data is None:
            page1_data = self.get_offline_tasks_by_page(page=1)
            if isinstance(page1_data, dict) and lock is not None:
                with lock:
                    self._offline_page1_cache_data = page1_data
                    self._offline_page1_cache_ts = time.monotonic()

        if not isinstance(page1_data, dict) or "tasks" not in page1_data:
            return None

        def _discard_matched(norm_task: dict):
            task_key = canonical_offline_key(norm_task.get("url", ""))
            if task_key:
                remaining.discard(task_key)
            task_ih = (norm_task.get("info_hash") or "").strip().lower()
            if task_ih:
                remaining.discard(f"btih:{task_ih}")

        task_list = []
        raw_page1_tasks = page1_data.get("tasks") or []
        for task in raw_page1_tasks:
            if isinstance(task, dict):
                norm = self._normalize_offline_task(task)
                task_list.append(norm)
                _discard_matched(norm)

        page_count = int(page1_data.get("page_count") or 1)
        if not remaining or page_count <= 1:
            return task_list

        if max_pages is None:
            per_page = max(len(raw_page1_tasks), 30)
            max_pages = min(page_count, max(3, (len(target_urls or []) + per_page - 1) // per_page + 2))
        else:
            max_pages = min(page_count, max(1, int(max_pages)))

        for page in range(2, max_pages + 1):
            if not remaining:
                break
            page_data = self.get_offline_tasks_by_page(page=page)
            if not isinstance(page_data, dict) or "tasks" not in page_data:
                break
            for task in (page_data.get("tasks") or []):
                if isinstance(task, dict):
                    norm = self._normalize_offline_task(task)
                    task_list.append(norm)
                    _discard_matched(norm)

        return task_list

    @handle_token_expiry
    def get_offline_tasks_by_page(self, page=1):
        url = f"{self.base_url}/open/offline/get_task_list"
        params = {"page": page}
        response = self._make_api_request("GET", url, params=params)
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("code") == 0 and "data" in response:
            return response["data"]
        else:
            init.logger.warn(f"获取离线下载任务列表失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def get_offline_tasks(self):
        """获取全量云端离线任务（直接复用首页响应，避免重复请求第 1 页）"""
        url = f"{self.base_url}/open/offline/get_task_list"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)
        task_list = []
        if isinstance(response, dict) and response.get("code") == 0 and isinstance(response.get("data"), dict):
            first_page = response["data"]
            for task in (first_page.get("tasks") or []):
                if isinstance(task, dict):
                    task_list.append(self._normalize_offline_task(task))

            page_count = int(first_page.get("page_count") or 1)
            for i in range(2, page_count + 1):
                time.sleep(1)
                tasks = self.get_offline_tasks_by_page(i)
                if isinstance(tasks, dict) and "tasks" in tasks:
                    for task in (tasks.get("tasks") or []):
                        if isinstance(task, dict):
                            task_list.append(self._normalize_offline_task(task))
            return task_list
        else:
            init.logger.warn(f"获取离线下载任务列表失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def del_faild_offline_task(self, info_hash, delete_source_file=False):
        """
        删除离线任务（/open/offline/del_task）

        Args:
            info_hash (str): 离线任务的 info_hash
            delete_source_file (bool): 是否同时删除源文件（1=删除，0=不删除），默认 False（安全默认，保留源文件）
        """
        url = f"{self.base_url}/open/offline/del_task"
        del_flag = 1 if delete_source_file else 0
        data = {
            "info_hash": info_hash,
            "del_source_file": del_flag,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(
                f"清理离线下载任务成功! (info_hash={info_hash}, del_source_file={del_flag})"
            )
            return True
        else:
            msg = response.get("message") if isinstance(response, dict) else response
            init.logger.warn(
                f"清理离线下载任务失败(info_hash={info_hash}, del_source_file={del_flag}): {msg}"
            )
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def clear_cloud_task(self, flag=CLEAR_TASK_ALL, *, allow_delete_source=False):
        """清空 115 云端离线任务（默认严禁会删除源文件的 flag=4/5）。"""
        if isinstance(flag, bool) or not isinstance(flag, int) or flag not in CLEAR_TASK_VALID_FLAGS:
            raise ValueError(f"无效的 clear_cloud_task flag={flag!r}，必须为 0~5 之间的整数")
        if flag in CLEAR_TASK_DESTRUCTIVE_FLAGS and not allow_delete_source:
            raise ValueError("拒绝执行会删除网盘源文件的 flag=4/5，除非显式传入 allow_delete_source=True")

        url = f"{self.base_url}/open/offline/clear_task"
        data = {"flag": flag}
        response = self._make_api_request("POST", url, data=data)
        _raise_if_rate_limited(response)
        if isinstance(response, dict) and response.get("state") == True:
            self.invalidate_offline_page1_cache()
            init.logger.info(f"清理云端任务成功！(flag={flag})")
            return True
        else:
            msg = response.get("message") if isinstance(response, dict) else response
            init.logger.warn(f"清理云端任务失败(flag={flag}): {msg}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def get_quota_info(self):
        """获取配额信息"""
        url = f"{self.base_url}/open/offline/get_quota_info"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info(f"获取配额信息成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取配额信息失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    def check_offline_download_success(self, url, offline_timeout=300):
        time_out = 0
        task_name = ""
        while time_out < offline_timeout:
            tasks = self.get_offline_tasks()
            if not tasks:
                return False, ""

            task = lookup_offline_task(build_offline_task_index(tasks), url)
            if task is not None:
                task_name = task.get("name", "")
                if self._is_offline_task_completed(task):
                    init.logger.info(f"[{task_name}]离线下载任务成功！")
                    return True, task_name
                time.sleep(10)
                time_out += 10
            else:
                time.sleep(10)
                time_out += 10
        init.logger.warn(f"[{task_name}]离线下载超时!")
        return False, task_name

    def check_offline_download_success_no_waite(self, url):
        task_name = ""
        tasks = self.get_offline_tasks()
        if not tasks:
            return False, ""

        task = lookup_offline_task(build_offline_task_index(tasks), url)
        if task is not None:
            task_name = task.get("name", "")
            if self._is_offline_task_completed(task):
                init.logger.info(f"[{task_name}]离线下载任务成功！")
                return True, task_name
            init.logger.warn(f"[{task_name}]离线下载任务未完成!")
            return False, task_name

        init.logger.warn(f"未找到匹配的离线下载任务: {url}")
        return False, task_name

    def clear_failed_task(self, url):
        tasks = self.get_offline_tasks()
        if not tasks:
            return
        task = lookup_offline_task(build_offline_task_index(tasks), url)
        if isinstance(task, dict) and task.get("info_hash"):
            status = self._parse_task_status(task.get("status"))
            if self._is_offline_task_completed(task):
                init.logger.warn(
                    f"防误删护栏触发：clear_failed_task 命中已完成任务 "
                    f"(info_hash={task['info_hash']}, status={task.get('status')}, "
                    f"percentDone={task.get('percentDone')})，强制保留源文件仅删任务记录"
                )
                self.del_faild_offline_task(task["info_hash"], delete_source_file=False)
            elif status == -1:
                self.del_faild_offline_task(task["info_hash"], delete_source_file=True)
            else:
                init.logger.warn(
                    f"防误删护栏触发：clear_failed_task 命中非明确失败任务 "
                    f"(info_hash={task['info_hash']}, status={task.get('status')})，保留源文件"
                )
                self.del_faild_offline_task(task["info_hash"], delete_source_file=False)
