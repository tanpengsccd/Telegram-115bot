# -*- coding: utf-8 -*-
"""Shared helpers, filters, path/folder sanitizers, STRM/Emby integration, and pending_tasks TTL store."""

from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Dict, Optional, Tuple
import uuid

import requests
from telegram.ext import filters

import init
from app.core.open_115 import RateLimitAPIError
from app.utils.archive_link_parser import is_supported_archive_document
from app.utils.file_link_parser import is_supported_link_document
from app.utils.strm_path import (
    safe_path_component,
    safe_relative_path,
    write_strm_atomically,
)
from app.utils.tg_ui import (
    TG_CAPTION_LIMIT,
    clip_html_lines_to_budget,
    has_balanced_blockquotes,
)

_DEFAULT_SAVE_PATH_PREFIX = "default_save_path:"
_PENDING_TASKS_TTL_SEC = 1800   # 30 minutes
_PENDING_TASKS_MAX_SIZE = 200
_MAX_FOLDER_NAME_CHARS = 120
_MAX_FOLDER_NAME_UTF8_BYTES = 180

_BLOCKQUOTE_SPLIT_RE = re.compile(
    r"^(.*?)(<blockquote(?:\s+expandable)?\s*>)(.*?)(</blockquote>)(.*)$",
    re.DOTALL | re.IGNORECASE,
)

LINK_PROTOCOL_RE = re.compile(
    r'(magnet:|ed2k://|thunder://|https?://[^\s"\'<>]+?\.torrent)',
    re.IGNORECASE,
)


def _dh_attr(name: str, default):
    """Resolve symbol through the public `download_handler` facade so unittest.mock.patch works seamlessly."""
    mod = sys.modules.get("app.handlers.download_handler") or sys.modules.get("download_handler")
    return getattr(mod, name, default) if mod is not None else default


class DownloadUrlType(Enum):
    ED2K = "ED2K"
    THUNDER = "thunder"
    MAGNET = "magnet"
    TORRENT = "torrent"
    UNKNOWN = "unknown"

    def __str__(self):
        return self.value


_PARSER_KIND_TO_URL_TYPE = {
    "magnet": DownloadUrlType.MAGNET,
    "ed2k": DownloadUrlType.ED2K,
    "thunder": DownloadUrlType.THUNDER,
    "torrent": DownloadUrlType.TORRENT,
}


def _redact_tg_error(err: object) -> str:
    """Redact Telegram Bot Token / API hash from exception strings before replying or logging."""
    raw = str(err or "")
    try:
        from app.utils.tg_file_downloader import redact_tg_secrets
        return redact_tg_secrets(raw)
    except Exception:
        pass
    cfg = getattr(init, "bot_config", None) or {}
    for secret in (
        str(cfg.get("bot_token") or "").strip(),
        str(cfg.get("tg_api_hash") or "").strip(),
    ):
        if secret and secret in raw:
            raw = raw.replace(secret, "***REDACTED***")
    raw = re.sub(r"\bbot\d{6,}:[A-Za-z0-9_-]{20,}", "bot***REDACTED***", raw)
    return raw


def _clip_caption_safe(text: str, parse_mode=None, limit: int = TG_CAPTION_LIMIT) -> str:
    """Strictly clip a Telegram caption to <= limit chars without breaking HTML tags or blockquotes."""
    raw = str(text or "")
    if len(raw) <= limit:
        return raw

    is_html = bool(parse_mode and str(parse_mode).lower() == "html")
    if not is_html:
        return clip_html_lines_to_budget(raw.splitlines(), limit, overflow_hint="…")

    match = _BLOCKQUOTE_SPLIT_RE.match(raw)
    if match:
        prefix, open_tag, inner, close_tag, suffix = match.groups()
        outer_len = len(prefix) + len(open_tag) + len(close_tag) + len(suffix)
        inner_budget = limit - outer_len
        if inner_budget >= 40:
            clipped_inner = clip_html_lines_to_budget(
                inner.splitlines(),
                inner_budget,
                overflow_hint="<i>…另有 {omitted} 项已省略</i>",
            )
            if clipped_inner:
                candidate = f"{prefix}{open_tag}{clipped_inner}{close_tag}{suffix}"
                if len(candidate) <= limit and has_balanced_blockquotes(candidate):
                    return candidate
        without_bq = f"{prefix.rstrip()}\n\n{suffix.lstrip()}".strip() if suffix.strip() else prefix.rstrip()
        if len(without_bq) <= limit and has_balanced_blockquotes(without_bq):
            return without_bq
        raw = without_bq

    cleaned = re.sub(r"</?blockquote(?:\s+expandable)?\s*>", "", raw, flags=re.IGNORECASE)
    return clip_html_lines_to_budget(cleaned.splitlines(), limit)


