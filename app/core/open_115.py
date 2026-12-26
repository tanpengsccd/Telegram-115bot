# -*- coding: utf-8 -*-
"""115 OpenAPI unified facade assembling auth, files, offline, and clean submodules."""

import os
import sys
import time

current_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.append(parent_dir)
if current_dir not in sys.path:
    sys.path.append(current_dir)

import requests  # noqa: F401 - kept for backward-compatible monkeypatching (patch("app.core.open_115.requests.*"))

import init
from app.utils.alioss import upload_file_to_oss  # noqa: F401 - facade patch hook
from app.utils.message_queue import add_task_to_queue  # noqa: F401 - facade patch hook

from app.core.open_115_auth import (
    DEFAULT_HTTP_TIMEOUT,
    NonRetryableAPIError,
    OpenAPI115AuthMixin,
    RATE_LIMIT_COOLDOWN_SECONDS,
    RATE_LIMIT_ERROR_CODES,
    RATE_LIMIT_MESSAGE_HINTS,
    RateLimitAPIError,
    _ORIG_REQUESTS_GET,
    _ORIG_REQUESTS_POST,
    _check_rate_limit_cooldown,
    _is_rate_limit_response,
    _parse_api_code,
    _raise_if_rate_limited,
    _trigger_rate_limit_cooldown,
    handle_token_expiry,
    is_rate_limit_response,
    reset_rate_limit_cooldown,
)
from app.core.open_115_clean import OpenAPI115CleanMixin
from app.core.open_115_files import (
    OpenAPI115FilesMixin,
    calculate_sha1,
    file_sha1,
    file_sha1_by_range,
    get_parent_paths,
    sha1_digest,
)
from app.core.open_115_offline import (
    CLEAR_TASK_ALL,
    CLEAR_TASK_ALL_WITH_SOURCE,
    CLEAR_TASK_COMPLETED,
    CLEAR_TASK_COMPLETED_WITH_SOURCE,
    CLEAR_TASK_DESTRUCTIVE_FLAGS,
    CLEAR_TASK_FAILED,
    CLEAR_TASK_RUNNING,
    CLEAR_TASK_SAFE_FLAGS,
    CLEAR_TASK_VALID_FLAGS,
    OpenAPI115OfflineMixin,
    _ED2K_RAW_RE,
    _ED2K_UNQUOTED_RE,
    _MAGNET_BTIH_RE,
    _canonical_offline_key,
    build_offline_task_index,
    canonical_offline_key,
    lookup_offline_task,
)


class OpenAPI_115(
    OpenAPI115AuthMixin,
    OpenAPI115FilesMixin,
    OpenAPI115OfflineMixin,
    OpenAPI115CleanMixin,
):
    """115 开放平台客户端（由 auth / files / offline / clean 四个职责 Mixin 组合而成）。"""

    CLEAR_TASK_COMPLETED = CLEAR_TASK_COMPLETED
    CLEAR_TASK_ALL = CLEAR_TASK_ALL
    CLEAR_TASK_FAILED = CLEAR_TASK_FAILED
    CLEAR_TASK_RUNNING = CLEAR_TASK_RUNNING
    CLEAR_TASK_COMPLETED_WITH_SOURCE = CLEAR_TASK_COMPLETED_WITH_SOURCE
    CLEAR_TASK_ALL_WITH_SOURCE = CLEAR_TASK_ALL_WITH_SOURCE

    def __init__(self):
        self._init_runtime_state()
        self.get_token()  # 仅从本地文件或配置加载已有 Token，绝不阻塞触发 auth_pkce


__all__ = [
    "OpenAPI_115",
    "OpenAPI115AuthMixin",
    "OpenAPI115FilesMixin",
    "OpenAPI115OfflineMixin",
    "OpenAPI115CleanMixin",
    "NonRetryableAPIError",
    "RateLimitAPIError",
    "DEFAULT_HTTP_TIMEOUT",
    "RATE_LIMIT_COOLDOWN_SECONDS",
    "RATE_LIMIT_ERROR_CODES",
    "RATE_LIMIT_MESSAGE_HINTS",
    "CLEAR_TASK_COMPLETED",
    "CLEAR_TASK_ALL",
    "CLEAR_TASK_FAILED",
    "CLEAR_TASK_RUNNING",
    "CLEAR_TASK_COMPLETED_WITH_SOURCE",
    "CLEAR_TASK_ALL_WITH_SOURCE",
    "CLEAR_TASK_SAFE_FLAGS",
    "CLEAR_TASK_DESTRUCTIVE_FLAGS",
    "CLEAR_TASK_VALID_FLAGS",
    "is_rate_limit_response",
    "reset_rate_limit_cooldown",
    "handle_token_expiry",
    "canonical_offline_key",
    "build_offline_task_index",
    "lookup_offline_task",
    "file_sha1",
    "sha1_digest",
    "calculate_sha1",
    "file_sha1_by_range",
    "get_parent_paths",
]


if __name__ == "__main__":
    init.init_log()
    init.load_yaml_config()
    app = OpenAPI_115()
    app.offline_download_specify_path("magnet:?xt=urn:btih:56D89F7BD61BE24E2E1374E5E3AFF9E256BA3D7", "/test")
