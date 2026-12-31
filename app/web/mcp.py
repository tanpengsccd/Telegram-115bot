# -*- coding: utf-8 -*-
"""
Zero-dependency native stateless Streamable HTTP MCP Server for Telegram-115Bot (`POST /mcp`).

Protocol compatibility:
- MCP Streamable HTTP (2025-11-25, 2025-06-18, 2025-03-26, 2024-11-05) over JSON-RPC 2.0.
- Completely stateless HTTP (no SSE hold-open state):
  - `POST /mcp` handles JSON-RPC requests & batches; notifications return `202 Accepted`.
  - `GET /mcp` returns `405 Method Not Allowed` (`Allow: POST, OPTIONS, DELETE`).
  - `DELETE /mcp` & `OPTIONS /mcp` return `204 No Content`.
  - `GET/HEAD /mcp/icon.svg` serves a public 64x64 Glacier Cyan cloud-download SVG icon.
- Auth uses independent `mcp.token` if set, otherwise falls back to `web.api_key` (constant-time comparison).
- Supports `mcp.mode` (`read_only` -> 14 tools, `full` -> 25 tools), `mcp.allow_destructive`,
  and `mcp.mask_sensitive` (personal privacy redaction across all MCP tool outputs).
"""

import asyncio
import base64
import binascii
import copy
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Request, Response

import init
from app.core.cloud_extract_115 import CloudExtractError
from app.core.config_store import is_system_initialized, update_config_fields
from app.core.open_115 import RateLimitAPIError
from app.core.tg_bot_manager import tg_bot_manager
from app.handlers.download_handler import get_default_save_path, get_user_last_save_path
from app.handlers.menu_handler import BOT_VERSION
from app.utils.operation_log import list_recent_operations, record_operation
from app.web.auth import extract_client_ip, get_api_key
from app.web.config import (
    VALID_MCP_MODES,
    get_mcp_config,
    get_notify_tg_on_web_download,
    get_web_config,
)
from app.web.services import (
    MAX_UPLOAD_FILE_BYTES,
    VALID_FOLDER_STRATEGIES,
    _capture_active_115_account_snapshot,
    _validate_cloud_item_name,
    clear_cloud_tasks_payload,
    delete_cloud_files_payload,
    delete_cloud_task_payload,
    delete_group_payload,
    get_active_cloud_extract_payload,
    get_categories_list,
    get_cloud_extract_progress_payload,
    get_cloud_extract_push_status_payload,
    get_cloud_tasks_payload,
    get_effective_user_id,
    get_group_detail_payload,
    get_live_task_payload,
    get_log_file_path,
    get_status_payload,
    list_cloud_archive_entries_payload,
    list_cloud_files_payload,
    list_unified_tasks_payload,
    mv_cloud_files_payload,
    parse_raw_text_payload,
    parse_uploaded_file_payload,
    push_cloud_extract_payload,
    retry_group_payload,
    start_cloud_extract_payload,
    submit_download_payload,
    upload_cloud_file_payload,
)
from app.web.themes import (
    ThemeNotFoundError,
    ThemeProtectionError,
    activate_theme_payload,
    get_runtime_theme_payload,
    list_themes_payload,
)

SUPPORTED_PROTOCOL_VERSIONS = [
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_BODY_BYTES = 16 * 1024 * 1024
MAX_MCP_FILE_BYTES = MAX_UPLOAD_FILE_BYTES  # 10 MB decoded file limit
MAX_MCP_BATCH_SIZE = 20
MIN_CUSTOM_MCP_TOKEN_LENGTH = 24
_FORBIDDEN_LOCAL_PATH_ARGS = ("file_path", "local_path", "server_path", "filepath", "src_path")

# Per-IP sliding-window brute-force limiter for `/mcp` auth failures
MCP_AUTH_RL_WINDOW_SECONDS = 300
MCP_AUTH_RL_MAX_FAILURES = 5
MCP_AUTH_RL_LOCKOUT_SECONDS = 120
_MCP_AUTH_RL_MAX_BUCKETS = 2048

_mcp_auth_rl_lock = threading.Lock()
_mcp_auth_rl_state: Dict[str, Dict[str, Any]] = {}


def _prune_mcp_auth_rl_locked(now: float) -> None:
    cutoff = now - MCP_AUTH_RL_WINDOW_SECONDS
    stale = []
    for ip, entry in _mcp_auth_rl_state.items():
        fails = [ts for ts in entry.get("failures", []) if ts >= cutoff]
        entry["failures"] = fails
        if not fails and float(entry.get("locked_until", 0.0)) <= now:
            stale.append(ip)
    for ip in stale:
        _mcp_auth_rl_state.pop(ip, None)
    while len(_mcp_auth_rl_state) > _MCP_AUTH_RL_MAX_BUCKETS:
        _mcp_auth_rl_state.pop(next(iter(_mcp_auth_rl_state)), None)


def check_mcp_auth_rate_limit(client_ip: str) -> Optional[int]:
    """Return remaining lockout seconds for `client_ip` on `/mcp`, or None if allowed."""
    key = str(client_ip or "unknown").strip() or "unknown"
    now = time.monotonic()
    with _mcp_auth_rl_lock:
        entry = _mcp_auth_rl_state.get(key)
        if not entry:
            return None
        locked_until = float(entry.get("locked_until", 0.0))
        if locked_until > now:
            return max(1, int(locked_until - now + 0.999))
        return None


def record_mcp_auth_failure(client_ip: str) -> Optional[int]:
    """Record a failed `/mcp` auth attempt for `client_ip`; returns lockout seconds when triggered."""
    key = str(client_ip or "unknown").strip() or "unknown"
    now = time.monotonic()
    cutoff = now - MCP_AUTH_RL_WINDOW_SECONDS
    with _mcp_auth_rl_lock:
        _prune_mcp_auth_rl_locked(now)
        entry = _mcp_auth_rl_state.setdefault(key, {"failures": [], "locked_until": 0.0})
        fails = [ts for ts in entry.get("failures", []) if ts >= cutoff]
        fails.append(now)
        entry["failures"] = fails
        if len(fails) >= MCP_AUTH_RL_MAX_FAILURES:
            entry["locked_until"] = now + MCP_AUTH_RL_LOCKOUT_SECONDS
            return MCP_AUTH_RL_LOCKOUT_SECONDS
        return None


def clear_mcp_auth_failures(client_ip: str) -> None:
    key = str(client_ip or "unknown").strip() or "unknown"
    with _mcp_auth_rl_lock:
        _mcp_auth_rl_state.pop(key, None)


def reset_mcp_auth_rate_limiter() -> None:
    """Clear all in-memory `/mcp` auth rate-limit buckets (for unit tests)."""
    with _mcp_auth_rl_lock:
        _mcp_auth_rl_state.clear()


def _get_current_web_api_key_for_isolation() -> str:
    """Read current `web.api_key` from config/auth to enforce strict MCP token isolation."""
    cfg_key = ""
    raw_cfg = getattr(init, "bot_config", None)
    if isinstance(raw_cfg, dict):
        web_blk = raw_cfg.get("web")
        if isinstance(web_blk, dict):
            cfg_key = str(web_blk.get("api_key") or "").strip()
    if cfg_key:
        return cfg_key
    try:
        return str(get_api_key() or "").strip()
    except Exception:
        return ""


def validate_custom_mcp_token(token: Any) -> str:
    """Validate independent MCP token: must be >= 24 chars when non-empty and MUST NOT equal `web.api_key`."""
    tok = str(token or "").strip()
    if tok and len(tok) < MIN_CUSTOM_MCP_TOKEN_LENGTH:
        raise ValueError(
            f"自定义 MCP Token 长度不能少于 {MIN_CUSTOM_MCP_TOKEN_LENGTH} 个字符"
        )
    if tok:
        web_key = _get_current_web_api_key_for_isolation()
        if web_key and hmac.compare_digest(tok.encode("utf-8"), web_key.encode("utf-8")):
            raise ValueError("MCP Token 不得与 Web API Key 相同，请使用独立令牌")
    return tok


def _build_mcp_cors_headers(request: Optional[Request]) -> Dict[str, str]:
    """
    Build CORS response headers for `/mcp` strictly from `web.cors_origins` whitelist.
    Never emits `Access-Control-Allow-Origin: *` when `web.cors_origins` is unconfigured.
    """
    raw_origins = get_web_config().get("cors_origins") or []
    allowed = [str(o).strip() for o in raw_origins if str(o).strip()]
    if not allowed:
        return {}

    req_origin = (request.headers.get("Origin") or "").strip() if request is not None else ""
    base_headers = {
        "Access-Control-Allow-Methods": "POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": (
            "Authorization, X-API-Key, Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id"
        ),
        "Access-Control-Expose-Headers": "MCP-Protocol-Version",
        "Access-Control-Max-Age": "86400",
    }

    if "*" in allowed:
        return {"Access-Control-Allow-Origin": "*", **base_headers}
    if req_origin and req_origin in allowed:
        return {"Access-Control-Allow-Origin": req_origin, "Vary": "Origin", **base_headers}
    return {"Vary": "Origin"}

# Crisp 64x64 Glacier Cyan cloud-download SVG icon served publicly at /mcp/icon.svg
MCP_SERVER_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" fill="none">'
    "<defs>"
    '<linearGradient id="tg115-bg" x1="4" y1="4" x2="60" y2="60" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#09131F"/>'
    '<stop offset="55%" stop-color="#0B2A3C"/>'
    '<stop offset="100%" stop-color="#0891B2"/>'
    "</linearGradient>"
    '<linearGradient id="tg115-cyan" x1="16" y1="16" x2="48" y2="50" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#67E8F9"/>'
    '<stop offset="100%" stop-color="#22D3EE"/>'
    "</linearGradient>"
    "</defs>"
    '<rect x="4" y="4" width="56" height="56" rx="15" fill="url(#tg115-bg)"/>'
    '<rect x="5" y="5" width="54" height="54" rx="14" stroke="#22D3EE" stroke-opacity="0.45" stroke-width="1.5"/>'
    '<path d="M21 38H19.5C15.36 38 12 34.86 12 30.9C12 27.26 14.84 24.24 18.5 23.86'
    'C19.86 18.78 24.52 15 30.1 15C36.68 15 42 20.18 42.16 26.64'
    'C46.02 27.18 49 30.42 49 34.34C49 38.58 45.5 42 41.2 42H39" '
    'stroke="url(#tg115-cyan)" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M32 27V47" stroke="#ECFEFF" stroke-width="3.4" stroke-linecap="round"/>'
    '<path d="M24.5 40.5L32 48L39.5 40.5" stroke="#ECFEFF" stroke-width="3.4" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    "</svg>"
)

mcp_router = APIRouter()