def _get_pending_tasks() -> OrderedDict:
    """Return TTL-pruned (30 min) and capacity-bounded (200) pending_tasks mapping on `init`."""
    raw = getattr(init, "pending_tasks", None)
    if isinstance(raw, OrderedDict):
        store = raw
    elif isinstance(raw, dict):
        store = OrderedDict(raw)
        init.pending_tasks = store
    else:
        store = OrderedDict()
        init.pending_tasks = store

    now = time.time()
    cutoff = now - _PENDING_TASKS_TTL_SEC
    expired_keys = [
        k
        for k, v in list(store.items())
        if isinstance(v, dict) and v.get("created_at") is not None and float(v.get("created_at", 0)) < cutoff
    ]
    for k in expired_keys:
        store.pop(k, None)

    while len(store) > _PENDING_TASKS_MAX_SIZE:
        store.popitem(last=False)

    return store


def _register_pending_task(task_id: str, payload: dict) -> dict:
    """Insert or refresh a pending task entry with TTL timestamp and bounded capacity eviction."""
    store = _get_pending_tasks()
    entry = dict(payload)
    entry.setdefault("created_at", time.time())
    if task_id in store:
        store.move_to_end(task_id)
    store[task_id] = entry
    while len(store) > _PENDING_TASKS_MAX_SIZE:
        store.popitem(last=False)
    return entry


def _ensure_bot_session():
    if not hasattr(init, "bot_session") or not isinstance(init.bot_session, dict):
        init.bot_session = {}
    return init.bot_session


def _ensure_user_last_save_map():
    session = _ensure_bot_session()
    if "user_last_save" not in session or not isinstance(session["user_last_save"], dict):
        session["user_last_save"] = {}
    return session["user_last_save"]


def remember_user_last_save_path(user_id: int, selected_path: str):
    session = _ensure_bot_session()
    session["movie_last_save"] = selected_path
    user_map = _ensure_user_last_save_map()
    user_map[user_id] = selected_path
    try:
        from app.utils.bot_settings import set_setting
        set_setting(f"{_DEFAULT_SAVE_PATH_PREFIX}{user_id}", selected_path)
    except Exception:
        pass
    try:
        from app.core.config_store import is_config_in_active_data_dir, update_config_fields
        if is_config_in_active_data_dir():
            update_config_fields(lambda cfg: cfg.__setitem__("default_save_path", selected_path))
    except Exception:
        pass


def get_user_last_save_path(user_id: int):
    if hasattr(init, "bot_session") and isinstance(init.bot_session, dict):
        user_map = init.bot_session.get("user_last_save")
        if isinstance(user_map, dict) and user_map.get(user_id):
            return user_map.get(user_id)
    try:
        from app.utils.bot_settings import get_setting
        persisted = get_setting(f"{_DEFAULT_SAVE_PATH_PREFIX}{user_id}")
        if persisted:
            _ensure_user_last_save_map()[user_id] = persisted
            return persisted
    except Exception:
        pass
    return None


def get_default_save_path(user_id: int):
    """
    解析用户的默认保存文件夹（按优先级）：
    1. 用户上次记住并持久化的默认目录；
    2. config.yaml 中配置的 default_save_path / offline_path；
    3. config.yaml 中 category_folder 的第一个可用目录。
    """
    remembered = get_user_last_save_path(user_id)
    if remembered:
        return remembered

    cfg = getattr(init, "bot_config", None) or {}
    if isinstance(cfg, dict):
        for key in ("default_save_path", "offline_path"):
            val = str(cfg.get(key) or "").strip()
            if val.startswith("/") and len(val) > 1:
                return val
        for cat in cfg.get("category_folder") or []:
            if not isinstance(cat, dict):
                continue
            for item in cat.get("path_map") or []:
                if isinstance(item, dict):
                    p = str(item.get("path") or "").strip()
                    if p:
                        return p
    return None


