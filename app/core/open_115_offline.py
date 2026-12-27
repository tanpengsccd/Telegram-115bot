# -*- coding: utf-8 -*-
"""115 OpenAPI offline task canonical matching, submission, 10008 dedup, polling, and cleanup."""

import base64
from collections.abc import Mapping
import copy
from decimal import Decimal, InvalidOperation
import math
import re
import time
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote

import init
from app.core.open_115_auth import (
    _API_ERROR_CODE_KEYS,
    AccountSwitchedError,
    NonRetryableAPIError,
    RateLimitAPIError,
    _is_falsy_api_flag,
    _is_positive_api_flag,
    _parse_api_code,
    _raise_if_rate_limited,
    handle_token_expiry,
    is_explicit_api_error_or_truncated_deep,
    is_explicit_api_error_response,
    is_explicit_truncated_response,
)
from app.utils.file_link_parser import canonicalize_download_link


_STRICT_OFFLINE_PERCENT_RE = re.compile(r"\A[+-]?(?:\d+(?:\.\d+)?|\.\d+)\Z", re.ASCII)
_STRICT_OFFLINE_INT_RE = re.compile(r"\A-?\d+\Z", re.ASCII)
_STRICT_POS_INT_STR_RE = re.compile(r"\A[1-9][0-9]*\Z", re.ASCII)
_STRICT_NONNEG_INT_STR_RE = re.compile(r"\A[0-9]+\Z", re.ASCII)
_STRICT_NUMERIC_LIKE_RE = re.compile(r"\A[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z", re.ASCII)
_SAFE_STR_TASK_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z", re.ASCII)
_EXISTING_OFFLINE_MESSAGE_HINTS = (
    "任务已存在",
    "已存在",
    "already exist",
    "duplicate",
    "repeat",
)


def _freeze_value(value: Any) -> Any:
    """递归将嵌套 Mapping/list/set 冻结为不可变只读结构（FrozenDict / tuple / frozenset）。"""
    if isinstance(value, FrozenDict):
        return value
    if isinstance(value, Mapping):
        return FrozenDict(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(v) for v in value)
    return value


class FrozenDict(Mapping):
    """
    真正不可变只读映射（继承 collections.abc.Mapping + 底层 MappingProxyType，不继承可变 dict）：
    - 递归冻结所有嵌套 Mapping / list / set，确保离线提交归属明细在多线程调用间绝对不可篡改；
    - 彻底阻断 __setitem__ / __delitem__ / __setattr__ / __delattr__ / 重复调用 __init__ / dict.update 强改。
    """

    __slots__ = ("_proxy", "_initialized")

    def __new__(cls, *args, **kwargs):
        obj = super().__new__(cls)
        object.__setattr__(obj, "_initialized", False)
        object.__setattr__(obj, "_proxy", MappingProxyType({}))
        return obj

    def __init__(self, mapping=(), **kwargs):
        if object.__getattribute__(self, "_initialized"):
            raise TypeError("FrozenDict is immutable and cannot be re-initialized")
        raw = dict(mapping, **kwargs)
        frozen = {k: _freeze_value(v) for k, v in raw.items()}
        object.__setattr__(self, "_proxy", MappingProxyType(frozen))
        object.__setattr__(self, "_initialized", True)

    def __getitem__(self, key):
        return self._proxy[key]

    def __iter__(self):
        return iter(self._proxy)

    def __len__(self):
        return len(self._proxy)

    def __contains__(self, key):
        return key in self._proxy

    def __repr__(self):
        return f"FrozenDict({dict(self._proxy)!r})"

    def __eq__(self, other):
        if isinstance(other, FrozenDict):
            return dict(self._proxy) == dict(other._proxy)
        if isinstance(other, Mapping):
            return dict(self._proxy) == dict(other)
        return NotImplemented

    def _readonly(self, *args, **kwargs):
        raise TypeError("FrozenDict is immutable")

    __setitem__ = _readonly
    __delitem__ = _readonly
    __setattr__ = _readonly
    __delattr__ = _readonly
    pop = _readonly
    popitem = _readonly
    clear = _readonly
    update = _readonly
    setdefault = _readonly
    __ior__ = _readonly

    def to_dict(self) -> Dict[str, Any]:
        """转换为普通可变 dict/list 副本（用于 JSON 序列化或日志输出，不影响原不可变对象）。"""
        def _thaw(val: Any) -> Any:
            if isinstance(val, FrozenDict):
                return {k: _thaw(v) for k, v in val._proxy.items()}
            if isinstance(val, tuple):
                return [_thaw(v) for v in val]
            if isinstance(val, frozenset):
                return list(val)
            return val

        return _thaw(self)

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return FrozenDict({k: copy.deepcopy(v, memo) for k, v in self._proxy.items()})


def parse_offline_task_status(raw_status: Any) -> Optional[int]:
    """严格解析云端离线任务 status 字段（拒绝 bool、float、超长数字串与非法串）。"""
    if raw_status is None or isinstance(raw_status, (bool, float, dict, list, tuple, set)):
        return None
    if type(raw_status) is int:
        return raw_status
    if isinstance(raw_status, str):
        s = raw_status.strip()
        if 0 < len(s) <= 32 and _STRICT_OFFLINE_INT_RE.match(s):
            return int(s)
    return None


def parse_offline_task_percent_strict(raw_percent: Any) -> Tuple[Optional[Decimal], bool]:
    """严格解析云端任务进度 percentDone（拒绝 bool、下划线、NaN/Inf、超长串、越界及非法串）。返回 (Decimal_or_None, is_valid)。"""
    if raw_percent is None or raw_percent == "":
        return None, True
    if isinstance(raw_percent, (bool, dict, list, tuple, set)):
        return None, False
    if type(raw_percent) is int:
        d = Decimal(raw_percent)
    elif isinstance(raw_percent, float):
        if not math.isfinite(raw_percent):
            return None, False
        d = Decimal(str(raw_percent))
    elif isinstance(raw_percent, str):
        s = raw_percent.strip()
        if not s:
            return None, True
        if len(s) > 64 or not _STRICT_OFFLINE_PERCENT_RE.match(s):
            return None, False
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None, False
    else:
        return None, False
    if not d.is_finite() or d < Decimal("0") or d > Decimal("100"):
        return None, False
    return d, True


def is_offline_task_conflicted(task: Any) -> bool:
    """
    判定云端离线任务是否存在状态与进度冲突：
    - 存在非空 percentDone 但值非法/越界；
    - status in (0, 1) 但 percentDone >= 100；
    - status == -1 但 percentDone >= 100；
    - status == 2 但显式 percentDone != 100（例如 status=2, percentDone=15）！
    冲突任务绝不视为已完成或已失败终态，必须延后复查并严禁删除云端记录或触发清理！
    """
    if not isinstance(task, Mapping):
        return False
    status = parse_offline_task_status(task.get("status"))
    has_pct_key = "percentDone" in task and task.get("percentDone") not in (None, "")
    pct, pct_valid = parse_offline_task_percent_strict(task.get("percentDone"))
    if has_pct_key and not pct_valid:
        return True
    if status in (0, 1) and pct is not None and pct >= Decimal("100"):
        return True
    if status == -1 and pct is not None and pct >= Decimal("100"):
        return True
    if status == 2 and pct is not None and pct != Decimal("100"):
        return True
    return False


def is_offline_task_terminal_success(task: Any) -> bool:
    """
    统一明确完成终态判定（全仓单源契约）：
    - 必须为显式 status == 2 且进度未冲突（拒绝 status=2, percentDone=15 与 status=1, percentDone=100！）。
    """
    if not isinstance(task, Mapping):
        return False
    status = parse_offline_task_status(task.get("status"))
    if status != 2:
        return False
    return not is_offline_task_conflicted(task)


def is_offline_task_terminal_failed(task: Any) -> bool:
    """
    统一明确失败终态判定（全仓单源契约）：
    - 必须为显式 status == -1 且进度未冲突（拒绝 status=-1, percentDone=100！）。
    """
    if not isinstance(task, Mapping):
        return False
    status = parse_offline_task_status(task.get("status"))
    if status != -1:
        return False
    return not is_offline_task_conflicted(task)


def is_offline_task_active(task: Any) -> bool:
    """统一活跃任务判定：status in (0, 1) 且无状态冲突（0=排队中，1=下载中），严禁强杀或删除记录。"""
    if not isinstance(task, Mapping):
        return False
    if is_offline_task_conflicted(task):
        return False
    status = parse_offline_task_status(task.get("status"))
    return status in (0, 1)


def extract_owned_submit_keys(
    detail: Any,
    *,
    expected_account_fp: str = "",
    expected_token_version: Optional[int] = None,
) -> Tuple[bool, set, set]:
    """
    严格从请求级提交明细中提取本次提交真正归属的任务键集合 (ok, owned_keys, non_owned_keys)：
    - 仅接受逐任务显式 `owned_by_current_submit is True`；
    - 严禁从 `status == "created"`、独立的 `newly_created_urls` 列表或布尔返回值反向推断归属！
    - 若传入账号范围 (expected_account_fp / expected_token_version)，核验不一致时直接拒绝认领任何归属。
    """
    if not isinstance(detail, Mapping):
        return False, set(), set()

    ok = detail.get("ok") is True
    exp_fp = str(expected_account_fp or "").strip()
    if exp_fp:
        det_fp = str(detail.get("account_fingerprint") or "").strip()
        if det_fp != exp_fp:
            return False, set(), set()
    if expected_token_version is not None:
        det_ver = detail.get("account_token_version")
        if det_ver is None or isinstance(det_ver, bool) or int(det_ver) != int(expected_token_version):
            return False, set(), set()

    owned_keys: set = set()
    non_owned_keys: set = set()
    results = detail.get("results")
    if isinstance(results, (list, tuple)):
        for item in results:
            if not isinstance(item, Mapping):
                continue
            u = str(item.get("url") or item.get("link") or "").strip()
            ck = str(item.get("canonical_key") or "").strip() or canonical_offline_key(u) or u
            if not ck:
                continue
            if item.get("owned_by_current_submit") is True:
                owned_keys.add(ck)
            else:
                non_owned_keys.add(ck)
    owned_keys -= non_owned_keys
    return ok, owned_keys, non_owned_keys