class McpToolError(Exception):
    """Structured tool error returned as MCP `isError: True` with Chinese diagnostic message."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ── Tool Registry (14 Read-Only + 11 Read-Write = 25 Core Tools) ─────────────

_UPLOAD_OVERWRITE_DANGER_WARNING = (
    "⚠️ 危险操作：overwrite=true 会在新文件上传后删除目标目录下原有同名文件（移入 115 回收站）并替换，"
    "除非明确知晓后果且确实必要，否则严禁启用；启用该参数需在设置页开启 mcp.allow_destructive。"
)

MCP_TOOLS: List[Dict[str, Any]] = [
    # ── Read-Only Tools (14) ──
    {
        "name": "tg115_get_overview",
        "title": "获取系统总览与配额状态",
        "description": (
            "获取 115 账号授权与空间容量、离线下载配额与重置倒计时、Telegram Bot 状态、"
            "清理策略（clean_policy）、任务队列计数汇总及当前激活皮肤（绝不包含任何密钥或 Token）。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否绕过内存缓存强制向 115 刷新账号与配额信息",
                }
            },
        },
    },
    {
        "name": "tg115_list_task_groups",
        "title": "查询本地任务队列与任务组",
        "description": (
            "按状态筛选列出实时进行中任务与持久化离线任务组队列，支持 all / active / retry / done / dead、"
            "服务端分页（page）与全库关键词搜索（query），并返回全库真实计数与自动重试预算状态。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["all", "active", "retry", "done", "dead"],
                    "default": "all",
                    "description": "队列状态筛选：all(全部) | active(进行中) | retry(待重试) | done(已完成) | dead(已失败/死任务)",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 30,
                    "description": "每页返回最大条数（1-100，默认 30）",
                },
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10000,
                    "default": 1,
                    "description": "页码（1-10000，默认 1）",
                },
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "可选全库搜索关键词（按文件夹名、任务组 ID、保存目录、资源名或磁力链接匹配）",
                },
            },
        },
    },
    {
        "name": "tg115_get_task_group",
        "title": "查看任务组详情与磁力明细",
        "description": "根据 group_id 查询指定持久化任务组的保存目录、状态统计与逐条磁力链接明细。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "string", "description": "任务组 ID"},
            },
        },
    },
    {
        "name": "tg115_list_cloud_tasks",
        "title": "分页查看 115 官方云端离线任务",
        "description": "分页查询 115 官方网盘云端离线下载任务列表、进度百分比与 info_hash。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 1,
                    "description": "页码（从 1 开始）",
                },
                "force_refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否绕过缓存强制向 115 刷新该页云端任务",
                },
            },
        },
    },
    {
        "name": "tg115_parse_links",
        "title": "干跑解析文本中的下载链接",
        "description": "从原始文本中无副作用提取 magnet / ed2k / thunder / torrent 链接清单与推荐子目录名，不提交下载。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["raw_text"],
            "properties": {
                "raw_text": {"type": "string", "description": "待解析的原始文本内容"},
            },
        },
    },
    {
        "name": "tg115_list_categories",
        "title": "列出分类下载目录与默认路径",
        "description": "返回已配置的 115 分类下载目录（category_folder）以及当前默认保存路径与记忆路径。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "tg115_list_themes",
        "title": "列出已安装的 Web 皮肤列表",
        "description": "列出所有官方预置皮肤与外部安装皮肤、激活状态与外观模式设置。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "tg115_list_operation_logs",
        "title": "查询近期操作审计日志",
        "description": "按时间倒序查询近期来自 Web / API / TG / MCP 的统一操作审计记录。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 30,
                    "description": "返回条数上限（1-200，默认 30）",
                }
            },
        },
    },
    {
        "name": "tg115_get_recent_logs",
        "title": "读取尾部脱敏运行日志",
        "description": (
            "读取服务端 115bot.log 尾部日志并支持关键词过滤（1-500 行）；"
            "无论脱敏开关是否开启，均强制打码 Token、API Key、密码等敏感凭据。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 100,
                    "description": "返回尾部行数（1-500，默认 100）",
                },
                "keyword": {
                    "type": "string",
                    "default": "",
                    "description": "可选关键词筛选（忽略大小写）",
                },
            },
        },
    },
    {
        "name": "tg115_list_cloud_files",
        "title": "浏览 115 网盘文件与识别压缩包",
        "description": (
            "通过官方 OpenAPI（零 Cookie 风控）分页浏览 115 网盘目录文件，自动识别 .zip/.rar/.7z 可解压压缩包"
            "及分卷压缩包（.part1.rar/.r00/.z01/.7z.001/.zip.001 等）拦截原因。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "cid": {
                    "type": "string",
                    "default": "0",
                    "description": "目录 file_id（默认 0 表示根目录）",
                },
                "path": {
                    "type": "string",
                    "default": "",
                    "description": "可选按绝对路径浏览（如 /影视/电影，传入时优先于 cid）",
                },
                "only_archives": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否仅返回压缩包条目",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 100,
                    "description": "每页条数（1-500，默认 100）",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "分页偏移量（默认 0）",
                },
            },
        },
    },
    {
        "name": "tg115_preview_cloud_archive",
        "title": "云端预览 115 压缩包内文件目录树",
        "description": (
            "对指定 pick_code 的网盘压缩包执行云解析预检（可选解压密码 secret）并预览包内文件与子目录树，"
            "不执行实际解压写入；要求先在设置中启用云端在线解压并配置 115 Cookie。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["pick_code"],
            "properties": {
                "pick_code": {"type": "string", "description": "网盘压缩包 pick_code"},
                "secret": {"type": "string", "default": "", "description": "可选解压密码"},
                "path": {"type": "string", "default": "", "description": "压缩包内相对目录路径（留空查根目录）"},
                "next_marker": {"type": "string", "default": "", "description": "分页游标"},
                "page_count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 999,
                    "default": 200,
                    "description": "每页返回条目数（1-999，默认 200）",
                },
                "skip_push": {
                    "type": "boolean",
                    "default": False,
                    "description": "若已完成过预检，可传 true 直接列出包内子目录",
                },
            },
        },
    },
    {
        "name": "tg115_parse_file",
        "title": "上传文件/压缩包干跑解析链接与目录规划",
        "description": (
            "无副作用解析上传的链接文档（.txt/.csv/.html/.htm/.xlsx/.xlsm/.xls/.torrent）"
            "及 ≤10MB 压缩包（.zip/.rar/.7z/.tar/.tar.gz/.tgz/.tar.bz2/.tbz2/.tar.xz/.txz，仅白名单提取文本链接），"
            "返回提取链接、自动对齐 Bot 的目标目录与推荐子目录名，不提交下载。"
            "内容通过 content_text（UTF-8）或 content_base64（标准 Base64）二选一传入，严禁传服务端路径。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["file_name"],
            "properties": {
                "file_name": {"type": "string", "description": "上传的文件名（含扩展名，如 links.txt 或 pack.zip）"},
                "content_text": {"type": "string", "description": "UTF-8 文本文件内容（与 content_base64 严格二选一）"},
                "content_base64": {"type": "string", "description": "标准 Base64 编码的二进制文件内容（解码后 ≤10MB，与 content_text 二选一）"},
                "mime_type": {"type": "string", "default": "", "description": "可选 MIME 类型"},
                "archive_password": {"type": "string", "default": "", "description": "可选压缩包优先解压密码（不写入日志或返回）"},
                "save_path": {"type": "string", "default": "", "description": "可选 115 目标保存目录（省略时自动对齐 Bot 默认保存路径）"},
                "folder_strategy": {
                    "type": "string",
                    "enum": ["auto", "always", "none"],
                    "default": "auto",
                    "description": "子目录策略：auto(≥2条或显式命名建子目录，1条不建) | always(单条也建子目录) | none(不建子目录)",
                },
            },
        },
    },
    {
        "name": "tg115_get_cloud_extract_progress",
        "title": "查询 115 云端在线解压进度或活跃任务",
        "description": (
            "传入 extract_id 时查询指定云端解压任务实时进度并自动维护并发锁；"
            "省略 extract_id 时返回当前活跃或最近一次云端解压任务状态。"
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "extract_id": {
                    "type": "string",
                    "default": "",
                    "description": "可选云端解压任务 ID；省略时返回当前活跃/最近任务状态",
                },
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "省略 extract_id 且存在进行中任务时，是否主动向 115 刷新一次进度",
                },
            },
        },
    },
    {
        "name": "tg115_get_live_task",
        "title": "查询实时离线下载任务详情",
        "description": "根据提交离线下载返回的 tracker_id（task_id）查询实时任务进度、阶段与逐条链接执行明细。",
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "description": "实时任务 tracker_id（如 dl_a1b2c3d4）"},
            },
        },
    },
    # ── Read-Write Tools (11, visible & callable only in `full` mode) ──
    {
        "name": "tg115_submit_download",
        "title": "提交 115 离线下载任务",
        "description": "提交单条或多条 magnet / ed2k / thunder / torrent 链接或包含链接的文本至 115 离线下载队列。",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string", "description": "包含链接与可选标题行的原始文本"},
                "links": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "显式传入的下载链接列表",
                },
                "save_path": {"type": "string", "description": "115 保存目录（省略时使用默认目录）"},
                "custom_folder_name": {"type": "string", "description": "批量任务子文件夹名称（可选）"},
                "notify_tg": {"type": "boolean", "description": "完成后是否推送汇总到 Telegram（省略时跟随全局设置）"},
                "remember_path": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否记住本次保存目录为默认目录",
                },
            },
        },
    },
    {
        "name": "tg115_retry_task_group",
        "title": "手动立即重试失败任务组",
        "description": "对指定任务组中的失败/待重试磁力项立即触发一次重新提交。",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "string", "description": "要重试的任务组 ID"},
            },
        },
    },
    {
        "name": "tg115_delete_task_group",
        "title": "删除本地任务组记录",
        "description": "仅删除本地 SQLite 中的任务组追踪记录，不会删除 115 网盘中已下载的文件。",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["group_id"],
            "properties": {
                "group_id": {"type": "string", "description": "要删除记录的任务组 ID"},
            },
        },
    },
    {
        "name": "tg115_clear_cloud_tasks",
        "title": "清空 115 云端离线任务记录",
        "description": (
            "清空 115 官方云端离线任务记录。仅允许安全标记：0=已完成记录, 1=全部记录, 2=失败任务"
            "（均不删除网盘源文件；传入 4/5 等危险标记将被强制拦截）。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["flag"],
            "properties": {
                "flag": {
                    "type": "integer",
                    "enum": [0, 1, 2],
                    "description": "0=已完成任务记录, 1=全部任务记录, 2=失败任务",
                }
            },
        },
    },
    {
        "name": "tg115_delete_cloud_task",
        "title": "删除单条 115 云端离线任务",
        "description": (
            "根据 info_hash 删除单条 115 云端离线任务。默认仅删任务记录（delete_source=false）；"
            "同时删除网盘源文件（delete_source=true）需在设置页显式开启 mcp.allow_destructive。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["info_hash"],
            "properties": {
                "info_hash": {"type": "string", "description": "115 云端任务 info_hash"},
                "delete_source": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否同时删除 115 网盘源文件（需开启 allow_destructive）",
                },
            },
        },
    },
    {
        "name": "tg115_activate_theme",
        "title": "切换 Web 控制台激活皮肤",
        "description": "将 Web 控制台激活皮肤切换为指定的官方或已安装 theme_id 并原子落盘。",
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["theme_id"],
            "properties": {
                "theme_id": {"type": "string", "description": "目标皮肤 ID（如 obsidian-prism 或 emerald-command）"},
            },
        },
    },
    {
        "name": "tg115_extract_cloud_archive",
        "title": "执行 115 网盘压缩包云端在线解压",
        "description": (
            "将已通过云端预检的 115 压缩包在线解压到指定网盘目录（支持 to_path 不存在时自动创建目录）；"
            "受 MCP full 权限模式、全局单任务互斥锁、冷却间隔与操作审计严格约束。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "required": ["pick_code"],
            "properties": {
                "pick_code": {"type": "string", "description": "压缩包 pick_code"},
                "to_pid": {"type": "string", "default": "", "description": "目标目录 file_id（与 to_path 二选一）"},
                "to_path": {"type": "string", "default": "", "description": "目标目录绝对路径（不存在时自动创建）"},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选指定解压的文件列表（当 files 与 dirs 均为空时须显式传 extract_all=true 才全量解压）",
                },
                "dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选指定解压的目录列表",
                },
                "extract_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "显式确认解压整个压缩包全部内容（files 与 dirs 均为空时必须显式设为 true）",
                },
                "dirname": {"type": "string", "default": "", "description": "可选包内相对子目录"},
                "archive_name": {"type": "string", "default": "", "description": "可选压缩包文件名（用于审计展示）"},
            },
        },
    },
    {
        "name": "tg115_submit_file_download",
        "title": "上传文件/压缩包解析并提交 115 离线下载",
        "description": (
            "上传 8 种链接文档或 ≤10MB 压缩包（安全白名单提取文本链接），自动对齐 Bot 规则解析默认目录与文件名子目录，"
            "支持 folder_strategy(auto/always/none) 与 dry_run=true 零副作用预检。"
            "remember_path 默认 false，仅显式传 save_path 且 remember_path=true 时才更新默认目录；"
            "内容通过 content_text 或 content_base64 严格二选一传入。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "required": ["file_name"],
            "properties": {
                "file_name": {"type": "string", "description": "上传的文件名（含扩展名）"},
                "content_text": {"type": "string", "description": "UTF-8 文本文件内容（与 content_base64 严格二选一）"},
                "content_base64": {"type": "string", "description": "标准 Base64 编码的二进制文件内容（解码后 ≤10MB，与 content_text 二选一）"},
                "mime_type": {"type": "string", "default": "", "description": "可选 MIME 类型"},
                "archive_password": {"type": "string", "default": "", "description": "可选压缩包优先解压密码（严禁入日志与审计）"},
                "save_path": {"type": "string", "default": "", "description": "可选 115 保存目录（省略时自动使用 Bot 默认目录）"},
                "custom_folder_name": {"type": "string", "default": "", "description": "可选显式子目录名（优先于自动文件名子目录）"},
                "folder_strategy": {
                    "type": "string",
                    "enum": ["auto", "always", "none"],
                    "default": "auto",
                    "description": "子目录策略：auto(≥2条或显式命名建子目录，1条不建) | always(单条也建子目录) | none(不建子目录)",
                },
                "notify_tg": {"type": "boolean", "description": "完成后是否通知 Telegram（省略时跟随全局设置）"},
                "remember_path": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否记住本次显式传入的 save_path 为默认目录（默认 false，未传 save_path 时不生效）",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅执行完整解析与目标目录计算，零副作用、不提交下载、不写审计",
                },
            },
        },
    },
    {
        "name": "tg115_mv_cloud_file",
        "title": "移动或重命名 115 网盘文件/目录",
        "description": (
            "通过官方 OpenAPI（无需 Cookie）移动或重命名 115 网盘文件/目录（单次 1-50 项）。"
            "支持单独移动、原地改名、单条移动并改名（move → rename，部分失败如实回传）；"
            "硬拦截根目录 0 / '/'、任意一级顶层目录以及已配置的分类/默认下载目录及其祖先目录。"
            "支持 create_dir=true 自动递归创建不存在的目标路径，以及 dry_run=true 零副作用预检。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待移动/重命名的网盘 file_id 列表（与 source_paths 二选一或合并去重，最多 50 项）",
                },
                "source_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待移动/重命名的网盘绝对路径列表（如 /媒体库/临时/demo.mkv，最多 50 项）",
                },
                "to_cid": {
                    "type": "string",
                    "default": "",
                    "description": "目标目录 file_id（与 to_path 二选一）",
                },
                "to_path": {
                    "type": "string",
                    "default": "",
                    "description": "目标目录绝对路径（与 to_cid 二选一；不存在时默认报错，create_dir=true 可递归创建）",
                },
                "new_name": {
                    "type": "string",
                    "default": "",
                    "description": "新文件名/目录名（仅单条操作允许传入，禁止含 '/'、'\\'、'..' 或控制字符）",
                },
                "create_dir": {
                    "type": "boolean",
                    "default": False,
                    "description": "目标 to_path 不存在时是否自动递归创建目录（默认 false）",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅校验目标与保护目录规则并返回执行计划，不动网盘、不建目录、不写审计",
                },
            },
        },
    },
    {
        "name": "tg115_delete_cloud_files",
        "title": "删除 115 网盘文件或目录至回收站",
        "description": (
            "通过官方 OpenAPI（无需 Cookie）删除 1-50 个 115 网盘文件或目录至 115 回收站。"
            "正式删除（dry_run=false）强制要求在设置页显式开启 mcp.allow_destructive=true；"
            "硬拦截根目录 0 / '/'、任意一级顶层目录及配置中的分类/默认下载目录及其祖先目录（整批原子前置拒绝）。"
            "支持 dry_run=true 零副作用预演目标清单。"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待删除的网盘 file_id 列表（与 paths 二选一或合并去重，最多 50 项）",
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "待删除的网盘绝对路径列表（最多 50 项）",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅反查校验目标清单与保护目录规则，不执行删除",
                },
            },
        },
    },
    {
        "name": "tg115_upload_cloud_file",
        "title": "上传中小文件至 115 网盘",
        "description": (
            "通过官方 OpenAPI（无需 Cookie，自动优先 SHA1 秒传，未命中时经阿里云 OSS 直传）上传 1B-10MB 文件到 115 网盘。"
            "内容通过 content_text（UTF-8）或 content_base64（标准 Base64）严格二选一传入，严禁传入服务端本地路径；"
            "目标目录省略时自动回退系统默认保存目录。默认 overwrite=false（由 115 自动追加序号防覆盖）。"
            f"{_UPLOAD_OVERWRITE_DANGER_WARNING}"
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
        "inputSchema": {
            "type": "object",
            "required": ["file_name"],
            "properties": {
                "file_name": {
                    "type": "string",
                    "description": "上传到网盘的目标文件名（禁止含 '/'、'\\'、'..' 或控制字符）",
                },
                "content_text": {
                    "type": "string",
                    "description": "UTF-8 文本文件内容（1B-10MB，与 content_base64 严格二选一）",
                },
                "content_base64": {
                    "type": "string",
                    "description": "标准 Base64 编码的二进制文件内容（解码后 1B-10MB，与 content_text 严格二选一）",
                },
                "to_cid": {
                    "type": "string",
                    "default": "",
                    "description": "目标目录 file_id（与 to_path 二选一；均省略时回退系统默认保存目录）",
                },
                "to_path": {
                    "type": "string",
                    "default": "",
                    "description": "目标目录绝对路径（与 to_cid 二选一；不存在时默认报错，create_dir=true 可递归创建）",
                },
                "create_dir": {
                    "type": "boolean",
                    "default": False,
                    "description": "目标 to_path 不存在时是否自动递归创建目录（默认 false）",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": _UPLOAD_OVERWRITE_DANGER_WARNING,
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时仅计算 SHA1、体积并检查目标目录与同名冲突，不上传、不建目录、不写审计",
                },
            },
        },
    },
]

_MCP_TOOLS_BY_NAME: Dict[str, Dict[str, Any]] = {t["name"]: t for t in MCP_TOOLS}

_TASK_STATUS_FILTER_MAP = {
    "all": "all",
    "active": "run",
    "retry": "retry",
    "done": "done",
    "dead": "fail",
}


# ── Redaction & Privacy Masking ──────────────────────────────────────────────

_SECRET_KEYS_PATTERN = (
    r"bot_token|access_token|refresh_token|api_key|web_api_key|x-api-key|"
    r"archive_password|password_hash|password|passwd|pwd|rpc_secret|session_secret|"
    r"tg_api_hash|mcp_token|token|code_verifier|tg115_session|"
    r"access_key_id|access_key_secret|security_token|accesskeyid|accesskeysecret|securitytoken|"
    r"115_cookie|raw_cookie|cookie_str|cookies|cookie|seid|kid|secret"
)
_P115_COOKIE_UID_RE = re.compile(
    r'(["\']?\bUID["\']?\s*(?:=|:)\s*["\']?)\d+_[A-Za-z0-9]{1,4}_\d+(["\']?)',
    re.IGNORECASE,
)
_P115_COOKIE_CID_RE = re.compile(
    r'(["\']?\b(?:CID|SEID|KID)["\']?\s*(?:=|:)\s*["\']?)[A-Za-z0-9_-]{8,}(["\']?)',
    re.IGNORECASE,
)
_SECRET_JSON_RE = re.compile(
    rf"""(["'](?:{_SECRET_KEYS_PATTERN})["']\s*:\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s,}\]]+)""",
    re.IGNORECASE,
)
_SECRET_KV_RE = re.compile(
    rf"""(\b(?:{_SECRET_KEYS_PATTERN})\s*(?:=|:)\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)""",
    re.IGNORECASE,
)
_SECRET_CN_RE = re.compile(
    r'((?:初始密码|登录密码|密码|密钥)\s*[:：]\s*)([^\s（()）,，;；"\']+)'
)
_BEARER_RE = re.compile(r'(\bBearer\s+)([^\s"\',;}\]]+)', re.IGNORECASE)
_BASIC_AUTH_RE = re.compile(
    r'(\bAuthorization\s*["\']?\s*[:=]\s*["\']?\s*Basic\s+)([^\s"\',;}\]]+)',
    re.IGNORECASE,
)
_T115_TOKEN_RE = re.compile(r'\bt115_(?:mcp_)?[A-Za-z0-9_-]{4,}\b')
_PBKDF2_RE = re.compile(r'pbkdf2_sha256\$[^\s"\',;}\]]+')
_TG_BOT_TOKEN_RE = re.compile(r'(?<!\d)\d{6,15}:[A-Za-z0-9_-]{20,}|\b\d{6,12}:[A-Za-z0-9_-]{16,}\b')
_URL_EMBEDDED_CRED_RE = re.compile(
    r'(\b(?:https?|socks5h?|socks4a?|socks4|ftp)://)([^\s/@\'"<>]+:[^\s/@\'"<>]+@)',
    re.IGNORECASE,
)
_URL_SENSITIVE_QUERY_RE = re.compile(
    r'([?&](?:passkey|token|apikey|api_key|key|secret|auth|authorization|sig|signature|'
    r'password|passwd|pwd|access_token|refresh_token|x-emby-token)=)([^&\s\'"<>#)\]}]+)',
    re.IGNORECASE,
)

_MAGNET_LINK_RE = re.compile(r'magnet:\?[^\s\'"<>)}\]]+', re.IGNORECASE)
_ED2K_LINK_RE = re.compile(r'ed2k://[^\s\'"<>)}\]]+', re.IGNORECASE)
_THUNDER_LINK_RE = re.compile(r'thunder://[^\s\'"<>)}\]]+', re.IGNORECASE)
_HTTP_URL_RE = re.compile(r'https?://[^\s\'"<>)\]}]+', re.IGNORECASE)
_INFO_HASH_RE = re.compile(
    r'(["\']?\binfo_hash["\']?\s*(?:=|:)\s*["\']?)[0-9a-fA-F]{16,64}(["\']?)',
    re.IGNORECASE,
)
_UID_KV_RE = re.compile(
    r'(["\']?\b(?:user_id|chat_id|allowed_user|uid|user)["\']?\s*(?:=|:)\s*)'
    r'(?:\[[^\]]*\]|["\']-?\d+["\']|-?\d+)',
    re.IGNORECASE,
)
_USERNAME_KV_RE = re.compile(
    r'(["\']?\b(?:user_name|username)["\']?\s*(?:=|:)\s*)'
    r'(?:"[^"]*"|\'[^\']*\'|[^\s,;}\]]+)',
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_AT_HANDLE_RE = re.compile(r'@[A-Za-z0-9_]{4,}')
_IPV4_RE = re.compile(
    r'\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b'
)
_CN_ACCOUNT_RE = re.compile(r'(账号|用户)「[^」]+」')
_QUOTED_UNIX_PATH_RE = re.compile(
    r"""(?P<q>["'])/(?!api/|mcp(?:\b|/)|__themes/|docs\b|redoc\b|openapi\.json\b)"""
    r"""[^"'/\r\n\[]+(?:/[^"'\r\n\[]+)*(?P=q)"""
)
_PATH_SEG_CHAR = r'[^\s/\'"<>()（）\[\]【】{},，;；:：=→]'
_UNIX_PATH_RE = re.compile(
    rf'(?<![A-Za-z0-9_.:/])/(?!api/|mcp(?:\b|/)|__themes/|docs\b|redoc\b|openapi\.json\b)'
    rf'{_PATH_SEG_CHAR}+(?: {_PATH_SEG_CHAR}+)*(?:/{_PATH_SEG_CHAR}+(?: {_PATH_SEG_CHAR}+)*)*'
)
_MEDIA_FILENAME_RE = re.compile(
    r'[^\s/\\\'"<>()\[\]{},，;；:]+\.(?:mp4|mkv|avi|mov|wmv|flv|ts|m2ts|rmvb|iso|srt|ass|ssa|sub|mp3|flac|zip|rar|7z|tar|gz|torrent|txt|csv|xlsx|xlsm|xls|html|htm|nfo)\b',
    re.IGNORECASE,
)


def redact_log_secrets(line: str) -> str:
    """Always redact secrets/tokens/passwords/115 Cookies/URL credentials & sensitive query params from log text."""
    s = str(line or "")
    s = _URL_EMBEDDED_CRED_RE.sub(r"\1[REDACTED]@", s)
    s = _URL_SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", s)
    s = _BEARER_RE.sub(r"\1[REDACTED]", s)
    s = _BASIC_AUTH_RE.sub(r"\1[REDACTED]", s)
    s = _T115_TOKEN_RE.sub("[REDACTED_TOKEN]", s)
    s = _PBKDF2_RE.sub("[REDACTED_HASH]", s)
    s = _TG_BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", s)
    s = _P115_COOKIE_UID_RE.sub(r"\1[REDACTED]\2", s)
    s = _P115_COOKIE_CID_RE.sub(r"\1[REDACTED]\2", s)
    s = _SECRET_JSON_RE.sub(r'\1"[REDACTED]"', s)
    s = _SECRET_KV_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_CN_RE.sub(r"\1[REDACTED]", s)
    return s


_PICK_CODE_KV_RE = re.compile(
    r"""(["']?\b(?:pick_code|file_name|fn|pc)\b["']?\s*(?:=|:)\s*)(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)""",
    re.IGNORECASE,
)


def redact_log_privacy(line: str) -> str:
    """Additional privacy redaction (paths, filenames, links, URLs, IPs, handles, hashes, user IDs, pick_code) when `mask_sensitive=True`."""
    s = redact_log_secrets(line)
    s = _PICK_CODE_KV_RE.sub(r"\1[MASKED]", s)
    s = _MAGNET_LINK_RE.sub("magnet:?[MASKED]", s)
    s = _ED2K_LINK_RE.sub("ed2k://[MASKED]", s)
    s = _THUNDER_LINK_RE.sub("thunder://[MASKED]", s)
    s = _HTTP_URL_RE.sub("[MASKED_URL]", s)
    s = _INFO_HASH_RE.sub(r"\1[MASKED_HASH]\2", s)
    s = _UID_KV_RE.sub(r"\1[MASKED_UID]", s)
    s = _USERNAME_KV_RE.sub(r"\1[MASKED_USER]", s)
    s = _CN_ACCOUNT_RE.sub(r"\1「[MASKED]」", s)
    s = _EMAIL_RE.sub("[MASKED_EMAIL]", s)
    s = _AT_HANDLE_RE.sub("@[MASKED_HANDLE]", s)
    s = _IPV4_RE.sub("[MASKED_IP]", s)
    s = _QUOTED_UNIX_PATH_RE.sub(lambda m: f"{m.group('q')}/[MASKED_PATH]{m.group('q')}", s)
    s = _UNIX_PATH_RE.sub("/[MASKED_PATH]", s)
    s = _MEDIA_FILENAME_RE.sub("[MASKED_FILE]", s)
    return s


def _mask_non_empty(value: Any, placeholder: str) -> Any:
    if value is None:
        return None
    s = str(value).strip()
    return placeholder if s else value


def _mask_path(value: Any) -> Any:
    if value is None:
        return None
    s = str(value).strip()
    return "/[MASKED_PATH]" if s else value


def _mask_link(value: Any) -> Any:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return value
    low = s.lower()
    if low.startswith("magnet:"):
        return "magnet:?xt=urn:btih:[MASKED]"
    if low.startswith("ed2k://"):
        return "ed2k://[MASKED]"
    if low.startswith("thunder://"):
        return "thunder://[MASKED]"
    return "[MASKED_LINK]"


def _mask_theme_meta_fields(meta: Any) -> None:
    if not isinstance(meta, dict):
        return
    if meta.get("repo_url"):
        meta["repo_url"] = "[MASKED_URL]"
    opts = meta.get("options")
    if isinstance(opts, dict) and opts:
        meta["options"] = {"_masked": True}


def _mask_tool_payload(tool_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply privacy masking to an MCP tool's structured payload when `mcp.mask_sensitive` is True."""
    masked = copy.deepcopy(payload)

    if tool_name == "tg115_get_overview":
        acc = masked.get("account")
        if isinstance(acc, dict):
            if acc.get("user_name") is not None:
                acc["user_name"] = _mask_non_empty(acc["user_name"], "[MASKED_USER]")
            if acc.get("user_id") is not None:
                acc["user_id"] = "[MASKED_UID]"
        tg = masked.get("tg_bot")
        if isinstance(tg, dict):
            if tg.get("bot_username"):
                tg["bot_username"] = "@[MASKED_BOT]"
            if tg.get("last_error"):
                tg["last_error"] = redact_log_privacy(str(tg["last_error"]))
        if masked.get("error"):
            masked["error"] = redact_log_privacy(str(masked["error"]))
        masked["default_save_path"] = _mask_path(masked.get("default_save_path"))
        masked["remembered_save_path"] = _mask_path(masked.get("remembered_save_path"))

    elif tool_name == "tg115_list_task_groups":
        if masked.get("query"):
            masked["query"] = "[MASKED_QUERY]"
        for item in masked.get("tasks") or []:
            if isinstance(item, dict):
                item["title"] = _mask_non_empty(item.get("title"), "[MASKED_TASK]")
                item["save_path"] = _mask_path(item.get("save_path"))
                if item.get("stage"):
                    item["stage"] = redact_log_privacy(str(item["stage"]))

    elif tool_name == "tg115_get_task_group":
        masked["display_name"] = _mask_non_empty(masked.get("display_name"), "[MASKED_GROUP]")
        masked["save_path"] = _mask_path(masked.get("save_path"))
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_ITEM]")
                item["magnet"] = _mask_link(item.get("magnet"))

    elif tool_name == "tg115_list_cloud_tasks":
        if masked.get("error"):
            masked["error"] = redact_log_privacy(str(masked["error"]))
        for item in masked.get("tasks") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_CLOUD_TASK]")
                item["url"] = _mask_link(item.get("url"))

    elif tool_name == "tg115_parse_links":
        masked["suggested_folder_name"] = _mask_non_empty(
            masked.get("suggested_folder_name"), "[MASKED_FOLDER]"
        )
        for item in masked.get("links") or []:
            if isinstance(item, dict):
                item["link"] = _mask_link(item.get("link"))
                item["display_name"] = _mask_non_empty(item.get("display_name"), "[MASKED_LINK_NAME]")

    elif tool_name == "tg115_list_categories":
        masked["default_save_path"] = _mask_path(masked.get("default_save_path"))
        masked["remembered_save_path"] = _mask_path(masked.get("remembered_save_path"))
        for cat in masked.get("categories") or []:
            if isinstance(cat, dict):
                for pm in cat.get("path_map") or []:
                    if isinstance(pm, dict):
                        pm["path"] = _mask_path(pm.get("path"))

    elif tool_name == "tg115_list_themes":
        if masked.get("store_url"):
            masked["store_url"] = "[MASKED_URL]"
        for theme in masked.get("themes") or []:
            _mask_theme_meta_fields(theme)

    elif tool_name == "tg115_activate_theme":
        _mask_theme_meta_fields(masked.get("theme_meta"))

    elif tool_name == "tg115_list_operation_logs":
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["summary"] = _mask_non_empty(item.get("summary"), "[MASKED_DETAIL]")
                item["detail"] = _mask_non_empty(item.get("detail"), "[MASKED_DETAIL]")

    elif tool_name == "tg115_get_recent_logs":
        masked["log_path"] = _mask_path(masked.get("log_path"))
        if masked.get("keyword"):
            masked["keyword"] = "[MASKED_KEYWORD]"

    elif tool_name == "tg115_submit_download":
        masked["save_path"] = _mask_path(masked.get("save_path"))
        masked["target_display_path"] = _mask_path(masked.get("target_display_path"))
        masked["custom_folder_name"] = _mask_non_empty(
            masked.get("custom_folder_name"), "[MASKED_FOLDER]"
        )

    elif tool_name == "tg115_retry_task_group":
        if masked.get("message"):
            masked["message"] = redact_log_privacy(str(masked["message"]))

    elif tool_name == "tg115_list_cloud_files":
        masked["path"] = _mask_path(masked.get("path"))
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_FILE]")
                item["pick_code"] = _mask_non_empty(item.get("pick_code"), "[MASKED_PC]")

    elif tool_name == "tg115_preview_cloud_archive":
        masked["pick_code"] = _mask_non_empty(masked.get("pick_code"), "[MASKED_PC]")
        masked["path"] = _mask_path(masked.get("path"))
        if masked.get("message"):
            masked["message"] = redact_log_privacy(str(masked["message"]))
        ps = masked.get("push_status")
        if isinstance(ps, dict):
            if "pick_code" in ps:
                ps["pick_code"] = _mask_non_empty(ps.get("pick_code"), "[MASKED_PC]")
            if "archive_name" in ps:
                ps["archive_name"] = _mask_non_empty(ps.get("archive_name"), "[MASKED_ARCHIVE]")
            if ps.get("message"):
                ps["message"] = redact_log_privacy(str(ps["message"]))
        for entry in masked.get("entries") or []:
            if isinstance(entry, dict):
                entry["name"] = _mask_non_empty(entry.get("name"), "[MASKED_ENTRY]")
                entry["path"] = _mask_path(entry.get("path"))

    elif tool_name == "tg115_extract_cloud_archive":
        masked["pick_code"] = _mask_non_empty(masked.get("pick_code"), "[MASKED_PC]")
        masked["archive_name"] = _mask_non_empty(masked.get("archive_name"), "[MASKED_ARCHIVE]")
        masked["target_path"] = _mask_path(masked.get("target_path"))
        if masked.get("message"):
            masked["message"] = redact_log_privacy(str(masked["message"]))

    elif tool_name in ("tg115_parse_file", "tg115_submit_file_download"):
        masked["file_name"] = _mask_non_empty(masked.get("file_name"), "[MASKED_FILE]")
        if "preview_filename" in masked:
            masked["preview_filename"] = _mask_non_empty(masked.get("preview_filename"), "[MASKED_FILE]")
        if "save_path" in masked:
            masked["save_path"] = _mask_path(masked.get("save_path"))
        masked["resolved_save_path"] = _mask_path(masked.get("resolved_save_path"))
        masked["target_display_path"] = _mask_path(masked.get("target_display_path"))
        masked["suggested_folder_name"] = _mask_non_empty(
            masked.get("suggested_folder_name"), "[MASKED_FOLDER]"
        )
        if "custom_folder_name" in masked:
            masked["custom_folder_name"] = _mask_non_empty(
                masked.get("custom_folder_name"), "[MASKED_FOLDER]"
            )
        masked["resolved_folder_name"] = _mask_non_empty(
            masked.get("resolved_folder_name"), "[MASKED_FOLDER]"
        )
        if masked.get("quota_warning"):
            masked["quota_warning"] = redact_log_privacy(str(masked["quota_warning"]))
        for item in masked.get("links") or []:
            if isinstance(item, dict):
                item["link"] = _mask_link(item.get("link"))
                item["display_name"] = _mask_non_empty(item.get("display_name"), "[MASKED_LINK_NAME]")
        arch_rep = masked.get("archive_report")
        if isinstance(arch_rep, dict) and isinstance(arch_rep.get("warnings"), list):
            arch_rep["warnings"] = [redact_log_privacy(str(w)) for w in arch_rep["warnings"]]

    elif tool_name == "tg115_get_cloud_extract_progress":
        if masked.get("message"):
            masked["message"] = redact_log_privacy(str(masked["message"]))
        for key in ("active", "task"):
            sub = masked.get(key)
            if isinstance(sub, dict):
                sub["pick_code"] = _mask_non_empty(sub.get("pick_code"), "[MASKED_PC]")
                sub["archive_name"] = _mask_non_empty(sub.get("archive_name"), "[MASKED_ARCHIVE]")
                sub["target_path"] = _mask_path(sub.get("target_path"))
                if sub.get("message"):
                    sub["message"] = redact_log_privacy(str(sub["message"]))

    elif tool_name == "tg115_get_live_task":
        masked["title"] = _mask_non_empty(masked.get("title"), "[MASKED_TASK]")
        masked["save_path"] = _mask_path(masked.get("save_path"))
        if masked.get("stage"):
            masked["stage"] = redact_log_privacy(str(masked["stage"]))
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_ITEM]")
                item["link"] = _mask_link(item.get("link"))
                if item.get("error"):
                    item["error"] = redact_log_privacy(str(item["error"]))

    elif tool_name == "tg115_mv_cloud_file":
        masked["target_path"] = _mask_path(masked.get("target_path"))
        masked["new_name"] = _mask_non_empty(masked.get("new_name"), "[MASKED_FILE]")
        if masked.get("error"):
            masked["error"] = redact_log_privacy(str(masked["error"]))
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_FILE]")
                item["path"] = _mask_path(item.get("path"))
                item["pick_code"] = _mask_non_empty(item.get("pick_code"), "[MASKED_PC]")

    elif tool_name == "tg115_delete_cloud_files":
        if masked.get("error"):
            masked["error"] = redact_log_privacy(str(masked["error"]))
        if masked.get("warning"):
            masked["warning"] = redact_log_privacy(str(masked["warning"]))
        for item in masked.get("items") or []:
            if isinstance(item, dict):
                item["name"] = _mask_non_empty(item.get("name"), "[MASKED_FILE]")
                item["path"] = _mask_path(item.get("path"))
                item["pick_code"] = _mask_non_empty(item.get("pick_code"), "[MASKED_PC]")

    elif tool_name == "tg115_upload_cloud_file":
        existing_raw = payload.get("existing_same_name") if isinstance(payload.get("existing_same_name"), dict) else {}
        raw_names_to_scrub = [
            str(x)
            for x in (
                payload.get("temp_file_name"),
                payload.get("backup_file_name"),
                payload.get("file_name"),
                existing_raw.get("name"),
                existing_raw.get("pick_code"),
                (payload.get("rollback") or {}).get("backup_file_name")
                if isinstance(payload.get("rollback"), dict)
                else None,
            )
            if isinstance(x, str) and x.strip()
        ]
        # Replace longest names first so prefixed temp/backup names don't leave partial fragments
        raw_names_to_scrub.sort(key=len, reverse=True)

        def _scrub_upload_text(text: Any) -> str:
            s = str(text or "")
            for rn in raw_names_to_scrub:
                if rn in s:
                    s = s.replace(rn, "[MASKED_FILE]")
            return redact_log_privacy(s)

        masked["file_name"] = _mask_non_empty(masked.get("file_name"), "[MASKED_FILE]")
        if "temp_file_name" in masked:
            masked["temp_file_name"] = _mask_non_empty(masked.get("temp_file_name"), "[MASKED_FILE]")
        if "backup_file_name" in masked:
            masked["backup_file_name"] = _mask_non_empty(masked.get("backup_file_name"), "[MASKED_FILE]")
        masked["target_path"] = _mask_path(masked.get("target_path"))
        if masked.get("error"):
            masked["error"] = _scrub_upload_text(masked["error"])
        if masked.get("warning"):
            masked["warning"] = _scrub_upload_text(masked["warning"])
        rb = masked.get("rollback")
        if isinstance(rb, dict):
            if "backup_file_name" in rb:
                rb["backup_file_name"] = _mask_non_empty(rb.get("backup_file_name"), "[MASKED_FILE]")
            if "recovery_file" in rb:
                rb["recovery_file"] = _mask_path(rb.get("recovery_file"))
            if rb.get("error"):
                rb["error"] = _scrub_upload_text(rb["error"])
        existing = masked.get("existing_same_name")
        if isinstance(existing, dict):
            existing["name"] = _mask_non_empty(existing.get("name"), "[MASKED_FILE]")
            if "path" in existing:
                existing["path"] = _mask_path(existing.get("path"))
            existing["pick_code"] = _mask_non_empty(existing.get("pick_code"), "[MASKED_PC]")

    return masked