def clear_user_last_save_path(user_id: int = None):
    cleared = False
    if hasattr(init, "bot_session") and isinstance(init.bot_session, dict):
        session = init.bot_session
        if user_id is None:
            if "movie_last_save" in session:
                session.pop("movie_last_save", None)
                cleared = True
            if "user_last_save" in session:
                session.pop("user_last_save", None)
                cleared = True
        else:
            user_map = session.get("user_last_save")
            if isinstance(user_map, dict) and user_id in user_map:
                user_map.pop(user_id, None)
                cleared = True
    try:
        from app.utils.bot_settings import delete_setting, delete_settings_by_prefix
        if user_id is None:
            if delete_settings_by_prefix(_DEFAULT_SAVE_PATH_PREFIX):
                cleared = True
        else:
            if delete_setting(f"{_DEFAULT_SAVE_PATH_PREFIX}{user_id}"):
                cleared = True
    except Exception:
        pass
    try:
        from app.core.config_store import is_config_in_active_data_dir, update_config_fields
        if is_config_in_active_data_dir() and (getattr(init, "bot_config", None) or {}).get("default_save_path"):
            update_config_fields(lambda cfg: cfg.__setitem__("default_save_path", ""))
            cleared = True
    except Exception:
        pass
    return cleared


def _truncate_utf8_safe(text: str, max_chars: int, max_bytes: int) -> str:
    if len(text) > max_chars:
        text = text[:max_chars]
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    # Trim codepoint-by-codepoint to never split multi-byte UTF-8 sequences
    out_chars = []
    byte_total = 0
    for ch in text:
        ch_len = len(ch.encode("utf-8"))
        if byte_total + ch_len > max_bytes:
            break
        out_chars.append(ch)
        byte_total += ch_len
    return "".join(out_chars)


def sanitize_folder_name(text: str, max_len: int = _MAX_FOLDER_NAME_CHARS) -> str:
    """
    安全清理文件夹名称：
    1. 清除 ASCII 控制字符（\\x00-\\x1f, \\x7f）
    2. 移除冒号 `:`，替换文件系统非法字符 `/ \\ ? * " < > |` 为 `-`
    3. 剥离首尾点与空白，并阻断中间 `..` 路径穿越段
    4. 按字符数与 UTF-8 字节数双重限长，防止超长目录名触发 OS/115 报错
    """
    if not text:
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", str(text))
    cleaned = cleaned.replace(":", "")
    for char in ("/", "\\", "?", "*", '"', "<", ">", "|"):
        cleaned = cleaned.replace(char, "-")
    cleaned = cleaned.strip(" .")
    cleaned = re.sub(r"\.{2,}", "-", cleaned)
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return ""
    cleaned = _truncate_utf8_safe(cleaned, max_chars=max(1, int(max_len)), max_bytes=_MAX_FOLDER_NAME_UTF8_BYTES)
    return cleaned.strip(" .")


def is_valid_link(link: str) -> DownloadUrlType:
    patterns = {
        DownloadUrlType.MAGNET: r"^magnet:\?xt=urn:btih:([a-fA-F0-9]{40}|[a-zA-Z2-7]{32})(?:&.+)?$",
        DownloadUrlType.ED2K: r"^ed2k://\|file\|.+\|[0-9]+\|[a-fA-F0-9]{32}\|",
        DownloadUrlType.THUNDER: r"^thunder://[a-zA-Z0-9=+/]+$",
        DownloadUrlType.TORRENT: r'^https?://[^\s"\'<>]+?\.torrent(?:\?[^\s"\'<>]*)?$',
    }
    for url_type, pattern in patterns.items():
        if re.match(pattern, link, re.IGNORECASE):
            return url_type
    return DownloadUrlType.UNKNOWN