_MAGNET_BTIH_RE = re.compile(r"xt=urn:btih:([a-zA-Z0-9]+)", re.IGNORECASE)
_ED2K_RAW_RE = re.compile(r"^ed2k://\|file\|[^|]+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)
_ED2K_UNQUOTED_RE = re.compile(r"^ed2k://\|file\|.+\|\d+\|([a-fA-F0-9]{32})(?:\||$)", re.IGNORECASE)

# 115 开放平台 /open/offline/clear_task 官方 flag 枚举
CLEAR_TASK_COMPLETED = 0              # 清空已完成（仅删任务记录，保留网盘源文件）
CLEAR_TASK_ALL = 1                    # 清空全部（仅删任务记录，保留网盘源文件）
CLEAR_TASK_FAILED = 2                 # 清空失败
CLEAR_TASK_RUNNING = 3                # 清空进行中（项目白名单禁止）
CLEAR_TASK_COMPLETED_WITH_SOURCE = 4  # 清空已完成任务并清空对应源文件（高危禁止）
CLEAR_TASK_ALL_WITH_SOURCE = 5        # 清空全部任务并清空对应源文件（高危禁止）

# 核心清空接口统一严格限定安全白名单 {0, 1, 2}
CLEAR_TASK_SAFE_FLAGS = (
    CLEAR_TASK_COMPLETED,
    CLEAR_TASK_ALL,
    CLEAR_TASK_FAILED,
)
CLEAR_TASK_DESTRUCTIVE_FLAGS = (
    CLEAR_TASK_COMPLETED_WITH_SOURCE,
    CLEAR_TASK_ALL_WITH_SOURCE,
)
CLEAR_TASK_VALID_FLAGS = CLEAR_TASK_SAFE_FLAGS


def canonical_offline_key(url: str) -> str:
    """
    计算离线下载链接的规范化匹配键（与 file_link_parser.canonicalize_download_link 共享单源实现）：
    - magnet: 提取 BTIH（32位 Base32 自动转为 40位小写十六进制）-> 'btih:<hash>'
    - ed2k: 提取 32位 MD4 小写十六进制 -> 'ed2k:<md4>'
    - http/https/ftp: 仅协议与主机转小写，完整保留区分大小写的路径、文件名、percent-encoding 与查询签名
    - thunder: 仅前缀 scheme 转小写，保留 Base64 payload 原始大小写
    """
    return canonicalize_download_link(url)


_canonical_offline_key = canonical_offline_key


def build_offline_task_index(tasks) -> dict:
    """
    为云端离线任务列表建立多级查找索引（优先保留靠前/最新的任务）：
    exact -> canonical (scheme/host/btih/ed2k-md4 规范化，完整保留路径/文件名/查询签名大小写) -> info_hash (btih 兜底)
    R12 P1-07: 若任务携带明确异链 URL（与 info_hash 对应的 btih 不一致），绝不注册到 info_hash 兜底索引！
    """
    exact = {}
    unquoted = {}
    canonical = {}
    by_info_hash = {}
    for task in (tasks or []):
        if not isinstance(task, dict):
            continue
        url = task.get("url") or ""
        ckey = canonical_offline_key(url) if isinstance(url, str) and url.strip() else ""
        if isinstance(url, str) and url:
            exact.setdefault(url, task)
            if ckey:
                canonical.setdefault(ckey, task)
        raw_ih = task.get("info_hash")
        ih = raw_ih.strip().lower() if isinstance(raw_ih, str) else ""
        if ih:
            # 仅当任务未携带 url 或其 url 规范键就是 btih:<ih> 时，才允许通过 info_hash 兜底索引命中！
            if (not ckey) or (ckey == f"btih:{ih}"):
                by_info_hash.setdefault(ih, task)
    return {
        "exact": exact,
        "unquoted": unquoted,
        "canonical": canonical,
        "info_hash": by_info_hash,
    }


def lookup_offline_task(index: dict, url: str):
    """
    按 exact -> canonical -> info_hash 顺序查找匹配的云端离线任务（绝不对区分大小写的路径/查询做全局小写降级）：
    R12 P1-07:
    - 绝不通过 info_hash 兜底匹配携带显式异链的任务；
    - 对磁链查询 (btih:<hex>)，若命中任务显式携带了冲突的 info_hash，亦拒绝误命中！
    """
    if not index or not url or not isinstance(url, str):
        return None
    ckey = canonical_offline_key(url)

    def _task_compatible_with_query(candidate: Any) -> bool:
        if not isinstance(candidate, dict):
            return False
        cand_url = candidate.get("url")
        if isinstance(cand_url, str) and cand_url.strip():
            cand_ck = canonical_offline_key(cand_url)
            if ckey and cand_ck and cand_ck != ckey:
                return False
        raw_ih = candidate.get("info_hash")
        cand_ih = raw_ih.strip().lower() if isinstance(raw_ih, str) else ""
        if ckey and ckey.startswith("btih:") and cand_ih and f"btih:{cand_ih}" != ckey:
            return False
        return True

    task = index["exact"].get(url)
    if task is not None and _task_compatible_with_query(task):
        return task
    if ckey:
        task = index["canonical"].get(ckey)
        if task is not None and _task_compatible_with_query(task):
            return task
        if ckey.startswith("btih:"):
            task = index["info_hash"].get(ckey[5:])
            if task is not None and _task_compatible_with_query(task):
                return task
    return None


class OpenAPI115OfflineMixin:
    """115 OpenAPI 离线下载任务提交、查重、轮询、配额与清理 Mixin。"""

    @handle_token_expiry
    def offline_download(self, download_url):
        """提交单条离线下载（offline_path 为空时回退 default_save_path，不再 KeyError；R12 P2-02 同步走子项/容器详细解析）"""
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

        wp_id = str(file_info["file_id"])
        data = {
            "urls": download_url,
            "wp_path_id": wp_id,
        }
        response = self._make_api_request("POST", url, data=data, headers=self._get_headers())
        _raise_if_rate_limited(response)
        top_code = self._extract_top_level_response_code(response)
        if isinstance(response, dict) and top_code == 40140125:
            return response
        is_err, _ = is_explicit_api_error_response(response)
        is_trunc, _ = is_explicit_truncated_response(response)
        if isinstance(response, dict) and response.get("state") is True and top_code in (None, 0) and not is_err and not is_trunc:
            eff_urls = [u.strip() for u in str(download_url or "").splitlines() if u.strip()]
            if eff_urls:
                entries, overall_ok = self._build_submit_entries_from_response(response, eff_urls, wp_id)
                if (not overall_ok) or any(e.get("status") not in ("created", "created_unverified") for e in entries):
                    init.logger.warn(f"离线下载任务添加失败(子项/容器异常或已存在): {response}")
                    return None
            self.invalidate_offline_page1_cache()
            init.logger.info(f"离线下载任务添加成功: {response.get('message', '')}")
            return True
        else:
            err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
            init.logger.warn(f"离线下载任务添加失败: {err_msg}")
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
        return parse_offline_task_status(raw_status)

    @staticmethod
    def _parse_task_percent_strict(raw_percent) -> Tuple[Optional[Decimal], bool]:
        return parse_offline_task_percent_strict(raw_percent)

    @staticmethod
    def is_offline_task_conflicted(task) -> bool:
        return is_offline_task_conflicted(task)

    @staticmethod
    def is_offline_task_terminal_success(task) -> bool:
        return is_offline_task_terminal_success(task)

    @staticmethod
    def is_offline_task_terminal_failed(task) -> bool:
        return is_offline_task_terminal_failed(task)

    @staticmethod
    def is_offline_task_active(task) -> bool:
        return is_offline_task_active(task)

    @staticmethod
    def _is_offline_task_conflicted(task) -> bool:
        return is_offline_task_conflicted(task)

    @staticmethod
    def _is_offline_task_completed(task) -> bool:
        return is_offline_task_terminal_success(task)

    @staticmethod
    def _is_offline_task_active(task) -> bool:
        return is_offline_task_active(task)

    @staticmethod
    def _is_offline_task_failed(task) -> bool:
        return is_offline_task_terminal_failed(task)

    def safe_delete_cloud_offline_record(
        self,
        task: Any,
        *,
        owned_by_current_submit: bool,
        expected_wp_path_id: str,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        expected_info_hash: str = "",
        expected_task_id: str = "",
    ) -> Tuple[bool, str]:
        """
        全仓统一的云端离线任务记录安全删除门禁（铁律：恒传 delete_source_file=False，绝不删网盘源文件）：
        必须同时满足全部 7 项核验才允许调用 /open/offline/del_task：
        1. owned_by_current_submit is True（经请求级明细或持久化证明归属当前提交）；
        2. 存在有效非空 info_hash 且无 task_id/id 别名冲突；
        3. 若传入 expected_info_hash，云端任务 info_hash 必须与之严格一致（拒绝 A/B 哈希冲突！）；
        4. 若传入 expected_task_id，云端任务 canonical task_id（兼容 task_id 与 id 别名）必须与之严格一致（拒绝 8→9 突变！）；
        5. 明确终态（is_offline_task_terminal_success 或 is_offline_task_terminal_failed，绝不删活跃或冲突态）；
        6. task.wp_path_id 非空且严格等于 expected_wp_path_id；
        7. 若传入 expected_account_fp / expected_token_version，当前账号指纹与版本未发生变化，
           并在发包瞬间绑定同一账号凭据头。
        """
        if not isinstance(task, Mapping):
            return False, "invalid_task"
        if owned_by_current_submit is not True:
            if getattr(init, "logger", None):
                init.logger.warn("防误删护栏触发：云端离线任务缺少明确归属证明，保留记录不删除")
            return False, "not_owned"

        if task.get("_task_id_invalid") is True:
            if getattr(init, "logger", None):
                init.logger.warn("防误删护栏触发：云端离线任务包含非法或冲突的 task_id/id 别名，拒绝删除")
            return False, "task_id_conflict"
        task_tid, tid_invalid = self._extract_canonical_task_id(task)
        if tid_invalid:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端离线任务 task_id/id 别名非法或冲突 "
                    f"(task_id={task.get('task_id')!r}, id={task.get('id')!r})，拒绝删除"
                )
            return False, "task_id_conflict"

        info_hash, ih_invalid = self._extract_canonical_info_hash(task)
        if ih_invalid or not info_hash:
            return False, "missing_info_hash"

        exp_ih = str(expected_info_hash or "").strip().lower()
        if exp_ih and info_hash.lower() != exp_ih:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端任务 info_hash 与持久化记录不一致 "
                    f"(cloud_ih={info_hash!r}, expected_ih={exp_ih!r})，拒绝删除"
                )
            return False, "info_hash_mismatch"

        if expected_task_id is not None and str(expected_task_id).strip() != "":
            exp_tid, exp_tid_inv = self._parse_valid_task_id(expected_task_id)
            if exp_tid_inv or not exp_tid:
                return False, "invalid_expected_task_id"
            if not task_tid or task_tid != exp_tid:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防误删护栏触发：云端任务 task_id 与持久化/提交记录不一致 "
                        f"(cloud_tid={task_tid!r}, expected_tid={exp_tid!r}, info_hash={info_hash})，拒绝删除"
                    )
                return False, "task_id_mismatch"

        if is_offline_task_conflicted(task):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端离线任务存在状态/进度冲突 "
                    f"(info_hash={info_hash}, status={task.get('status')!r}, percentDone={task.get('percentDone')!r})，拒绝删除"
                )
            return False, "status_conflicted"

        if is_offline_task_active(task):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端离线任务处于活跃态 (info_hash={info_hash}, status={task.get('status')!r})，拒绝删除"
                )
            return False, "task_active"

        if not (is_offline_task_terminal_success(task) or is_offline_task_terminal_failed(task)):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端离线任务非明确终态 (info_hash={info_hash}, status={task.get('status')!r})，拒绝删除"
                )
            return False, "non_terminal_status"

        exp_wp = str(expected_wp_path_id or "").strip()
        if not exp_wp or exp_wp == "0":
            if getattr(init, "logger", None):
                init.logger.warn(f"防误删护栏触发：缺少有效期望目录 wp_path_id (info_hash={info_hash})，拒绝删除")
            return False, "missing_expected_wp_path_id"

        task_wp = self._extract_task_wp_path_id(task)
        if not task_wp or task_wp != exp_wp:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防误删护栏触发：云端任务目录不一致或缺失 wp_path_id "
                    f"(info_hash={info_hash}, cloud_wp={task_wp!r}, expected_wp={exp_wp!r})，保留原记录"
                )
            return False, "wp_path_mismatch"

        if isinstance(expected_token_version, bool):
            return False, "token_version_changed"
        exp_fp = str(expected_account_fp or "").strip()
        has_exp_ver = isinstance(expected_token_version, int) and expected_token_version > 0
        if exp_fp or has_exp_ver:
            scope_fn = getattr(self, "_current_account_cache_scope", None)
            cur_ver, cur_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
            if exp_fp and cur_fp != exp_fp:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防误删护栏触发：删除云端任务前检测到账号切换 (info_hash={info_hash})，拒绝删除"
                    )
                return False, "account_switched"
            if has_exp_ver and cur_ver != expected_token_version:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防误删护栏触发：删除云端任务前检测到凭据版本变化 "
                        f"(info_hash={info_hash}, expected_ver={expected_token_version}, cur_ver={cur_ver})，拒绝删除"
                    )
                return False, "token_version_changed"

        is_default_del = (
            "del_faild_offline_task" not in getattr(self, "__dict__", {})
            and getattr(type(self), "del_faild_offline_task", None) is OpenAPI115OfflineMixin.del_faild_offline_task
        )
        if is_default_del and (exp_fp or has_exp_ver):
            ok = self.del_faild_offline_task(
                info_hash,
                delete_source_file=False,
                expected_account_fp=exp_fp,
                expected_token_version=expected_token_version if has_exp_ver else 0,
            )
        else:
            ok = self.del_faild_offline_task(info_hash, delete_source_file=False)
        if ok is True:
            return True, "deleted"
        return False, "delete_api_failed"

    @classmethod
    def _extract_duplicate_identity_graph(
        cls, response: Any
    ) -> Tuple[
        List[Tuple[str, str]],
        Dict[str, Dict[str, str]],
        Dict[str, set],
        set,
        bool,
        Dict[str, Dict[str, str]],
        set,
        Dict[str, set],
        Dict[str, str],
        Dict[str, set],
        Dict[str, set],
        set,
    ]:
        """
        R15/R16/R17/R18/R19 P0-03: Complete 3-way symmetric identity graph (`URL` <-> `info_hash` <-> `task_id`)
        with fixpoint conflict closure across the ENTIRE 10008 response tree:
        1) Every dict (top-level, `data`, nested `tasks`/`result`, list items, arbitrary nested dicts/lists
           up to max depth 8) contributes ALL `info_hash`, `task_id`/`cloud_task_id`/`id`, and URL credentials
           BEFORE deduplication;
        2) Ancestor URLs/`task_id`s propagate DOWN and descendant hashless URLs propagate UP;
        3) Fixpoint closure propagates ANY conflict (2+ URLs, 2+ task_ids, 2+ info_hashes, or invalid alias)
           throughout the connected `(URL, info_hash, task_id)` component while keeping unrelated tasks in a
           mixed batch completely intact!
        Returns `(deduped_entries, urls_by_tid, ihs_by_tid, conflicted_tids, has_global_conflict,
                  urls_by_ih, conflicted_ihs, tids_by_ih, global_orphan_urls,
                  tids_by_url, ihs_by_url, conflicted_urls)`.
        """
        if not isinstance(response, dict):
            return [], {}, {}, set(), True, {}, set(), {}, {}, {}, {}, set()

        ordered_ihs: List[str] = []
        candidate_ih_keys: set = set()
        urls_by_ih: Dict[str, Dict[str, str]] = {}
        conflicted_ihs: set = set()
        tids_by_ih: Dict[str, set] = {}
        ihs_by_tid: Dict[str, set] = {}
        urls_by_tid: Dict[str, Dict[str, str]] = {}
        conflicted_tids: set = set()
        tids_by_url: Dict[str, set] = {}
        ihs_by_url: Dict[str, set] = {}
        conflicted_urls: set = set()
        global_orphan_urls: Dict[str, str] = {}
        has_global_conflict = False

        def _ensure_ih(ih_val: str) -> str:
            ih_key = ih_val.strip().lower()
            if ih_key and ih_key not in urls_by_ih:
                ordered_ihs.append(ih_val)
                urls_by_ih[ih_key] = {}
                tids_by_ih[ih_key] = set()
            return ih_key

        def _ensure_tid(tid_val: str) -> str:
            tid_key = tid_val.strip()
            if tid_key and tid_key not in urls_by_tid:
                urls_by_tid[tid_key] = {}
                ihs_by_tid[tid_key] = set()
            return tid_key

        def _ensure_url(u_ck: str) -> str:
            if u_ck and u_ck not in tids_by_url:
                tids_by_url[u_ck] = set()
                ihs_by_url[u_ck] = set()
            return u_ck

        def _add_url_to_ih(ih_key: str, ih_val: str, u_val: str) -> None:
            if not ih_key or not u_val:
                return
            ck = _ensure_url(canonical_offline_key(u_val) or u_val)
            urls_by_ih[ih_key][ck] = u_val
            ihs_by_url[ck].add(ih_key)
            if cls._is_btih_hash_conflict(u_val, ih_val):
                conflicted_ihs.add(ih_key)
                conflicted_urls.add(ck)

        def _add_url_to_tid(tid_key: str, u_val: str) -> None:
            if not tid_key or not u_val:
                return
            ck = _ensure_url(canonical_offline_key(u_val) or u_val)
            urls_by_tid[tid_key][ck] = u_val
            tids_by_url[ck].add(tid_key)

        def _link_ih_tid(ih_key: str, tid_key: str) -> None:
            if ih_key and tid_key:
                tids_by_ih[ih_key].add(tid_key)
                ihs_by_tid[tid_key].add(ih_key)

        def _walk_dup_tree(
            node: Any,
            *,
            ancestor_urls: Tuple[Tuple[str, str], ...],
            ancestor_ihs: Tuple[Tuple[str, str], ...],
            ancestor_tids: Tuple[str, ...],
            allow_new_candidate: bool,
            depth: int,
        ) -> None:
            nonlocal has_global_conflict
            if depth < 0:
                has_global_conflict = True
                return
            if isinstance(node, list):
                for item in node:
                    if isinstance(item, dict):
                        is_dup_item = (
                            item.get("code") == 10008
                            or item.get("state") is False
                            or not item.get("state")
                        )
                        _walk_dup_tree(
                            item,
                            ancestor_urls=ancestor_urls,
                            ancestor_ihs=ancestor_ihs,
                            ancestor_tids=ancestor_tids,
                            allow_new_candidate=is_dup_item,
                            depth=depth - 1,
                        )
                    elif isinstance(item, list):
                        _walk_dup_tree(
                            item,
                            ancestor_urls=ancestor_urls,
                            ancestor_ihs=ancestor_ihs,
                            ancestor_tids=ancestor_tids,
                            allow_new_candidate=allow_new_candidate,
                            depth=depth - 1,
                        )
                return
            if not isinstance(node, dict):
                return

            u_val, u_inv = cls._extract_canonical_task_url(node)
            ih, ih_inv = cls._extract_canonical_info_hash(node)
            tid, tid_inv = cls._extract_canonical_task_id(node)

            u_ck_here = _ensure_url(canonical_offline_key(u_val) or u_val) if (u_val and not u_inv) else ""

            if ih_inv:
                for k in ("info_hash", "hash"):
                    raw_h = node.get(k)
                    if isinstance(raw_h, str) and raw_h.strip():
                        conflicted_ihs.add(raw_h.strip().lower())
                if tid and not tid_inv:
                    conflicted_tids.add(_ensure_tid(tid))
                for at in ancestor_tids:
                    conflicted_tids.add(at)
                if u_ck_here:
                    conflicted_urls.add(u_ck_here)
                for _ack, _ in ancestor_urls:
                    conflicted_urls.add(_ack)
                if not ancestor_ihs and node is response:
                    has_global_conflict = True
            if tid_inv:
                for k in ("task_id", "cloud_task_id", "id"):
                    raw_t = node.get(k)
                    if isinstance(raw_t, (str, int)) and not isinstance(raw_t, bool) and str(raw_t).strip():
                        conflicted_tids.add(str(raw_t).strip())
                if ih and not ih_inv:
                    conflicted_ihs.add(_ensure_ih(ih))
                for anc_k, _ in ancestor_ihs:
                    conflicted_ihs.add(anc_k)
                if u_ck_here:
                    conflicted_urls.add(u_ck_here)
                for _ack, _ in ancestor_urls:
                    conflicted_urls.add(_ack)
                if node is response:
                    has_global_conflict = True
            if u_inv:
                for uk in ("url", "link", "source", "task_url"):
                    raw_u = node.get(uk)
                    if isinstance(raw_u, str) and raw_u.strip():
                        conflicted_urls.add(_ensure_url(canonical_offline_key(raw_u.strip()) or raw_u.strip()))
                if ih and not ih_inv:
                    conflicted_ihs.add(_ensure_ih(ih))
                if tid and not tid_inv:
                    conflicted_tids.add(_ensure_tid(tid))
                for anc_k, _ in ancestor_ihs:
                    conflicted_ihs.add(anc_k)
                for at in ancestor_tids:
                    conflicted_tids.add(at)
                for _ack, _ in ancestor_urls:
                    conflicted_urls.add(_ack)
                if not ih and not tid and not ancestor_ihs and not ancestor_tids and not ancestor_urls:
                    has_global_conflict = True

            next_anc_urls = ancestor_urls
            if u_val and not u_inv:
                next_anc_urls = ancestor_urls + ((u_ck_here, u_val),)

            next_anc_tids = ancestor_tids
            cur_tid_key = ""
            if tid and not tid_inv:
                cur_tid_key = _ensure_tid(tid)
                if u_val and not u_inv:
                    _add_url_to_tid(cur_tid_key, u_val)
                for _ack, _au in ancestor_urls:
                    _add_url_to_tid(cur_tid_key, _au)
                for anc_k, _ in ancestor_ihs:
                    _link_ih_tid(anc_k, cur_tid_key)
                next_anc_tids = ancestor_tids + (cur_tid_key,)
            elif u_val and not u_inv and ancestor_tids:
                for at in ancestor_tids:
                    _add_url_to_tid(at, u_val)

            next_anc_ihs = ancestor_ihs
            if ih and not ih_inv:
                ih_key = _ensure_ih(ih)
                if allow_new_candidate:
                    candidate_ih_keys.add(ih_key)
                if u_val and not u_inv:
                    _add_url_to_ih(ih_key, ih, u_val)
                for _ack, _au in ancestor_urls:
                    _add_url_to_ih(ih_key, ih, _au)
                if cur_tid_key:
                    _link_ih_tid(ih_key, cur_tid_key)
                for at in ancestor_tids:
                    _link_ih_tid(ih_key, at)
                next_anc_ihs = ancestor_ihs + ((ih_key, ih),)
            elif u_val and not u_inv:
                if not cur_tid_key and not ancestor_tids:
                    global_orphan_urls[u_ck_here] = u_val
                if ancestor_ihs:
                    # Hashless descendant object carrying a URL propagates its URL UP to enclosing `info_hash`es!
                    for anc_k, anc_ih in ancestor_ihs:
                        _add_url_to_ih(anc_k, anc_ih, u_val)

            for k, v in node.items():
                if isinstance(v, (dict, list)):
                    child_allow = allow_new_candidate if isinstance(v, dict) else False
                    _walk_dup_tree(
                        v,
                        ancestor_urls=next_anc_urls,
                        ancestor_ihs=next_anc_ihs,
                        ancestor_tids=next_anc_tids,
                        allow_new_candidate=child_allow,
                        depth=depth - 1,
                    )

        _walk_dup_tree(
            response,
            ancestor_urls=(),
            ancestor_ihs=(),
            ancestor_tids=(),
            allow_new_candidate=True,
            depth=8,
        )
        if has_global_conflict:
            return (
                [],
                urls_by_tid,
                ihs_by_tid,
                conflicted_tids,
                True,
                urls_by_ih,
                conflicted_ihs,
                tids_by_ih,
                global_orphan_urls,
                tids_by_url,
                ihs_by_url,
                conflicted_urls,
            )

        # R19 P0-03: Fixpoint conflict closure across ALL THREE identity dimensions (`URL` <-> `info_hash` <-> `task_id`):
        # Any cardinality > 1 or invalid alias in a connected component marks EVERY linked URL, info_hash, and task_id
        # conflicted while leaving unrelated tasks in a mixed batch completely unaffected!
        for _u_ck, _ts in tids_by_url.items():
            if len(_ts) > 1:
                conflicted_urls.add(_u_ck)
        for _u_ck, _hs in ihs_by_url.items():
            if len(_hs) > 1:
                conflicted_urls.add(_u_ck)
        for _h_k, _ts in tids_by_ih.items():
            if len(_ts) > 1 or len(urls_by_ih.get(_h_k) or {}) > 1:
                conflicted_ihs.add(_h_k)
        for _t_k, _hs in ihs_by_tid.items():
            if len(_hs) > 1 or len(urls_by_tid.get(_t_k) or {}) > 1:
                conflicted_tids.add(_t_k)

        changed = True
        while changed:
            changed = False
            for _u_ck in list(conflicted_urls):
                for _h_k in ihs_by_url.get(_u_ck) or ():
                    if _h_k not in conflicted_ihs:
                        conflicted_ihs.add(_h_k)
                        changed = True
                for _t_k in tids_by_url.get(_u_ck) or ():
                    if _t_k not in conflicted_tids:
                        conflicted_tids.add(_t_k)
                        changed = True
            for _h_k in list(conflicted_ihs):
                for _u_ck in urls_by_ih.get(_h_k) or ():
                    if _u_ck not in conflicted_urls:
                        conflicted_urls.add(_u_ck)
                        changed = True
                for _t_k in tids_by_ih.get(_h_k) or ():
                    if _t_k not in conflicted_tids:
                        conflicted_tids.add(_t_k)
                        changed = True
            for _t_k in list(conflicted_tids):
                for _u_ck in urls_by_tid.get(_t_k) or ():
                    if _u_ck not in conflicted_urls:
                        conflicted_urls.add(_u_ck)
                        changed = True
                for _h_k in ihs_by_tid.get(_t_k) or ():
                    if _h_k not in conflicted_ihs:
                        conflicted_ihs.add(_h_k)
                        changed = True

        deduped = []
        seen_lower = set()
        for ih in ordered_ihs:
            ih_key = ih.strip().lower()
            if ih_key in seen_lower or ih_key in conflicted_ihs:
                continue
            linked_tids = tids_by_ih.get(ih_key) or set()
            if len(linked_tids) > 1:
                conflicted_ihs.add(ih_key)
                continue
            ck_map = dict(urls_by_ih.get(ih_key) or {})
            for tid_key in linked_tids:
                if tid_key in conflicted_tids or len(ihs_by_tid.get(tid_key) or set()) > 1:
                    conflicted_ihs.add(ih_key)
                    break
                for _tck, _tu in (urls_by_tid.get(tid_key) or {}).items():
                    if _tck in conflicted_urls or cls._is_btih_hash_conflict(_tu, ih):
                        conflicted_ihs.add(ih_key)
                        conflicted_urls.add(_tck)
                        break
                    ck_map[_tck] = _tu
                if ih_key in conflicted_ihs:
                    break
            if ih_key in conflicted_ihs:
                continue
            if not ck_map and global_orphan_urls:
                for _ock, _ou in global_orphan_urls.items():
                    if _ock in conflicted_urls or cls._is_btih_hash_conflict(_ou, ih):
                        conflicted_ihs.add(ih_key)
                        break
                    ck_map[_ock] = _ou
            if ih_key in conflicted_ihs or len(ck_map) > 1 or any(_ck in conflicted_urls for _ck in ck_map):
                conflicted_ihs.add(ih_key)
                for _ck in ck_map:
                    conflicted_urls.add(_ck)
                continue
            if ih_key not in candidate_ih_keys:
                continue
            seen_lower.add(ih_key)
            only_url = next(iter(ck_map.values())) if len(ck_map) == 1 else ""
            deduped.append((ih, only_url))
        return (
            deduped,
            urls_by_tid,
            ihs_by_tid,
            conflicted_tids,
            False,
            urls_by_ih,
            conflicted_ihs,
            tids_by_ih,
            global_orphan_urls,
            tids_by_url,
            ihs_by_url,
            conflicted_urls,
        )

    @classmethod
    def _extract_duplicate_info_hashes(cls, response) -> list:
        """
        从 10008 响应体中提取直接返回的 (info_hash, url) 列表（如有）。
        """
        return cls._extract_duplicate_identity_graph(response)[0]

    def find_offline_tasks_by_urls_checked(self, target_urls) -> Dict[str, Any]:
        """
        深度分页查找指定链接在 115 云端离线列表中的对应任务（全程绑定账号指纹与 token_version）：
        - R15 P0-04: 强制 `scan_all_pages=True` 扫完全部页，严禁单链接首页面命中失败态后提前停止
          而漏看后续页同一任务的活跃/冲突状态！
        - complete=True：同一账号下已完整遍历全部页且零失败；
        - complete=False：发生分页查询失败、切号、缺失/非法身份、跨页冲突或截断，任何错误时彻底清空已累计数据。
        """
        urls = [str(u).strip() for u in (target_urls or []) if str(u or "").strip()]
        if not urls:
            return {"matched": {}, "tasks": [], "complete": True, "error": None}
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        start_scope = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        qres = self.get_offline_tasks_for_links_checked(
            urls, max_pages=999, use_cache=False, scan_all_pages=True
        )
        end_scope = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        err = str(qres.get("error") or "")
        if end_scope != start_scope or err == "account_switched":
            return {"matched": {}, "tasks": [], "complete": False, "error": "account_switched"}
        if qres.get("complete") is not True or err:
            return {"matched": {}, "tasks": [], "complete": False, "error": err or "incomplete"}
        cloud_tasks = qres.get("tasks") or []
        index = build_offline_task_index(cloud_tasks)
        matched = {}
        for u in urls:
            task = lookup_offline_task(index, u)
            if task is not None:
                matched[u] = task
        return {
            "matched": matched,
            "tasks": cloud_tasks,
            "complete": True,
            "error": None,
        }

    def find_offline_tasks_by_urls(self, target_urls) -> dict:
        """深度分页查找指定链接在 115 云端离线列表中的对应任务（兼容旧返回 dict）。"""
        return self.find_offline_tasks_by_urls_checked(target_urls)["matched"]

    @classmethod
    def _build_offline_submit_detail(
        cls,
        entries: List[Dict[str, Any]],
        *,
        ok: bool = True,
        error: str = "",
        code: Any = None,
        account_token_version: Optional[int] = None,
        account_fingerprint: str = "",
        wp_path_id: str = "",
    ) -> FrozenDict:
        """
        构造请求级完全不可变的离线提交归属明细（FrozenDict + tuple）：
        - 逐任务显式携带 `owned_by_current_submit: bool`（仅在调用方明确传入 `owned_by_current_submit=True` 时为 True，
          绝不从 `status == "created"` 或外层列表反向推断！）；
        - 统一解析 `task_id`/`id` 与 `info_hash`/`hash` 别名，若存在冲突则强制剥夺归属；
        - 携带本次提交对应的账号范围 (`account_token_version`, `account_fingerprint`)、目标目录 CID (`wp_path_id`) 及任务身份。
        """
        normalized: List[FrozenDict] = []
        default_wp = str(wp_path_id or "").strip()
        for entry in (entries or []):
            if not isinstance(entry, Mapping):
                continue
            u = str(entry.get("url") or "").strip()
            if not u:
                continue
            status = str(entry.get("status") or "unknown").strip()
            owned = entry.get("owned_by_current_submit") is True
            tid_val, tid_inv = cls._extract_canonical_task_id(entry)
            ih_val, ih_inv = cls._extract_canonical_info_hash(entry)
            if tid_inv or ih_inv:
                owned = False
                if status == "created":
                    status = "failed"
                tid_val = ""
                ih_val = ""
            entry_wp = str(entry.get("wp_path_id") or default_wp).strip()
            normalized.append(FrozenDict({
                "url": u,
                "canonical_key": canonical_offline_key(u) or u,
                "status": status,
                "owned_by_current_submit": owned,
                "info_hash": ih_val or "",
                "task_id": tid_val or "",
                "wp_path_id": entry_wp,
            }))

        newly_created = tuple(r["url"] for r in normalized if r["owned_by_current_submit"] is True)
        existing_generic = tuple(r["url"] for r in normalized if r["status"] == "existing")
        existing_active = tuple(r["url"] for r in normalized if r["status"] == "existing_active")
        existing_done = tuple(r["url"] for r in normalized if r["status"] == "existing_done")
        preexisting = existing_generic + existing_active + existing_done
        failed = tuple(r["url"] for r in normalized if r["status"] == "failed")
        unknown = tuple(r["url"] for r in normalized if r["status"] == "unknown")

        return FrozenDict({
            "ok": bool(ok),
            "error": str(error or ""),
            "code": code,
            "account_token_version": account_token_version,
            "account_fingerprint": str(account_fingerprint or "").strip(),
            "wp_path_id": default_wp,
            "results": tuple(normalized),
            "by_url": FrozenDict({r["url"]: r for r in normalized}),
            "newly_created_urls": newly_created,
            "preexisting_urls": preexisting,
            "reused_urls": preexisting,
            "existing_active_urls": existing_active,
            "existing_done_urls": existing_done,
            "failed_urls": failed,
            "unknown_urls": unknown,
            "reused_existing": bool(preexisting),
        })

    def _record_offline_submit_results(
        self,
        entries: List[Dict[str, Any]],
        *,
        ok: bool = True,
        error: str = "",
        code: Any = None,
        wp_path_id: str = "",
        account_token_version: Optional[int] = None,
        account_fingerprint: Optional[str] = None,
        account_switched: bool = False,
    ) -> FrozenDict:
        """
        构造本次调用专属的不可变明细并返回；同时以独立深拷贝同步写入向后兼容属性
        `last_offline_submit_detail` / `last_offline_submit_results`（绝不与返回值共享对象）。
        若调用方传入提交前锁定的 (account_token_version, account_fingerprint)，严格以该起始快照为准，
        绝不重新读取当前全局凭据把账号 A 的提交错误归属给已切换的账号 B！
        """
        if account_token_version is not None or account_fingerprint is not None:
            tok_ver = int(account_token_version or 0)
            acct_fp = str(account_fingerprint or "").strip()
        else:
            scope_fn = getattr(self, "_current_account_cache_scope", None)
            tok_ver, acct_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        detail = self._build_offline_submit_detail(
            entries,
            ok=ok,
            error=error,
            code=code,
            account_token_version=tok_ver,
            account_fingerprint=acct_fp,
            wp_path_id=wp_path_id,
        )
        if account_switched:
            merged = dict(detail)
            merged["account_switched"] = True
            detail = FrozenDict(merged)
        self.last_offline_submit_detail = copy.deepcopy(detail)
        self.last_offline_submit_results = [dict(r) for r in detail["results"]]
        return detail

    @classmethod
    def _extract_top_level_response_code(cls, response: Any) -> Optional[int]:
        """提取响应顶层非零错误码（统一覆盖 _API_ERROR_CODE_KEYS 全部别名）。"""
        if not isinstance(response, Mapping):
            return None
        for key in _API_ERROR_CODE_KEYS:
            parsed = _parse_api_code(response.get(key))
            if parsed is not None and parsed != 0:
                return parsed
        return 0 if any(_parse_api_code(response.get(k)) == 0 for k in _API_ERROR_CODE_KEYS) else None

    @classmethod
    def _extract_canonical_task_url(cls, obj: Any) -> Tuple[str, bool]:
        """
        R12 P0-02/P1-07: 严格提取并校验全部 URL 别名字段 (url / link / source / task_url)，
        返回 (canonical_url_str, is_invalid_or_conflicted)：
        - 任意已出现且非 None 的别名不是 str -> 非法；
        - 多个非空别名规范化键不一致（如 url=磁链6, link=磁链8）-> 明确冲突！
        """
        if not isinstance(obj, Mapping):
            return "", True
        first_url = ""
        seen_cks: set = set()
        for uk in ("url", "link", "source", "task_url"):
            if uk not in obj or obj.get(uk) is None:
                continue
            raw_u = obj.get(uk)
            if not isinstance(raw_u, str):
                return "", True
            s = raw_u.strip()
            if not s:
                continue
            if not first_url:
                first_url = s
            ck = canonical_offline_key(s) or s
            seen_cks.add(ck)
        if len(seen_cks) > 1:
            return "", True
        return first_url, False

    @staticmethod
    def _is_btih_hash_conflict(url_str: str, info_hash_str: str) -> bool:
        """R12 P0-02/P1-07: 若 URL 为 magnet BTIH 链接且携带 info_hash，两者必须严格一致，否则为显式身份冲突！"""
        if not url_str or not info_hash_str:
            return False
        ck = canonical_offline_key(url_str) or ""
        if ck.startswith("btih:"):
            return info_hash_str.strip().lower() != ck[5:]
        return False

    @classmethod
    def _is_identity_consistent_with_target(cls, target_u: str, parsed: Mapping[str, Any]) -> bool:
        """R12 P0-02: 所有提交绑定入口（顶层回退、直连 URL、info_hash、位置回退）共用的身份一致性门禁。"""
        target_ck = canonical_offline_key(target_u) or target_u
        p_url = str(parsed.get("url") or "").strip()
        p_ih = str(parsed.get("info_hash") or "").strip().lower()
        if p_url:
            p_ck = canonical_offline_key(p_url) or p_url
            if p_ck != target_ck:
                return False
            if cls._is_btih_hash_conflict(p_url, p_ih):
                return False
        if p_ih and target_ck.startswith("btih:"):
            if f"btih:{p_ih}" != target_ck:
                return False
        return True

    @classmethod
    def _classify_submit_item(cls, obj: Any, *, inspect_data_children: bool = True) -> Dict[str, Any]:
        """
        严格逐项判定 115 /open/offline/add_task_urls 响应子项的真实状态与身份：
        - 即使外层 state=True，只要子项存在 state=False/0、code/errno/errcode==10008 或其他非零码、
          消息提示「任务已存在」/已存在/duplicate、显式 error、owned_by_current_submit=False，
          浮点复用标志 (duplicate=1.0)，或 task_id/id / info_hash/hash / url/link / BTIH vs info_hash 冲突，
          均绝不可标记为 created / owned_by_current_submit=True！
        """
        if not isinstance(obj, Mapping):
            return {
                "status": "failed",
                "owned_by_current_submit": False,
                "task_id": "",
                "info_hash": "",
                "url": "",
                "wp_path_id": "",
                "explicit_outcome": True,
            }

        tid, tid_invalid = cls._extract_canonical_task_id(obj)
        ih, ih_invalid = cls._extract_canonical_info_hash(obj)
        item_url, url_invalid = cls._extract_canonical_task_url(obj)
        btih_conflict = cls._is_btih_hash_conflict(item_url, ih or "")
        obj_dict = obj if isinstance(obj, dict) else dict(obj)
        item_trunc, _ = is_explicit_truncated_response(obj_dict)
        # R13/R14/R15 P0-02: Recursively inspect ALL nested dict/list/tuple fields on child items
        # (INCLUDING `data=[[{"ok": False}]]`, `result=[{"ok": False}]`, `data={"ok": False, "tasks": []}`,
        # and arbitrary deep containers!), while outer/middle containers (`inspect_data_children=False`)
        # unfold batch lists separately and inspect sibling nested keys explicitly!
        nested_data_unhealthy = False
        if inspect_data_children:
            nested_containers = {
                k: v for k, v in obj_dict.items() if isinstance(v, (dict, list, tuple))
            }
            if nested_containers:
                nested_data_unhealthy = is_explicit_api_error_or_truncated_deep(nested_containers)[0]

        raw_wp = obj.get("wp_path_id")
        wp_invalid = False
        item_wp = ""
        if "wp_path_id" in obj and raw_wp is not None and raw_wp != "":
            if isinstance(raw_wp, (bool, float, dict, list, tuple, set)):
                wp_invalid = True
            else:
                item_wp = str(raw_wp).strip()
                if not item_wp:
                    wp_invalid = True

        if tid_invalid or ih_invalid or url_invalid or btih_conflict or item_trunc or wp_invalid or nested_data_unhealthy:
            return {
                "status": "failed",
                "owned_by_current_submit": False,
                "task_id": "",
                "info_hash": "",
                "url": "" if url_invalid else item_url,
                "wp_path_id": item_wp if not wp_invalid else "",
                "explicit_outcome": True,
            }

        item_state = obj.get("state")
        state_is_false = (
            item_state is False
            or (type(item_state) is int and item_state == 0)
            or (isinstance(item_state, str) and item_state.strip().lower() in ("false", "0", "fail", "failed", "error"))
        )

        codes: List[int] = []
        invalid_code_present = False
        for k in _API_ERROR_CODE_KEYS:
            if k in obj and obj.get(k) is not None and obj.get(k) != "":
                c = _parse_api_code(obj.get(k))
                if c is None:
                    invalid_code_present = True
                else:
                    codes.append(c)
        has_10008 = any(c == 10008 for c in codes)
        has_nonzero_code = invalid_code_present or any(c != 0 for c in codes)

        raw_status_str = obj.get("status").strip().lower() if isinstance(obj.get("status"), str) else ""
        status_existing = raw_status_str in ("existing", "existing_active", "existing_done", "duplicate", "reused", "already_exists")
        status_failed = raw_status_str in ("failed", "error", "rejected", "invalid")

        def _is_truthy_reuse_flag(val: Any) -> bool:
            """R12 P0-02: 严格假值白名单——除明确假值外（None/False/0/0.0/空/'false'/'0'/'no'），
            一切真值（含 duplicate=1.0、'1.0'、2.0、nan 等）均 fail-closed 判为复用已存在任务！"""
            if val is None or val is False:
                return False
            if type(val) is int:
                return val != 0
            if isinstance(val, float):
                return (not math.isfinite(val)) or val != 0.0
            if isinstance(val, str):
                s = val.strip().lower()
                if s in ("", "false", "0", "0.0", "no", "none", "null"):
                    return False
                return True
            return True

        bool_existing = any(
            _is_truthy_reuse_flag(obj.get(rk))
            for rk in (
                "existing",
                "already_exists",
                "is_existing",
                "preexisting",
                "reused",
                "reused_existing",
                "is_reused",
                "duplicate",
                "is_duplicate",
                "repeated",
                "is_repeated",
                "existed",
                "is_existed",
            )
        )
        ok_is_false = "ok" in obj and _is_falsy_api_flag(obj.get("ok"))
        state_is_false = state_is_false or ("state" in obj and _is_falsy_api_flag(obj.get("state")))

        msg_parts = [
            str(obj.get(k) or "").strip()
            for k in ("message", "error_msg", "err_msg", "error", "msg")
            if obj.get(k) not in (None, False)
        ]
        combined_msg = " ".join(p for p in msg_parts if p).lower()
        msg_existing = any(h in combined_msg for h in _EXISTING_OFFLINE_MESSAGE_HINTS) or "10008" in combined_msg
        # R10 P0-02: ANY truthy `error` (INCLUDING `error=True`!) MUST be treated as explicit failure!
        has_explicit_error_field = bool(obj.get("error"))

        if has_10008 or status_existing or msg_existing or bool_existing:
            eff_st = raw_status_str if raw_status_str in ("existing_active", "existing_done") else "existing"
            return {
                "status": eff_st,
                "owned_by_current_submit": False,
                "task_id": tid or "",
                "info_hash": ih or "",
                "url": item_url,
                "wp_path_id": item_wp,
                "explicit_outcome": True,
            }

        owned_flag_rejected = (
            "owned_by_current_submit" in obj
            and obj.get("owned_by_current_submit") is not True
        )
        if (
            state_is_false
            or ok_is_false
            or has_nonzero_code
            or status_failed
            or has_explicit_error_field
            or owned_flag_rejected
        ):
            return {
                "status": "failed",
                "owned_by_current_submit": False,
                "task_id": tid or "",
                "info_hash": ih or "",
                "url": item_url,
                "wp_path_id": item_wp,
                "explicit_outcome": True,
            }

        # R11 P0-02: Require affirmative creation evidence! Empty `{}` or items lacking any positive
        # signal (`state=True/1`, `ok=True/1`, `status='created'`, or valid `task_id`/`info_hash`)
        # MUST NOT fabricate `owned_by_current_submit=True`!
        # R13 P0-02: Always preserve `wp_path_id` so middle-layer `{"wp_path_id": "99", "tasks": [...]}`
        # is properly validated by `_container_identity_conflicts`!
        has_positive_flag = (
            ("state" in obj and _is_positive_api_flag(obj.get("state")))
            or ("ok" in obj and _is_positive_api_flag(obj.get("ok")))
            or raw_status_str == "created"
            or obj.get("owned_by_current_submit") is True
        )
        has_affirmative_evidence = bool(has_positive_flag or tid or ih)
        if not has_affirmative_evidence:
            return {
                "status": "created_unverified",
                "owned_by_current_submit": False,
                "task_id": "",
                "info_hash": "",
                "url": item_url,
                "wp_path_id": item_wp,
                "explicit_outcome": False,
            }

        return {
            "status": "created",
            "owned_by_current_submit": True,
            "task_id": tid or "",
            "info_hash": ih or "",
            "url": item_url,
            "wp_path_id": item_wp,
            "explicit_outcome": True,
        }

    @classmethod
    def _extract_submit_response_outcomes(
        cls,
        response: Any,
        submitted_urls: List[str],
        *,
        expected_wp_id: str = "",
    ) -> Tuple[Dict[str, Dict[str, Any]], bool, bool]:
        """
        逐项解析 /open/offline/add_task_urls 响应（兼容 dict/list/data.tasks/data.result/顶层），
        返回 (outcomes_by_ck, has_unmatched_existing, has_unmatched_failure)。
        R12/R13 P0-02: 所有绑定入口统一经过 _is_identity_consistent_with_target 校验，外层/中间层携带显式异链、
        冲突 task_id、冲突 wp_path_id、截断标志或 tasks/result 双列表冲突均直接撤销归属！
        """
        outcomes: Dict[str, Dict[str, Any]] = {}
        has_unmatched_existing = False
        has_unmatched_failure = False
        if not isinstance(response, Mapping) or not submitted_urls:
            return outcomes, has_unmatched_existing, has_unmatched_failure

        url_to_ck = {u: (canonical_offline_key(u) or u) for u in submitted_urls}
        ck_to_url = {ck: u for u, ck in url_to_ck.items()}
        exp_wp_norm = str(expected_wp_id or "").strip()

        def _fail_rec(u_key: str) -> Dict[str, Any]:
            return {
                "status": "failed",
                "owned_by_current_submit": False,
                "task_id": "",
                "info_hash": "",
                "url": u_key,
                "explicit_outcome": True,
            }

        def _store(u_key: str, parsed: Dict[str, Any]) -> bool:
            """返回 True 表示身份一致并写入；False 表示与目标链接身份冲突或 wp_path_id 错配并强制撤销归属。"""
            if not u_key:
                return False
            ck = url_to_ck.get(u_key) or canonical_offline_key(u_key) or u_key
            target_u = ck_to_url.get(ck, u_key)
            p_wp = str(parsed.get("wp_path_id") or "").strip()
            if exp_wp_norm and p_wp and p_wp != exp_wp_norm:
                outcomes[ck] = _fail_rec(target_u)
                return False
            if not cls._is_identity_consistent_with_target(target_u, parsed):
                outcomes[ck] = _fail_rec(target_u)
                return False
            existing_rec = outcomes.get(ck)
            if existing_rec is None:
                outcomes[ck] = dict(parsed)
                return True
            # 若同一 URL 出现冲突条目，保守降级为非归属！
            if parsed.get("owned_by_current_submit") is not True:
                existing_rec["owned_by_current_submit"] = False
                if parsed.get("status") in ("failed", "existing", "existing_active", "existing_done"):
                    existing_rec["status"] = parsed["status"]
            if parsed.get("task_id"):
                if existing_rec.get("task_id") and existing_rec["task_id"] != parsed["task_id"]:
                    existing_rec["owned_by_current_submit"] = False
                    existing_rec["status"] = "failed"
                    existing_rec["task_id"] = ""
                else:
                    existing_rec["task_id"] = parsed["task_id"]
            if parsed.get("info_hash"):
                if existing_rec.get("info_hash") and existing_rec["info_hash"].lower() != parsed["info_hash"].lower():
                    existing_rec["owned_by_current_submit"] = False
                    existing_rec["status"] = "failed"
                    existing_rec["info_hash"] = ""
                else:
                    existing_rec["info_hash"] = parsed["info_hash"]
            return True

        def _container_identity_conflicts(parsed_container: Mapping[str, Any]) -> bool:
            c_wp = str(parsed_container.get("wp_path_id") or "").strip()
            if exp_wp_norm and c_wp and c_wp != exp_wp_norm:
                return True
            c_url = str(parsed_container.get("url") or "").strip()
            c_ih = str(parsed_container.get("info_hash") or "").strip().lower()
            if c_url:
                c_ck = canonical_offline_key(c_url) or c_url
                if c_ck not in ck_to_url:
                    return True
                if not cls._is_identity_consistent_with_target(ck_to_url[c_ck], parsed_container):
                    return True
            elif c_ih:
                if len(submitted_urls) == 1:
                    if not cls._is_identity_consistent_with_target(submitted_urls[0], parsed_container):
                        return True
                else:
                    btih_targets = [ck for ck in ck_to_url if ck.startswith("btih:")]
                    if btih_targets and f"btih:{c_ih}" not in ck_to_url:
                        return True
            return False

        # R10/R12/R13/R15 P0-02: ALWAYS evaluate outer response FIRST (error flags, truncation,
        # sibling nested containers, wp_path_id, foreign URL/hash)!
        resp_dict = response if isinstance(response, dict) else dict(response)
        outer_err, _ = is_explicit_api_error_response(resp_dict)
        outer_trunc, _ = is_explicit_truncated_response(resp_dict)
        outer_extra_containers = {
            k: v for k, v in resp_dict.items() if k != "data" and isinstance(v, (dict, list, tuple))
        }
        outer_nested_err = (
            is_explicit_api_error_or_truncated_deep(outer_extra_containers)[0]
            if outer_extra_containers
            else False
        )
        top_parsed_all = cls._classify_submit_item(response, inspect_data_children=False)
        if (
            outer_err
            or outer_trunc
            or outer_nested_err
            or top_parsed_all["status"] != "created"
            or top_parsed_all.get("owned_by_current_submit") is not True
            or _container_identity_conflicts(top_parsed_all)
        ):
            is_outer_existing = (
                (not outer_err)
                and (not outer_trunc)
                and (not outer_nested_err)
                and (not _container_identity_conflicts(top_parsed_all))
                and str(top_parsed_all.get("status") or "").startswith("existing")
            )
            forced_status = str(top_parsed_all.get("status") or "failed") if is_outer_existing else "failed"
            for u in submitted_urls:
                outcomes[url_to_ck[u]] = {
                    "status": forced_status,
                    "owned_by_current_submit": False,
                    "task_id": "",
                    "info_hash": "",
                    "url": u,
                    "explicit_outcome": True,
                }
            return outcomes, is_outer_existing, (not is_outer_existing)

        container_constraints: List[Dict[str, Any]] = []
        if top_parsed_all.get("task_id") or top_parsed_all.get("info_hash") or top_parsed_all.get("url"):
            container_constraints.append(top_parsed_all)

        raw_data = response.get("data")
        raw_items: List[Any] = []
        from_multiple_lists = False
        if isinstance(raw_data, Mapping):
            has_tasks_list = isinstance(raw_data.get("tasks"), list)
            has_result_list = isinstance(raw_data.get("result"), list)
            is_data_container = has_tasks_list or has_result_list
            if is_data_container:
                from_multiple_lists = bool(has_tasks_list and has_result_list)
                # R11/R12/R13/R15/R16 P0-02: Evaluate intermediate `data` container BEFORE unfolding!
                # Exclude ONLY the key(s) that are ACTUALLY unfolded lists (`has_tasks_list` / `has_result_list`);
                # any non-list dict/object under `result` or `tasks` (e.g. `data={"tasks": [G], "result": {"ok": False}}`)
                # or any other sibling nested container MUST be recursively checked!
                data_dict = raw_data if isinstance(raw_data, dict) else dict(raw_data)
                mid_err, _ = is_explicit_api_error_response(data_dict)
                mid_trunc, _ = is_explicit_truncated_response(data_dict)
                unfolded_list_keys = set()
                if has_tasks_list:
                    unfolded_list_keys.add("tasks")
                if has_result_list:
                    unfolded_list_keys.add("result")
                mid_extra_containers = {
                    k: v
                    for k, v in data_dict.items()
                    if k not in unfolded_list_keys and isinstance(v, (dict, list, tuple))
                }
                mid_nested_err = (
                    is_explicit_api_error_or_truncated_deep(mid_extra_containers)[0]
                    if mid_extra_containers
                    else False
                )
                if not mid_nested_err:
                    for _nonlist_k in ("tasks", "result"):
                        if _nonlist_k not in unfolded_list_keys and _nonlist_k in data_dict:
                            _nv = data_dict.get(_nonlist_k)
                            if _nv is not None and _is_falsy_api_flag(_nv):
                                mid_nested_err = True
                                break
                mid_parsed = cls._classify_submit_item(data_dict, inspect_data_children=False)
                mid_bad_status = mid_parsed["status"] not in ("created", "created_unverified")
                mid_id_conflict = _container_identity_conflicts(mid_parsed)
                if mid_err or mid_trunc or mid_nested_err or mid_bad_status or mid_id_conflict:
                    is_mid_existing = (
                        (not mid_err)
                        and (not mid_trunc)
                        and (not mid_nested_err)
                        and (not mid_id_conflict)
                        and str(mid_parsed.get("status") or "").startswith("existing")
                    )
                    forced_mid_st = str(mid_parsed.get("status") or "failed") if is_mid_existing else "failed"
                    for u in submitted_urls:
                        outcomes[url_to_ck[u]] = {
                            "status": forced_mid_st,
                            "owned_by_current_submit": False,
                            "task_id": "",
                            "info_hash": "",
                            "url": u,
                            "explicit_outcome": True,
                        }
                    return outcomes, is_mid_existing, (not is_mid_existing)

                if mid_parsed.get("task_id") or mid_parsed.get("info_hash") or mid_parsed.get("url"):
                    container_constraints.append(mid_parsed)

                # If BOTH `tasks` and `result` lists exist, evaluate ALL entries from BOTH so neither hides failures!
                if has_tasks_list:
                    raw_items.extend(list(raw_data["tasks"]))
                if has_result_list:
                    raw_items.extend(list(raw_data["result"]))
            elif raw_data:
                raw_items = [raw_data]
        elif isinstance(raw_data, list):
            raw_items = list(raw_data)

        # Seed any container-level explicit identity (e.g. outer/mid `task_id="9"` with `url=U`) into `_store`
        # BEFORE binding child items so any child `task_id="8"` conflict immediately revokes ownership!
        if raw_items and container_constraints:
            for c_parsed in container_constraints:
                if c_parsed.get("url"):
                    c_ck = canonical_offline_key(c_parsed["url"]) or c_parsed["url"]
                    if c_ck in ck_to_url:
                        if not _store(ck_to_url[c_ck], c_parsed):
                            has_unmatched_failure = True
                elif len(submitted_urls) == 1 and (c_parsed.get("task_id") or c_parsed.get("info_hash")):
                    if not _store(submitted_urls[0], c_parsed):
                        has_unmatched_failure = True

        if not raw_items:
            if top_parsed_all["task_id"] or top_parsed_all["info_hash"] or top_parsed_all["url"]:
                if top_parsed_all["url"]:
                    top_ck = canonical_offline_key(top_parsed_all["url"]) or top_parsed_all["url"]
                    if top_ck in ck_to_url:
                        if not _store(ck_to_url[top_ck], top_parsed_all):
                            has_unmatched_failure = True
                    else:
                        has_unmatched_failure = True
                elif len(submitted_urls) == 1:
                    if not _store(submitted_urls[0], top_parsed_all):
                        has_unmatched_failure = True
            return outcomes, has_unmatched_existing, has_unmatched_failure

        unmatched: List[Tuple[int, Dict[str, Any]]] = []
        for idx, raw_item in enumerate(raw_items):
            parsed = cls._classify_submit_item(raw_item)
            matched = False
            if parsed["url"]:
                item_ck = canonical_offline_key(parsed["url"]) or parsed["url"]
                if item_ck in ck_to_url:
                    if not _store(ck_to_url[item_ck], parsed):
                        has_unmatched_failure = True
                    matched = True
            if not matched and parsed["info_hash"] and not parsed["url"]:
                btih_ck = f"btih:{parsed['info_hash'].lower()}"
                if btih_ck in ck_to_url:
                    if not _store(ck_to_url[btih_ck], parsed):
                        has_unmatched_failure = True
                    matched = True
            if not matched:
                unmatched.append((idx, parsed))

        if unmatched:
            # R14 P0-02: When `tasks` and `result` were BOTH present (`from_multiple_lists=True`),
            # positional binding across concatenated lists is ambiguous and FORBIDDEN — any unmatched
            # failure/10008 entry MUST set `has_unmatched_existing` / `has_unmatched_failure` and revoke ownership!
            if (not from_multiple_lists) and len(submitted_urls) == 1 and len(raw_items) == 1:
                only_parsed = unmatched[0][1]
                if cls._is_identity_consistent_with_target(submitted_urls[0], only_parsed):
                    if not _store(submitted_urls[0], only_parsed):
                        has_unmatched_failure = True
                else:
                    outcomes[url_to_ck[submitted_urls[0]]] = _fail_rec(submitted_urls[0])
                    has_unmatched_failure = True
            elif (not from_multiple_lists) and len(raw_items) == len(submitted_urls):
                for idx, parsed in unmatched:
                    if cls._is_identity_consistent_with_target(submitted_urls[idx], parsed):
                        if not _store(submitted_urls[idx], parsed):
                            has_unmatched_failure = True
                    else:
                        outcomes[url_to_ck[submitted_urls[idx]]] = _fail_rec(submitted_urls[idx])
                        has_unmatched_failure = True
            else:
                for _idx, parsed in unmatched:
                    if parsed.get("url") or parsed.get("info_hash") or parsed.get("owned_by_current_submit") is not True:
                        if str(parsed.get("status") or "").startswith("existing"):
                            has_unmatched_existing = True
                        else:
                            has_unmatched_failure = True

        return outcomes, has_unmatched_existing, has_unmatched_failure

    @classmethod
    def _build_submit_entries_from_response(
        cls,
        response: Any,
        submitted_urls: List[str],
        wp_id: str,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        根据外层 state=True 的提交响应逐项构造结果条目，返回 (entries, overall_ok)：
        - 任意子项 state=False / code=10008 / errno=10008 / 提示已存在 / 身份别名冲突 / wp_path_id 错配，
          均绝不标为 created 或 owned=True！
        """
        outcomes, has_unmatched_existing, has_unmatched_failure = cls._extract_submit_response_outcomes(
            response, submitted_urls, expected_wp_id=str(wp_id or "")
        )
        entries: List[Dict[str, Any]] = []
        any_failed = has_unmatched_failure
        any_unknown = False
        any_created_or_existing = False

        for u in submitted_urls:
            ck = canonical_offline_key(u) or u
            rec = outcomes.get(ck)
            if rec is not None:
                st = str(rec.get("status") or "failed")
                # R13 P0-02: If response also carried an unidentifiable failure or 10008/existing entry
                # (e.g., dual lists `tasks=[good], result=[{code:10008}]`), revoke fresh ownership!
                if has_unmatched_failure:
                    owned = False
                    if st in ("created", "created_unverified"):
                        st = "failed"
                elif has_unmatched_existing:
                    owned = False
                    if st in ("created", "created_unverified"):
                        st = "existing"
                else:
                    owned = (rec.get("owned_by_current_submit") is True) and (st == "created")
                entries.append({
                    "url": u,
                    "status": st,
                    "owned_by_current_submit": owned,
                    "wp_path_id": wp_id,
                    "task_id": "" if (has_unmatched_failure or has_unmatched_existing) else str(rec.get("task_id") or ""),
                    "info_hash": "" if (has_unmatched_failure or has_unmatched_existing) else str(rec.get("info_hash") or ""),
                })
                if st == "failed":
                    any_failed = True
                elif st == "unknown":
                    any_unknown = True
                else:
                    any_created_or_existing = True
            elif has_unmatched_failure:
                entries.append({
                    "url": u,
                    "status": "failed",
                    "owned_by_current_submit": False,
                    "wp_path_id": wp_id,
                    "task_id": "",
                    "info_hash": "",
                })
                any_failed = True
            elif has_unmatched_existing:
                entries.append({
                    "url": u,
                    "status": "existing",
                    "owned_by_current_submit": False,
                    "wp_path_id": wp_id,
                    "task_id": "",
                    "info_hash": "",
                })
                any_created_or_existing = True
            else:
                # R10 P0-02: Missing per-item creation evidence (e.g. `data=[]` or unmatched URL)
                # MUST NOT fabricate `owned_by_current_submit=True`! Submission succeeds (`overall_ok=True`)
                # so downloads proceed normally, while automatic destructive clean/AV rename stay blocked!
                entries.append({
                    "url": u,
                    "status": "created_unverified",
                    "owned_by_current_submit": False,
                    "wp_path_id": wp_id,
                    "task_id": "",
                    "info_hash": "",
                })
                any_created_or_existing = True

        overall_ok = (not any_failed) and (not any_unknown) and any_created_or_existing
        return entries, overall_ok

    @classmethod
    def _extract_submit_response_identities(
        cls,
        response: Any,
        submitted_urls: List[str],
    ) -> Dict[str, Dict[str, str]]:
        """向后兼容：从提交响应中提取每条有效链接对应的 canonical task_id 与 info_hash。"""
        outcomes, _unm_ex, _unm_fail = cls._extract_submit_response_outcomes(response, submitted_urls)
        identities: Dict[str, Dict[str, str]] = {}
        for ck, rec in outcomes.items():
            tid = str(rec.get("task_id") or "")
            ih = str(rec.get("info_hash") or "")
            if tid or ih:
                identities[ck] = {"task_id": tid, "info_hash": ih}
        return identities

    def _bind_offline_op_headers(
        self,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
        *,
        enforce_zero_version: bool = False,
    ) -> Tuple[Optional[Dict[str, str]], str]:
        """在执行离线任务提交/删除/清空前，于 _token_lock 内原子核验并绑定起始账号请求头。"""
        resolver = getattr(self, "_resolve_bound_headers", None)
        if callable(resolver):
            return resolver(
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
                enforce_zero_version=enforce_zero_version,
            )
        return self._get_headers(), "ok"

    def get_last_offline_submit_results(self) -> List[Dict[str, Any]]:
        """返回最近一次离线提交的逐条状态列表（兼容旧调用方）。"""
        return [dict(r) for r in (getattr(self, "last_offline_submit_results", None) or [])]

    def get_last_offline_submit_detail(self) -> FrozenDict:
        """返回最近一次离线提交的结构化归属汇总（兼容旧调用方）。"""
        detail = getattr(self, "last_offline_submit_detail", None)
        if isinstance(detail, Mapping):
            return copy.deepcopy(detail)
        return self._build_offline_submit_detail([], ok=False)

    def submit_offline_tasks_detailed(
        self,
        download_urls: Any,
        save_path: str,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
    ) -> FrozenDict:
        """
        提交单条或批量离线任务并直接返回本次请求专属的不可变结构化归属明细
        （created / existing_active / existing_done / failed / unknown），绝不依赖共享实例属性。
        """
        if isinstance(download_urls, str):
            raw_list = [u.strip() for u in download_urls.splitlines() if u.strip()]
        else:
            raw_list = [str(u).strip() for u in (download_urls or []) if str(u or "").strip()]
        deduped = self._dedupe_offline_urls(raw_list)
        if not deduped:
            return self._record_offline_submit_results([], ok=False, error="缺少有效下载链接")

        try:
            return self.offline_download_specify_path_batch_with_detail(
                deduped,
                save_path,
                owned_info_hashes=owned_info_hashes,
            )
        except RateLimitAPIError:
            raise
        except NonRetryableAPIError as e:
            err_detail = getattr(e, "submit_detail", None)
            if isinstance(err_detail, Mapping) and err_detail.get("results"):
                merged = dict(err_detail)
                merged["ok"] = False
                merged["error"] = str(e)
                merged["code"] = e.code
                return FrozenDict(merged)
            scope_fn = getattr(self, "_current_account_cache_scope", None)
            tok_ver, acct_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
            return self._build_offline_submit_detail(
                [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in deduped],
                ok=False,
                error=str(e),
                code=e.code,
                account_token_version=tok_ver,
                account_fingerprint=acct_fp,
            )

    def _raise_duplicate_error(self, message: str, *, code=10008, response=None, detail: Optional[Mapping] = None):
        err = NonRetryableAPIError(message, code=code, response=response)
        if isinstance(detail, Mapping):
            err.submit_detail = copy.deepcopy(detail)
        raise err

    @staticmethod
    def _extract_task_wp_path_id(task: Any) -> str:
        """安全提取云端任务的 wp_path_id（拒绝 bool 与容器类型，空/缺失返回 ''）。"""
        if not isinstance(task, Mapping):
            return ""
        raw = task.get("wp_path_id")
        if raw is None or isinstance(raw, (bool, dict, list, tuple, set)):
            return ""
        val = str(raw).strip()
        return "" if val in ("", "0") else val

    def _handle_duplicate_offline_submit_detailed(
        self,
        submitted_urls,
        api_url,
        wp_path_id,
        response,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
        _enforce_zero_version: bool = False,
    ) -> Tuple[Any, FrozenDict]:
        """
        统一处理 115 添加离线任务返回的 code == 10008（任务已存在）错误，并返回 (result, request_detail)：
        - 铁律 1：严禁传递 delete_source_file=True（自动路径全面禁止删除源文件，恒传 delete_source_file=False）；
        - 铁律 2：严禁删除活跃 (status in (0, 1))、状态冲突、已完成 (status == 2)、状态未知、或未证明归属的云端历史失败记录！
        - 铁律 3：10008 云端查询必须 complete is True；且仅当调用方显式传入经持久化核验的 owned_info_hashes
          证明该失败记录归属当前任务，且 task.wp_path_id 明确等于本次提交目标目录 CID 时，才允许通过
          safe_delete_cloud_offline_record() 清理失败记录并重提；否则一律保留历史记录并抛出 NonRetryableAPIError(10008)！
        - 铁律 4（R4-P0-01）：入口拒绝空账号快照并严格锁死为提交入口快照 (start_fp, start_ver)，
          全流程（查云端、删失败记录、重提 POST）均复核并透传锁内绑定请求头，彻底杜绝切换账号 B 后由 B 发出重复任务重提请求！
        - 直接返回请求级真不可变明细（FrozenDict），逐任务显式标记 owned_by_current_submit。
        """
        urls = [u for u in (submitted_urls or []) if u]
        target_wp_str = str(wp_path_id or "").strip()
        verified_owned_hashes = {
            str(ih).strip().lower()
            for ih in (owned_info_hashes or ())
            if isinstance(ih, str) and str(ih).strip()
        }
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _cur_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        cur_ver0, cur_fp0 = _cur_scope()

        def _abort_dup_switched(fp_val: str, ver_val: int, err_msg: str = "account_switched") -> Tuple[bool, FrozenDict]:
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号重复重提护栏触发：10008 重复处理阶段检测到账号异常或切换 "
                    f"(reason={err_msg}, start_ver={ver_val}, start_fp={fp_val!r})，立即中止且禁止发包"
                )
            detail_sw = self._record_offline_submit_results(
                [
                    {
                        "url": u,
                        "status": "failed",
                        "owned_by_current_submit": False,
                        "wp_path_id": target_wp_str,
                    }
                    for u in urls
                ],
                ok=False,
                error=err_msg,
                code=None,
                wp_path_id=target_wp_str,
                account_token_version=ver_val,
                account_fingerprint=fp_val,
                account_switched=(err_msg == "account_switched"),
            )
            return False, detail_sw

        if expected_account_fp is not None or expected_token_version is not None:
            start_fp = expected_account_fp.strip() if type(expected_account_fp) is str else ""
            if not start_fp:
                return _abort_dup_switched("", 0, "empty_account_credentials")
            if expected_token_version is not None:
                if (
                    isinstance(expected_token_version, bool)
                    or type(expected_token_version) is not int
                    or expected_token_version < 0
                    or (expected_token_version == 0 and not _enforce_zero_version)
                ):
                    return _abort_dup_switched(start_fp, 0, "invalid_account_snapshot")
                start_ver = expected_token_version
            else:
                start_ver = cur_ver0
        else:
            start_ver, start_fp = eff_scope_fn() if callable(eff_scope_fn) else (cur_ver0, cur_fp0)
            if not start_fp:
                return _abort_dup_switched("", 0, "empty_account_credentials")

        def _scope_changed_dup() -> bool:
            if not start_fp:
                return True
            c_ver, c_fp = _cur_scope()
            return c_ver != start_ver or c_fp != start_fp

        # R4-P0-01 入口硬拦截：若在进入 10008 重复处理前已切号，立即中止，零查询、零删除、零重提！
        if _scope_changed_dup():
            return _abort_dup_switched(start_fp, start_ver, "account_switched")

        if not urls:
            detail = self._record_offline_submit_results(
                [],
                ok=False,
                error="任务已存在",
                code=10008,
                wp_path_id=target_wp_str,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
            )
            self._raise_duplicate_error(
                response.get("message", "任务已存在") if isinstance(response, dict) else "任务已存在",
                code=10008,
                response=response,
                detail=detail,
            )

        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)

        def _run_dup_flow() -> Tuple[Any, FrozenDict]:
            if _scope_changed_dup():
                return _abort_dup_switched(start_fp, start_ver, "account_switched")

            (
                direct_entries,
                dup_urls_by_tid,
                dup_ihs_by_tid,
                dup_conflicted_tids,
                dup_global_conflict,
                dup_urls_by_ih,
                dup_conflicted_ihs,
                dup_tids_by_ih,
                dup_orphan_urls,
                dup_tids_by_url,
                dup_ihs_by_url,
                dup_conflicted_urls,
            ) = self._extract_duplicate_identity_graph(response)

            init.logger.warn(
                f"检测到重复任务（code: 10008），深度核查 {len(urls)} 个链接对应的云端状态"
                f"（响应携带 {len(direct_entries)} 个 info_hash）..."
            )
            checked = self.find_offline_tasks_by_urls_checked(urls)
            if _scope_changed_dup() or checked.get("error") == "account_switched":
                return _abort_dup_switched(start_fp, start_ver, "account_switched")

            matched_map = checked["matched"]
            cloud_tasks = checked["tasks"]
            query_complete = checked.get("complete") is True

            def _target_url_conflicts_in_10008(target_u: str) -> bool:
                """R19 P0-03: Check whether `target_u` itself is conflicted in the 10008 identity graph
                (e.g. same URL associated with conflicting task_ids/info_hashes/aliases)."""
                if dup_global_conflict:
                    return True
                t_ck = canonical_offline_key(target_u) or target_u
                if t_ck in dup_conflicted_urls:
                    return True
                if len(dup_tids_by_url.get(t_ck) or set()) > 1:
                    return True
                if len(dup_ihs_by_url.get(t_ck) or set()) > 1:
                    return True
                if t_ck.startswith("btih:"):
                    btih_h = t_ck[5:]
                    if btih_h in dup_conflicted_ihs:
                        return True
                if len(urls) == 1 and dup_orphan_urls and any(o_ck != t_ck for o_ck in dup_orphan_urls):
                    return True
                return False

            def _cloud_task_conflicts_with_10008(target_u: str, cloud_task: Mapping[str, Any]) -> bool:
                """R18/R19 P0-03: Cross-validate ANY matched cloud task (whether matched directly by URL/BTIH
                or via `direct_entries`) against the complete 3-way 10008 identity graph!"""
                if _target_url_conflicts_in_10008(target_u):
                    return True
                t_ck = canonical_offline_key(target_u) or target_u
                c_ih, c_ih_inv = self._extract_canonical_info_hash(cloud_task)
                c_tid, c_tid_inv = self._extract_canonical_task_id(cloud_task)
                if c_ih_inv or c_tid_inv:
                    return True
                url_claimed_tids = dup_tids_by_url.get(t_ck) or set()
                url_claimed_ihs = dup_ihs_by_url.get(t_ck) or set()
                if c_tid and url_claimed_tids and c_tid not in url_claimed_tids:
                    return True
                if c_ih and url_claimed_ihs and c_ih.strip().lower() not in url_claimed_ihs:
                    return True
                if c_ih:
                    c_ih_k = c_ih.strip().lower()
                    if c_ih_k in dup_conflicted_ihs:
                        return True
                    for u_ck in (dup_urls_by_ih.get(c_ih_k) or {}):
                        if u_ck != t_ck:
                            return True
                    linked_tids = dup_tids_by_ih.get(c_ih_k) or set()
                    if len(linked_tids) > 1:
                        return True
                    if c_tid and linked_tids and c_tid not in linked_tids:
                        return True
                    for lt in linked_tids:
                        if lt in dup_conflicted_tids:
                            return True
                        if any(u_ck != t_ck for u_ck in (dup_urls_by_tid.get(lt) or {})):
                            return True
                if c_tid:
                    if c_tid in dup_conflicted_tids:
                        return True
                    claimed_ihs = dup_ihs_by_tid.get(c_tid) or set()
                    if len(claimed_ihs) > 1:
                        return True
                    if c_ih and claimed_ihs and any(ci != c_ih.strip().lower() for ci in claimed_ihs):
                        return True
                    if any(u_ck != t_ck for u_ck in (dup_urls_by_tid.get(c_tid) or {})):
                        return True
                return False

            # R19 P1: Track conflicted URLs in a dedicated set so in mixed batches they NEVER fall through
            # into `unmatched_urls` and get blindly resubmitted alongside healthy active tasks!
            conflicted_dup_urls: set = set()

            # 用响应携带的 direct_entries 辅助定位对应云端任务（仅在完整查询且 URL/BTIH/info_hash/task_id 严格一致时辅助匹配！）
            # R13/R17/R18/R19 P0-03: 先隔离全部在 10008 响应中存在身份冲突的目标 URL 与直接命中项，再辅助补充 `direct_entries`！
            if query_complete:
                for u_check in urls:
                    if _target_url_conflicts_in_10008(u_check):
                        matched_map.pop(u_check, None)
                        conflicted_dup_urls.add(u_check)
                for u_matched, t_matched in list(matched_map.items()):
                    if _cloud_task_conflicts_with_10008(u_matched, t_matched):
                        matched_map.pop(u_matched, None)
                        conflicted_dup_urls.add(u_matched)
                if not dup_global_conflict:
                    tasks_by_ih = {
                        str(t.get("info_hash") or "").strip().lower(): t
                        for t in (cloud_tasks or [])
                        if isinstance(t, dict) and str(t.get("info_hash") or "").strip()
                    }
                    for ih, dup_url in direct_entries:
                        cloud_by_ih = tasks_by_ih.get(ih.lower())
                        if cloud_by_ih is None:
                            continue
                        candidate_target = None
                        if dup_url:
                            dup_ck = canonical_offline_key(dup_url) or dup_url
                            for u in urls:
                                if (canonical_offline_key(u) or u) == dup_ck:
                                    candidate_target = u
                                    break
                        elif len(urls) == 1:
                            candidate_target = urls[0]
                        if candidate_target is None or candidate_target in matched_map or candidate_target in conflicted_dup_urls:
                            continue
                        target_ck = canonical_offline_key(candidate_target) or candidate_target
                        cloud_u = str(cloud_by_ih.get("url") or "").strip()
                        if cloud_u and (canonical_offline_key(cloud_u) or cloud_u) != target_ck:
                            continue
                        if not self._is_identity_consistent_with_target(candidate_target, cloud_by_ih):
                            continue
                        if _cloud_task_conflicts_with_10008(candidate_target, cloud_by_ih):
                            conflicted_dup_urls.add(candidate_target)
                            continue
                        matched_map[candidate_target] = cloud_by_ih

            if not query_complete:
                msg = f"任务已存在且云端状态查询不完整 ({checked.get('error')})"
                detail = self._record_offline_submit_results(
                    [{"url": u, "status": "unknown", "owned_by_current_submit": False} for u in urls],
                    ok=False,
                    error=msg,
                    code=10008,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                init.logger.warn(f"code 10008 但云端离线列表查询不完整 ({checked.get('error')})，严禁删除任何云端记录或重提")
                self._raise_duplicate_error(msg, code=10008, response=response, detail=detail)

            if not matched_map:
                msg = response.get("message", "任务已存在") if isinstance(response, dict) else "任务已存在"
                detail = self._record_offline_submit_results(
                    [{"url": u, "status": "unknown", "owned_by_current_submit": False} for u in urls],
                    ok=False,
                    error=msg,
                    code=10008,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                init.logger.warn(f"code 10008 但未在云端离线列表中找到匹配任务，严禁盲删记录: {response}")
                self._raise_duplicate_error(msg, code=10008, response=response, detail=detail)

            completed_items = []
            active_items = []
            confirmed_failed_owned_items = []
            protected_failed_items = []
            unknown_items = []
            unmatched_urls = []

            for u in urls:
                if u in conflicted_dup_urls:
                    init.logger.warn(
                        f"重复任务在 10008 响应中存在身份冲突，隔离为 unknown（严禁删除或重提）: {u[:80]}"
                    )
                    unknown_items.append((u, None))
                    continue
                task = matched_map.get(u)
                if task is None:
                    unmatched_urls.append(u)
                elif self._is_offline_task_conflicted(task):
                    init.logger.warn(
                        f"重复任务云端状态与进度冲突 (status={task.get('status')!r}, percentDone={task.get('percentDone')!r})，"
                        f"严禁删除或认领完成，延后处理: {u[:80]}"
                    )
                    unknown_items.append((u, task))
                elif self._is_offline_task_completed(task):
                    task_wp = self._extract_task_wp_path_id(task)
                    if target_wp_str and task_wp and task_wp != target_wp_str:
                        init.logger.warn(
                            f"重复任务已完成但目标目录不同 (cloud wp_path_id={task_wp}, expected={target_wp_str})，"
                            f"保留云端记录不删除: {u[:80]}"
                        )
                    completed_items.append((u, task))
                elif self._is_offline_task_active(task):
                    init.logger.info(
                        f"重复任务在云端处于活跃态 (status={task.get('status')}, percent={task.get('percentDone', 0)}%)，"
                        f"严格保留不删除: {u[:80]}"
                    )
                    active_items.append((u, task))
                elif self._is_offline_task_failed(task):
                    # R13 P0-03: Double-check URL/BTIH/info_hash identity consistency before EVER treating a failed cloud record as deletable!
                    task_u_str = str(task.get("url") or "").strip()
                    u_ck = canonical_offline_key(u) or u
                    if (
                        (task_u_str and (canonical_offline_key(task_u_str) or task_u_str) != u_ck)
                        or not self._is_identity_consistent_with_target(u, task)
                    ):
                        unknown_items.append((u, task))
                        continue
                    task_wp = self._extract_task_wp_path_id(task)
                    task_ih = self._clean_scalar_identity(task.get("info_hash")).lower()
                    is_same_dir = bool(target_wp_str and task_wp and task_wp == target_wp_str)
                    has_verified_ownership = bool(task_ih and task_ih in verified_owned_hashes)
                    if not is_same_dir or not has_verified_ownership:
                        reason = (
                            "目标目录不一致或缺失 wp_path_id"
                            if not is_same_dir
                            else "非本次提交归属的历史失败记录（缺少持久化归属证明）"
                        )
                        init.logger.warn(
                            f"防误删护栏触发：10008 云端失败任务 {reason} "
                            f"(cloud wp_path_id={task_wp!r}, target={target_wp_str!r}, info_hash={task_ih!r})，"
                            f"严格保留历史记录不删除: {u[:80]}"
                        )
                        protected_failed_items.append((u, task))
                    else:
                        confirmed_failed_owned_items.append((u, task))
                else:
                    init.logger.warn(
                        f"重复任务云端状态未知 (status={task.get('status')!r})，严禁删除记录: {u[:80]}"
                    )
                    unknown_items.append((u, task))

            def _task_tid(t: Any) -> str:
                if not isinstance(t, Mapping):
                    return ""
                tid_v, tid_inv = self._extract_canonical_task_id(t)
                return "" if tid_inv else (tid_v or "")

            def _build_status_records(resubmit_outcome: str, resubmit_owned: bool) -> List[Dict[str, Any]]:
                records: List[Dict[str, Any]] = []
                for u, t in completed_items:
                    records.append({
                        "url": u,
                        "status": "existing_done",
                        "owned_by_current_submit": False,
                        "info_hash": (t or {}).get("info_hash", ""),
                        "task_id": _task_tid(t),
                        "wp_path_id": self._extract_task_wp_path_id(t),
                    })
                for u, t in active_items:
                    records.append({
                        "url": u,
                        "status": "existing_active",
                        "owned_by_current_submit": False,
                        "info_hash": (t or {}).get("info_hash", ""),
                        "task_id": _task_tid(t),
                        "wp_path_id": self._extract_task_wp_path_id(t),
                    })
                for u, t in confirmed_failed_owned_items:
                    records.append({
                        "url": u,
                        "status": resubmit_outcome,
                        "owned_by_current_submit": bool(resubmit_owned),
                        "info_hash": (t or {}).get("info_hash", ""),
                        "task_id": _task_tid(t),
                        "wp_path_id": target_wp_str,
                    })
                for u in unmatched_urls:
                    records.append({
                        "url": u,
                        "status": resubmit_outcome,
                        "owned_by_current_submit": bool(resubmit_owned),
                        "info_hash": "",
                        "task_id": "",
                        "wp_path_id": target_wp_str,
                    })
                for u, t in protected_failed_items:
                    records.append({
                        "url": u,
                        "status": "failed",
                        "owned_by_current_submit": False,
                        "info_hash": (t or {}).get("info_hash", ""),
                        "task_id": _task_tid(t),
                        "wp_path_id": self._extract_task_wp_path_id(t),
                    })
                for u, t in unknown_items:
                    records.append({
                        "url": u,
                        "status": "unknown",
                        "owned_by_current_submit": False,
                        "info_hash": (t or {}).get("info_hash", ""),
                        "task_id": _task_tid(t),
                        "wp_path_id": self._extract_task_wp_path_id(t),
                    })
                return records

            # 全部均已完成或处于排队/运行中活跃态，无需删除任何记录也无需重提
            if (
                not confirmed_failed_owned_items
                and not protected_failed_items
                and not unmatched_urls
                and not unknown_items
            ):
                if _scope_changed_dup():
                    return _abort_dup_switched(start_fp, start_ver, "account_switched")
                detail = self._record_offline_submit_results(
                    _build_status_records("created", False),
                    ok=True,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                init.logger.info(
                    f"重复任务（完成 {len(completed_items)} / 活跃 {len(active_items)}）均已存在且受保护，保留记录并返回成功"
                )
                return True, detail

            # 仅删除经显式归属核验且同目标目录的已证实失败 (status == -1) 记录，且恒传 delete_source_file=False！
            failed_delete_tasks = []
            seen_del_ih = set()
            for _, task in confirmed_failed_owned_items:
                ih = self._clean_scalar_identity(task.get("info_hash"))
                ih_l = ih.lower()
                if ih and ih_l not in seen_del_ih:
                    seen_del_ih.add(ih_l)
                    failed_delete_tasks.append(task)

            resubmit_urls = [u for u, _ in confirmed_failed_owned_items] + list(unmatched_urls)

            if not resubmit_urls:
                if protected_failed_items:
                    msg = (
                        f"任务已存在且云端历史失败记录缺少归属证明或位于其他目录"
                        f"（受保护 {len(protected_failed_items)} 条），已保留原云端记录不删除"
                    )
                else:
                    msg = response.get("message", "任务已存在且部分任务状态未知") if isinstance(response, dict) else "任务已存在"
                detail = self._record_offline_submit_results(
                    _build_status_records("failed", False),
                    ok=False,
                    error=msg,
                    code=10008,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                init.logger.warn(
                    f"code 10008 无可安全重提项（受保护历史失败={len(protected_failed_items)}, 未知={len(unknown_items)}），"
                    f"保留云端记录并中止重提"
                )
                self._raise_duplicate_error(msg, code=10008, response=response, detail=detail)

            if confirmed_failed_owned_items and not failed_delete_tasks:
                msg = response.get("message", "任务已存在") if isinstance(response, dict) else "任务已存在"
                detail = self._record_offline_submit_results(
                    _build_status_records("failed", False),
                    ok=False,
                    error=msg,
                    code=10008,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                init.logger.warn(f"匹配到同目录已失败归属任务但缺少 info_hash，无法清理重提: {response}")
                self._raise_duplicate_error(msg, code=10008, response=response, detail=detail)

            if failed_delete_tasks:
                deleted_any = False
                for task in failed_delete_tasks:
                    if _scope_changed_dup():
                        return _abort_dup_switched(start_fp, start_ver, "account_switched")
                    ih = self._clean_scalar_identity(task.get("info_hash"))
                    init.logger.info(
                        f"仅清理经归属核验且同目录(wp_path_id={target_wp_str})已证实失败(status=-1)的云端任务记录 "
                        f"info_hash={ih} (强制 delete_source_file=False 保留源文件)"
                    )
                    ok_del, _del_reason = self.safe_delete_cloud_offline_record(
                        task,
                        owned_by_current_submit=True,
                        expected_wp_path_id=target_wp_str,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
                    if ok_del:
                        deleted_any = True
                if _scope_changed_dup():
                    return _abort_dup_switched(start_fp, start_ver, "account_switched")
                if not deleted_any:
                    msg = f"任务已存在且删除失败记录失败: {response.get('message', '任务已存在') if isinstance(response, dict) else '任务已存在'}"
                    detail = self._record_offline_submit_results(
                        _build_status_records("failed", False),
                        ok=False,
                        error=msg,
                        code=10008,
                        wp_path_id=target_wp_str,
                        account_token_version=start_ver,
                        account_fingerprint=start_fp,
                    )
                    init.logger.error("清理已失败的重复离线任务失败，放弃重新提交")
                    self._raise_duplicate_error(msg, code=10008, response=response, detail=detail)
                time.sleep(1)

            # 每次重提前再次严格核验当前账号快照仍等于入口 (start_fp, start_ver) 并透传锁内请求头！
            if _scope_changed_dup():
                return _abort_dup_switched(start_fp, start_ver, "account_switched")

            retry_data = {
                "urls": "\n".join(resubmit_urls),
                "wp_path_id": wp_path_id,
            }
            bound_headers, _scope_reason = self._bind_offline_op_headers(
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
                enforce_zero_version=True,
            )
            if bound_headers is None or _scope_changed_dup():
                return _abort_dup_switched(start_fp, start_ver, "account_switched")

            init.logger.info(
                f"保留 {len(completed_items)} 条已完成、{len(active_items)} 条活跃与 {len(protected_failed_items)} 条受保护历史失败任务，"
                f"仅重提 {len(resubmit_urls)} 条已核验归属失败/新增链接..."
            )
            retry_response = self._make_api_request("POST", api_url, data=retry_data, headers=bound_headers)
            _raise_if_rate_limited(retry_response)
            if _scope_changed_dup():
                return _abort_dup_switched(start_fp, start_ver, "account_switched")

            retry_top_code = self._extract_top_level_response_code(retry_response)
            if isinstance(retry_response, dict) and retry_top_code == 40140125:
                return retry_response, self._build_offline_submit_detail(
                    [],
                    ok=False,
                    code=40140125,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )

            retry_is_err, _ = is_explicit_api_error_response(retry_response)
            if isinstance(retry_response, dict) and retry_response.get("state") is True and retry_top_code in (None, 0) and not retry_is_err:
                self.invalidate_offline_page1_cache()
                has_unresolved = bool(protected_failed_items or unknown_items)
                resub_entries, resub_ok = self._build_submit_entries_from_response(
                    retry_response, resubmit_urls, target_wp_str
                )
                resub_by_ck = {
                    (canonical_offline_key(e["url"]) or e["url"]): e
                    for e in resub_entries
                }
                records = _build_status_records("created", True)
                for rec in records:
                    if rec.get("owned_by_current_submit") is True:
                        ck = canonical_offline_key(rec["url"]) or rec["url"]
                        parsed_rec = resub_by_ck.get(ck)
                        if parsed_rec is not None:
                            rec["status"] = parsed_rec["status"]
                            rec["owned_by_current_submit"] = parsed_rec["owned_by_current_submit"] is True
                            if parsed_rec.get("task_id"):
                                rec["task_id"] = parsed_rec["task_id"]
                            elif rec["owned_by_current_submit"] is False and parsed_rec["status"] == "failed":
                                rec["task_id"] = ""
                            if parsed_rec.get("info_hash"):
                                rec["info_hash"] = parsed_rec["info_hash"]
                final_ok = (not has_unresolved) and resub_ok
                detail = self._record_offline_submit_results(
                    records,
                    ok=final_ok,
                    error="部分受保护历史失败/未知状态重复任务已保留未删除" if has_unresolved else ("" if resub_ok else "重提响应包含失败子项"),
                    code=10008 if has_unresolved else None,
                    wp_path_id=target_wp_str,
                    account_token_version=start_ver,
                    account_fingerprint=start_fp,
                )
                if has_unresolved:
                    self._raise_duplicate_error(
                        "部分受保护历史失败/未知状态重复任务已保留未删除，已仅重提安全项",
                        code=10008,
                        response=retry_response,
                        detail=detail,
                    )
                init.logger.info(f"清理同目录已核验归属失败记录并重提成功（重提 {len(resubmit_urls)} 条，未删除任何源文件）")
                return final_ok, detail

            err_msg = retry_response.get("message", str(retry_response)) if isinstance(retry_response, dict) else str(retry_response)
            err_code = retry_top_code if retry_top_code not in (None, 0) else (retry_response.get("code") if isinstance(retry_response, dict) else None)
            detail = self._record_offline_submit_results(
                _build_status_records("failed", False),
                ok=False,
                error=f"重新提交失败: {err_msg}",
                code=err_code,
                wp_path_id=target_wp_str,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
            )
            init.logger.error(f"重提失败/新增离线任务失败: {err_msg}")
            self._raise_duplicate_error(f"重新提交失败: {err_msg}", code=err_code, response=retry_response, detail=detail)

        if callable(scope_ctx_fn):
            try:
                with scope_ctx_fn(start_fp, start_ver, enforce_zero_version=True):
                    return _run_dup_flow()
            except AccountSwitchedError:
                return _abort_dup_switched(start_fp, start_ver, "account_switched")
        return _run_dup_flow()

    def _handle_duplicate_offline_submit(
        self,
        submitted_urls,
        api_url,
        wp_path_id,
        response,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ):
        """向后兼容包装：返回 bool 或 40140125 响应。"""
        res, _ = self._handle_duplicate_offline_submit_detailed(
            submitted_urls,
            api_url,
            wp_path_id,
            response,
            owned_info_hashes=owned_info_hashes,
            expected_account_fp=expected_account_fp,
            expected_token_version=expected_token_version,
        )
        return res

    @handle_token_expiry
    def _offline_download_specify_path_raw(
        self,
        download_url,
        save_path,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
    ):
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        start_ver, start_fp = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()

        def _switched_submit_result(eff_list: List[str], wp_val: str = "", err_msg: str = "account_switched"):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号归属污染护栏触发：单条离线提交期间账号异常或切换 "
                    f"(reason={err_msg}, start_ver={start_ver}, start_fp={start_fp!r})，拒绝将提交认领给新账号"
                )
            detail_sw = self._record_offline_submit_results(
                [
                    {
                        "url": u,
                        "status": "failed",
                        "owned_by_current_submit": False,
                        "wp_path_id": wp_val,
                    }
                    for u in eff_list
                ],
                ok=False,
                error=err_msg,
                code=None,
                wp_path_id=wp_val,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
                account_switched=(err_msg == "account_switched"),
            )
            return False, detail_sw

        url = f"{self.base_url}/open/offline/add_task_urls"
        raw_urls = [u.strip() for u in str(download_url or "").splitlines() if u.strip()]
        submitted_urls = self._dedupe_offline_urls(raw_urls)
        eff_urls = submitted_urls or ([str(download_url).strip()] if str(download_url or "").strip() else [])

        if not start_fp:
            return _switched_submit_result(eff_urls, "", "empty_account_credentials")
        if _get_scope() != (start_ver, start_fp):
            return _switched_submit_result(eff_urls)

        file_info = self._resolve_and_validate_offline_save_dir(
            save_path,
            start_ver=start_ver,
            start_fp=start_fp,
        )
        if _get_scope() != (start_ver, start_fp):
            return _switched_submit_result(eff_urls)
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            raise NonRetryableAPIError(f"获取保存目录信息失败: {save_path}")

        wp_id = str(file_info["file_id"]).strip()
        urls_string = "\n".join(submitted_urls) if submitted_urls else str(download_url or "")

        bound_headers, _scope_reason = self._bind_offline_op_headers(
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
            enforce_zero_version=True,
        )
        if bound_headers is None or _get_scope() != (start_ver, start_fp):
            return _switched_submit_result(eff_urls, wp_id)

        data = {
            "urls": urls_string,
            "wp_path_id": file_info["file_id"],
        }
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if _get_scope() != (start_ver, start_fp):
            return _switched_submit_result(eff_urls, wp_id)

        top_code = self._extract_top_level_response_code(response)
        if isinstance(response, dict) and top_code == 40140125:
            return response
        if isinstance(response, dict) and top_code == 10008:
            res, detail = self._handle_duplicate_offline_submit_detailed(
                submitted_urls or [str(download_url or "")],
                url,
                file_info["file_id"],
                response,
                owned_info_hashes=owned_info_hashes,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
                _enforce_zero_version=(start_ver == 0),
            )
            if isinstance(res, dict) and res.get("code") == 40140125:
                return res
            if _get_scope() != (start_ver, start_fp):
                return _switched_submit_result(eff_urls, wp_id)
            return res, detail
        outer_is_err, _ = is_explicit_api_error_response(response)
        if isinstance(response, dict) and response.get("state") is True and top_code in (None, 0) and not outer_is_err:
            self.invalidate_offline_page1_cache()
            entries, overall_ok = self._build_submit_entries_from_response(response, eff_urls, wp_id)
            detail = self._record_offline_submit_results(
                entries,
                ok=overall_ok,
                error="" if overall_ok else "提交响应包含失败或冲突子项",
                wp_path_id=wp_id,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
            )
            init.logger.info(f"离线下载任务添加响应处理完成 (ok={overall_ok}): {response}")
            return overall_ok, detail
        err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
        err_code = top_code if top_code not in (None, 0) else (response.get("code") if isinstance(response, dict) else None)
        detail = self._record_offline_submit_results(
            [{"url": u, "status": "failed", "owned_by_current_submit": False, "wp_path_id": wp_id} for u in eff_urls],
            ok=False,
            error=err_msg,
            code=err_code,
            wp_path_id=wp_id,
            account_token_version=start_ver,
            account_fingerprint=start_fp,
        )
        init.logger.warn(f"离线下载任务添加失败: {err_msg}")
        self._raise_duplicate_error(err_msg, code=err_code, response=response, detail=detail)

    def _resolve_and_validate_offline_save_dir(
        self,
        save_path: str,
        *,
        start_ver: int,
        start_fp: str,
    ) -> Optional[Dict[str, Any]]:
        """
        R13 P0-07: Resolve & validate offline save directory before submitting `/open/offline/add_task_urls`:
        - On real `OpenAPI_115` (`get_file_info` not overridden), use `get_file_info_strict` so HTTP 500/API
          errors NEVER fall through into `create_dir_recursive`;
        - Reject files (`fc=1`/`file_category=1`/`is_dir=False`), mismatched directory names, conflicting aliases,
          invalid parent depth, explicit API errors/truncation, and post-create CID/parent drift!
        """
        import os as _os
        from app.core.open_115_files import (
            FileInfoFetchError,
            OpenAPI115FilesMixin,
            _validate_explicit_path_and_paths_match,
            _validate_info_response_ids,
            _validate_item_type_aliases,
            validate_nonneg_resource_id,
        )

        norm_path = "/" + "/".join(seg for seg in str(save_path or "").strip().split("/") if seg)
        is_root = norm_path == "/"
        exp_name = "" if is_root else _os.path.basename(norm_path)
        exp_depth = 0 if is_root else len([s for s in norm_path.split("/") if s])

        def _validate_dir_dict(info_obj: Any, *, created_proof: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            if not isinstance(info_obj, dict) or not info_obj.get("file_id"):
                raise NonRetryableAPIError(f"获取保存目录信息失败: {save_path}")
            if is_explicit_api_error_or_truncated_deep(info_obj)[0]:
                raise NonRetryableAPIError(f"保存目录信息返回异常或截断状态: {save_path}")
            if not _validate_info_response_ids(info_obj, allow_root_zero=is_root):
                raise NonRetryableAPIError(f"保存目录返回非法或冲突 file_id: {save_path}")
            type_err = _validate_item_type_aliases(info_obj)
            if type_err:
                raise NonRetryableAPIError(f"保存目录类型别名冲突 ({type_err}): {save_path}")
            raw_fcs = [
                str(info_obj.get(k)).strip()
                for k in ("fc", "file_category")
                if info_obj.get(k) not in (None, "") and not isinstance(info_obj.get(k), bool)
            ]
            if any(v == "1" for v in raw_fcs) or info_obj.get("is_dir") is False:
                raise NonRetryableAPIError(f"离线保存目标路径是文件而非目录: {save_path}")
            if not is_root:
                names_found: List[str] = []
                for nk in ("file_name", "fn", "name", "n"):
                    if nk in info_obj and info_obj.get(nk) is not None:
                        if not isinstance(info_obj.get(nk), str):
                            raise NonRetryableAPIError(f"保存目录名称字段非法: {save_path}")
                        if info_obj[nk].strip():
                            names_found.append(info_obj[nk])
                if len(set(names_found)) > 1:
                    raise NonRetryableAPIError(f"保存目录名称别名冲突: {save_path}")
                if names_found and names_found[0] != exp_name:
                    raise NonRetryableAPIError(f"保存目录名称与目标路径不一致: {save_path}")
                # Check parent_id/pid consistency & depth if present
                pids: List[str] = []
                for pk in ("parent_id", "pid"):
                    if pk in info_obj and info_obj.get(pk) is not None and info_obj.get(pk) != "":
                        np = validate_nonneg_resource_id(info_obj.get(pk))
                        if np is None:
                            raise NonRetryableAPIError(f"保存目录 parent_id 非法: {save_path}")
                        pids.append(np)
                if len(set(pids)) > 1:
                    raise NonRetryableAPIError(f"保存目录 parent_id/pid 别名冲突: {save_path}")
                if pids:
                    if exp_depth == 1 and pids[0] != "0":
                        raise NonRetryableAPIError(f"一级保存目录返回非根 parent_id: {save_path}")
                    if exp_depth > 1 and pids[0] == "0":
                        raise NonRetryableAPIError(f"多级保存目录返回根 parent_id=0: {save_path}")
                # R14 P0-07: Validate BOTH explicit `path` AND `paths` ancestor chain!
                path_err = _validate_explicit_path_and_paths_match(info_obj, norm_path)
                if path_err:
                    raise NonRetryableAPIError(f"保存目录路径链校验失败 ({path_err}): {save_path}")
            if isinstance(created_proof, dict):
                pr_cid = str(created_proof.get("cid") or "").strip()
                pr_pid = str(created_proof.get("parent_cid") or "").strip()
                got_cid = str(info_obj.get("file_id") or "").strip()
                # R14 P0-08: Newly created directory MUST carry a verified non-empty created CID proof!
                if created_proof.get("existed") is not True and not pr_cid:
                    raise NonRetryableAPIError(f"新建保存目录缺少有效 file_id 创建证明: {save_path}")
                if pr_cid and got_cid != pr_cid:
                    raise NonRetryableAPIError(f"新建保存目录复查 file_id 与创建响应不一致: {save_path}")
                got_pid = str(info_obj.get("parent_id") or info_obj.get("pid") or "").strip()
                if pr_pid and got_pid and got_pid != pr_pid:
                    raise NonRetryableAPIError(f"新建保存目录复查 parent_id 与创建父目录不一致: {save_path}")
            return info_obj

        is_default_get_info = (
            "get_file_info" not in getattr(self, "__dict__", {})
            and getattr(type(self), "get_file_info", None) is OpenAPI115FilesMixin.get_file_info
        )
        scope_fn = getattr(self, "_current_account_cache_scope", None)

        def _scope_ok() -> bool:
            if not callable(scope_fn):
                return True
            return scope_fn() == (start_ver, start_fp)

        file_info = None
        if is_default_get_info and hasattr(self, "get_file_info_strict"):
            try:
                strict_res = self.get_file_info_strict(
                    path=save_path,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
            except FileInfoFetchError as fe:
                raise NonRetryableAPIError(f"查询保存目录状态失败，拒绝自动建目录: {save_path}") from fe
            if not _scope_ok():
                return None
            if strict_res.get("exists") is True:
                return _validate_dir_dict(strict_res.get("data"))
            # ONLY explicitly confirmed not_found may trigger create_dir_recursive!
        else:
            file_info = self.get_file_info(save_path)
            if not _scope_ok():
                return None
            if file_info:
                return _validate_dir_dict(file_info)

        proof = None
        if hasattr(self, "create_dir_recursive_with_proof"):
            proof = self.create_dir_recursive_with_proof(
                save_path,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
            )
        else:
            self.create_dir_recursive(save_path)
        if not _scope_ok():
            return None

        if is_default_get_info and hasattr(self, "get_file_info_strict"):
            try:
                strict_after = self.get_file_info_strict(
                    path=save_path,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
            except FileInfoFetchError as fe:
                raise NonRetryableAPIError(f"新建保存目录后查询状态失败: {save_path}") from fe
            if not _scope_ok():
                return None
            file_info = strict_after.get("data") if strict_after.get("exists") is True else None
        else:
            file_info = self.get_file_info(save_path)
            if not _scope_ok():
                return None
        return _validate_dir_dict(file_info, created_proof=proof)

    def offline_download_specify_path_with_detail(
        self,
        download_url,
        save_path,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> FrozenDict:
        """请求级不可变返回接口（单条/换行字符串）：直接返回本次调用专属的归属明细字典（支持入口账号快照绑定）。"""
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        cur_ver, cur_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        start_ver = (
            int(expected_token_version)
            if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)
            else cur_ver
        )
        start_fp = str(expected_account_fp or "").strip() or cur_fp
        eff_urls = [u.strip() for u in str(download_url or "").splitlines() if u.strip()]
        if (
            (expected_account_fp is not None and str(expected_account_fp).strip() != cur_fp)
            or (
                isinstance(expected_token_version, int)
                and not isinstance(expected_token_version, bool)
                and expected_token_version > 0
                and cur_ver != expected_token_version
            )
        ):
            return self._record_offline_submit_results(
                [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in eff_urls],
                ok=False,
                error="account_switched",
                account_token_version=start_ver,
                account_fingerprint=start_fp,
                account_switched=True,
            )
        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        if callable(scope_ctx_fn) and (expected_account_fp is not None or (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)):
            with scope_ctx_fn(start_fp, start_ver, enforce_zero_version=(start_ver == 0)):
                raw_res = self._offline_download_specify_path_raw(
                    download_url,
                    save_path,
                    owned_info_hashes=owned_info_hashes,
                )
        else:
            raw_res = self._offline_download_specify_path_raw(
                download_url,
                save_path,
                owned_info_hashes=owned_info_hashes,
            )
        if isinstance(raw_res, tuple) and len(raw_res) == 2 and isinstance(raw_res[1], Mapping):
            return raw_res[1]
        if isinstance(raw_res, Mapping) and raw_res.get("account_switched") is True:
            return self._record_offline_submit_results(
                [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in eff_urls],
                ok=False,
                error="account_switched",
                account_token_version=raw_res.get("account_token_version", start_ver),
                account_fingerprint=str(raw_res.get("account_fingerprint", start_fp) or ""),
                account_switched=True,
            )
        return self._build_offline_submit_detail(
            [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in eff_urls],
            ok=False,
            error="115 Access Token 已过期或刷新失败，请重新扫码授权",
            account_token_version=start_ver,
            account_fingerprint=start_fp,
        )

    def offline_download_specify_path(self, download_url, save_path):
        """薄包装（向后兼容返回 bool/None）：委托请求级 detail 接口执行。"""
        detail = self.offline_download_specify_path_with_detail(download_url, save_path)
        return True if detail.get("ok") else None

    @handle_token_expiry
    def _offline_download_specify_path_batch_raw(
        self,
        download_urls,
        save_path,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
    ):
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        start_ver, start_fp = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()
        submitted_urls = self._dedupe_offline_urls(download_urls)

        def _switched_batch_result(wp_val: str = "", err_msg: str = "account_switched"):
            if getattr(init, "logger", None):
                init.logger.warn(
                    f"防跨账号归属污染护栏触发：批量离线提交期间账号异常或切换 "
                    f"(reason={err_msg}, start_ver={start_ver}, start_fp={start_fp!r})，拒绝将提交认领给新账号"
                )
            detail_sw = self._record_offline_submit_results(
                [
                    {
                        "url": u,
                        "status": "failed",
                        "owned_by_current_submit": False,
                        "wp_path_id": wp_val,
                    }
                    for u in submitted_urls
                ],
                ok=False,
                error=err_msg,
                code=None,
                wp_path_id=wp_val,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
                account_switched=(err_msg == "account_switched"),
            )
            return False, detail_sw

        if not start_fp:
            return _switched_batch_result("", "empty_account_credentials")
        if _get_scope() != (start_ver, start_fp):
            return _switched_batch_result()

        url = f"{self.base_url}/open/offline/add_task_urls"
        file_info = self._resolve_and_validate_offline_save_dir(
            save_path,
            start_ver=start_ver,
            start_fp=start_fp,
        )
        if _get_scope() != (start_ver, start_fp):
            return _switched_batch_result()
        if not isinstance(file_info, dict) or not file_info.get("file_id"):
            raise NonRetryableAPIError(f"获取保存目录信息失败: {save_path}")

        wp_id = str(file_info["file_id"]).strip()
        urls_string = "\n".join(submitted_urls)

        bound_headers, _scope_reason = self._bind_offline_op_headers(
            expected_account_fp=start_fp,
            expected_token_version=start_ver,
            enforce_zero_version=True,
        )
        if bound_headers is None or _get_scope() != (start_ver, start_fp):
            return _switched_batch_result(wp_id)

        data = {
            "urls": urls_string,
            "wp_path_id": file_info["file_id"],
        }

        init.logger.info(f"批量提交 {len(submitted_urls)} 个离线下载任务")
        response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        _raise_if_rate_limited(response)
        if _get_scope() != (start_ver, start_fp):
            return _switched_batch_result(wp_id)

        top_code = self._extract_top_level_response_code(response)
        if isinstance(response, dict) and top_code == 40140125:
            return response
        if isinstance(response, dict) and top_code == 10008:
            res, detail = self._handle_duplicate_offline_submit_detailed(
                submitted_urls,
                url,
                file_info["file_id"],
                response,
                owned_info_hashes=owned_info_hashes,
                expected_account_fp=start_fp,
                expected_token_version=start_ver,
                _enforce_zero_version=(start_ver == 0),
            )
            if isinstance(res, dict) and res.get("code") == 40140125:
                return res
            if _get_scope() != (start_ver, start_fp):
                return _switched_batch_result(wp_id)
            return res, detail
        outer_batch_err, _ = is_explicit_api_error_response(response)
        if isinstance(response, dict) and response.get("state") is True and top_code in (None, 0) and not outer_batch_err:
            self.invalidate_offline_page1_cache()
            entries, overall_ok = self._build_submit_entries_from_response(response, submitted_urls, wp_id)
            detail = self._record_offline_submit_results(
                entries,
                ok=overall_ok,
                error="" if overall_ok else "批量提交响应包含失败或冲突子项",
                wp_path_id=wp_id,
                account_token_version=start_ver,
                account_fingerprint=start_fp,
            )
            init.logger.info(f"批量离线下载任务添加响应处理完成 (ok={overall_ok}): {response}")
            return overall_ok, detail
        err_msg = response.get("message", str(response)) if isinstance(response, dict) else str(response)
        err_code = top_code if top_code not in (None, 0) else (response.get("code") if isinstance(response, dict) else None)
        detail = self._record_offline_submit_results(
            [{"url": u, "status": "failed", "owned_by_current_submit": False, "wp_path_id": wp_id} for u in submitted_urls],
            ok=False,
            error=err_msg,
            code=err_code,
            wp_path_id=wp_id,
            account_token_version=start_ver,
            account_fingerprint=start_fp,
        )
        init.logger.warn(f"批量离线下载任务添加失败: {err_msg}")
        self._raise_duplicate_error(err_msg, code=err_code, response=response, detail=detail)

    def offline_download_specify_path_batch_with_detail(
        self,
        download_urls,
        save_path,
        *,
        owned_info_hashes: Optional[Iterable[str]] = None,
        expected_account_fp: Optional[str] = None,
        expected_token_version: Optional[int] = None,
    ) -> FrozenDict:
        """请求级不可变返回接口（批量链接）：直接返回本次调用专属的归属明细字典（支持入口账号快照绑定）。"""
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        cur_ver, cur_fp = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        start_ver = (
            int(expected_token_version)
            if (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)
            else cur_ver
        )
        start_fp = str(expected_account_fp or "").strip() or cur_fp
        submitted_urls = self._dedupe_offline_urls(download_urls)
        if (
            (expected_account_fp is not None and str(expected_account_fp).strip() != cur_fp)
            or (
                isinstance(expected_token_version, int)
                and not isinstance(expected_token_version, bool)
                and expected_token_version > 0
                and cur_ver != expected_token_version
            )
        ):
            return self._record_offline_submit_results(
                [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in submitted_urls],
                ok=False,
                error="account_switched",
                account_token_version=start_ver,
                account_fingerprint=start_fp,
                account_switched=True,
            )
        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        if callable(scope_ctx_fn) and (expected_account_fp is not None or (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)):
            with scope_ctx_fn(start_fp, start_ver, enforce_zero_version=(start_ver == 0)):
                raw_res = self._offline_download_specify_path_batch_raw(
                    download_urls,
                    save_path,
                    owned_info_hashes=owned_info_hashes,
                )
        else:
            raw_res = self._offline_download_specify_path_batch_raw(
                download_urls,
                save_path,
                owned_info_hashes=owned_info_hashes,
            )
        if isinstance(raw_res, tuple) and len(raw_res) == 2 and isinstance(raw_res[1], Mapping):
            return raw_res[1]
        if isinstance(raw_res, Mapping) and raw_res.get("account_switched") is True:
            return self._record_offline_submit_results(
                [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in submitted_urls],
                ok=False,
                error="account_switched",
                account_token_version=raw_res.get("account_token_version", start_ver),
                account_fingerprint=str(raw_res.get("account_fingerprint", start_fp) or ""),
                account_switched=True,
            )
        return self._build_offline_submit_detail(
            [{"url": u, "status": "failed", "owned_by_current_submit": False} for u in submitted_urls],
            ok=False,
            error="115 Access Token 已过期或刷新失败，请重新扫码授权",
            account_token_version=start_ver,
            account_fingerprint=start_fp,
        )

    def offline_download_specify_path_batch(self, download_urls, save_path):
        """批量添加离线下载任务（薄包装向后兼容返回 bool/None）。"""
        detail = self.offline_download_specify_path_batch_with_detail(download_urls, save_path)
        return True if detail.get("ok") else None

    def invalidate_offline_page1_cache(self):
        """主动失效第1页离线任务缓存（提交/删除/清理/切换凭据后调用）"""
        lock = getattr(self, "_offline_page1_cache_lock", None)
        if lock is not None:
            with lock:
                self._offline_page1_cache_ts = 0.0
                self._offline_page1_cache_data = None
                self._offline_page1_cache_token_version = -1
                self._offline_page1_cache_account_fp = ""
        else:
            self._offline_page1_cache_ts = 0.0
            self._offline_page1_cache_data = None
            self._offline_page1_cache_token_version = -1
            self._offline_page1_cache_account_fp = ""

    @classmethod
    def _extract_canonical_task_id(cls, obj: Any) -> Tuple[Optional[str], bool]:
        """
        统一抽取任务对象中的规范化 task_id（同时支持 task_id / cloud_task_id / id 三种别名），
        返回 (canonical_tid_or_None, is_invalid_or_conflict)：
        - 任一显式存在的别名（非 None 且非 ""）值非法 -> (None, True)
        - 多个显式存在的别名规范化值不一致（如 task_id="8", cloud_task_id="9" 或 id="9"）-> (None, True)
        - 否则返回唯一规范化正整数/安全字符串 ID（全部缺失时返回 (None, False)）。
        """
        if not isinstance(obj, Mapping):
            return None, True
        if obj.get("_task_id_invalid") is True:
            return None, True
        parsed_vals: List[str] = []
        for k in ("task_id", "cloud_task_id", "id"):
            if k in obj and obj.get(k) is not None and obj.get(k) != "":
                val, inv = cls._parse_valid_task_id(obj.get(k))
                if inv:
                    return None, True
                if val is not None:
                    parsed_vals.append(val)
        if not parsed_vals:
            return None, False
        if len(set(parsed_vals)) > 1:
            return None, True
        return parsed_vals[0], False

    @classmethod
    def _extract_canonical_info_hash(cls, obj: Any) -> Tuple[Optional[str], bool]:
        """
        统一抽取任务对象中的规范化 info_hash（同时支持 info_hash 与 hash 别名），返回 (canonical_ih_or_None, is_invalid_or_conflict)：
        - 任一显式存在且非法，或两者同时存在且小写规范值不一致 -> (None, True)。
        """
        if not isinstance(obj, Mapping):
            return None, True
        has_ih = "info_hash" in obj and obj.get("info_hash") is not None and obj.get("info_hash") != ""
        has_h = "hash" in obj and obj.get("hash") is not None and obj.get("hash") != ""
        if not has_ih and not has_h:
            return None, False
        ih_val: Optional[str] = None
        h_val: Optional[str] = None
        if has_ih:
            ih_val, ih_inv = cls._parse_valid_info_hash(obj.get("info_hash"))
            if ih_inv:
                return None, True
        if has_h:
            h_val, h_inv = cls._parse_valid_info_hash(obj.get("hash"))
            if h_inv:
                return None, True
        if ih_val is not None and h_val is not None and ih_val != h_val:
            return None, True
        return (ih_val or h_val), False

    @classmethod
    def _extract_canonical_task_file_id(cls, task: Any) -> Tuple[str, bool]:
        """
        R14 P1-03: Strictly validate `file_id` / `fid` on offline tasks via `validate_positive_resource_id`
        (rejecting '0'/0, composite IDs like '37,99', zero-vs-positive alias conflicts `{file_id: 0, fid: '37'}`,
        floats, bools, spaces, and alias conflicts) and normalize `fid` -> `file_id`.
        Returns `(canonical_file_id_or_empty, is_invalid_or_conflict)`.
        """
        from app.core.open_115_files import validate_positive_resource_id

        if not isinstance(task, Mapping):
            return "", True
        fid_vals: List[str] = []
        for fk in ("file_id", "fid"):
            if fk in task and task.get(fk) is not None and task.get(fk) != "":
                norm_fv = validate_positive_resource_id(task.get(fk))
                if norm_fv is None:
                    return "", True
                fid_vals.append(norm_fv)
        if len(set(fid_vals)) > 1:
            return "", True
        return (fid_vals[0] if fid_vals else ""), False

    @classmethod
    def _validate_raw_offline_task(cls, task: Any) -> Tuple[Optional[Tuple], Optional[str]]:
        """
        R12/R13 P1-07 -> P0: 规范化前先严格校验原始任务字典的全部异常与身份冲突字段：
        - 拒绝非字典、条目级及嵌套 `data` 显式错误/截断标志；
        - 拒绝 task_id/cloud_task_id/id 别名非法或冲突；
        - 拒绝 info_hash/hash 别名非法或冲突；
        - 拒绝 url/link/source/task_url 别名非法或冲突；
        - 拒绝 file_id/fid 复合 ID ('37,99')、非法值或别名冲突；
        - 拒绝磁链 BTIH 与 info_hash 显式冲突；
        - 返回 (unique_identity_tuple, None) 或 (None, error_reason)。
        """
        if not isinstance(task, dict):
            return None, "invalid_task_item"
        t_bad, t_bad_reason = is_explicit_api_error_or_truncated_deep(task)
        if t_bad:
            return None, f"task_item_{t_bad_reason or 'error'}"
        tid, tid_invalid = cls._extract_canonical_task_id(task)
        if tid_invalid:
            return None, "invalid_task_id"
        ih, ih_invalid = cls._extract_canonical_info_hash(task)
        if ih_invalid:
            return None, "invalid_info_hash"
        url_str, url_invalid = cls._extract_canonical_task_url(task)
        if url_invalid:
            return None, "invalid_task_url"
        if cls._is_btih_hash_conflict(url_str, ih or ""):
            return None, "btih_info_hash_conflict"
        _canon_fid, fid_invalid = cls._extract_canonical_task_file_id(task)
        if fid_invalid:
            return None, "invalid_task_file_id"
        if tid:
            return ("tid", tid), None
        if ih:
            return ("ih", ih), None
        if url_str:
            ckey = canonical_offline_key(url_str) or url_str
            add_time = cls._clean_scalar_identity(task.get("add_time"))
            return ("url", ckey, add_time), None
        return None, "missing_task_identity"

    @classmethod
    def _has_conflicting_duplicate_tasks(cls, tasks: List[Dict[str, Any]]) -> bool:
        """
        R13 P0-04: 检测同一云端任务快照内出现相同 task_id、info_hash 或规范化 url 的矛盾重复记录
        （例如同任务出现 status=2/percentDone=100 与 status=2/percentDone=15，或不同 file_id/wp_path_id/url）！
        """
        by_tid: Dict[str, Tuple[Any, ...]] = {}
        by_ih: Dict[str, Tuple[Any, ...]] = {}
        by_ck: Dict[str, Tuple[Any, ...]] = {}

        def _sig(t: Dict[str, Any]) -> Tuple[Any, ...]:
            tid, _ = cls._extract_canonical_task_id(t)
            ih, _ = cls._extract_canonical_info_hash(t)
            fid, _ = cls._extract_canonical_task_file_id(t)
            wp = str(t.get("wp_path_id") or "").strip()
            st = parse_offline_task_status(t.get("status"))
            pct_dec, pct_ok = parse_offline_task_percent_strict(t.get("percentDone"))
            pct_sig = ("ok", str(pct_dec.normalize())) if (pct_ok and pct_dec is not None) else ("none" if pct_ok else f"bad:{t.get('percentDone')!r}")
            u_raw, _ = cls._extract_canonical_task_url(t)
            ck = canonical_offline_key(u_raw) if u_raw else ""
            return (tid or "", ih or "", fid, wp, st, pct_sig, ck)

        for t in tasks:
            if not isinstance(t, dict):
                continue
            s = _sig(t)
            tid, ih, ck = s[0], s[1], s[6]
            if tid:
                prev = by_tid.get(tid)
                if prev is not None and prev != s:
                    return True
                by_tid[tid] = s
            if ih:
                prev = by_ih.get(ih)
                if prev is not None and prev != s:
                    return True
                by_ih[ih] = s
            if ck:
                prev = by_ck.get(ck)
                if prev is not None and prev != s:
                    return True
                by_ck[ck] = s
        return False

    @classmethod
    def _normalize_offline_task(cls, task: dict) -> dict:
        canon_tid, tid_invalid = cls._extract_canonical_task_id(task)
        canon_ih, ih_invalid = cls._extract_canonical_info_hash(task)
        canon_url, url_invalid = cls._extract_canonical_task_url(task)
        canon_fid, fid_invalid = cls._extract_canonical_task_file_id(task)
        norm = {
            "name": task.get("name", ""),
            "url": "" if url_invalid else (canon_url or task.get("url", "")),
            "status": task.get("status"),
            "percentDone": task.get("percentDone"),
            "info_hash": "" if ih_invalid else (canon_ih or task.get("info_hash", "")),
            "file_id": "" if fid_invalid else (canon_fid or task.get("file_id", "")),
            "wp_path_id": task.get("wp_path_id", ""),
            "delete_file_id": task.get("delete_file_id", ""),
            "add_time": task.get("add_time", ""),
            "task_id": "" if tid_invalid else (canon_tid or ""),
        }
        if tid_invalid:
            norm["_task_id_invalid"] = True
        return norm

    @staticmethod
    def _clean_scalar_identity(val: Any) -> str:
        """提取非空标量身份字符串（拒绝 None、bool、float 及 dict/list/tuple/set 容器）。"""
        if val is None or isinstance(val, (bool, float, dict, list, tuple, set)):
            return ""
        return str(val).strip()

    @staticmethod
    def _parse_valid_task_id(raw: Any) -> Tuple[Optional[str], bool]:
        """
        严格校验 task_id，返回 (valid_id_str_or_None, was_present_and_invalid)：
        - None 或空字符串 -> 视为缺失 (None, False)，允许降级检查 info_hash / url；
        - bool / float (如 1.2) / 容器 -> 明确非法 (None, True)；
        - int -> 必须 > 0（拒绝 0 和负数），否则 (None, True)；
        - str -> 若形如数字/浮点/带符号/前导零（如 "0", "-1", "1.2", "0.0", "1e2"），
          仅接受严格正整数串 ^[1-9][0-9]*$；否则要求非空安全标识符 [A-Za-z0-9][A-Za-z0-9_-]{0,127}。
        """
        if raw is None:
            return None, False
        if isinstance(raw, (bool, float, dict, list, tuple, set)):
            return None, True
        if type(raw) is int:
            return (str(raw), False) if raw > 0 else (None, True)
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None, False
            if any(ch.isspace() for ch in s):
                return None, True
            if _STRICT_NUMERIC_LIKE_RE.match(s) or s.startswith(("+", "-", "0")):
                if _STRICT_POS_INT_STR_RE.match(s):
                    return s, False
                return None, True
            if _SAFE_STR_TASK_ID_RE.match(s):
                return s, False
            return None, True
        return None, True

    @staticmethod
    def _parse_valid_info_hash(raw: Any) -> Tuple[Optional[str], bool]:
        """严格校验 info_hash，返回 (valid_lower_str_or_None, was_present_and_invalid)。"""
        if raw is None:
            return None, False
        if isinstance(raw, (bool, float, int, dict, list, tuple, set)):
            return None, True
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None, False
            if (
                any(ch.isspace() for ch in s)
                or s in ("0", "-1")
                or s.startswith("-")
                or not _SAFE_STR_TASK_ID_RE.match(s)
            ):
                return None, True
            return s.lower(), False
        return None, True

    @classmethod
    def _offline_task_unique_id(cls, norm_task: dict) -> Optional[Tuple]:
        """
        提取云端离线任务的稳定唯一身份（严格优先级：canonical task_id/id -> info_hash -> (canonical_url, add_time)）：
        - 必须完整校验任务字典中**所有显式提供**的身份字段（含 task_id/id 别名冲突、非法 info_hash、非字符串 url）；
        - 任一显式身份字段格式/类型非法、别名冲突，或全部身份字段均缺失，一律立即返回 None，由调用方废弃整次查询！
        """
        if not isinstance(norm_task, Mapping):
            return None
        tid, tid_invalid = cls._extract_canonical_task_id(norm_task)
        if tid_invalid:
            return None
        ih, ih_invalid = cls._extract_canonical_info_hash(norm_task)
        if ih_invalid:
            return None
        raw_url = norm_task.get("url")
        if raw_url is not None and not isinstance(raw_url, str):
            return None
        url = raw_url.strip() if isinstance(raw_url, str) else ""

        if tid:
            return ("tid", tid)
        if ih:
            return ("ih", ih)
        if url:
            ckey = canonical_offline_key(url) or url
            add_time = cls._clean_scalar_identity(norm_task.get("add_time"))
            return ("url", ckey, add_time)
        return None

    @staticmethod
    def _parse_nonneg_int_strict(value: Any) -> Tuple[Optional[int], bool]:
        if value is None or value == "":
            return None, True
        if isinstance(value, bool):
            return None, False
        if type(value) is int:
            return (value, True) if value >= 0 else (None, False)
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None, True
            if len(s) <= 32 and _STRICT_NONNEG_INT_STR_RE.fullmatch(s):
                return int(s), True
            return None, False
        return None, False

    @classmethod
    def _validate_offline_page_payload(cls, page_data: Any, page_num: int) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """
        严格校验单页离线任务列表结构（R12 P1-07 -> P0）：
        - 必须为 dict 且显式包含 tasks 键；
        - 若单页接口已标记 account_switched=True，优先透传 account_switched；
        - 统一调用 is_explicit_api_error_response + is_explicit_truncated_response 拒绝一切上游错误与显式截断标志；
        - tasks 必须为 list，且每条原始任务均须在规范化前通过 _validate_raw_offline_task 身份与错误字段校验！
        """
        if isinstance(page_data, dict) and page_data.get("account_switched") is True:
            return None, "account_switched"
        if isinstance(page_data, dict):
            p_err, p_err_reason = is_explicit_api_error_response(page_data)
            if p_err:
                return None, f"page{page_num}_{p_err_reason or 'upstream_error'}"
            p_trunc, p_trunc_reason = is_explicit_truncated_response(page_data)
            if p_trunc:
                return None, f"page{page_num}_{p_trunc_reason or 'truncated'}"
        if not isinstance(page_data, dict) or "tasks" not in page_data:
            return None, f"page{page_num}_fetch_failed"
        raw_tasks = page_data.get("tasks")
        if not isinstance(raw_tasks, list):
            return None, f"page{page_num}_invalid_tasks_type"
        for task in raw_tasks:
            uid, item_err = cls._validate_raw_offline_task(task)
            if item_err or uid is None:
                if item_err == "missing_task_identity" and page_num >= 2:
                    return None, f"page_{page_num}_missing_task_identity"
                return None, f"page{page_num}_{item_err or 'invalid_task_item'}"
        if cls._has_conflicting_duplicate_tasks(raw_tasks):
            return None, f"page{page_num}_conflicting_duplicate_tasks"
        return raw_tasks, None

    def get_offline_tasks_for_links_checked(
        self, target_urls, max_pages=None, use_cache=True, scan_all_pages: bool = False
    ) -> Dict[str, Any]:
        """
        按需分页获取离线任务状态并显式携带完整性元数据：
        - 全程绑定起始账号指纹与 token_version，且全部返回出口统一经过 _finish() 终态门禁：
          任一次检测到切号或版本变化立即丢弃全部累计任务、禁止写回首页缓存并返回
          complete=False, tasks=[], error='account_switched'！
        - 统一先校验再返回：首页即使所有目标链接看似命中，也必须先校验 count/page_count/响应结构与每条任务合法性；
        - 任意不完整情况（含 truncated_max_pages、分页元数据非法、任务身份缺失/冲突等）一律清空累计任务返回 tasks=[]，
          绝不泄露部分累计任务列表！
        """
        remaining = {canonical_offline_key(u) for u in (target_urls or []) if u}
        remaining.discard("")
        page1_data = None

        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        start_token_ver, start_acct_fp = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()

        def _scope_changed() -> bool:
            cur_ver, cur_fp = _get_scope()
            return cur_ver != start_token_ver or cur_fp != start_acct_fp

        def _abort_account_switched(fetched_pages: int) -> Dict[str, Any]:
            meta_sw = {
                "tasks": [],
                "complete": False,
                "error": "account_switched",
                "pages_fetched": fetched_pages,
                "page_count": 0,
                "account_token_version": start_token_ver,
                "account_fingerprint": start_acct_fp,
            }
            self._last_offline_query_meta = meta_sw
            return meta_sw

        def _finish(
            tasks: List[Dict[str, Any]],
            *,
            complete: bool,
            error: Optional[str],
            pages_fetched: int,
            page_count: int,
        ) -> Dict[str, Any]:
            if _scope_changed():
                return _abort_account_switched(pages_fetched)
            err_str = str(error or "")
            if err_str == "account_switched":
                return _abort_account_switched(pages_fetched)
            if (not complete) or err_str:
                # 统一防泄漏兜底（含 truncated_max_pages / 分页元数据错 / 身份冲突）：不完整结果一律返回空列表 []！
                tasks = []
                complete = False
            meta_out = {
                "tasks": tasks,
                "complete": bool(complete),
                "error": error,
                "pages_fetched": pages_fetched,
                "page_count": page_count,
                "account_token_version": start_token_ver,
                "account_fingerprint": start_acct_fp,
            }
            self._last_offline_query_meta = meta_out
            return meta_out

        if _scope_changed():
            return _abort_account_switched(0)

        lock = getattr(self, "_offline_page1_cache_lock", None)
        ttl = getattr(self, "_offline_page1_cache_ttl", 3.0)
        if use_cache and lock is not None:
            with lock:
                if (
                    self._offline_page1_cache_data is not None
                    and (time.monotonic() - self._offline_page1_cache_ts) < ttl
                    and getattr(self, "_offline_page1_cache_token_version", -1) == start_token_ver
                    and getattr(self, "_offline_page1_cache_account_fp", "") == start_acct_fp
                ):
                    page1_data = copy.deepcopy(self._offline_page1_cache_data)

        fetched_page1_fresh = False
        if page1_data is None:
            try:
                page1_data = self.get_offline_tasks_by_page(page=1)
                fetched_page1_fresh = True
            except RateLimitAPIError:
                raise
            except Exception as e:
                return _finish([], complete=False, error=f"page1_exception:{type(e).__name__}", pages_fetched=0, page_count=0)

        if _scope_changed() or (isinstance(page1_data, dict) and page1_data.get("account_switched") is True):
            return _abort_account_switched(0)

        raw_page1_tasks, page1_err = self._validate_offline_page_payload(page1_data, 1)
        if page1_err is not None or raw_page1_tasks is None:
            return _finish([], complete=False, error=page1_err or "page1_fetch_failed", pages_fetched=0, page_count=0)

        def _discard_matched(norm_task: dict):
            # R13 P1-01: ONLY discard a target URL when `lookup_offline_task` would genuinely match it!
            # Foreign URL with same `info_hash` (e.g. url="https://example.com/x", info_hash=H) MUST NOT trigger early-stop!
            task_u = str(norm_task.get("url") or "").strip()
            task_key = canonical_offline_key(task_u) if task_u else ""
            if task_key:
                remaining.discard(task_key)
                # Only also match btih:<ih> when task has NO conflicting foreign URL
                task_ih = self._clean_scalar_identity(norm_task.get("info_hash")).lower()
                if task_ih and task_key == f"btih:{task_ih}":
                    remaining.discard(f"btih:{task_ih}")
            else:
                task_ih = self._clean_scalar_identity(norm_task.get("info_hash")).lower()
                if task_ih:
                    remaining.discard(f"btih:{task_ih}")

        task_list: List[Dict[str, Any]] = []
        seen_task_by_uid: Dict[Tuple, Dict[str, Any]] = {}
        for task in raw_page1_tasks:
            norm = self._normalize_offline_task(task)
            uid = self._offline_task_unique_id(norm)
            if uid is None:
                return _finish([], complete=False, error="page1_missing_task_identity", pages_fetched=1, page_count=0)
            if uid in seen_task_by_uid:
                if self._has_conflicting_duplicate_tasks([seen_task_by_uid[uid], norm]):
                    return _finish([], complete=False, error="page1_conflicting_duplicate_tasks", pages_fetched=1, page_count=0)
                continue
            seen_task_by_uid[uid] = norm
            task_list.append(norm)
            _discard_matched(norm)

        declared_page_count, pc_valid = self._parse_nonneg_int_strict(page1_data.get("page_count"))
        declared_count, cnt_valid = self._parse_nonneg_int_strict(page1_data.get("count"))
        pages_fetched = 1

        # P1-07 核心铁律：即使首页看似全部命中目标链接，也必须先严格校验首页分页元数据（count/page_count）再返回！
        if not pc_valid or not cnt_valid:
            return _finish([], complete=False, error="invalid_pagination_metadata", pages_fetched=pages_fetched, page_count=0)

        if declared_page_count is not None and declared_page_count == 0:
            if not (len(raw_page1_tasks) == 0 and (declared_count is None or declared_count == 0)):
                return _finish([], complete=False, error="invalid_page_count_zero", pages_fetched=pages_fetched, page_count=0)

        if declared_count is not None and (len(raw_page1_tasks) > declared_count or len(task_list) > declared_count):
            return _finish([], complete=False, error="page1_count_less_than_returned", pages_fetched=pages_fetched, page_count=0)

        if len(raw_page1_tasks) == 0 and (
            (declared_page_count is not None and declared_page_count > 1)
            or (declared_count is not None and declared_count > 0)
        ):
            return _finish([], complete=False, error="page1_short_page", pages_fetched=pages_fetched, page_count=0)

        if declared_page_count == 1 and declared_count is not None and len(task_list) != declared_count:
            return _finish([], complete=False, error="page1_count_mismatch", pages_fetched=pages_fetched, page_count=1)

        if declared_page_count is None and declared_count is None and len(raw_page1_tasks) > 0:
            return _finish([], complete=False, error="missing_pagination_metadata", pages_fetched=pages_fetched, page_count=0)

        # 仅在首页结构、全部条目身份、分页元数据均合法且凭据未变更时才回填缓存（锁顺序：_token_lock -> _offline_page1_cache_lock）
        if fetched_page1_fresh and lock is not None:
            tok_lock_fn = getattr(self, "_get_token_lock", None)
            if callable(tok_lock_fn):
                with tok_lock_fn():
                    cur_ver, cur_fp = _get_scope()
                    if cur_ver != start_token_ver or cur_fp != start_acct_fp:
                        return _abort_account_switched(0)
                    with lock:
                        self._offline_page1_cache_data = copy.deepcopy(page1_data)
                        self._offline_page1_cache_ts = time.monotonic()
                        self._offline_page1_cache_token_version = start_token_ver
                        self._offline_page1_cache_account_fp = start_acct_fp
            else:
                if _scope_changed():
                    return _abort_account_switched(0)
                with lock:
                    self._offline_page1_cache_data = copy.deepcopy(page1_data)
                    self._offline_page1_cache_ts = time.monotonic()
                    self._offline_page1_cache_token_version = start_token_ver
                    self._offline_page1_cache_account_fp = start_acct_fp

        # R15 P1-01 & P0-04: Compute `page_count` and run final-page unique-count verification
        # BEFORE any `not remaining` early return! That guarantees:
        # 1) Count-only single-page responses like `{"count": 2, "tasks": [A, A]}` (raw=2, unique=1 != 2)
        #    ALWAYS fail closed with `page1_count_mismatch` even when `target_urls=[U]` matched `A`;
        # 2) When `scan_all_pages=True` (used by 10008 destructive checks), NEVER early-stop on Page 1
        #    so Page 2+ conflicts for the same link are ALWAYS detected!
        page_count: Optional[int] = None
        if declared_page_count is not None:
            page_count = 1 if declared_page_count == 0 else declared_page_count
        elif declared_count is not None:
            if declared_count == 0 and len(raw_page1_tasks) == 0:
                page_count = 1
            elif len(raw_page1_tasks) == 0:
                return _finish([], complete=False, error="page1_short_page", pages_fetched=pages_fetched, page_count=0)
            elif len(raw_page1_tasks) >= declared_count:
                page_count = 1
            else:
                page_count = (declared_count + len(raw_page1_tasks) - 1) // len(raw_page1_tasks)
        elif not remaining and not scan_all_pages:
            page_count = 1
        else:
            # 既无 page_count 又无 count，且尚有未命中目标链接 -> 无法证实第 1 页已是尾页！
            return _finish([], complete=False, error="missing_pagination_metadata", pages_fetched=pages_fetched, page_count=0)

        if page_count <= 1:
            if declared_count is not None and len(task_list) != declared_count:
                return _finish([], complete=False, error="page1_count_mismatch", pages_fetched=pages_fetched, page_count=page_count)
            return _finish(task_list, complete=True, error=None, pages_fetched=pages_fetched, page_count=page_count)

        # 所有目标链接已在合法校验后的第 1 页全部命中（且未要求全页扫描） -> 经统一终态门禁复核账号未变后才返回完整
        if not remaining and not scan_all_pages:
            return _finish(task_list, complete=True, error=None, pages_fetched=pages_fetched, page_count=page_count)

        if max_pages is None:
            per_page = max(len(raw_page1_tasks), 30)
            eff_max_pages = min(page_count, max(3, (len(target_urls or []) + per_page - 1) // per_page + 2))
        else:
            eff_max_pages = min(page_count, max(1, int(max_pages)))

        page_error = None
        for page in range(2, eff_max_pages + 1):
            if not remaining and not scan_all_pages:
                break
            # 请求下一页前复核账号指纹与凭据版本
            if _scope_changed():
                return _abort_account_switched(pages_fetched)
            try:
                page_data = self.get_offline_tasks_by_page(page=page)
            except RateLimitAPIError:
                raise
            except Exception as e:
                page_error = f"page_{page}_exception:{type(e).__name__}"
                break
            # 收到响应后立即复核账号指纹与凭据版本，严禁合并跨账号页！
            if _scope_changed() or (isinstance(page_data, dict) and page_data.get("account_switched") is True):
                return _abort_account_switched(pages_fetched)

            raw_page_tasks, p_err = self._validate_offline_page_payload(page_data, page)
            if p_err is not None or raw_page_tasks is None:
                task_list.clear()
                page_error = p_err or f"page_{page}_fetch_failed"
                break

            # 先校验本页全部条目的合法唯一身份，防止被后续分页元数据错误（count="bad"/count_drift）遮蔽！
            page_norms: List[Tuple[Tuple, Dict[str, Any]]] = []
            missing_identity_in_page = False
            for task in raw_page_tasks:
                norm = self._normalize_offline_task(task)
                uid = self._offline_task_unique_id(norm)
                if uid is None:
                    missing_identity_in_page = True
                    break
                page_norms.append((uid, norm))

            if missing_identity_in_page:
                # 任一分页发现缺失/非法任务身份，彻底废弃整次查询结果，绝不漏出前面任何页累计任务！
                task_list.clear()
                return _finish(
                    [],
                    complete=False,
                    error=f"page_{page}_missing_task_identity",
                    pages_fetched=pages_fetched + 1,
                    page_count=page_count,
                )

            # 检测跨页 count / page_count 元数据漂移或非法值
            p_cnt, p_cnt_ok = self._parse_nonneg_int_strict(page_data.get("count"))
            p_pc, p_pc_ok = self._parse_nonneg_int_strict(page_data.get("page_count"))
            if not p_cnt_ok or not p_pc_ok:
                task_list.clear()
                page_error = f"page_{page}_invalid_pagination_metadata"
                break
            if declared_count is not None and p_cnt is not None and p_cnt != declared_count:
                task_list.clear()
                page_error = f"page_{page}_count_drift:{declared_count}->{p_cnt}"
                break
            if declared_page_count is not None and p_pc is not None and p_pc != declared_page_count:
                task_list.clear()
                page_error = f"page_{page}_page_count_drift:{declared_page_count}->{p_pc}"
                break
            if declared_count is None and p_cnt is not None:
                declared_count = p_cnt

            pages_fetched += 1
            new_unique_in_page = 0
            cross_page_conflict = False
            for uid, norm in page_norms:
                if uid in seen_task_by_uid:
                    # R14 P0-04: Compare full conflict signature BEFORE deduplicating across pages!
                    if self._has_conflicting_duplicate_tasks([seen_task_by_uid[uid], norm]):
                        cross_page_conflict = True
                        break
                    continue
                seen_task_by_uid[uid] = norm
                task_list.append(norm)
                new_unique_in_page += 1
                _discard_matched(norm)

            if cross_page_conflict:
                task_list.clear()
                page_error = f"page_{page}_conflicting_duplicate_tasks"
                break

            if len(raw_page_tasks) > 0 and new_unique_in_page == 0:
                task_list.clear()
                page_error = f"page_{page}_duplicate_or_stagnant"
                break
            if len(raw_page_tasks) == 0 and page < page_count:
                task_list.clear()
                page_error = f"page_{page}_premature_empty"
                break

        if page_error:
            complete = False
            error = page_error
        elif self._has_conflicting_duplicate_tasks(task_list):
            complete = False
            error = "conflicting_duplicate_tasks"
        elif (remaining or scan_all_pages) and eff_max_pages < page_count:
            complete = False
            error = "truncated_max_pages"
        elif declared_count is not None and (pages_fetched >= page_count or remaining) and len(task_list) != declared_count:
            # R14 P1-01: When all declared pages were fetched (`pages_fetched >= page_count`), ALWAYS verify total unique count!
            complete = False
            error = "total_unique_count_mismatch"
        else:
            complete = True
            error = None

        return _finish(
            task_list,
            complete=complete,
            error=error,
            pages_fetched=pages_fetched,
            page_count=page_count,
        )

    def get_offline_tasks_for_links(self, target_urls, max_pages=None, use_cache=True):
        """
        按需分页获取离线任务状态：
        - 发生 truncated_max_pages（超最大页数截断）时视作不完整结果返回 []（绝不泄露部分累计任务）；
        - 发生其他错误/非法身份/元数据异常/切号时返回 None。
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)
        start_scope = eff_scope_fn() if callable(eff_scope_fn) else (scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), ""))
        qres = self.get_offline_tasks_for_links_checked(target_urls, max_pages=max_pages, use_cache=use_cache)
        end_scope = scope_fn() if callable(scope_fn) else (int(getattr(self, "token_version", 0)), "")
        err = str(qres.get("error") or "")
        if end_scope != start_scope or err == "account_switched":
            return None
        if err == "truncated_max_pages":
            return []
        if qres.get("complete") is not True:
            return None
        return qres["tasks"]

    @handle_token_expiry
    def get_offline_tasks_by_page(self, page=1):
        """
        单页获取云端离线任务列表（下沉账号终态复核 + 上游显式错误页识别 + 单页结构/身份/分页元数据强制校验）：
        - 入口继承线程局部绑定账号快照或锁定当前 (start_ver, start_fp)，发包与收到响应后均复核账号范围未变；
        - 一旦检测到切号，丢弃旧账号响应，返回
          {"ok": False, "count": 0, "page_count": 0, "tasks": [], "account_switched": True, "error": "account_switched"}；
        - 上游显式错误页（state is False / 非零 code·errno·errcode / data 异常 / tasks 非 list / 条目非 dict 或身份非法冲突 /
          分页 count·page_count 非法）统一返回 {"ok": False, "error": <reason>, "tasks": [], "count": 0, "page_count": 0}，
          让 Web/TG 立即识别上游错误页而绝不当作空列表展示！
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        def _err_page(reason: str, *, switched: bool = False) -> Dict[str, Any]:
            out: Dict[str, Any] = {
                "ok": False,
                "error": str(reason or "upstream_error"),
                "tasks": [],
                "count": 0,
                "page_count": 0,
            }
            if switched:
                out["account_switched"] = True
            return out

        start_scope = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()
        if _get_scope() != start_scope:
            return _err_page("account_switched", switched=True)

        url = f"{self.base_url}/open/offline/get_task_list"
        params = {"page": page}

        from app.core.open_115_auth import OpenAPI115AuthMixin
        is_default_req = (
            "_make_api_request" not in getattr(self, "__dict__", {})
            and getattr(type(self), "_make_api_request", None) is OpenAPI115AuthMixin._make_api_request
        )
        resolver = getattr(self, "_resolve_bound_headers", None)
        if is_default_req and callable(resolver):
            bound_headers, _ = resolver(
                expected_account_fp=start_scope[1],
                expected_token_version=start_scope[0],
                enforce_zero_version=True,
            )
            if bound_headers is None:
                return _err_page("account_switched", switched=True)
            response = self._make_api_request("GET", url, params=params, headers=bound_headers)
        else:
            response = self._make_api_request("GET", url, params=params)

        _raise_if_rate_limited(response)
        if _get_scope() != start_scope:
            if getattr(init, "logger", None):
                init.logger.warn(f"单页获取离线任务(page={page})收到响应后检测到账号切换，丢弃旧账号响应")
            return _err_page("account_switched", switched=True)

        if not isinstance(response, dict):
            init.logger.warn(f"获取离线下载任务列表失败(非字典响应): {response}")
            return _err_page("invalid_response")

        top_code = self._extract_top_level_response_code(response)
        if top_code == 40140125:
            return response
        resp_is_err, resp_err_reason = is_explicit_api_error_response(response)
        if resp_is_err:
            init.logger.warn(f"获取离线下载任务列表失败({resp_err_reason}): {response}")
            return _err_page(resp_err_reason)
        resp_trunc, resp_trunc_reason = is_explicit_truncated_response(response)
        if resp_trunc:
            init.logger.warn(f"获取离线下载任务列表失败({resp_trunc_reason}): {response}")
            return _err_page(resp_trunc_reason)
        if response.get("code") != 0 or "data" not in response:
            init.logger.warn(f"获取离线下载任务列表失败: {response}")
            return _err_page("upstream_missing_data")

        data = response.get("data")
        if _get_scope() != start_scope:
            return _err_page("account_switched", switched=True)
        if not isinstance(data, dict):
            return _err_page("invalid_data_type")
        data_is_err, data_err_reason = is_explicit_api_error_response(data)
        if data_is_err:
            return _err_page(data_err_reason)
        data_trunc, data_trunc_reason = is_explicit_truncated_response(data)
        if data_trunc:
            return _err_page(data_trunc_reason)
        if "tasks" not in data or not isinstance(data.get("tasks"), list):
            return _err_page("invalid_task_item")

        raw_tasks = data.get("tasks")
        normalized_tasks: List[Dict[str, Any]] = []
        for item in raw_tasks:
            raw_uid, raw_item_err = self._validate_raw_offline_task(item)
            if raw_item_err or raw_uid is None:
                return _err_page("invalid_task_item")
            norm = self._normalize_offline_task(item)
            if self._offline_task_unique_id(norm) is None:
                return _err_page("invalid_task_item")
            copied_item = dict(item)
            if norm.get("task_id"):
                copied_item["task_id"] = norm["task_id"]
            if norm.get("info_hash"):
                copied_item["info_hash"] = norm["info_hash"]
            if norm.get("url"):
                copied_item["url"] = norm["url"]
            if norm.get("file_id"):
                copied_item["file_id"] = norm["file_id"]
            normalized_tasks.append(copied_item)

        if self._has_conflicting_duplicate_tasks(normalized_tasks):
            return _err_page("conflicting_duplicate_tasks")

        d_pc, pc_ok = self._parse_nonneg_int_strict(data.get("page_count"))
        d_cnt, cnt_ok = self._parse_nonneg_int_strict(data.get("count"))
        if not pc_ok or not cnt_ok:
            return _err_page("invalid_pagination_metadata")
        if d_pc is not None and d_pc == 0 and (len(normalized_tasks) > 0 or (d_cnt is not None and d_cnt > 0)):
            return _err_page("invalid_page_count_zero")
        if d_pc is not None and d_pc > 1 and len(normalized_tasks) == 0:
            return _err_page("short_page_empty")
        if d_cnt is not None and len(normalized_tasks) > d_cnt:
            return _err_page("count_less_than_returned")
        if d_pc == 1 and d_cnt is not None and len(normalized_tasks) != d_cnt:
            return _err_page("page_count_mismatch")
        if d_pc is None and d_cnt is None and len(normalized_tasks) > 0:
            return _err_page("missing_pagination_metadata")

        result_page = dict(data)
        result_page["tasks"] = normalized_tasks
        return result_page

    @handle_token_expiry
    def get_offline_tasks(self):
        """
        获取全量云端离线任务（全程绑定账号指纹与 token_version + 统一严格条目结构与身份校验）：
        - 任意页遇到上游显式错误、非字典条目（如 null）、非法/冲突 task_id/id 或非法 info_hash、
          分页元数据异常或中途切号，一律立即废弃整次查询返回 None！
        """
        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        start_scope = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()
        if _get_scope() != start_scope:
            return None
        url = f"{self.base_url}/open/offline/get_task_list"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)
        if _get_scope() != start_scope:
            if getattr(init, "logger", None):
                init.logger.warn("获取全量离线任务首页后检测到账号切换或凭据变更，丢弃结果")
            return None
        task_list = []
        top_code = self._extract_top_level_response_code(response) if isinstance(response, dict) else None
        if isinstance(response, dict) and top_code == 40140125:
            return response
        full_is_err, full_err_reason = is_explicit_api_error_response(response)
        full_trunc, _ = is_explicit_truncated_response(response)
        if (
            isinstance(response, dict)
            and not full_is_err
            and not full_trunc
            and response.get("code") == 0
            and isinstance(response.get("data"), dict)
            and not is_explicit_api_error_response(response["data"])[0]
            and not is_explicit_truncated_response(response["data"])[0]
        ):
            first_page = response["data"]
            raw_p1, p1_err = self._validate_offline_page_payload(first_page, 1)
            if p1_err is not None or raw_p1 is None:
                return None
            seen_by_uid: Dict[Tuple, Dict[str, Any]] = {}
            for task in raw_p1:
                norm = self._normalize_offline_task(task)
                uid = self._offline_task_unique_id(norm)
                if uid is None:
                    if getattr(init, "logger", None):
                        init.logger.warn("获取全量离线任务首页包含缺失或非法身份条目，废弃整次结果")
                    return None
                if uid in seen_by_uid:
                    if self._has_conflicting_duplicate_tasks([seen_by_uid[uid], norm]):
                        return None
                    continue
                seen_by_uid[uid] = norm
                task_list.append(norm)

            pc_parsed, pc_ok = self._parse_nonneg_int_strict(first_page.get("page_count"))
            cnt_parsed, cnt_ok = self._parse_nonneg_int_strict(first_page.get("count"))
            if not pc_ok or not cnt_ok:
                return None
            if pc_parsed is not None and pc_parsed == 0 and (len(task_list) > 0 or (cnt_parsed is not None and cnt_parsed > 0)):
                return None
            if pc_parsed is None and cnt_parsed is None and len(task_list) > 0:
                return None
            if cnt_parsed is not None and len(task_list) > cnt_parsed:
                return None
            # R13 P1-01: Reject empty page 1 when page_count > 1 or count > 0!
            if len(raw_p1) == 0 and ((pc_parsed is not None and pc_parsed > 1) or (cnt_parsed is not None and cnt_parsed > 0)):
                return None
            if pc_parsed == 1 and cnt_parsed is not None and len(task_list) != cnt_parsed:
                return None
            page_count = pc_parsed if (pc_parsed is not None and pc_parsed >= 1) else 1
            for i in range(2, page_count + 1):
                if _get_scope() != start_scope:
                    if getattr(init, "logger", None):
                        init.logger.warn(f"获取全量离线任务第 {i} 页前检测到账号切换，丢弃全部已拉取页")
                    return None
                time.sleep(1)
                if _get_scope() != start_scope:
                    return None
                tasks = self.get_offline_tasks_by_page(i)
                if _get_scope() != start_scope or (isinstance(tasks, dict) and tasks.get("account_switched") is True):
                    if getattr(init, "logger", None):
                        init.logger.warn(f"获取全量离线任务第 {i} 页后检测到账号切换，丢弃全部已拉取页")
                    return None
                raw_pi, pi_err = self._validate_offline_page_payload(tasks, i)
                if pi_err is not None or raw_pi is None:
                    return None
                # R13 P1-01: Detect cross-page count / page_count drift and duplicate/stagnant pages!
                pi_pc, pi_pc_ok = self._parse_nonneg_int_strict(tasks.get("page_count"))
                pi_cnt, pi_cnt_ok = self._parse_nonneg_int_strict(tasks.get("count"))
                if not pi_pc_ok or not pi_cnt_ok:
                    return None
                if pc_parsed is not None and pi_pc is not None and pi_pc != pc_parsed:
                    return None
                if cnt_parsed is not None and pi_cnt is not None and pi_cnt != cnt_parsed:
                    return None
                if cnt_parsed is None and pi_cnt is not None:
                    cnt_parsed = pi_cnt
                if len(raw_pi) == 0 and (i < page_count or (cnt_parsed is None or len(task_list) < cnt_parsed)):
                    return None
                new_unique_in_page = 0
                for task in raw_pi:
                    norm = self._normalize_offline_task(task)
                    uid = self._offline_task_unique_id(norm)
                    if uid is None:
                        if getattr(init, "logger", None):
                            init.logger.warn(f"获取全量离线任务第 {i} 页包含缺失或非法身份条目，废弃整次结果")
                        return None
                    if uid in seen_by_uid:
                        # R14 P0-04: Compare full conflict signature BEFORE deduplicating across pages!
                        if self._has_conflicting_duplicate_tasks([seen_by_uid[uid], norm]):
                            return None
                        continue
                    seen_by_uid[uid] = norm
                    task_list.append(norm)
                    new_unique_in_page += 1
                if len(raw_pi) > 0 and new_unique_in_page == 0:
                    return None
            if cnt_parsed is not None and len(task_list) != cnt_parsed:
                return None
            if self._has_conflicting_duplicate_tasks(task_list):
                return None
            if _get_scope() != start_scope:
                return None
            return task_list
        else:
            init.logger.warn(f"获取离线下载任务列表失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    @handle_token_expiry
    def del_faild_offline_task(
        self,
        info_hash,
        delete_source_file=False,
        *,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """
        删除离线任务（/open/offline/del_task），支持发包前在 _token_lock 内核验账号指纹与版本。

        Args:
            info_hash (str): 离线任务的 info_hash
            delete_source_file (bool): 是否同时删除源文件（1=删除，0=不删除），默认 False（安全默认，保留源文件）
        """
        resolver = getattr(self, "_resolve_bound_headers", None)
        if callable(resolver) and (str(expected_account_fp or "").strip() or (isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0)):
            headers, scope_reason = resolver(
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
            )
            if headers is None:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防跨账号误删护栏触发：del_faild_offline_task 发包前检测到账号变更 ({scope_reason})，info_hash={info_hash}"
                    )
                return None
        else:
            headers = self._get_headers()

        url = f"{self.base_url}/open/offline/del_task"
        del_flag = 1 if delete_source_file else 0
        data = {
            "info_hash": info_hash,
            "del_source_file": del_flag,
        }
        response = self._make_api_request("POST", url, data=data, headers=headers)
        _raise_if_rate_limited(response)
        if (
            isinstance(response, dict)
            and response.get("state") is True
            and not is_explicit_api_error_or_truncated_deep(response)[0]
        ):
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
    def clear_cloud_task(
        self,
        flag=CLEAR_TASK_ALL,
        *,
        allow_delete_source=False,
        expected_account_fp: str = "",
        expected_token_version: int = 0,
    ):
        """清空 115 云端离线任务（核心接口统一严格限定安全白名单 flag in {0, 1, 2}，支持发包前账号指纹与版本绑定）。"""
        if isinstance(flag, bool) or not isinstance(flag, int) or flag not in CLEAR_TASK_SAFE_FLAGS:
            raise ValueError(
                f"拒绝执行不受支持或高危的 clear_cloud_task flag={flag!r}，"
                f"核心接口仅允许安全白名单 {CLEAR_TASK_SAFE_FLAGS}（0=已完成/1=全部记录/2=失败）"
            )

        has_scope = bool(str(expected_account_fp or "").strip()) or (
            isinstance(expected_token_version, int) and not isinstance(expected_token_version, bool) and expected_token_version > 0
        )
        resolver = getattr(self, "_resolve_bound_headers", None)
        if has_scope and callable(resolver):
            bound_headers, scope_reason = resolver(
                expected_account_fp=expected_account_fp,
                expected_token_version=expected_token_version,
            )
            if bound_headers is None:
                if getattr(init, "logger", None):
                    init.logger.warn(
                        f"防跨账号误清理护栏触发：clear_cloud_task 发包前检测到账号变更 ({scope_reason})，flag={flag}"
                    )
                return None
            url = f"{self.base_url}/open/offline/clear_task"
            data = {"flag": flag}
            response = self._make_api_request("POST", url, data=data, headers=bound_headers)
        else:
            url = f"{self.base_url}/open/offline/clear_task"
            data = {"flag": flag}
            response = self._make_api_request("POST", url, data=data)
        _raise_if_rate_limited(response)
        if (
            isinstance(response, dict)
            and response.get("state") is True
            and not is_explicit_api_error_or_truncated_deep(response)[0]
        ):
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

    def clear_failed_task(
        self,
        url,
        *,
        expected_wp_path_id: str = "",
        owned_by_current_submit: bool = False,
    ):
        """
        清理明确失败/已完成离线任务记录（自动路径全面禁止删除源文件 delete_source_file=False）：
        - R12-P1-03: 全程绑定入口账号指纹与 token_version，查询前后复核账号未切换，并复用
          safe_delete_cloud_offline_record 透传入口账号范围以在发包前锁内原子核验，彻底阻断跨账号 del_task！
        - 必须显式确认归属 (owned_by_current_submit=True)、明确终态（无状态冲突）、
          且 wp_path_id 明确存在并与 expected_wp_path_id 一致，否则保留原云端记录不删除！
        """
        if owned_by_current_submit is not True:
            init.logger.warn("防误删护栏触发：clear_failed_task 未提供明确归属 (owned_by_current_submit=True)，保留云端记录")
            return
        exp_wp = str(expected_wp_path_id or "").strip()
        if not exp_wp:
            init.logger.warn("防误删护栏触发：clear_failed_task 缺少 expected_wp_path_id，保留云端记录")
            return

        scope_fn = getattr(self, "_current_account_cache_scope", None)
        eff_scope_fn = getattr(self, "_get_effective_bound_scope", None)

        def _get_scope() -> Tuple[int, str]:
            if callable(scope_fn):
                return scope_fn()
            return int(getattr(self, "token_version", 0)), ""

        start_ver, start_fp = eff_scope_fn() if callable(eff_scope_fn) else _get_scope()
        start_scope = (start_ver, start_fp)

        scope_ctx_fn = getattr(self, "_bound_account_scope_ctx", None)
        if callable(scope_ctx_fn):
            with scope_ctx_fn(start_fp, start_ver, enforce_zero_version=True):
                tasks = self.get_offline_tasks()
        else:
            tasks = self.get_offline_tasks()

        if _get_scope() != start_scope:
            init.logger.warn(
                "防跨账号误删护栏触发：clear_failed_task 查询任务后检测到账号切换，拒绝执行 del_task"
            )
            return
        if not tasks:
            return
        task = lookup_offline_task(build_offline_task_index(tasks), url)
        if not isinstance(task, dict) or not task.get("info_hash"):
            return
        task_wp = self._extract_task_wp_path_id(task)
        if not task_wp or task_wp != exp_wp:
            init.logger.warn(
                f"防误删护栏触发：clear_failed_task 任务目录不一致或缺失 wp_path_id "
                f"(cloud={task_wp!r}, expected={exp_wp!r})，保留云端记录不删除"
            )
            return
        if self._is_offline_task_conflicted(task) or self._is_offline_task_active(task):
            init.logger.warn(
                f"防误删护栏触发：clear_failed_task 命中活跃或状态冲突任务 "
                f"(info_hash={task['info_hash']}, status={task.get('status')!r}, "
                f"percentDone={task.get('percentDone')!r})，拒绝删除"
            )
            return
        if self._is_offline_task_completed(task) or self._is_offline_task_failed(task):
            if _get_scope() != start_scope:
                init.logger.warn(
                    "防跨账号误删护栏触发：clear_failed_task 删除前检测到账号切换，拒绝执行 del_task"
                )
                return
            # 铁律：自动路径一律禁止 delete_source_file=True，且绑定入口账号快照透传给安全删除门禁！
            if callable(scope_ctx_fn):
                with scope_ctx_fn(start_fp, start_ver, enforce_zero_version=True):
                    self.safe_delete_cloud_offline_record(
                        task,
                        owned_by_current_submit=True,
                        expected_wp_path_id=exp_wp,
                        expected_account_fp=start_fp,
                        expected_token_version=start_ver,
                    )
            else:
                self.safe_delete_cloud_offline_record(
                    task,
                    owned_by_current_submit=True,
                    expected_wp_path_id=exp_wp,
                    expected_account_fp=start_fp,
                    expected_token_version=start_ver,
                )
        else:
            init.logger.warn(
                f"防误删护栏触发：clear_failed_task 命中状态未知任务 "
                f"(info_hash={task['info_hash']}, status={task.get('status')!r})，拒绝删除"
            )