# ── Token & Settings Management Helpers (for /api/v1/mcp/*) ──────────────────

def _mask_token_for_display(token: str) -> str:
    tok = str(token or "").strip()
    if not tok:
        return ""
    if len(tok) <= 10:
        return f"{tok[:2]}****{tok[-2:]}" if len(tok) >= 4 else "****"
    prefix_len = 9 if tok.startswith("t115_mcp_") else 8
    return f"{tok[:prefix_len]}****{tok[-4:]}"


def get_effective_mcp_token(mcp_cfg: Optional[Dict] = None) -> Tuple[str, bool]:
    """
    Return `(effective_token, using_web_api_key)`.
    Enforces strict credential isolation: NEVER falls back to `web.api_key` when `mcp.token` is empty.
    """
    if not is_system_initialized():
        return "", False
    cfg = mcp_cfg if isinstance(mcp_cfg, dict) else get_mcp_config()
    custom = str(cfg.get("token") or "").strip()
    if custom:
        return custom, False
    return "", False


def verify_mcp_token(provided_token: str, mcp_cfg: Optional[Dict] = None) -> Tuple[bool, str]:
    """
    Verify an incoming MCP Bearer/X-API-Key token strictly against the independent `mcp.token`.
    Rejects authentication when `mcp.token` is empty/unconfigured OR equals `web.api_key`.
    """
    expected_token, _ = get_effective_mcp_token(mcp_cfg)
    if not expected_token:
        return False, "Unauthorized: MCP token is not configured; please generate an independent MCP token first"
    web_key = _get_current_web_api_key_for_isolation()
    if web_key and hmac.compare_digest(str(expected_token).encode("utf-8"), web_key.encode("utf-8")):
        return False, "Unauthorized: MCP token must be distinct from web.api_key; please rotate MCP token"
    if not provided_token:
        return False, "Unauthorized: invalid or missing MCP token"
    if web_key and hmac.compare_digest(str(provided_token).encode("utf-8"), web_key.encode("utf-8")):
        return False, "Unauthorized: web.api_key cannot be used to authenticate MCP requests"
    if not hmac.compare_digest(str(provided_token).encode("utf-8"), str(expected_token).encode("utf-8")):
        return False, "Unauthorized: invalid or missing MCP token"
    return True, ""