def line_contains_link(line: str) -> bool:
    line = line.strip()
    if not line:
        return False
    if is_valid_link(line) != DownloadUrlType.UNKNOWN:
        return True
    link_detection_patterns = [
        r"ed2k://\|file\|[^\|]+\|[0-9]+\|[a-fA-F0-9]{32}\|/?",
        r'magnet:\?xt=urn:btih:(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})(?:[&\?][^\s"\'<>]*)?',
        r"thunder://[a-zA-Z0-9=+/]+",
        r'https?://[^\s"\'<>]+?\.torrent(?:\?[^\s"\'<>]*)?',
    ]
    for pattern in link_detection_patterns:
        if re.search(pattern, line, re.IGNORECASE):
            return True
    for fragment in line.split():
        if is_valid_link(fragment.strip()) != DownloadUrlType.UNKNOWN:
            return True
    return False


def extract_links_from_lines(lines: list) -> list:
    valid_links = []
    link_extraction_patterns = [
        (DownloadUrlType.ED2K, r"ed2k://\|file\|[^\|]+\|[0-9]+\|[a-fA-F0-9]{32}\|/?"),
        (DownloadUrlType.MAGNET, r'magnet:\?xt=urn:btih:(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})(?:[&\?][^\s"\'<>]*)?'),
        (DownloadUrlType.THUNDER, r"thunder://[a-zA-Z0-9=+/]+"),
        (DownloadUrlType.TORRENT, r'https?://[^\s"\'<>]+?\.torrent(?:\?[^\s"\'<>]*)?'),
    ]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        dl_url_type = is_valid_link(line)
        if dl_url_type != DownloadUrlType.UNKNOWN:
            valid_links.append({"link": line, "type": dl_url_type})
            continue
        found_in_line = False
        for link_type, pattern in link_extraction_patterns:
            matches = re.findall(pattern, line, re.IGNORECASE)
            for match in matches:
                if is_valid_link(match) != DownloadUrlType.UNKNOWN:
                    valid_links.append({"link": match, "type": link_type})
                    found_in_line = True
        if found_in_line:
            continue
        for fragment in line.split():
            fragment = fragment.strip()
            if not fragment:
                continue
            dl_url_type = is_valid_link(fragment)
            if dl_url_type != DownloadUrlType.UNKNOWN:
                valid_links.append({"link": fragment, "type": dl_url_type})
    return valid_links


def extract_folder_name_from_text(message_text: str) -> str:
    """从文本中提取首行+尾行非链接文字作为文件夹名。"""
    lines = message_text.strip().split("\n")
    non_link_lines = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line_contains_link(line):
            continue
        non_link_lines.append(line)
    if not non_link_lines:
        return ""
    folder_name = non_link_lines[0] if len(non_link_lines) == 1 else (non_link_lines[0] + non_link_lines[-1])
    return sanitize_folder_name(folder_name)


def extract_message_text_and_entity_links(message) -> str:
    """提取消息正文、媒体配文(caption)及 text_link 实体中的链接文本。"""
    if message is None:
        return ""
    parts = []
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if text:
        parts.append(text.strip())
    for entities_attr in ("entities", "caption_entities"):
        entities = getattr(message, entities_attr, None) or []
        for ent in entities:
            url = getattr(ent, "url", None)
            if url and LINK_PROTOCOL_RE.search(url) and url not in text:
                parts.append(url)
    return "\n".join(parts).strip()


class DownloadLinkFilter(filters.MessageFilter):
    """匹配正文、媒体配文(caption)或超链接实体中包含磁力/ed2k/迅雷/种子链接的消息"""

    def filter(self, message) -> bool:
        if message is None:
            return False
        doc = getattr(message, "document", None)
        if is_supported_link_document(doc) or is_supported_archive_document(doc):
            return False
        combined = extract_message_text_and_entity_links(message)
        return bool(combined and LINK_PROTOCOL_RE.search(combined))


class LinkDocumentFilter(filters.MessageFilter):
    """匹配支持提取下载链接的文档或压缩包（.txt/.csv/.html/.htm/.xlsx/.xls/.torrent/.zip/.rar/.7z/.tar*）"""

    def filter(self, message) -> bool:
        if message is None:
            return False
        doc = getattr(message, "document", None)
        return is_supported_link_document(doc) or is_supported_archive_document(doc)