def get_mcp_settings_payload() -> Dict[str, Any]:
    """Build complete MCP settings & tool catalog summary for Web console (`/api/v1/mcp/settings`)."""
    cfg = get_mcp_config()
    mode = cfg["mode"]
    effective_token, using_web_api_key = get_effective_mcp_token(cfg)
    has_custom_token = bool(effective_token)

    tools_summary: List[Dict[str, Any]] = []
    read_only_count = 0
    write_count = 0
    exposed_count = 0

    for tool in MCP_TOOLS:
        is_ro = bool(tool["annotations"]["readOnlyHint"])
        is_dest = bool(tool["annotations"]["destructiveHint"])
        is_exposed = is_ro or (mode == "full")
        if is_ro:
            read_only_count += 1
        else:
            write_count += 1
        if is_exposed:
            exposed_count += 1
        tools_summary.append({
            "name": tool["name"],
            "title": tool["title"],
            "description": tool["description"],
            "read_only": is_ro,
            "destructive": is_dest,
            "exposed": is_exposed,
        })

    return {
        "enabled": bool(cfg["enabled"]),
        "mode": mode,
        "allow_destructive": bool(cfg["allow_destructive"]),
        "mask_sensitive": bool(cfg["mask_sensitive"]),
        "has_custom_token": has_custom_token,
        "token_configured": has_custom_token,
        "token_masked": _mask_token_for_display(effective_token),
        "effective_token": effective_token,
        "using_web_api_key": using_web_api_key,
        "endpoint_path": "/mcp",
        "icon_path": "/mcp/icon.svg",
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "tool_counts": {
            "total": len(MCP_TOOLS),
            "read_only": read_only_count,
            "write": write_count,
            "exposed": exposed_count,
        },
        "tools": tools_summary,
    }


def update_mcp_settings_payload(
    *,
    enabled: Optional[bool] = None,
    mode: Optional[str] = None,
    allow_destructive: Optional[bool] = None,
    mask_sensitive: Optional[bool] = None,
) -> Dict[str, Any]:
    """Validate and atomically update `mcp.*` settings in `config.yaml`."""
    for fname, fval in (
        ("enabled", enabled),
        ("allow_destructive", allow_destructive),
        ("mask_sensitive", mask_sensitive),
    ):
        if fval is not None and not isinstance(fval, bool):
            raise ValueError(f"mcp.{fname} 必须为布尔值（true/false）")

    validated_mode: Optional[str] = None
    if mode is not None:
        if not isinstance(mode, str) or mode.strip().lower() not in VALID_MCP_MODES:
            raise ValueError("mcp.mode 必须为 read_only 或 full")
        validated_mode = mode.strip().lower()

    def _mut(cfg: Dict) -> None:
        mcp = cfg.setdefault("mcp", {})
        if enabled is not None:
            mcp["enabled"] = enabled
        if validated_mode is not None:
            mcp["mode"] = validated_mode
        if allow_destructive is not None:
            mcp["allow_destructive"] = allow_destructive
        if mask_sensitive is not None:
            mcp["mask_sensitive"] = mask_sensitive

    if any(x is not None for x in (enabled, validated_mode, allow_destructive, mask_sensitive)):
        update_config_fields(_mut)

    return get_mcp_settings_payload()


def rotate_mcp_token_payload(*, use_web_api_key: bool = False) -> Dict[str, Any]:
    """Generate a new independent `t115_mcp_<40hex>` token (reusing `web.api_key` is forbidden)."""
    if use_web_api_key:
        raise ValueError("出于安全隔离要求，MCP 已禁止复用 Web API Key，请生成并使用独立的 MCP Token")
    new_token = f"t115_mcp_{secrets.token_hex(20)}"

    def _mut(cfg: Dict) -> None:
        cfg.setdefault("mcp", {})["token"] = new_token

    update_config_fields(_mut)
    return get_mcp_settings_payload()


# ── Tool Execution Engine (Runs via `asyncio.to_thread`) ─────────────────────