DOWNLOAD_LINK_FILTER = DownloadLinkFilter()
LINK_DOCUMENT_FILTER = LinkDocumentFilter()


def extract_txt_created_time_str(message) -> str:
    """提取 TXT/文档消息的创建时间（UTC+8，格式 YYYYMMDD_HHMM）。"""
    tz_cn = timezone(timedelta(hours=8))
    dt = None
    if message is not None:
        forward_origin = getattr(message, "forward_origin", None)
        if forward_origin is not None:
            dt = getattr(forward_origin, "date", None)
        if dt is None:
            dt = getattr(message, "forward_date", None)
        if dt is None:
            dt = getattr(message, "date", None)

    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_cn = dt.astimezone(tz_cn)
    else:
        dt_cn = datetime.now(tz_cn)
    return dt_cn.strftime("%Y%m%d_%H%M")


def _build_quota_summary_lines(link_count: int) -> Tuple[str, str]:
    quota_info_text = ""
    quota_warning = ""
    try:
        if init.openapi_115 is not None:
            quota_info = init.openapi_115.get_quota_info()
            if isinstance(quota_info, dict) and "count" in quota_info:
                total_quota = quota_info.get("count", 0)
                used_quota = quota_info.get("used", 0)
                remaining_quota = total_quota - used_quota
                quota_info_text = f"\n💾 本月配额还剩 {remaining_quota}/{total_quota} 个，本次将消耗 {link_count} 个配额。"
                if remaining_quota < link_count:
                    quota_warning = "\n⚠️ 剩余配额不足以完成此次任务，部分链接可能无法下载。"
    except RateLimitAPIError as e:
        init.logger.warn(f"获取配额信息触发 115 访问上限: {e}")
        quota_warning = f"\n⚠️ {e}"
    except Exception as e:
        init.logger.warn(f"获取配额信息失败: {e}")
    return quota_info_text, quota_warning


class StrmDirTreeLockManager:
    """
    Directory-tree mutex shared by `/sync` and `create_strm_file`.
    Two resolved paths conflict if they are equal or one is an ancestor of the other.
    Locks are acquired/released by the exact thread performing disk I/O.
    """

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._active: Dict[str, Tuple[Path, int]] = {}

    @staticmethod
    def _paths_overlap(a: Path, b: Path) -> bool:
        return a == b or a.is_relative_to(b) or b.is_relative_to(a)

    def _has_conflict_locked(self, resolved: Path) -> bool:
        for active_path, _ in self._active.values():
            if self._paths_overlap(resolved, active_path):
                return True
        return False

    def has_conflict(self, target_dir: Path) -> bool:
        resolved = Path(target_dir).resolve()
        with self._cond:
            return self._has_conflict_locked(resolved)

    def acquire(self, target_dir: Path, *, blocking: bool = True) -> Optional[str]:
        resolved = Path(target_dir).resolve()
        tid = threading.get_ident()
        with self._cond:
            while self._has_conflict_locked(resolved):
                if not blocking:
                    return None
                self._cond.wait()
            token = uuid.uuid4().hex
            self._active[token] = (resolved, tid)
            return token

    def release(self, token: Optional[str]) -> None:
        if not token:
            return
        with self._cond:
            removed = self._active.pop(token, None)
            if removed is not None:
                self._cond.notify_all()

    @contextmanager
    def lock(self, target_dir: Path, *, blocking: bool = True):
        token = self.acquire(target_dir, blocking=blocking)
        if token is None:
            raise BlockingIOError(f"STRM 目录树正在被其他任务占用: {target_dir}")
        try:
            yield token
        finally:
            self.release(token)


STRM_TREE_LOCK_MANAGER = StrmDirTreeLockManager()