def _require_non_empty_str(args: Dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise McpToolError("invalid_params", f"参数 {key} 必须为非空字符串")
    return val.strip()


def _parse_int_arg(args: Dict[str, Any], key: str, default: int, *, min_val: int, max_val: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise McpToolError("invalid_params", f"参数 {key} 必须为整数")
    return max(min_val, min(max_val, val))


def _decode_mcp_uploaded_file_args(args: Dict[str, Any]) -> Tuple[str, bytes, str, str, str, str]:
    """
    Validate & decode file upload arguments for `tg115_parse_file` / `tg115_submit_file_download`.
    Returns `(safe_file_name, content_bytes, mime_type, archive_password, save_path, folder_strategy)`.
    Enforces anti-LFI checks, strict `content_text` XOR `content_base64`, valid Base64, and <= 10MB cap.
    """
    for bad_key in _FORBIDDEN_LOCAL_PATH_ARGS:
        if bad_key in args and args.get(bad_key) not in (None, ""):
            raise McpToolError(
                "forbidden_path_arg",
                "安全限制：不允许传入服务端本地文件路径参数，请通过 content_text 或 content_base64 传入文件内容",
            )

    raw_file_name = _require_non_empty_str(args, "file_name")
    safe_file_name = os.path.basename(raw_file_name.replace("\\", "/")).strip()
    if not safe_file_name or safe_file_name in (".", ".."):
        raise McpToolError("invalid_params", "参数 file_name 无效，请提供合法文件名（含扩展名）")

    content_text = args.get("content_text")
    content_base64 = args.get("content_base64")
    if content_text is not None and not isinstance(content_text, str):
        raise McpToolError("invalid_params", "参数 content_text 必须为字符串")
    if content_base64 is not None and not isinstance(content_base64, str):
        raise McpToolError("invalid_params", "参数 content_base64 必须为字符串")

    has_text = isinstance(content_text, str) and content_text != ""
    has_b64 = isinstance(content_base64, str) and content_base64.strip() != ""
    if has_text and has_b64:
        raise McpToolError("invalid_params", "参数 content_text 与 content_base64 必须二选一，不可同时传入")
    if not has_text and not has_b64:
        raise McpToolError("invalid_params", "必须传入 content_text 或 content_base64 之一且内容不能为空")

    if has_text:
        assert isinstance(content_text, str)
        raw_bytes = content_text.encode("utf-8")
        if len(raw_bytes) > MAX_MCP_FILE_BYTES:
            raise McpToolError("file_too_large", "文件内容体积超过 10MB 上限")
    else:
        assert isinstance(content_base64, str)
        compact = re.sub(r"\s+", "", content_base64)
        max_b64_chars = ((MAX_MCP_FILE_BYTES + 2) // 3) * 4 + 16
        if len(compact) > max_b64_chars:
            raise McpToolError("file_too_large", "文件内容体积超过 10MB 上限")
        try:
            raw_bytes = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            raise McpToolError("invalid_base64", "参数 content_base64 不是合法的标准 Base64 编码")
        if not raw_bytes:
            raise McpToolError("invalid_params", "解码后的文件内容不能为空")
        if len(raw_bytes) > MAX_MCP_FILE_BYTES:
            raise McpToolError("file_too_large", "文件解码后体积超过 10MB 上限")

    mime_type = args.get("mime_type", "")
    if mime_type is not None and not isinstance(mime_type, str):
        raise McpToolError("invalid_params", "参数 mime_type 必须为字符串")
    archive_password = args.get("archive_password", "")
    if archive_password is not None and not isinstance(archive_password, str):
        raise McpToolError("invalid_params", "参数 archive_password 必须为字符串")
    save_path = args.get("save_path", "")
    if save_path is not None and not isinstance(save_path, str):
        raise McpToolError("invalid_params", "参数 save_path 必须为字符串")
    folder_strategy = args.get("folder_strategy", "auto")
    if folder_strategy is not None and not isinstance(folder_strategy, str):
        raise McpToolError("invalid_params", "参数 folder_strategy 必须为字符串（auto / always / none）")
    strategy_clean = (folder_strategy or "auto").strip().lower() or "auto"
    if strategy_clean not in VALID_FOLDER_STRATEGIES:
        raise McpToolError("invalid_params", "参数 folder_strategy 必须为 auto、always 或 none")

    return (
        safe_file_name,
        raw_bytes,
        (mime_type or "").strip(),
        archive_password or "",
        (save_path or "").strip(),
        strategy_clean,
    )


def _validate_optional_id_list(args: Dict[str, Any], key: str) -> Optional[List[str]]:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, list):
        raise McpToolError("invalid_params", f"参数 {key} 必须为字符串数组")
    out: List[str] = []
    for item in val:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise McpToolError("invalid_params", f"参数 {key} 的元素必须为非空字符串")
        out.append(str(item))
    return out


def _validate_optional_path_list(args: Dict[str, Any], key: str) -> Optional[List[str]]:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise McpToolError("invalid_params", f"参数 {key} 必须为字符串数组")
    return list(val)


def _decode_mcp_cloud_upload_args(args: Dict[str, Any]) -> Tuple[str, bytes, str, str, bool, bool, bool]:
    """
    Validate & decode arguments for `tg115_upload_cloud_file`.
    Enforces anti-LFI checks, strict filename safety (no '/', '\\', '..', control chars),
    strict `content_text` XOR `content_base64`, and 1B..10MB size limit.
    """
    for bad_key in _FORBIDDEN_LOCAL_PATH_ARGS:
        if bad_key in args and args.get(bad_key) not in (None, ""):
            raise McpToolError(
                "forbidden_path_arg",
                "安全限制：不允许传入服务端本地文件路径参数，请通过 content_text 或 content_base64 传入文件内容",
            )

    raw_file_name = args.get("file_name")
    try:
        safe_file_name = _validate_cloud_item_name(raw_file_name, field_name="file_name")
    except ValueError as e:
        raise McpToolError("invalid_params", str(e))

    content_text = args.get("content_text")
    content_base64 = args.get("content_base64")
    if content_text is not None and not isinstance(content_text, str):
        raise McpToolError("invalid_params", "参数 content_text 必须为字符串")
    if content_base64 is not None and not isinstance(content_base64, str):
        raise McpToolError("invalid_params", "参数 content_base64 必须为字符串")

    has_text_arg = content_text is not None
    has_b64_arg = content_base64 is not None
    if has_text_arg and has_b64_arg and (content_text != "" and content_base64.strip() != ""):
        raise McpToolError("invalid_params", "参数 content_text 与 content_base64 必须二选一，不可同时传入")
    if not has_text_arg and not has_b64_arg:
        raise McpToolError("invalid_params", "必须传入 content_text 或 content_base64 之一（1B–10MB）")

    if has_text_arg and (not has_b64_arg or content_base64.strip() == ""):
        assert isinstance(content_text, str)
        raw_bytes = content_text.encode("utf-8")
        if len(raw_bytes) < 1:
            raise McpToolError("empty_file", "不支持上传 0 字节空文件，文件内容至少需要 1 字节")
        if len(raw_bytes) > MAX_MCP_FILE_BYTES:
            raise McpToolError("file_too_large", "文件内容体积超过 10MB 上限")
    else:
        assert isinstance(content_base64, str)
        compact = re.sub(r"\s+", "", content_base64)
        if not compact:
            raise McpToolError("empty_file", "不支持上传 0 字节空文件，content_base64 不能为空")
        max_b64_chars = ((MAX_MCP_FILE_BYTES + 2) // 3) * 4 + 16
        if len(compact) > max_b64_chars:
            raise McpToolError("file_too_large", "文件内容体积超过 10MB 上限")
        try:
            raw_bytes = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            raise McpToolError("invalid_base64", "参数 content_base64 不是合法的标准 Base64 编码")
        if len(raw_bytes) < 1:
            raise McpToolError("empty_file", "不支持上传 0 字节空文件，解码后的文件内容不能为空")
        if len(raw_bytes) > MAX_MCP_FILE_BYTES:
            raise McpToolError("file_too_large", "文件解码后体积超过 10MB 上限")

    raw_to_cid = args.get("to_cid", "")
    if raw_to_cid is not None and (isinstance(raw_to_cid, bool) or not isinstance(raw_to_cid, (str, int))):
        raise McpToolError("invalid_params", "参数 to_cid 必须为字符串或整数")
    raw_to_path = args.get("to_path", "")
    if raw_to_path is not None and not isinstance(raw_to_path, str):
        raise McpToolError("invalid_params", "参数 to_path 必须为字符串")

    raw_create_dir = args.get("create_dir", False)
    if not isinstance(raw_create_dir, bool):
        raise McpToolError("invalid_params", "参数 create_dir 必须为布尔值")
    raw_overwrite = args.get("overwrite", False)
    if not isinstance(raw_overwrite, bool):
        raise McpToolError("invalid_params", "参数 overwrite 必须为布尔值")
    raw_dry_run = args.get("dry_run", False)
    if not isinstance(raw_dry_run, bool):
        raise McpToolError("invalid_params", "参数 dry_run 必须为布尔值")

    return (
        safe_file_name,
        raw_bytes,
        str(raw_to_cid) if (raw_to_cid is not None and raw_to_cid != "") else "",
        (raw_to_path or "").strip(),
        raw_create_dir,
        raw_overwrite,
        raw_dry_run,
    )


def _read_recent_logs_sanitized(lines: int, keyword: str, *, mask_sensitive: bool) -> Dict[str, Any]:
    log_path = get_log_file_path()
    if not os.path.exists(log_path):
        return {
            "exists": False,
            "file_size": 0,
            "lines": [],
            "returned_count": 0,
            "keyword": keyword,
            "log_path": log_path,
        }

    file_size = os.path.getsize(log_path)
    kw = (keyword or "").strip()
    kw_lower = kw.lower()

    # When keyword is given, inspect up to last 2000 lines, redact first (anti keyword-oracle), then filter
    scan_cap = 2000 if kw else lines
    buf: deque = deque(maxlen=scan_cap)
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            buf.append(raw_line.rstrip("\r\n"))

    sanitized_all = [
        redact_log_privacy(ln) if mask_sensitive else redact_log_secrets(ln)
        for ln in buf
    ]
    if kw:
        matched = [ln for ln in sanitized_all if kw_lower in ln.lower()]
        final_lines = matched[-lines:]
    else:
        final_lines = sanitized_all[-lines:]

    return {
        "exists": True,
        "file_size": file_size,
        "lines": final_lines,
        "returned_count": len(final_lines),
        "keyword": kw,
        "log_path": log_path,
    }


_PRE_SNAPSHOT_CLOUD_TOOLS = frozenset({
    "tg115_clear_cloud_tasks",
    "tg115_delete_cloud_task",
    "tg115_mv_cloud_file",
    "tg115_delete_cloud_files",
    "tg115_upload_cloud_file",
})


def _execute_tool_sync(
    tool_name: str,
    args: Dict[str, Any],
    mcp_cfg: Dict[str, Any],
    pre_account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Dict[str, Any]:
    mask_sensitive = bool(mcp_cfg.get("mask_sensitive", False))

    if tool_name == "tg115_get_overview":
        raw_force = args.get("force_refresh", False)
        if not isinstance(raw_force, bool):
            raise McpToolError("invalid_params", "参数 force_refresh 必须为布尔值")
        force_refresh = raw_force
        status_data = get_status_payload(force=force_refresh)
        tg_status = tg_bot_manager.get_status()
        tasks_data = list_unified_tasks_payload("all", page=1, page_size=1)
        theme_rt = get_runtime_theme_payload()
        raw_cp = (getattr(init, "bot_config", None) or {}).get("clean_policy") or {}
        clean_policy = {
            "switch": str(raw_cp.get("switch", "on")),
            "less_than": str(raw_cp.get("less_than", "100M")),
        }
        payload: Dict[str, Any] = {
            "version": status_data.get("version"),
            "upstream_base_version": status_data.get("upstream_base_version"),
            "build_channel": status_data.get("build_channel"),
            "git_commit": status_data.get("git_commit"),
            "server_time": status_data.get("server_time"),
            "updated_at": status_data.get("updated_at"),
            "updated_text": status_data.get("updated_text"),
            "cached": status_data.get("cached"),
            "authorized": status_data.get("authorized"),
            "can_qr_auth": status_data.get("can_qr_auth"),
            "account": status_data.get("account"),
            "storage": status_data.get("storage"),
            "quota": status_data.get("quota"),
            "tg_bot": tg_status,
            "clean_policy": clean_policy,
            "default_save_path": status_data.get("default_save_path"),
            "remembered_save_path": status_data.get("remembered_save_path"),
            "auto_retry_enabled": status_data.get("auto_retry_enabled"),
            "retry_max_wait_hours": status_data.get("retry_max_wait_hours"),
            "retry_max_wait_label": status_data.get("retry_max_wait_label"),
            "notify_tg_on_web_download": status_data.get("notify_tg_on_web_download"),
            "docs_enabled": bool(status_data.get("docs_enabled", False)),
            "task_queue_summary": tasks_data.get("counts"),
            "task_queue_persisted_summary": tasks_data.get("persisted_counts"),
            "retry_queue_items": tasks_data.get("item_counts"),
            "retry_budget": tasks_data.get("retry_budget") or status_data.get("retry_budget"),
            "active_theme": {
                "active_theme": theme_rt.get("active_theme"),
                "effective_theme": theme_rt.get("effective_theme"),
                "theme_mode": theme_rt.get("theme_mode"),
                "title": (theme_rt.get("theme_meta") or {}).get("title"),
            },
            "rate_limited": bool(status_data.get("rate_limited")),
            "error_code": status_data.get("error_code"),
            "error": status_data.get("error"),
        }

    elif tool_name == "tg115_list_task_groups":
        status_arg = str(args.get("status") or "all").strip().lower()
        if status_arg not in _TASK_STATUS_FILTER_MAP:
            raise McpToolError(
                "invalid_params",
                "status 必须为 all、active、retry、done 或 dead 之一",
            )
        limit = _parse_int_arg(args, "limit", 30, min_val=1, max_val=100)
        page = _parse_int_arg(args, "page", 1, min_val=1, max_val=10000)
        raw_query = args.get("query", "")
        if raw_query is not None and not isinstance(raw_query, str):
            raise McpToolError("invalid_params", "参数 query 必须为字符串")
        query_str = (raw_query or "").strip()[:200]
        if mask_sensitive and query_str:
            # 防侧信道：脱敏模式下不拿明文 query 扫描隐私标题/路径/链接，仅保留全量聚合计数与预算
            res = list_unified_tasks_payload(
                _TASK_STATUS_FILTER_MAP[status_arg],
                limit=1,
                page=1,
                page_size=1,
                query="",
            )
            tasks_list: List[Dict[str, Any]] = []
            eff_page = 1
            eff_total_matched = 0
            eff_total_pages = 1
        else:
            res = list_unified_tasks_payload(
                _TASK_STATUS_FILTER_MAP[status_arg],
                limit=limit,
                page=page,
                page_size=limit,
                query=query_str,
            )
            tasks_list = res.get("tasks") or []
            eff_page = int(res.get("page") or page)
            eff_total_matched = int(res.get("total_matched") if res.get("total_matched") is not None else len(tasks_list))
            eff_total_pages = int(res.get("total_pages") or 1)
        counts = res.get("counts") or {}
        persisted_counts = res.get("persisted_counts") or {}
        payload = {
            "status": status_arg,
            "query": query_str,
            "limit": limit,
            "page": eff_page,
            "page_size": limit,
            "total_matched": eff_total_matched,
            "total_pages": eff_total_pages,
            "counts": {
                "all": counts.get("all", 0),
                "active": counts.get("run", 0),
                "retry": counts.get("retry", 0),
                "done": counts.get("done", 0),
                "dead": counts.get("fail", 0),
            },
            "persisted_counts": {
                "all": persisted_counts.get("all", 0),
                "active": persisted_counts.get("run", 0),
                "retry": persisted_counts.get("retry", 0),
                "done": persisted_counts.get("done", 0),
                "dead": persisted_counts.get("fail", 0),
            },
            "item_counts": res.get("item_counts") or {"failed_items": 0, "due_retry_items": 0},
            "auto_retry_enabled": res.get("auto_retry_enabled"),
            "retry_max_wait_hours": res.get("retry_max_wait_hours"),
            "retry_budget": res.get("retry_budget"),
            "tasks": tasks_list,
        }

    elif tool_name == "tg115_get_task_group":
        group_id = _require_non_empty_str(args, "group_id")
        detail = get_group_detail_payload(group_id, page=1, page_size=200, mode="all")
        if not detail:
            raise McpToolError("not_found", f"未找到任务组记录: {group_id}")
        payload = detail

    elif tool_name == "tg115_list_cloud_tasks":
        page = _parse_int_arg(args, "page", 1, min_val=1, max_val=10000)
        raw_force = args.get("force_refresh", False)
        if not isinstance(raw_force, bool):
            raise McpToolError("invalid_params", "参数 force_refresh 必须为布尔值")
        force_refresh = raw_force
        payload = get_cloud_tasks_payload(page=page, force=force_refresh)
        if payload.get("rate_limited"):
            raise RateLimitAPIError(
                message=payload.get("error"),
                code=payload.get("error_code"),
            )

    elif tool_name == "tg115_parse_links":
        raw_text = args.get("raw_text")
        if not isinstance(raw_text, str):
            raise McpToolError("invalid_params", "参数 raw_text 必须为字符串")
        payload = parse_raw_text_payload(raw_text)

    elif tool_name == "tg115_list_categories":
        uid = get_effective_user_id()
        payload = {
            "default_save_path": get_default_save_path(uid),
            "remembered_save_path": get_user_last_save_path(uid),
            "categories": get_categories_list(),
        }

    elif tool_name == "tg115_list_themes":
        payload = list_themes_payload()

    elif tool_name == "tg115_list_operation_logs":
        limit = _parse_int_arg(args, "limit", 30, min_val=1, max_val=200)
        items = list_recent_operations(limit=limit)
        payload = {"count": len(items), "items": items}

    elif tool_name == "tg115_get_recent_logs":
        lines = _parse_int_arg(args, "lines", 100, min_val=1, max_val=500)
        raw_kw = args.get("keyword")
        if raw_kw is not None and not isinstance(raw_kw, str):
            raise McpToolError("invalid_params", "参数 keyword 必须为字符串")
        payload = _read_recent_logs_sanitized(lines, raw_kw or "", mask_sensitive=mask_sensitive)

    elif tool_name == "tg115_list_cloud_files":
        raw_cid = args.get("cid", "0")
        if raw_cid is not None and not isinstance(raw_cid, (str, int)):
            raise McpToolError("invalid_params", "参数 cid 必须为字符串或整数")
        raw_path = args.get("path", "")
        if raw_path is not None and not isinstance(raw_path, str):
            raise McpToolError("invalid_params", "参数 path 必须为字符串")
        raw_only_arch = args.get("only_archives", False)
        if not isinstance(raw_only_arch, bool):
            raise McpToolError("invalid_params", "参数 only_archives 必须为布尔值")
        limit = _parse_int_arg(args, "limit", 100, min_val=1, max_val=500)
        offset = _parse_int_arg(args, "offset", 0, min_val=0, max_val=100000)
        payload = list_cloud_files_payload(
            cid=str(raw_cid if raw_cid is not None else "0"),
            path=raw_path or "",
            only_archives=raw_only_arch,
            limit=limit,
            offset=offset,
        )

    elif tool_name == "tg115_preview_cloud_archive":
        pick_code = _require_non_empty_str(args, "pick_code")
        raw_secret = args.get("secret", "")
        if raw_secret is not None and not isinstance(raw_secret, str):
            raise McpToolError("invalid_params", "参数 secret 必须为字符串")
        raw_path = args.get("path", "")
        if raw_path is not None and not isinstance(raw_path, str):
            raise McpToolError("invalid_params", "参数 path 必须为字符串")
        raw_marker = args.get("next_marker", "")
        if raw_marker is not None and not isinstance(raw_marker, str):
            raise McpToolError("invalid_params", "参数 next_marker 必须为字符串")
        page_count = _parse_int_arg(args, "page_count", 200, min_val=1, max_val=999)
        raw_skip_push = args.get("skip_push", False)
        if not isinstance(raw_skip_push, bool):
            raise McpToolError("invalid_params", "参数 skip_push 必须为布尔值")

        push_status = None
        if not raw_skip_push:
            push_status = push_cloud_extract_payload(pick_code=pick_code, secret=raw_secret or "")
            if not push_status.get("ready") and push_status.get("status") == "running":
                for _ in range(3):
                    time.sleep(0.5)
                    push_status = get_cloud_extract_push_status_payload(pick_code)
                    if push_status.get("ready") or push_status.get("status") in ("need_password", "failed"):
                        break
            if not push_status.get("ready"):
                payload = {
                    **push_status,
                    "path": raw_path or "",
                    "entries": [],
                    "total_returned": 0,
                    "has_more": False,
                }
            else:
                listing = list_cloud_archive_entries_payload(
                    pick_code=pick_code,
                    path=raw_path or "",
                    next_marker=raw_marker or "",
                    page_count=page_count,
                )
                payload = {
                    **listing,
                    "push_status": push_status,
                }
        else:
            payload = list_cloud_archive_entries_payload(
                pick_code=pick_code,
                path=raw_path or "",
                next_marker=raw_marker or "",
                page_count=page_count,
            )

    elif tool_name == "tg115_parse_file":
        safe_file_name, raw_bytes, mime_type, archive_password, save_path, folder_strategy = (
            _decode_mcp_uploaded_file_args(args)
        )
        try:
            payload = parse_uploaded_file_payload(
                safe_file_name,
                raw_bytes,
                mime_type=mime_type,
                archive_password=archive_password,
                save_path=save_path or None,
                folder_strategy=folder_strategy,
            )
        except UnicodeDecodeError:
            raise McpToolError(
                "decode_failed",
                "无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16），二进制文档或压缩包请使用 content_base64 传入",
            )

    elif tool_name == "tg115_get_cloud_extract_progress":
        raw_eid = args.get("extract_id", "")
        if raw_eid is not None and not isinstance(raw_eid, str):
            raise McpToolError("invalid_params", "参数 extract_id 必须为字符串")
        raw_refresh = args.get("refresh", False)
        if not isinstance(raw_refresh, bool):
            raise McpToolError("invalid_params", "参数 refresh 必须为布尔值")
        eid = (raw_eid or "").strip()
        if eid:
            payload = get_cloud_extract_progress_payload(eid)
        else:
            payload = get_active_cloud_extract_payload(refresh=raw_refresh)

    elif tool_name == "tg115_get_live_task":
        task_id = _require_non_empty_str(args, "task_id")
        detail = get_live_task_payload(task_id)
        if not detail:
            raise McpToolError("not_found", f"实时任务不存在或已过期: {task_id}")
        payload = detail

    elif tool_name == "tg115_submit_file_download":
        safe_file_name, raw_bytes, mime_type, archive_password, save_path, folder_strategy = (
            _decode_mcp_uploaded_file_args(args)
        )
        custom_folder_name = args.get("custom_folder_name", "")
        if custom_folder_name is not None and not isinstance(custom_folder_name, str):
            raise McpToolError("invalid_params", "参数 custom_folder_name 必须为字符串")
        notify_tg = args.get("notify_tg")
        if notify_tg is not None and not isinstance(notify_tg, bool):
            raise McpToolError("invalid_params", "参数 notify_tg 必须为布尔值")
        raw_remember = args.get("remember_path", False)
        if not isinstance(raw_remember, bool):
            raise McpToolError("invalid_params", "参数 remember_path 必须为布尔值")
        raw_dry_run = args.get("dry_run", False)
        if not isinstance(raw_dry_run, bool):
            raise McpToolError("invalid_params", "参数 dry_run 必须为布尔值")

        try:
            parsed = parse_uploaded_file_payload(
                safe_file_name,
                raw_bytes,
                mime_type=mime_type,
                archive_password=archive_password,
                save_path=save_path or None,
                custom_folder_name=(custom_folder_name or "").strip() or None,
                folder_strategy=folder_strategy,
            )
        except UnicodeDecodeError:
            raise McpToolError(
                "decode_failed",
                "无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16），二进制文档或压缩包请使用 content_base64 传入",
            )

        urls = [item["link"] for item in parsed["links"]]
        if not urls:
            arch_rep = parsed.get("archive_report") or {}
            arch_warns = arch_rep.get("warnings") or []
            if arch_warns:
                raise McpToolError("no_links_found", f"未从文件中提取到有效下载链接（{arch_warns[0]}）")
            raise McpToolError("no_links_found", "未从文件中提取到有效的磁力 / 种子 / ed2k / 迅雷下载链接")

        resolved_save_path = parsed["resolved_save_path"]
        if not resolved_save_path:
            raise McpToolError("missing_save_path", "未指定保存路径，且系统尚未配置默认下载目录")

        resolved_folder = parsed["resolved_folder_name"]
        effective_remember = bool(raw_remember and bool(save_path))

        if raw_dry_run:
            uid = get_effective_user_id()
            eff_notify = get_notify_tg_on_web_download() if notify_tg is None else bool(notify_tg)
            if eff_notify and uid <= 0:
                eff_notify = False
            payload = {
                "ok": True,
                "dry_run": True,
                "submitted": False,
                "file_name": parsed["file_name"],
                "doc_kind": parsed["doc_kind"],
                "link_count": len(urls),
                "accepted_count": len(urls),
                "save_path": resolved_save_path,
                "resolved_save_path": resolved_save_path,
                "suggested_folder_name": parsed["suggested_folder_name"],
                "custom_folder_name": resolved_folder,
                "resolved_folder_name": resolved_folder,
                "target_display_path": parsed["target_display_path"],
                "folder_strategy": parsed["folder_strategy"],
                "folder_source": parsed["folder_source"],
                "remember_path_applied": False,
                "will_remember_path": effective_remember,
                "notify_tg": eff_notify,
                "links": parsed["links"],
                "quota": parsed.get("quota"),
                "quota_warning": parsed.get("quota_warning"),
                "archive_report": parsed.get("archive_report"),
            }
        else:
            res = submit_download_payload(
                links=urls,
                save_path=resolved_save_path,
                custom_folder_name=resolved_folder,
                notify_tg=notify_tg,
                remember_path=effective_remember,
                force_subfolder=bool(resolved_folder),
                folder_strategy=parsed["folder_strategy"],
            )
            record_operation(
                "MCP",
                "文件提交下载",
                f"{parsed['file_name']}（{res['accepted_count']} 条）→ {res['target_display_path']}",
                status="ok",
            )
            payload = {
                **res,
                "dry_run": False,
                "submitted": True,
                "file_name": parsed["file_name"],
                "doc_kind": parsed["doc_kind"],
                "link_count": len(urls),
                "resolved_save_path": res["save_path"],
                "suggested_folder_name": parsed["suggested_folder_name"],
                "resolved_folder_name": resolved_folder,
                "folder_strategy": parsed["folder_strategy"],
                "folder_source": parsed["folder_source"],
                "remember_path_applied": effective_remember,
                "archive_report": parsed.get("archive_report"),
            }

    elif tool_name == "tg115_submit_download":
        raw_text = args.get("raw_text")
        links = args.get("links")
        if raw_text is not None and not isinstance(raw_text, str):
            raise McpToolError("invalid_params", "参数 raw_text 必须为字符串")
        if links is not None:
            if not isinstance(links, list) or not all(isinstance(x, str) for x in links):
                raise McpToolError("invalid_params", "参数 links 必须为字符串数组")
        save_path = args.get("save_path")
        if save_path is not None and not isinstance(save_path, str):
            raise McpToolError("invalid_params", "参数 save_path 必须为字符串")
        custom_folder_name = args.get("custom_folder_name")
        if custom_folder_name is not None and not isinstance(custom_folder_name, str):
            raise McpToolError("invalid_params", "参数 custom_folder_name 必须为字符串")
        notify_tg = args.get("notify_tg")
        if notify_tg is not None and not isinstance(notify_tg, bool):
            raise McpToolError("invalid_params", "参数 notify_tg 必须为布尔值")
        raw_remember = args.get("remember_path", True)
        if not isinstance(raw_remember, bool):
            raise McpToolError("invalid_params", "参数 remember_path 必须为布尔值")
        remember_path = raw_remember

        res = submit_download_payload(
            links=links,
            raw_text=raw_text,
            save_path=save_path,
            custom_folder_name=custom_folder_name,
            notify_tg=notify_tg,
            remember_path=remember_path,
        )
        record_operation(
            "MCP",
            "提交离线下载",
            f"添加 {res['accepted_count']} 条链接 → {res['target_display_path']}",
            status="ok",
        )
        payload = res

    elif tool_name == "tg115_retry_task_group":
        group_id = _require_non_empty_str(args, "group_id")
        res = retry_group_payload(group_id)
        record_operation(
            "MCP",
            "手动重试任务组",
            f"任务组 {group_id}：{res.get('message') or ('成功' if res.get('ok') else '失败')}",
            status="ok" if res.get("ok") else "warn",
        )
        payload = res

    elif tool_name == "tg115_delete_task_group":
        group_id = _require_non_empty_str(args, "group_id")
        res = delete_group_payload(group_id)
        record_operation("MCP", "删除任务记录", f"删除任务组 {group_id}", status="ok")
        payload = res

    elif tool_name == "tg115_clear_cloud_tasks":
        flag = args.get("flag")
        if isinstance(flag, bool) or not isinstance(flag, int) or flag not in (0, 1, 2):
            raise McpToolError(
                "invalid_flag",
                "flag 仅允许 0(已完成记录)、1(全部记录) 或 2(失败任务)；严禁传入 4/5 等删除网盘源文件的危险标记",
            )
        res = clear_cloud_tasks_payload(flag, account_snapshot=pre_account_snapshot)
        label = {
            0: "已完成任务记录（不删源文件）",
            1: "全部任务记录（不删源文件）",
            2: "失败任务",
        }[flag]
        record_operation(
            "MCP",
            "清空115云端任务",
            f"清空云端{label}",
            status="ok" if res.get("ok") else "error",
        )
        payload = res

    elif tool_name == "tg115_delete_cloud_task":
        info_hash = _require_non_empty_str(args, "info_hash")
        raw_del_src = args.get("delete_source", False)
        if not isinstance(raw_del_src, bool):
            raise McpToolError("invalid_params", "参数 delete_source 必须为布尔值（true 或 false）")
        del_src = raw_del_src
        if del_src and not bool(mcp_cfg.get("allow_destructive", False)):
            record_operation(
                "MCP",
                "拒绝删除云端源文件",
                f"任务 {info_hash[:12]}... 请求 delete_source=true，但 mcp.allow_destructive 未开启",
                status="warn",
            )
            raise McpToolError(
                "destructive_disabled",
                "当前未开启破坏性操作权限（mcp.allow_destructive=false），已拒绝同时删除 115 网盘源文件；"
                "如需放行请在 Web 设置页显式开启 allow_destructive",
            )
        res = delete_cloud_task_payload(info_hash, del_src, account_snapshot=pre_account_snapshot)
        mode_text = "含源文件" if del_src else "仅删记录"
        record_operation(
            "MCP",
            "删除115云端任务",
            f"{info_hash[:12]}...（{mode_text}）",
            status="ok" if res.get("ok") else "error",
        )
        payload = res

    elif tool_name == "tg115_activate_theme":
        theme_id = _require_non_empty_str(args, "theme_id")
        res = activate_theme_payload(theme_id)
        title = (res.get("theme_meta") or {}).get("title") or theme_id
        record_operation(
            "MCP",
            "切换Web皮肤",
            f"切换至皮肤「{title}」({res['active_theme']})",
            status="ok",
        )
        payload = res

    elif tool_name == "tg115_extract_cloud_archive":
        pick_code = _require_non_empty_str(args, "pick_code")
        to_pid = args.get("to_pid", "")
        to_path = args.get("to_path", "")
        if to_pid is not None and not isinstance(to_pid, (str, int)):
            raise McpToolError("invalid_params", "参数 to_pid 必须为字符串或整数")
        if to_path is not None and not isinstance(to_path, str):
            raise McpToolError("invalid_params", "参数 to_path 必须为字符串")
        files = args.get("files")
        if files is not None and (not isinstance(files, list) or not all(isinstance(x, str) for x in files)):
            raise McpToolError("invalid_params", "参数 files 必须为字符串数组")
        dirs = args.get("dirs")
        if dirs is not None and (not isinstance(dirs, list) or not all(isinstance(x, str) for x in dirs)):
            raise McpToolError("invalid_params", "参数 dirs 必须为字符串数组")
        dirname = args.get("dirname", "")
        if dirname is not None and not isinstance(dirname, str):
            raise McpToolError("invalid_params", "参数 dirname 必须为字符串")
        archive_name = args.get("archive_name", "")
        if archive_name is not None and not isinstance(archive_name, str):
            raise McpToolError("invalid_params", "参数 archive_name 必须为字符串")
        extract_all = args.get("extract_all", None)
        if extract_all is not None and not isinstance(extract_all, bool):
            raise McpToolError("invalid_params", "参数 extract_all 必须为布尔值")

        payload = start_cloud_extract_payload(
            pick_code=pick_code,
            to_pid=str(to_pid or ""),
            to_path=to_path or "",
            files=files,
            dirs=dirs,
            dirname=dirname or "",
            archive_name=archive_name or "",
            extract_all=extract_all,
            source="MCP",
        )

    elif tool_name == "tg115_mv_cloud_file":
        file_ids_arg = _validate_optional_id_list(args, "file_ids")
        source_paths_arg = _validate_optional_path_list(args, "source_paths")
        raw_to_cid = args.get("to_cid", "")
        if raw_to_cid is not None and (isinstance(raw_to_cid, bool) or not isinstance(raw_to_cid, (str, int))):
            raise McpToolError("invalid_params", "参数 to_cid 必须为字符串或整数")
        raw_to_path = args.get("to_path", "")
        if raw_to_path is not None and not isinstance(raw_to_path, str):
            raise McpToolError("invalid_params", "参数 to_path 必须为字符串")
        raw_new_name = args.get("new_name", "")
        if raw_new_name is not None and not isinstance(raw_new_name, str):
            raise McpToolError("invalid_params", "参数 new_name 必须为字符串")
        raw_create_dir = args.get("create_dir", False)
        if not isinstance(raw_create_dir, bool):
            raise McpToolError("invalid_params", "参数 create_dir 必须为布尔值")
        raw_dry_run = args.get("dry_run", False)
        if not isinstance(raw_dry_run, bool):
            raise McpToolError("invalid_params", "参数 dry_run 必须为布尔值")

        res = mv_cloud_files_payload(
            file_ids=file_ids_arg,
            source_paths=source_paths_arg,
            to_cid=str(raw_to_cid) if (raw_to_cid is not None and raw_to_cid != "") else "",
            to_path=raw_to_path or "",
            new_name=raw_new_name if raw_new_name is not None else "",
            create_dir=raw_create_dir,
            dry_run=raw_dry_run,
            account_snapshot=pre_account_snapshot,
        )
        if not raw_dry_run:
            action_label = {
                "move": "移动网盘文件",
                "rename": "重命名网盘文件",
                "move_and_rename": "移动并重命名网盘文件",
            }.get(res.get("action", ""), "移动/重命名网盘文件")
            target_desc = res.get("target_path") or (f"cid={res.get('target_cid')}" if res.get("target_cid") else "")
            if res.get("new_name"):
                target_desc = f"{target_desc} -> {res['new_name']}" if target_desc else res["new_name"]
            summary = f"{res.get('count', 0)} 项 → {target_desc}" if target_desc else f"{res.get('count', 0)} 项"
            if res.get("partial"):
                op_status = "warn"
            elif res.get("ok"):
                op_status = "ok"
            else:
                op_status = "error"
            record_operation("MCP", action_label, summary, detail=res.get("error") or "", status=op_status)
        payload = res

    elif tool_name == "tg115_delete_cloud_files":
        file_ids_arg = _validate_optional_id_list(args, "file_ids")
        paths_arg = _validate_optional_path_list(args, "paths")
        raw_dry_run = args.get("dry_run", False)
        if not isinstance(raw_dry_run, bool):
            raise McpToolError("invalid_params", "参数 dry_run 必须为布尔值")

        allow_destructive = bool(mcp_cfg.get("allow_destructive", False))
        if not raw_dry_run and not allow_destructive:
            record_operation(
                "MCP",
                "拒绝删除网盘文件",
                "请求删除 115 网盘文件，但 mcp.allow_destructive 未开启",
                status="warn",
            )
            raise McpToolError(
                "destructive_disabled",
                "当前未开启破坏性操作权限（mcp.allow_destructive=false），已拒绝删除 115 网盘文件；"
                "如需放行请在 Web 设置页显式开启 allow_destructive（也可先传 dry_run=true 预演目标清单）",
            )

        res = delete_cloud_files_payload(
            file_ids=file_ids_arg,
            paths=paths_arg,
            dry_run=raw_dry_run,
            account_snapshot=pre_account_snapshot,
        )
        if raw_dry_run:
            res["allowed_to_execute"] = allow_destructive
            res["allow_destructive_required"] = True
            if not allow_destructive:
                res["warning"] = (
                    "⚠️ 当前未开启 mcp.allow_destructive，正式删除（dry_run=false）将被拦截；"
                    "如需执行请在 Web 设置页显式开启 allow_destructive"
                )
        else:
            record_operation(
                "MCP",
                "删除网盘文件",
                f"移入 115 回收站共 {res.get('count', 0)} 项",
                detail=res.get("error") or "",
                status="ok" if res.get("ok") else "error",
            )
        payload = res

    elif tool_name == "tg115_upload_cloud_file":
        safe_file_name, raw_bytes, to_cid_arg, to_path_arg, create_dir_arg, overwrite_arg, dry_run_arg = (
            _decode_mcp_cloud_upload_args(args)
        )
        allow_destructive = bool(mcp_cfg.get("allow_destructive", False))
        if overwrite_arg and not dry_run_arg and not allow_destructive:
            record_operation(
                "MCP",
                "拒绝强制覆盖上传",
                f"文件 {safe_file_name} 请求 overwrite=true，但 mcp.allow_destructive 未开启",
                status="warn",
            )
            raise McpToolError(
                "destructive_disabled",
                "当前未开启破坏性操作权限（mcp.allow_destructive=false），已拒绝 overwrite=true 强制覆盖上传；"
                "如需放行请在 Web 设置页显式开启 allow_destructive（默认 overwrite=false 无需此权限）",
            )

        res = upload_cloud_file_payload(
            file_name=safe_file_name,
            content_bytes=raw_bytes,
            to_cid=to_cid_arg,
            to_path=to_path_arg,
            create_dir=create_dir_arg,
            overwrite=overwrite_arg,
            dry_run=dry_run_arg,
            account_snapshot=pre_account_snapshot,
        )
        if dry_run_arg and overwrite_arg:
            res["allowed_to_execute"] = allow_destructive
            res["allow_destructive_required"] = True
            if not allow_destructive:
                res["warning"] = (
                    "⚠️ 危险操作：当前未开启 mcp.allow_destructive，正式覆盖上传（overwrite=true, dry_run=false）将被拦截；"
                    "请在确认后果后于 Web 设置页开启 allow_destructive"
                )
        if not dry_run_arg:
            action_label = "强制覆盖上传网盘文件" if overwrite_arg else "上传网盘文件"
            dst_desc = res.get("target_path") or (f"cid={res.get('target_cid')}" if res.get("target_cid") else "")
            mode_note = "秒传" if res.get("instant_upload") else "直传"
            summary = f"{safe_file_name}（{res.get('size_bytes', 0)}B，{mode_note}）→ {dst_desc}"
            if res.get("partial"):
                op_status = "warn"
            elif res.get("ok"):
                op_status = "ok"
            else:
                op_status = "error"
            record_operation("MCP", action_label, summary, detail=res.get("error") or "", status=op_status)
        payload = res

    else:
        raise McpToolError("unknown_tool", f"未知 MCP 工具: {tool_name}")

    return _mask_tool_payload(tool_name, payload) if mask_sensitive else payload


# ── JSON-RPC 2.0 Helpers & Request Handling ──────────────────────────────────

def _jsonrpc_success(msg_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _extract_mcp_bearer_or_key(request: Request) -> str:
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    api_key_header = (request.headers.get("X-API-Key") or "").strip()
    if api_key_header:
        return api_key_header
    return ""


_VALID_FORWARDED_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*|\[[0-9a-fA-F:]+\])(?::\d{1,5})?$"
)


def _is_valid_forwarded_host(raw_host: str) -> bool:
    if not raw_host or len(raw_host) > 255 or not _VALID_FORWARDED_HOST_RE.fullmatch(raw_host):
        return False
    try:
        parsed = urllib.parse.urlsplit(f"https://{raw_host}")
        if not parsed.hostname:
            return False
        port = parsed.port
        if port is not None and not (1 <= port <= 65535):
            return False
    except ValueError:
        return False
    return True


def _resolve_request_origin(request: Request) -> str:
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if fwd_proto in ("http", "https") and _is_valid_forwarded_host(fwd_host):
        return f"{fwd_proto}://{fwd_host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _json_response(
    payload: Any,
    *,
    status_code: int = 200,
    protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    cors_headers: Optional[Dict[str, str]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Response:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "MCP-Protocol-Version": protocol_version,
    }
    if cors_headers:
        headers.update(cors_headers)
    if extra_headers:
        headers.update(extra_headers)
    return Response(
        content=json.dumps(payload, ensure_ascii=False),
        status_code=status_code,
        headers=headers,
    )


async def _handle_single_rpc_message(
    msg: Any,
    *,
    request: Request,
    mcp_cfg: Dict[str, Any],
    initial_account_snapshot: Optional[Tuple[Any, str, int, str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Process one JSON-RPC 2.0 message. Returns `(response_dict_or_None, negotiated_protocol_version)`."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        return _jsonrpc_error(msg_id, -32600, "Invalid JSON-RPC 2.0 request"), None

    method = msg["method"]
    is_notification = ("id" not in msg) or method.startswith("notifications/")
    if is_notification:
        return None, None

    msg_id = msg.get("id")
    params = msg.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return _jsonrpc_error(msg_id, -32602, "JSON-RPC params must be an object"), None

    if method == "initialize":
        requested = str(params.get("protocolVersion") or "").strip()
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        mask_sensitive = bool(mcp_cfg.get("mask_sensitive", False))
        icon_src = "/mcp/icon.svg" if mask_sensitive else f"{_resolve_request_origin(request)}/mcp/icon.svg"
        mode = mcp_cfg["mode"]
        result = {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": "telegram-115bot-mcp",
                "title": "Telegram-115Bot MCP",
                "version": BOT_VERSION,
                "icons": [
                    {
                        "src": icon_src,
                        "mimeType": "image/svg+xml",
                        "sizes": ["any"],
                    }
                ],
            },
            "instructions": (
                f"Connected to Telegram-115Bot MCP ({mode} mode). "
                "Start with tg115_get_overview, tg115_list_task_groups, or tg115_list_cloud_tasks. "
                "Use tg115_parse_links / tg115_parse_file to dry-run links or uploaded files/archives "
                "before calling tg115_submit_download / tg115_submit_file_download. "
                "Use tg115_get_live_task and tg115_get_cloud_extract_progress to track live download and cloud extract progress. "
                "Use tg115_mv_cloud_file, tg115_delete_cloud_files, and tg115_upload_cloud_file for official OpenAPI cloud file management (dry_run supported). "
                "Cloud task clearing only permits safe record-only flags (0/1/2); "
                "deleting cloud source files, deleting cloud files, or uploading with overwrite=true requires mcp.allow_destructive=true."
            ),
        }
        return _jsonrpc_success(msg_id, result), negotiated

    if method == "ping":
        return _jsonrpc_success(msg_id, {}), None

    if method == "tools/list":
        is_full = mcp_cfg["mode"] == "full"
        visible = [
            {
                "name": t["name"],
                "title": t["title"],
                "description": t["description"],
                "annotations": dict(t["annotations"]),
                "inputSchema": t["inputSchema"],
            }
            for t in MCP_TOOLS
            if is_full or t["annotations"]["readOnlyHint"]
        ]
        return _jsonrpc_success(msg_id, {"tools": visible}), None

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        tool_def = _MCP_TOOLS_BY_NAME.get(tool_name)
        if not tool_def:
            return _jsonrpc_error(msg_id, -32602, f"Unknown tool: {tool_name}"), None

        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        elif not isinstance(tool_args, dict):
            return _jsonrpc_error(msg_id, -32602, "Tool arguments must be a JSON object"), None

        if (not tool_def["annotations"]["readOnlyHint"]) and mcp_cfg["mode"] != "full":
            err_payload = {
                "error": "read_only_mode",
                "message": f"当前 MCP 处于只读模式（read_only），禁止调用写操作工具「{tool_name}」",
            }
            return _jsonrpc_success(
                msg_id,
                {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            ), None

        try:
            # R10 R7-P0-01: Prefer immutable 115 account snapshot captured synchronously at HTTP
            # request arrival (BEFORE `verify_mcp_token` / threadpool queueing!); never re-capture
            # a newly authorized Account B!
            if tool_name in _PRE_SNAPSHOT_CLOUD_TOOLS:
                pre_snap = (
                    initial_account_snapshot
                    if initial_account_snapshot is not None
                    else getattr(request.state, "initial_115_account_snapshot", None)
                )
                if pre_snap is None:
                    pre_snap = _capture_active_115_account_snapshot()
            else:
                pre_snap = None
            output = await asyncio.to_thread(
                _execute_tool_sync,
                tool_name,
                tool_args,
                mcp_cfg,
                pre_snap,
            )
            return _jsonrpc_success(
                msg_id,
                {
                    "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False, indent=2)}],
                    "structuredContent": output,
                    "isError": False,
                },
            ), None
        except RateLimitAPIError as e:
            err_payload = {"error": "rate_limited", "code": e.code, "message": str(e)}
        except CloudExtractError as e:
            err_payload = {"error": e.code, "message": e.message}
        except McpToolError as e:
            err_payload = {"error": e.code, "message": e.message}
        except (ThemeNotFoundError, ThemeProtectionError) as e:
            err_payload = {"error": "theme_error", "message": str(e)}
        except ValueError as e:
            err_payload = {"error": "invalid_params", "message": str(e)}
        except RuntimeError as e:
            err_payload = {"error": "service_unavailable", "message": str(e)}
        except Exception as e:
            raw_err = redact_log_secrets(str(e))
            for secret_arg in ("archive_password", "secret"):
                sv = tool_args.get(secret_arg)
                if isinstance(sv, str) and sv and sv in raw_err:
                    raw_err = raw_err.replace(sv, "[REDACTED]")
            if init.logger:
                init.logger.error(f"MCP 工具执行异常 ({tool_name}): {raw_err}")
            err_payload = {"error": "execution_failed", "message": "工具执行发生内部错误，请查看服务端日志"}

        sanitizer = redact_log_privacy if bool(mcp_cfg.get("mask_sensitive", False)) else redact_log_secrets
        if isinstance(err_payload.get("message"), str):
            msg_out = err_payload["message"]
            for secret_arg in ("archive_password", "secret"):
                sv = tool_args.get(secret_arg)
                if isinstance(sv, str) and sv and sv in msg_out:
                    msg_out = msg_out.replace(sv, "[REDACTED]")
            err_payload["message"] = sanitizer(msg_out)

        return _jsonrpc_success(
            msg_id,
            {
                "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                "structuredContent": err_payload,
                "isError": True,
            },
        ), None

    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}"), None


# ── FastAPI HTTP Endpoints (`/mcp` & `/mcp/icon.svg`) ────────────────────────

@mcp_router.api_route("/mcp/icon.svg", methods=["GET", "HEAD", "OPTIONS"], include_in_schema=False)
async def mcp_icon_endpoint(request: Request):
    method = request.method.upper()
    cors_headers = _build_mcp_cors_headers(request)
    if method == "OPTIONS":
        return Response(status_code=204, headers=cors_headers)
    headers = {
        "Content-Type": "image/svg+xml; charset=utf-8",
        "Cache-Control": "public, max-age=86400",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
        "X-Content-Type-Options": "nosniff",
        **cors_headers,
    }
    if method == "HEAD":
        return Response(content=b"", status_code=200, headers=headers)
    return Response(content=MCP_SERVER_ICON_SVG, status_code=200, headers=headers)


@mcp_router.get("/mcp", include_in_schema=False)
async def mcp_get_not_allowed(request: Request):
    return _json_response(
        _jsonrpc_error(None, -32000, "Stateless MCP endpoint: use POST for JSON-RPC messages"),
        status_code=405,
        cors_headers=_build_mcp_cors_headers(request),
        extra_headers={"Allow": "POST, OPTIONS, DELETE"},
    )


@mcp_router.delete("/mcp", include_in_schema=False)
async def mcp_delete_session(request: Request):
    return Response(status_code=204, headers=_build_mcp_cors_headers(request))


@mcp_router.options("/mcp", include_in_schema=False)
async def mcp_options_cors(request: Request):
    return Response(status_code=204, headers=_build_mcp_cors_headers(request))


@mcp_router.post("/mcp", include_in_schema=False)
async def mcp_post_rpc(request: Request):
    # R10 R7-P0-01: Capture immutable 115 account snapshot synchronously BEFORE `verify_mcp_token`
    # `asyncio.to_thread()` queueing (preferring outermost ASGI middleware snapshot if present)!
    req_account_snapshot = getattr(request.state, "initial_115_account_snapshot", None)
    if req_account_snapshot is None:
        req_account_snapshot = _capture_active_115_account_snapshot()

    req_proto = (request.headers.get("MCP-Protocol-Version") or "").strip()
    protocol_version = req_proto if req_proto in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    cors_headers = _build_mcp_cors_headers(request)

    if not is_system_initialized():
        return _json_response(
            _jsonrpc_error(None, -32000, "System is not initialized"),
            status_code=503,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
        )

    mcp_cfg = get_mcp_config()
    if not mcp_cfg.get("enabled", True):
        return _json_response(
            _jsonrpc_error(None, -32000, "MCP service is disabled"),
            status_code=503,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
        )

    client_ip = extract_client_ip(request)
    retry_after = check_mcp_auth_rate_limit(client_ip)
    if retry_after is not None:
        return _json_response(
            _jsonrpc_error(None, -32001, f"Too many authentication failures; retry after {retry_after}s"),
            status_code=429,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
            extra_headers={"Retry-After": str(retry_after)},
        )

    provided_token = _extract_mcp_bearer_or_key(request)
    auth_ok, auth_err = await asyncio.to_thread(verify_mcp_token, provided_token, mcp_cfg)
    if not auth_ok:
        locked_for = record_mcp_auth_failure(client_ip)
        if locked_for is not None:
            try:
                record_operation(
                    "MCP",
                    "MCP 鉴权防爆破锁定",
                    f"客户端 {client_ip} 连续 MCP 鉴权失败，已临时锁定 {locked_for} 秒",
                    status="warn",
                )
            except Exception:
                pass
        return _json_response(
            _jsonrpc_error(None, -32001, auth_err or "Unauthorized: invalid or missing MCP token"),
            status_code=401,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
            extra_headers={"WWW-Authenticate": 'Bearer realm="Telegram-115Bot MCP"'},
        )

    clear_mcp_auth_failures(client_ip)

    # Enforce strict 16 MB body size cap before full buffering (supports 10 MB binary file Base64 + JSON overhead)
    content_length_raw = request.headers.get("Content-Length")
    if content_length_raw is not None:
        try:
            if int(content_length_raw) > MAX_MCP_BODY_BYTES:
                return _json_response(
                    _jsonrpc_error(None, -32700, "Payload too large (max 16MB)"),
                    status_code=413,
                    protocol_version=protocol_version,
                    cors_headers=cors_headers,
                )
        except ValueError:
            pass

    body_buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        body_buf.extend(chunk)
        if len(body_buf) > MAX_MCP_BODY_BYTES:
            return _json_response(
                _jsonrpc_error(None, -32700, "Payload too large (max 16MB)"),
                status_code=413,
                protocol_version=protocol_version,
                cors_headers=cors_headers,
            )

    if not body_buf:
        return _json_response(
            _jsonrpc_error(None, -32700, "Empty JSON-RPC body"),
            status_code=400,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
        )

    try:
        payload = json.loads(body_buf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_response(
            _jsonrpc_error(None, -32700, "Parse error"),
            status_code=400,
            protocol_version=protocol_version,
            cors_headers=cors_headers,
        )

    if isinstance(payload, list):
        if len(payload) == 0:
            return _json_response(
                _jsonrpc_error(None, -32600, "Empty batch"),
                status_code=400,
                protocol_version=protocol_version,
                cors_headers=cors_headers,
            )
        if len(payload) > MAX_MCP_BATCH_SIZE:
            return _json_response(
                _jsonrpc_error(None, -32600, f"Batch size exceeds maximum limit ({MAX_MCP_BATCH_SIZE})"),
                status_code=400,
                protocol_version=protocol_version,
                cors_headers=cors_headers,
            )
        responses: List[Dict[str, Any]] = []
        negotiated_ver = protocol_version
        for item in payload:
            resp_obj, item_ver = await _handle_single_rpc_message(
                item,
                request=request,
                mcp_cfg=mcp_cfg,
                initial_account_snapshot=req_account_snapshot,
            )
            if item_ver:
                negotiated_ver = item_ver
            if resp_obj is not None:
                responses.append(resp_obj)
        if not responses:
            return Response(
                status_code=202,
                headers={"MCP-Protocol-Version": negotiated_ver, **cors_headers},
            )
        return _json_response(
            responses,
            status_code=200,
            protocol_version=negotiated_ver,
            cors_headers=cors_headers,
        )

    resp_obj, negotiated_ver = await _handle_single_rpc_message(
        payload,
        request=request,
        mcp_cfg=mcp_cfg,
        initial_account_snapshot=req_account_snapshot,
    )
    effective_ver = negotiated_ver or protocol_version
    if resp_obj is None:
        return Response(
            status_code=202,
            headers={"MCP-Protocol-Version": effective_ver, **cors_headers},
        )
    return _json_response(
        resp_obj,
        status_code=200,
        protocol_version=effective_ver,
        cors_headers=cors_headers,
    )