def create_strm_file(new_name, file_list):
    """安全创建 .strm 软链文件，严格校验解析路径位于 strm_root 与 mount_root 之下并持目录树锁防与 /sync 竞态。"""
    cfg = init.bot_config or {}
    if not cfg.get("create_strm", False):
        return
    try:
        mount_root_raw = str(cfg.get("mount_root") or "").strip()
        strm_root_raw = str(cfg.get("strm_root") or "").strip()
        if not mount_root_raw or not strm_root_raw:
            init.logger.warn("mount_root 或 strm_root 未配置，跳过创建 .strm 文件")
            return

        cd2_mount_root = Path(mount_root_raw).resolve()
        strm_root = Path(strm_root_raw).resolve()

        rel_dir_str = str(new_name or "").replace("\\", "/").lstrip("/")
        relative_path = Path(rel_dir_str)
        if not rel_dir_str or relative_path.is_absolute() or ".." in relative_path.parts:
            init.logger.warn(f"拒绝越界或非法的 strm 目录路径: {new_name!r}")
            return

        safe_rel_dir = safe_relative_path(relative_path)
        cd2_mount_path = (cd2_mount_root / relative_path).resolve()
        strm_path = (strm_root / safe_rel_dir).resolve()
        if not strm_path.is_relative_to(strm_root) or not cd2_mount_path.is_relative_to(cd2_mount_root):
            init.logger.warn(f"拒绝越界 strm 目标路径: strm_path={strm_path}, root={strm_root}")
            return

        with STRM_TREE_LOCK_MANAGER.lock(strm_path, blocking=True):
            for raw_file in (file_list or []):
                rel_file_str = str(raw_file or "").replace("\\", "/").lstrip("/")
                if not rel_file_str:
                    continue
                rel_file = Path(rel_file_str)
                if rel_file.is_absolute() or ".." in rel_file.parts or not rel_file.name:
                    init.logger.warn(f"跳过非法文件名（防路径穿越）: {raw_file!r}")
                    continue

                stem = rel_file.stem
                if not stem or stem in (".", ".."):
                    init.logger.warn(f"跳过无效文件名: {raw_file!r}")
                    continue

                safe_file_parent = safe_relative_path(rel_file.parent)
                safe_strm_name = safe_path_component(stem, suffix=".strm")
                target_file = (strm_path / safe_file_parent / safe_strm_name).resolve()
                mkv_file = (cd2_mount_path / rel_file).resolve()
                if (
                    not target_file.is_relative_to(strm_path)
                    or not target_file.is_relative_to(strm_root)
                    or not mkv_file.is_relative_to(cd2_mount_root)
                ):
                    init.logger.warn(f"跳过越界 strm 文件写入: {target_file}")
                    continue

                write_strm_atomically(target_file, str(mkv_file))
                init.logger.info(f"strm文件创建成功，{target_file} -> {mkv_file}")
    except Exception as e:
        init.logger.info(f"Error creating .strm files: {e}")


def notice_emby_scan_library():
    cfg = init.bot_config or {}
    emby_server = str(cfg.get("emby_server") or "").strip()
    api_key = cfg.get("api_key", "")
    if not emby_server or api_key is None or str(api_key).strip() == "" or str(api_key).strip().lower() == "your_api_key":
        init.logger.warn("Emby API Key 或服务器地址未配置，跳过通知Emby扫库")
        return False
    if emby_server.endswith("/"):
        emby_server = emby_server[:-1]
    url = f"{emby_server}/Library/Refresh"
    headers = {"X-Emby-Token": str(api_key).strip()}
    try:
        emby_response = requests.post(url, headers=headers, timeout=15)
    except Exception as e:
        init.logger.error(f"通知Emby扫库请求异常：{e}")
        return False
    if emby_response.status_code in (200, 204) and emby_response.text == "":
        init.logger.info("通知Emby扫库成功！")
        return True
    init.logger.error(f"通知Emby扫库失败：{emby_response}")
    return False


def save_failed_download_to_db(title, magnet, save_path, chat_id=None, origin_message_id=None):
    """保存失败的下载任务：统一加入任务队列（1 条链接的任务组），由后台按 2 倍退避自动重试。"""
    from app.core.batch_task_manager import create_single_retry_group
    return create_single_retry_group(
        title or "",
        magnet,
        save_path,
        chat_id=chat_id,
        origin_message_id=origin_message_id,
    )
