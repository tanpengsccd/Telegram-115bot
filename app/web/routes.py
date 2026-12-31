# -*- coding: utf-8 -*-
"""REST API v1 routes & Server-Sent Events (SSE) streams."""

import asyncio
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from app.utils.operation_log import clear_operation_logs, list_recent_operations, record_operation
from app.utils.task_tracker import get_tracker_version
from app.web.auth import (
    SESSION_COOKIE_NAME,
    _verify_credentials,
    authenticate_user,
    check_auth_rate_limit,
    clear_auth_failures,
    clear_session_cookie,
    extract_client_ip,
    get_web_username,
    is_https_request,
    record_auth_failure,
    require_auth,
    require_auth_sse,
    rotate_api_key,
    rotate_session_secret,
    set_session_cookie,
    update_web_password,
)
from app.web.qr_auth import (
    QrRateLimitError,
    cancel_qr_session,
    cancel_reserved_web_oauth_session,
    get_qr_session_status,
    reserve_web_oauth_session,
    start_qr_session,
)
from app.core.config_store import is_system_initialized
from app.core.open_115 import RateLimitAPIError
from app.core.tg_bot_manager import tg_bot_manager
from app.web.themes import (
    FALLBACK_THEME_ID,
    MAX_ZIP_UPLOAD_BYTES,
    THEME_OVERRIDE_COOKIE_NAME,
    ThemeNotFoundError,
    ThemeProtectionError,
    activate_theme_payload,
    delete_theme_payload,
    get_runtime_theme_payload,
    get_theme_preview_file,
    get_theme_store_payload,
    install_theme_from_github_url,
    install_theme_from_zip_bytes,
    list_themes_payload,
    resolve_theme_dir,
    safe_join_under,
    update_theme_options_payload,
    update_theme_store_url_payload,
    validate_theme_id,
)
from app.web.mcp import (
    get_mcp_settings_payload,
    redact_log_secrets,
    rotate_mcp_token_payload,
    update_mcp_settings_payload,
)
from app.web.services import (
    ConfigValidationError,
    ExtractSelectionRequiredError,
    batch_delete_cloud_tasks_payload,
    batch_delete_groups_payload,
    batch_retry_groups_payload,
    cancel_cloud_extract_qr_payload,
    clear_cloud_tasks_payload,
    clear_groups_payload,
    complete_initial_setup_payload,
    delete_cloud_task_payload,
    delete_group_payload,
    export_config_yaml_payload,
    get_active_cloud_extract_payload,
    get_build_meta_safe,
    get_cloud_extract_config_payload,
    get_cloud_extract_progress_payload,
    get_cloud_extract_push_status_payload,
    get_cloud_extract_qr_status_payload,
    get_cloud_tasks_payload,
    get_full_config_payload,
    get_group_detail_payload,
    get_live_task_payload,
    get_log_file_path,
    get_settings_payload,
    get_setup_status_payload,
    get_status_payload,
    import_config_yaml_payload,
    iter_redacted_log_chunks,
    list_cloud_archive_entries_payload,
    list_cloud_files_payload,
    list_unified_tasks_payload,
    manage_cloud_extract_cookie_payload,
    parse_raw_text_payload,
    parse_uploaded_file_payload,
    preview_clear_groups_payload,
    push_cloud_extract_payload,
    read_log_tail,
    reload_config_payload,
    reset_default_path_payload,
    retry_group_payload,
    save_full_config_payload,
    start_cloud_extract_payload,
    start_cloud_extract_qr_payload,
    submit_download_payload,
    update_cloud_extract_config_payload,
    update_settings_payload,
)

router = APIRouter(prefix="/api/v1")

MAX_LINK_FILE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB for /files/parse & /files/submit
MAX_CONFIG_IMPORT_BYTES = 1 * 1024 * 1024      # 1 MB for /config/import

SSE_MAX_CONCURRENT_CONNECTIONS = 10
SSE_REAUTH_INTERVAL_SECONDS = 10.0
SSE_LOG_CHUNK_BYTES = 64 * 1024

_sse_active_lock = threading.Lock()
_sse_active_count = 0


def _acquire_sse_slot() -> bool:
    global _sse_active_count
    with _sse_active_lock:
        if _sse_active_count >= SSE_MAX_CONCURRENT_CONNECTIONS:
            return False
        _sse_active_count += 1
        return True


def _release_sse_slot() -> None:
    global _sse_active_count
    with _sse_active_lock:
        _sse_active_count = max(0, _sse_active_count - 1)


def get_active_sse_count() -> int:
    with _sse_active_lock:
        return _sse_active_count


def _is_request_authenticated(request: Request) -> bool:
    if not is_system_initialized():
        return False
    try:
        _verify_credentials(
            request.cookies.get(SESSION_COOKIE_NAME),
            request.headers.get("X-API-Key"),
            request.headers.get("Authorization"),
        )
        return True
    except HTTPException:
        return False


async def _read_upload_bounded(file: UploadFile, max_bytes: int, label: str) -> bytes:
    """Stream uploaded file in 64KB chunks and abort with HTTP 413 as soon as size exceeds `max_bytes`."""
    chunks = bytearray()
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            limit_mb = max(1, max_bytes // (1024 * 1024))
            raise HTTPException(
                status_code=413,
                detail=f"{label}体积超过上限（最大 {limit_mb}MB）",
            )
    return bytes(chunks)


# ── Pydantic Request Schemas ─────────────────────────────────────────────────

class LoginRequest(BaseModel):
    username: str = Field(..., description="Web 登录用户名")
    password: str = Field(..., description="Web 登录密码")


class ParseTextRequest(BaseModel):
    raw_text: str = Field(..., description="包含磁力/ed2k/迅雷/种子链接的原始文本")


class SubmitDownloadRequest(BaseModel):
    links: Optional[List[str]] = Field(default=None, description="待提交的链接列表")
    raw_text: Optional[str] = Field(default=None, description="或直接传入包含链接与标题行的原始文本")
    save_path: Optional[str] = Field(default=None, description="115 保存目录（省略时使用默认目录）")
    custom_folder_name: Optional[str] = Field(default=None, description="批量任务子目录名（可选）")
    notify_tg: Optional[bool] = Field(default=None, description="任务完成后是否同步发通知到 Telegram（省略时跟随全局设置）")
    remember_path: bool = Field(default=True, description="是否将本次目录记住为默认目录")


class ClearCloudRequest(BaseModel):
    flag: int = Field(..., description="0=已完成任务记录（不删源文件）, 1=全部任务记录（不删源文件）, 2=失败任务")


class BatchCloudDeleteRequest(BaseModel):
    info_hashes: List[str] = Field(..., min_length=1, description="要批量删除的 115 云端任务 info_hash 列表")
    delete_source: StrictBool = Field(default=False, description="是否同时删除网盘源文件")


class BatchGroupsRequest(BaseModel):
    group_ids: List[str] = Field(..., min_length=1, description="要批量操作的任务组 ID 列表")


class UpdateSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_retry_enabled: Optional[StrictBool] = None
    retry_max_wait_hours: Optional[StrictInt] = None
    retry_budget_per_round: Optional[StrictInt] = None
    retry_budget_daily: Optional[StrictInt] = None
    retry_quota_reserve: Optional[StrictInt] = None
    retry_backlog_strategy: Optional[StrictStr] = None
    notify_tg_on_web_download: Optional[StrictBool] = None
    default_save_path: Optional[StrictStr] = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)
    new_username: Optional[str] = None


class SetupQrStartRequest(BaseModel):
    app_id_115: Optional[str] = None


class SetupCompleteRequest(BaseModel):
    username: str = Field(default="admin")
    password: str = Field(..., min_length=6)
    app_id_115: str = ""
    tg_enabled: StrictBool = True
    bot_token: str = ""
    allowed_users: Optional[object] = None
    default_save_path: str = ""
    category_folder: Optional[List[Dict]] = None


class ActivateThemeRequest(BaseModel):
    theme_id: str = Field(..., description="要激活的皮肤 ID")


class PreviewThemeRequest(BaseModel):
    theme_id: str = Field(..., description="要预览的皮肤 ID")


class UpdateThemeOptionsRequest(BaseModel):
    theme_id: Optional[str] = Field(default=None, description="目标皮肤 ID（省略时默认当前生效皮肤）")
    options: Optional[Any] = Field(default=None, description="皮肤自定义选项对象（JSON 序列化不超过 64KB）")
    theme_mode: Optional[str] = Field(default=None, description="外观模式：light | dark | system")


class InstallGithubThemeRequest(BaseModel):
    url: str = Field(..., description="GitHub 仓库 URL（仅支持 https://github.com/<owner>/<repo>[/tree/<ref>]）")
    theme_id: Optional[str] = Field(default=None, description="可选自定义皮肤 ID")


class UpdateThemeStoreUrlRequest(BaseModel):
    store_url: str = Field(default="", description="远程 HTTPS 皮肤商店 JSON URL（空字符串表示清空）")


class UpdateMcpSettingsRequest(BaseModel):
    enabled: Optional[StrictBool] = Field(default=None, description="是否启用 MCP 服务端")
    mode: Optional[str] = Field(default=None, description="权限模式：read_only | full")
    allow_destructive: Optional[StrictBool] = Field(default=None, description="是否允许通过 MCP 删除云端任务时同时删除网盘源文件")
    mask_sensitive: Optional[StrictBool] = Field(default=None, description="是否对 MCP 工具输出中的个人敏感信息自动脱敏")


class RotateMcpTokenRequest(BaseModel):
    use_web_api_key: StrictBool = Field(
        default=False,
        description="已废弃参数（安全隔离要求禁止复用 Web API Key；传入 true 将返回 HTTP 422 拒绝）",
    )


class UpdateCloudExtractConfigRequest(BaseModel):
    enabled: Optional[StrictBool] = Field(default=None, description="是否启用 115 云端在线解压")
    qr_app: Optional[str] = Field(default=None, description="默认扫码客户端槽位：alipaymini | wechatmini | tv | qandroid | web")
    min_interval_seconds: Optional[int] = Field(default=None, description="最小操作冷却间隔（1-60 秒）")


class ManageCloudExtractCookieRequest(BaseModel):
    action: str = Field(default="save", description="save | test | clear")
    cookie: Optional[str] = Field(default=None, description="手动粘贴的 115 Cookie（绝不写入 config.yaml 或明文回传）")
    dry_run: StrictBool = Field(default=False, description="为 true 时仅执行在线有效性预检，不落盘覆盖现有凭据")
    verify: StrictBool = Field(default=True, description="保存前是否先在线校验 Cookie 有效性")
    auto_enable: Optional[StrictBool] = Field(default=None, description="保存成功时是否自动开启 cloud_extract.enabled")


class CloudExtractQrStartRequest(BaseModel):
    app: Optional[str] = Field(default=None, description="可选扫码槽位：alipaymini | wechatmini | tv | qandroid | web")


class CloudExtractPushRequest(BaseModel):
    pick_code: str = Field(..., description="待解析压缩包的 115 pick_code")
    secret: str = Field(default="", description="可选解压密码（不写入日志）")
    archive_name: str = Field(default="", description="可选压缩包文件名（用于分卷与格式前置拦截）")
    size: int = Field(default=0, ge=0, description="可选文件体积字节数（用于 20GB 上限前置拦截）")


class CloudExtractStartRequest(BaseModel):
    pick_code: str = Field(..., description="压缩包的 115 pick_code")
    to_pid: str = Field(default="", description="解压目标目录 file_id（与 to_path 二选一）")
    to_path: str = Field(default="", description="解压目标网盘路径（不存在时通过官方 OpenAPI 自动创建）")
    files: Optional[List[str]] = Field(default=None, description="可选指定解压的文件列表")
    dirs: Optional[List[str]] = Field(default=None, description="可选指定解压的目录列表")
    dirname: str = Field(default="", description="可选压缩包内相对子目录")
    archive_name: str = Field(default="", description="可选压缩包名称（用于任务跟踪与审计记录）")
    extract_all: StrictBool = Field(default=False, description="当未指定 files 与 dirs 时，必须显式设为 true 才允许全量解压")


# ── Public Health, Setup Wizard & Auth ───────────────────────────────────────

@router.get("/health", tags=["System"])
async def health():
    meta = get_build_meta_safe()
    return {
        "ok": True,
        "ts": int(time.time()),
        "version": meta["version"],
        "upstream_base_version": meta["upstream_base_version"],
        "build_channel": meta["build_channel"],
        "git_commit": meta["git_commit"],
    }


@router.get("/setup/status", tags=["Setup Wizard"])
async def api_setup_status():
    return await asyncio.to_thread(get_setup_status_payload)


async def _run_qr_start_with_cancel_guard(
    app_id_override: Optional[str],
    *,
    client_ip: str,
) -> Dict:
    """
    Reserve unified OAuth version, cancel event, and deadline synchronously BEFORE dispatching
    `asyncio.to_thread(start_qr_session, ...)`. On `asyncio.CancelledError` or ANY `BaseException`,
    immediately invalidates the reserved session so the worker thread cannot register/commit tokens (R5 R3-P1-02).
    """
    oauth_ver, cancel_evt, deadline = reserve_web_oauth_session()
    completed = False
    try:
        res = await asyncio.to_thread(
            start_qr_session,
            app_id_override,
            client_ip=client_ip,
            pre_reserved_oauth_version=oauth_ver,
            pre_reserved_cancel_event=cancel_evt,
            pre_reserved_deadline=deadline,
        )
        completed = True
        return res
    except BaseException:
        if not completed:
            cancel_reserved_web_oauth_session(oauth_ver, cancel_evt)
        raise


@router.post("/setup/qr/start", tags=["Setup Wizard"])
async def api_setup_qr_start(request: Request, body: SetupQrStartRequest):
    if is_system_initialized():
        raise HTTPException(status_code=409, detail="系统已完成初始化，请登录后在控制台扫码")
    try:
        return await _run_qr_start_with_cancel_guard(
            body.app_id_115,
            client_ip=extract_client_ip(request),
        )
    except RateLimitAPIError:
        raise
    except QrRateLimitError as e:
        raise HTTPException(
            status_code=429,
            detail=str(e),
            headers={"Retry-After": str(e.retry_after)},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/setup/qr/{session_id}", tags=["Setup Wizard"])
async def api_setup_qr_status(session_id: str):
    if is_system_initialized():
        raise HTTPException(status_code=409, detail="系统已完成初始化")
    data = get_qr_session_status(session_id)
    if not data:
        raise HTTPException(status_code=404, detail="扫码会话不存在或已过期")
    return data


@router.post("/setup/complete", tags=["Setup Wizard"])
async def api_setup_complete(request: Request, body: SetupCompleteRequest, response: Response):
    try:
        res = await asyncio.to_thread(
            complete_initial_setup_payload,
            username=body.username,
            password=body.password,
            app_id_115=body.app_id_115,
            tg_enabled=body.tg_enabled,
            bot_token=body.bot_token,
            allowed_users=body.allowed_users,
            default_save_path=body.default_save_path,
            category_folder=body.category_folder,
        )
        set_session_cookie(response, res["username"], request=request)
        return res
    except PermissionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/auth/login", tags=["Auth"])
async def login(request: Request, body: LoginRequest, response: Response):
    client_ip = extract_client_ip(request)
    uname = str(body.username or "").strip()
    retry_after = check_auth_rate_limit(client_ip, uname)
    if retry_after is not None:
        try:
            record_operation(
                "Web",
                "登录限流拦截",
                f"客户端 {client_ip} 登录失败过多，已临时锁定（剩余 {retry_after} 秒）",
                status="warn",
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录尝试过于频繁，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )

    authenticated = await asyncio.to_thread(authenticate_user, body.username, body.password)
    if not authenticated:
        locked_for = record_auth_failure(client_ip, uname)
        if locked_for is not None:
            try:
                record_operation(
                    "Web",
                    "登录防爆破锁定",
                    f"客户端 {client_ip} 连续登录失败触发锁定（{locked_for} 秒）",
                    status="warn",
                )
            except Exception:
                pass
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    clear_auth_failures(client_ip, uname)
    username = get_web_username()
    set_session_cookie(response, username, request=request)
    return {"ok": True, "username": username}


@router.post("/auth/logout", tags=["Auth"])
async def logout(request: Request, response: Response):
    # Rotate `web.session_secret` atomically on authenticated logout to revoke ALL sessions across devices
    if _is_request_authenticated(request):
        try:
            await asyncio.to_thread(rotate_session_secret)
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"轮换会话密钥失败，登出未能生效，请检查配置文件写权限: {e}",
            )
        try:
            record_operation("Web", "退出登录", "已轮换会话密钥并吊销全端活跃会话")
        except Exception:
            pass
    clear_session_cookie(response, request=request)
    return {"ok": True}


@router.get("/auth/me", tags=["Auth"])
async def auth_me(user: Dict = Depends(require_auth)):
    return {"authenticated": True, "username": user["username"], "auth_type": user["auth_type"]}


def _req_source(user: Dict) -> str:
    return "API" if (user or {}).get("auth_type") == "api_key" else "Web"


# ── System Status, Operations & 115 QR PKCE Auth ─────────────────────────────

@router.get("/status", tags=["System"])
async def api_status(
    force: bool = Query(default=False, description="是否绕过缓存强制向 115 刷新状态"),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(get_status_payload, force)


@router.get("/operations", tags=["System"])
async def api_list_operations(
    limit: int = Query(default=15, ge=1, le=200),
    source: Optional[str] = Query(default=None, description="可选筛选来源：Web | API | TG | MCP"),
    _: Dict = Depends(require_auth),
):
    items = await asyncio.to_thread(list_recent_operations, limit, source)
    return {"items": items, "count": len(items)}


@router.delete("/operations", tags=["System"])
async def api_clear_operations(_: Dict = Depends(require_auth)):
    removed = await asyncio.to_thread(clear_operation_logs)
    return {"ok": True, "removed": removed}


@router.post("/115/qr/start", tags=["115 QR Auth"])
async def api_qr_start(request: Request, _: Dict = Depends(require_auth)):
    try:
        return await _run_qr_start_with_cancel_guard(
            None,
            client_ip=extract_client_ip(request),
        )
    except RateLimitAPIError:
        raise
    except QrRateLimitError as e:
        raise HTTPException(
            status_code=429,
            detail=str(e),
            headers={"Retry-After": str(e.retry_after)},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/115/qr/{session_id}", tags=["115 QR Auth"])
async def api_qr_status(session_id: str, _: Dict = Depends(require_auth)):
    data = get_qr_session_status(session_id)
    if not data:
        raise HTTPException(status_code=404, detail="扫码会话不存在或已过期")
    return data


@router.post("/115/qr/{session_id}/cancel", tags=["115 QR Auth"])
async def api_qr_cancel(session_id: str, _: Dict = Depends(require_auth)):
    cancelled = cancel_qr_session(session_id)
    return {"ok": True, "cancelled": cancelled}


# ── Downloads & Multi-Format File Parsing ────────────────────────────────────

@router.post("/files/parse", tags=["Downloads & Files"])
async def api_parse_file(
    file: UploadFile = File(...),
    archive_password: Optional[str] = Form(default=""),
    save_path: Optional[str] = Form(default=None),
    folder_strategy: str = Form(default="auto"),
    _: Dict = Depends(require_auth),
):
    content = await _read_upload_bounded(file, MAX_LINK_FILE_UPLOAD_BYTES, "链接文件")
    pwd = archive_password or ""
    try:
        return await asyncio.to_thread(
            parse_uploaded_file_payload,
            file.filename or "upload.txt",
            content,
            file.content_type or "",
            archive_password=pwd,
            save_path=save_path,
            folder_strategy=folder_strategy,
        )
    except RateLimitAPIError:
        raise
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16）")
    except ValueError as e:
        msg = str(e)
        if pwd and pwd in msg:
            msg = msg.replace(pwd, "[REDACTED]")
        raise HTTPException(status_code=400, detail=msg)
    except Exception as e:
        msg = str(e)
        if pwd and pwd in msg:
            msg = msg.replace(pwd, "[REDACTED]")
        raise HTTPException(status_code=400, detail=f"解析文件失败: {msg}")


@router.post("/files/submit", tags=["Downloads & Files"])
async def api_submit_file(
    file: UploadFile = File(...),
    save_path: Optional[str] = Form(default=None),
    custom_folder_name: Optional[str] = Form(default=None),
    notify_tg: Optional[bool] = Form(default=None),
    archive_password: Optional[str] = Form(default=""),
    folder_strategy: str = Form(default="auto"),
    user: Dict = Depends(require_auth),
):
    """直接上传多格式链接文件或压缩包并解析提交到 115 离线下载（面向自动化脚本与外部 API）。"""
    content = await _read_upload_bounded(file, MAX_LINK_FILE_UPLOAD_BYTES, "链接文件")
    pwd = archive_password or ""
    try:
        parsed = await asyncio.to_thread(
            parse_uploaded_file_payload,
            file.filename or "upload.txt",
            content,
            file.content_type or "",
            archive_password=pwd,
            save_path=save_path,
            custom_folder_name=custom_folder_name,
            folder_strategy=folder_strategy,
        )
        urls = [item["link"] for item in parsed["links"]]
        if not urls:
            arch_rep = parsed.get("archive_report") or {}
            arch_warns = arch_rep.get("warnings") or []
            if arch_warns:
                raise ValueError(f"未检测到有效下载链接（{arch_warns[0]}）")
            raise ValueError("未检测到有效的磁力 / 种子 / ed2k / 迅雷下载链接")

        resolved_folder = parsed["resolved_folder_name"]
        result = await asyncio.to_thread(
            submit_download_payload,
            links=urls,
            save_path=save_path,
            custom_folder_name=resolved_folder,
            notify_tg=notify_tg,
            force_subfolder=bool(resolved_folder),
            folder_strategy=parsed["folder_strategy"],
        )
        result["doc_kind"] = parsed["doc_kind"]
        result["file_name"] = parsed["file_name"]
        result["folder_strategy"] = parsed["folder_strategy"]
        result["resolved_save_path"] = result["save_path"]
        result["resolved_folder_name"] = resolved_folder
        result["folder_source"] = parsed["folder_source"]
        result["archive_report"] = parsed["archive_report"]
        record_operation(
            _req_source(user),
            "文件提交下载",
            f"{parsed['file_name']}（{result['accepted_count']} 条）→ {result['target_display_path']}",
        )
        return result
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16）")
    except ValueError as e:
        msg = str(e)
        if pwd and pwd in msg:
            msg = msg.replace(pwd, "[REDACTED]")
        raise HTTPException(status_code=400, detail=msg)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post("/downloads/parse-text", tags=["Downloads & Files"])
async def api_parse_text(body: ParseTextRequest, _: Dict = Depends(require_auth)):
    return await asyncio.to_thread(parse_raw_text_payload, body.raw_text)


@router.post("/downloads/submit", tags=["Downloads & Files"])
async def api_submit_download(body: SubmitDownloadRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(
            submit_download_payload,
            links=body.links,
            raw_text=body.raw_text,
            save_path=body.save_path,
            custom_folder_name=body.custom_folder_name,
            notify_tg=body.notify_tg,
            remember_path=body.remember_path,
        )
        record_operation(
            _req_source(user),
            "提交离线下载",
            f"添加 {res['accepted_count']} 条链接 → {res['target_display_path']}",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


# ── Unified Task Queue & Batch Group Management ──────────────────────────────

@router.get("/tasks", tags=["Task Queue"])
async def api_list_tasks(
    filter: str = Query(default="all", description="all | run | retry | done | fail"),
    limit: int = Query(default=200, ge=1, le=500),
    page: int = Query(default=1, ge=1),
    page_size: Optional[int] = Query(default=None, ge=1, le=200),
    q: str = Query(default="", max_length=200),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(
        list_unified_tasks_payload,
        filter,
        limit,
        page=page,
        page_size=page_size,
        query=q,
    )


@router.get("/tasks/live/{task_id}", tags=["Task Queue"])
async def api_get_live_task(task_id: str, _: Dict = Depends(require_auth)):
    data = get_live_task_payload(task_id)
    if not data:
        raise HTTPException(status_code=404, detail="实时任务不存在或已过期")
    return data


@router.get("/tasks/groups/clear-preview", tags=["Task Queue"])
async def api_preview_clear_groups(
    category: str = Query(..., description="done | fail"),
    _: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(preview_clear_groups_payload, category)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/tasks/groups/{group_id}", tags=["Task Queue"])
async def api_get_group_detail(
    group_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    mode: str = Query(default="all", description="all | failed"),
    _: Dict = Depends(require_auth),
):
    data = await asyncio.to_thread(get_group_detail_payload, group_id, page, page_size, mode)
    if not data:
        raise HTTPException(status_code=404, detail="未找到该任务组记录")
    return data


@router.post("/tasks/groups/batch-retry", tags=["Task Queue"])
async def api_batch_retry_groups(body: BatchGroupsRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(batch_retry_groups_payload, body.group_ids)
        record_operation(
            _req_source(user),
            "批量重试任务组",
            f"共 {res['total']} 组：成功触发 {res['retried']}，跳过/失败 {res['failed']}",
            status="ok" if res["failed"] == 0 else "warn",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/tasks/groups/batch-delete", tags=["Task Queue"])
async def api_batch_delete_groups(body: BatchGroupsRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(batch_delete_groups_payload, body.group_ids)
        record_operation(_req_source(user), "批量删除任务记录", f"删除 {res['deleted']} 个任务组记录")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/tasks/groups/{group_id}/retry", tags=["Task Queue"])
async def api_retry_group(group_id: str, user: Dict = Depends(require_auth)):
    res = await asyncio.to_thread(retry_group_payload, group_id)
    record_operation(
        _req_source(user),
        "手动重试任务组",
        f"任务组 {group_id}：{res.get('message') or ('成功' if res.get('ok') else '失败')}",
        status="ok" if res.get("ok") else "warn",
    )
    return res


@router.delete("/tasks/groups/{group_id}", tags=["Task Queue"])
async def api_delete_group(group_id: str, user: Dict = Depends(require_auth)):
    res = await asyncio.to_thread(delete_group_payload, group_id)
    record_operation(_req_source(user), "删除任务记录", f"删除任务组 {group_id}")
    return res


@router.delete("/tasks/groups", tags=["Task Queue"])
async def api_clear_groups(
    category: str = Query(..., description="done | fail"),
    user: Dict = Depends(require_auth),
):
    try:
        res = await asyncio.to_thread(clear_groups_payload, category)
        label = "已完成" if category == "done" else "已失败"
        items_suffix = f"（含 {res['removed_items']} 条链接）" if res.get("removed_items") else ""
        record_operation(_req_source(user), "清空任务记录", f"清空 {res['removed']} 个{label}任务组{items_suffix}")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── 115 Official Cloud Offline Tasks ─────────────────────────────────────────

@router.get("/cloud/tasks", tags=["115 Cloud Tasks"])
async def api_cloud_tasks(
    page: int = Query(default=1, ge=1),
    force: bool = Query(default=False, description="是否绕过缓存强制向 115 刷新该页云端任务"),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(get_cloud_tasks_payload, page, force)


def _require_request_115_snapshot(request: Request, operation_label: str):
    """
    R10 R7-P0-01: Validate the immutable 115 account snapshot captured synchronously at HTTP
    request arrival (BEFORE sync `require_auth` threadpool queueing!). Never re-captures a newly
    authorized Account B if the request arrived while 115 credentials were empty!
    """
    from app.web.services import _is_authenticated_115_snapshot, _require_authenticated_115_snapshot

    req_snap = getattr(request.state, "initial_115_account_snapshot", None)
    if req_snap is None:
        return _require_authenticated_115_snapshot(operation_label)
    start_client, start_fp, start_ver, start_scope = req_snap
    if start_client is None:
        raise RuntimeError("115 客户端尚未初始化，请先在首页完成 115 扫码授权")
    if not _is_authenticated_115_snapshot(start_client, start_fp, start_ver):
        raise RuntimeError(
            f"115 账号尚未授权或凭据快照为空（fp/version 无效），已拒绝执行{operation_label}，请先完成 115 扫码授权"
        )
    return start_client, start_fp, start_ver, start_scope


@router.post("/cloud/tasks/batch-delete", tags=["115 Cloud Tasks"])
async def api_batch_delete_cloud_tasks(
    request: Request,
    body: BatchCloudDeleteRequest,
    user: Dict = Depends(require_auth),
):
    try:
        # R10 R7-P0-01: Use immutable account snapshot captured at request arrival (pre-auth)!
        acct_snap = _require_request_115_snapshot(request, "批量删除云端离线任务")
        res = await asyncio.to_thread(
            batch_delete_cloud_tasks_payload,
            body.info_hashes,
            body.delete_source,
            acct_snap,
        )
        mode = "含源文件" if body.delete_source else "仅删记录"
        switched_suffix = "（中途检测到账号切换已中止剩余条目）" if res.get("account_switched") else ""
        record_operation(
            _req_source(user),
            "批量删除115云端任务",
            f"共 {res['total']} 条（{mode}）：成功 {res['deleted']}，失败 {res['failed']}{switched_suffix}",
            status="ok" if (res.get("ok") and res["failed"] == 0 and not res.get("account_switched")) else "warn",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


def _parse_strict_query_bool(raw: Optional[str], field_name: str, default: bool = False) -> bool:
    """
    Strictly parse exact query boolean literals (`"true"` / `"false"` ONLY — no case folding or
    whitespace stripping!); reject `"TRUE"`, `" true "`, `"yes"`, `"1"`, `"on"` with HTTP 422.
    """
    if raw is None:
        return default
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise HTTPException(
        status_code=422,
        detail=f"参数 {field_name} 仅允许精确字面量 \"true\" 或 \"false\"，收到 {raw!r}",
    )


@router.delete("/cloud/tasks/{info_hash}", tags=["115 Cloud Tasks"])
async def api_delete_cloud_task(
    info_hash: str,
    request: Request,
    delete_source: Optional[str] = Query(default=None),
    delete_source_file: Optional[str] = Query(default=None),
    user: Dict = Depends(require_auth),
):
    ds_vals = request.query_params.getlist("delete_source")
    dsf_vals = request.query_params.getlist("delete_source_file")
    if len(ds_vals) > 1:
        raise HTTPException(status_code=422, detail="参数 delete_source 不可重复传递")
    if len(dsf_vals) > 1:
        raise HTTPException(status_code=422, detail="参数 delete_source_file 不可重复传递")

    raw_ds = ds_vals[0] if ds_vals else delete_source
    raw_dsf = dsf_vals[0] if dsf_vals else delete_source_file

    if raw_ds is not None and raw_dsf is not None:
        b1 = _parse_strict_query_bool(raw_ds, "delete_source", default=False)
        b2 = _parse_strict_query_bool(raw_dsf, "delete_source_file", default=False)
        if b1 != b2:
            raise HTTPException(status_code=422, detail="delete_source 与 delete_source_file 参数值冲突")
        eff_delete_source = b1
    elif raw_dsf is not None:
        eff_delete_source = _parse_strict_query_bool(raw_dsf, "delete_source_file", default=False)
    else:
        eff_delete_source = _parse_strict_query_bool(raw_ds, "delete_source", default=False)
    try:
        # R10 R7-P0-01: Use immutable account snapshot captured at request arrival (pre-auth)!
        acct_snap = _require_request_115_snapshot(request, "删除云端离线任务")
        res = await asyncio.to_thread(delete_cloud_task_payload, info_hash, eff_delete_source, acct_snap)
        mode = "含源文件" if eff_delete_source else "仅删记录"
        record_operation(_req_source(user), "删除115云端任务", f"{info_hash[:12]}...（{mode}）", status="ok" if res["ok"] else "error")
        return res
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post("/cloud/tasks/clear", tags=["115 Cloud Tasks"])
async def api_clear_cloud_tasks(
    request: Request,
    body: ClearCloudRequest,
    user: Dict = Depends(require_auth),
):
    if isinstance(body.flag, bool) or body.flag not in (0, 1, 2):
        raise HTTPException(
            status_code=400,
            detail="flag 必须为 0(已完成任务记录)、1(全部任务记录) 或 2(失败任务)，禁止通过清空接口删除源文件",
        )
    try:
        # R10 R7-P0-01: Use immutable account snapshot captured at request arrival (pre-auth)!
        acct_snap = _require_request_115_snapshot(request, "清空云端离线任务")
        res = await asyncio.to_thread(clear_cloud_tasks_payload, body.flag, acct_snap)
        label = {
            0: "已完成任务记录（不删源文件）",
            1: "全部任务记录（不删源文件）",
            2: "失败任务",
        }.get(body.flag, f"flag={body.flag}")
        record_operation(_req_source(user), "清空115云端任务", f"清空云端{label}", status="ok" if res["ok"] else "error")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


# ── 115 Cloud Files (OpenAPI) & Cloud Online Extract (p115client) ────────────

@router.get("/cloud/files", tags=["115 Cloud Extract"])
async def api_list_cloud_files(
    cid: str = Query(default="0", description="目标目录 file_id（0 为网盘根目录）"),
    path: str = Query(default="", description="可选按网盘绝对路径浏览（如 /影视/电影）"),
    only_archives: bool = Query(default=False, description="是否仅返回压缩包条目"),
    keep_dirs: bool = Query(default=False, description="当 only_archives=true 时是否保留子目录用于钻取导航"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            list_cloud_files_payload,
            cid=cid,
            path=path,
            only_archives=only_archives,
            keep_dirs=keep_dirs,
            limit=limit,
            offset=offset,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/cloud/extract/config", tags=["115 Cloud Extract"])
async def api_get_cloud_extract_config(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(get_cloud_extract_config_payload)


@router.put("/cloud/extract/config", tags=["115 Cloud Extract"])
async def api_update_cloud_extract_config(
    body: UpdateCloudExtractConfigRequest,
    user: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            update_cloud_extract_config_payload,
            enabled=body.enabled,
            qr_app=body.qr_app,
            min_interval_seconds=body.min_interval_seconds,
            source=_req_source(user),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/cloud/extract/cookie", tags=["115 Cloud Extract"])
async def api_manage_cloud_extract_cookie(
    body: ManageCloudExtractCookieRequest,
    user: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            manage_cloud_extract_cookie_payload,
            action=body.action,
            cookie=body.cookie,
            dry_run=body.dry_run,
            verify=body.verify,
            auto_enable=body.auto_enable,
            source=_req_source(user),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/cloud/extract/qr/start", tags=["115 Cloud Extract"])
async def api_cloud_extract_qr_start(
    request: Request,
    body: Optional[CloudExtractQrStartRequest] = Body(default=None),
    user: Dict = Depends(require_auth),
):
    try:
        app_slot = body.app if body is not None else None
        return await asyncio.to_thread(
            start_cloud_extract_qr_payload,
            app_slot,
            client_ip=extract_client_ip(request),
            source=_req_source(user),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/cloud/extract/qr/status/{session_id}", tags=["115 Cloud Extract"])
async def api_cloud_extract_qr_status(session_id: str, _: Dict = Depends(require_auth)):
    data = get_cloud_extract_qr_status_payload(session_id)
    if not data:
        raise HTTPException(status_code=404, detail="Cookie 扫码会话不存在或已过期")
    return data


@router.post("/cloud/extract/qr/cancel/{session_id}", tags=["115 Cloud Extract"])
async def api_cloud_extract_qr_cancel(session_id: str, _: Dict = Depends(require_auth)):
    return cancel_cloud_extract_qr_payload(session_id)


@router.post("/cloud/extract/push", tags=["115 Cloud Extract"])
async def api_cloud_extract_push(
    body: CloudExtractPushRequest,
    _: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            push_cloud_extract_payload,
            pick_code=body.pick_code,
            secret=body.secret,
            archive_name=body.archive_name,
            size=body.size,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/cloud/extract/push-status", tags=["115 Cloud Extract"])
async def api_cloud_extract_push_status(
    pick_code: str = Query(..., description="压缩包 pick_code"),
    _: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(get_cloud_extract_push_status_payload, pick_code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/cloud/extract/entries", tags=["115 Cloud Extract"])
async def api_cloud_extract_entries(
    pick_code: str = Query(..., description="压缩包 pick_code"),
    path: str = Query(default="", description="压缩包内相对目录路径"),
    next_marker: str = Query(default="", description="分页游标"),
    page_count: int = Query(default=200, ge=1, le=999),
    _: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            list_cloud_archive_entries_payload,
            pick_code=pick_code,
            path=path,
            next_marker=next_marker,
            page_count=page_count,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/cloud/extract/start", tags=["115 Cloud Extract"])
async def api_cloud_extract_start(
    body: CloudExtractStartRequest,
    user: Dict = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(
            start_cloud_extract_payload,
            pick_code=body.pick_code,
            to_pid=body.to_pid,
            to_path=body.to_path,
            files=body.files,
            dirs=body.dirs,
            dirname=body.dirname,
            archive_name=body.archive_name,
            extract_all=body.extract_all,
            source=_req_source(user),
        )
    except ExtractSelectionRequiredError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/cloud/extract/progress/{extract_id}", tags=["115 Cloud Extract"])
async def api_cloud_extract_progress(extract_id: str, _: Dict = Depends(require_auth)):
    try:
        return await asyncio.to_thread(get_cloud_extract_progress_payload, extract_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/cloud/extract/active", tags=["115 Cloud Extract"])
async def api_cloud_extract_active(
    refresh: bool = Query(default=False, description="存在运行中任务时是否主动刷新上游进度"),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(get_active_cloud_extract_payload, refresh=refresh)


# ── Settings & Logs ──────────────────────────────────────────────────────────

@router.get("/settings", tags=["Settings & Logs"])
async def api_get_settings(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(get_settings_payload)


@router.patch("/settings", tags=["Settings & Logs"])
async def api_update_settings(body: UpdateSettingsRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(
            update_settings_payload,
            auto_retry_enabled=body.auto_retry_enabled,
            retry_max_wait_hours=body.retry_max_wait_hours,
            retry_budget_per_round=body.retry_budget_per_round,
            retry_budget_daily=body.retry_budget_daily,
            retry_quota_reserve=body.retry_quota_reserve,
            retry_backlog_strategy=body.retry_backlog_strategy,
            notify_tg_on_web_download=body.notify_tg_on_web_download,
            default_save_path=body.default_save_path,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    parts = []
    if body.auto_retry_enabled is not None:
        parts.append(f"自动重试={'开启' if body.auto_retry_enabled else '关闭'}")
    if body.retry_max_wait_hours is not None:
        parts.append(f"重试上限={res['retry_max_wait_label']}")
    if body.retry_budget_per_round is not None:
        parts.append(f"每轮重试预算={res['retry_budget_per_round']}")
    if body.retry_budget_daily is not None:
        parts.append(f"每日重试上限={res['retry_budget_daily']}")
    if body.retry_quota_reserve is not None:
        parts.append(f"预留手动配额={res['retry_quota_reserve']}")
    if body.retry_backlog_strategy is not None:
        strat_label = (res.get("retry_budget") or {}).get("backlog_strategy_label") or res["retry_backlog_strategy"]
        parts.append(f"积压策略={strat_label}")
    if body.notify_tg_on_web_download is not None:
        parts.append(f"TG通知={'开启' if body.notify_tg_on_web_download else '关闭'}")
    if body.default_save_path is not None:
        parts.append(f"默认目录={body.default_save_path or '清空'}")
    if parts:
        record_operation(_req_source(user), "更新系统设置", "，".join(parts))
    return res


@router.post("/settings/reset-default-path", tags=["Settings & Logs"])
async def api_reset_default_path(user: Dict = Depends(require_auth)):
    res = await asyncio.to_thread(reset_default_path_payload)
    record_operation(_req_source(user), "重置默认目录", "清空已记住的默认保存目录")
    return res


@router.post("/settings/reload", tags=["Settings & Logs"])
async def api_reload_config(user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(reload_config_payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"重载配置失败，已保留原运行配置: {e}")
    record_operation(_req_source(user), "重载配置", "从磁盘热重载 config.yaml")
    return res


@router.post("/settings/password", tags=["Settings & Logs"])
async def api_change_password(
    request: Request,
    body: ChangePasswordRequest,
    response: Response,
    user: Dict = Depends(require_auth),
):
    client_ip = extract_client_ip(request)
    uname = str(user.get("username") or "").strip()
    retry_after = check_auth_rate_limit(client_ip, uname)
    if retry_after is not None:
        try:
            record_operation(
                _req_source(user),
                "改密限流拦截",
                f"客户端 {client_ip} 凭据校验失败过多，已临时锁定（剩余 {retry_after} 秒）",
                status="warn",
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"密码校验失败过于频繁，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )

    verified = await asyncio.to_thread(authenticate_user, uname, body.current_password)
    if not verified:
        locked_for = record_auth_failure(client_ip, uname)
        if locked_for is not None:
            try:
                record_operation(
                    _req_source(user),
                    "改密防爆破锁定",
                    f"客户端 {client_ip} 连续输入错误密码触发锁定（{locked_for} 秒）",
                    status="warn",
                )
            except Exception:
                pass
        raise HTTPException(status_code=400, detail="当前密码不正确")

    clear_auth_failures(client_ip, uname)
    try:
        await asyncio.to_thread(update_web_password, body.new_password, body.new_username)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"保存新密码配置失败，凭据未变更，请检查配置文件写权限: {e}",
        )
    new_user = get_web_username()
    set_session_cookie(response, new_user, request=request)
    record_operation(_req_source(user), "修改登录密码", f"更新 Web 账号「{new_user}」登录凭据")
    return {"ok": True, "username": new_user}


@router.post("/settings/api-key/rotate", tags=["Settings & Logs"])
async def api_rotate_key(user: Dict = Depends(require_auth)):
    try:
        new_key = await asyncio.to_thread(rotate_api_key)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"轮换 API Key 持久化失败，旧凭据保持不变: {e}",
        )
    record_operation(_req_source(user), "轮换 API Key", "重新生成外部 REST API 密钥")
    return {"ok": True, "api_key": new_key}


# ── Full Visual Config, TG Hot-Reload & Versioned config.yaml Import/Export ──

@router.get("/config", tags=["Configuration"])
async def api_get_full_config(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(get_full_config_payload)


@router.put("/config", tags=["Configuration"])
async def api_save_full_config(body: Dict, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(save_full_config_payload, body)
        record_operation(_req_source(user), "保存全量配置", "原子保存 config.yaml 并同步运行状态")
        return res
    except ConfigValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/tg/status", tags=["Telegram Bot"])
async def api_tg_status(_: Dict = Depends(require_auth)):
    return tg_bot_manager.get_status()


@router.post("/tg/restart", tags=["Telegram Bot"])
async def api_tg_restart(user: Dict = Depends(require_auth)):
    restart_fn = getattr(tg_bot_manager, "restart", None)
    if callable(restart_fn):
        st = await asyncio.to_thread(restart_fn)
    else:
        st = await asyncio.to_thread(tg_bot_manager.sync_with_config)
    record_operation(_req_source(user), "热重启 TG Bot", f"当前状态：{st.get('state')}")
    return st


@router.get("/config/export", tags=["Configuration"])
async def api_export_config(user: Dict = Depends(require_auth)):
    yaml_text = await asyncio.to_thread(export_config_yaml_payload)
    record_operation(_req_source(user), "导出配置", "导出版本化 config.yaml（已自动脱敏凭据）")
    return Response(
        content=yaml_text,
        media_type="application/x-yaml; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="config.yaml"'},
    )


@router.post("/config/import", tags=["Configuration"])
async def api_import_config(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    user: Dict = Depends(require_auth),
):
    raw = await _read_upload_bounded(file, MAX_CONFIG_IMPORT_BYTES, "配置文件")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="config.yaml 必须为 UTF-8 编码文本")
    try:
        res = await asyncio.to_thread(import_config_yaml_payload, text)
        set_session_cookie(response, get_web_username(), request=request)
        record_operation(_req_source(user), "导入配置", f"导入 {file.filename or 'config.yaml'} 并热生效")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/logs", tags=["Settings & Logs"])
async def api_get_logs(
    lines: int = Query(default=200, ge=10, le=2000),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(read_log_tail, lines)


@router.get("/logs/download", tags=["Settings & Logs"])
async def api_download_logs(_: Dict = Depends(require_auth)):
    log_path = get_log_file_path()
    if not os.path.exists(log_path):
        raise HTTPException(status_code=404, detail="日志文件不存在")
    return StreamingResponse(
        iter_redacted_log_chunks(log_path),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="115bot.log"'},
    )


# ── Theme Plugin Engine v1 ───────────────────────────────────────────────────

@router.get("/themes/runtime", tags=["Themes"])
async def api_themes_runtime(
    request: Request,
    theme_id: Optional[str] = Query(default=None, description="可选查询指定皮肤的运行时外观态（未登录仅允许当前激活主题与官方逃生别名）"),
):
    """公开免登录读取当前非敏感皮肤外观态（防止登录页触发 401 噪音）。"""
    authed = _is_request_authenticated(request)
    return await asyncio.to_thread(get_runtime_theme_payload, theme_id, authenticated=authed)


@router.get("/themes", tags=["Themes"])
async def api_list_themes(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(list_themes_payload)


@router.post("/themes/activate", tags=["Themes"])
async def api_activate_theme(
    request: Request,
    body: ActivateThemeRequest,
    response: Response,
    user: Dict = Depends(require_auth),
):
    try:
        res = await asyncio.to_thread(activate_theme_payload, body.theme_id)
        response.delete_cookie(
            key=THEME_OVERRIDE_COOKIE_NAME,
            path="/",
            secure=is_https_request(request),
            httponly=True,
            samesite="lax",
        )
        title = (res.get("theme_meta") or {}).get("title") or body.theme_id
        record_operation(_req_source(user), "切换Web皮肤", f"切换至皮肤「{title}」({res['active_theme']})")
        return res
    except ThemeNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/themes/preview", tags=["Themes"])
async def api_start_theme_preview(
    request: Request,
    body: PreviewThemeRequest,
    response: Response,
    _: Dict = Depends(require_auth),
):
    try:
        preview_id = validate_theme_id(body.theme_id, allow_normalize=False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    entry = await asyncio.to_thread(resolve_theme_dir, preview_id)
    if not entry:
        raise HTTPException(status_code=404, detail=f"预览皮肤不存在或缺少 index.html: {preview_id}")
    _, preview_dir = entry
    preview_index = safe_join_under(preview_dir, "index.html")
    if not preview_index or not os.path.isfile(preview_index):
        raise HTTPException(status_code=404, detail=f"预览皮肤缺少 index.html: {preview_id}")

    response.set_cookie(
        key=THEME_OVERRIDE_COOKIE_NAME,
        value=f"preview:{preview_id}",
        max_age=3600,
        httponly=True,
        secure=is_https_request(request),
        samesite="lax",
        path="/",
    )
    return {"ok": True, "theme_id": preview_id, "preview_url": "/"}


@router.delete("/themes/preview", tags=["Themes"])
async def api_clear_theme_preview(
    request: Request,
    response: Response,
    _: Dict = Depends(require_auth),
):
    response.delete_cookie(
        key=THEME_OVERRIDE_COOKIE_NAME,
        path="/",
        secure=is_https_request(request),
        httponly=True,
        samesite="lax",
    )
    return {"ok": True}


@router.patch("/themes/options", tags=["Themes"])
async def api_update_theme_options(body: UpdateThemeOptionsRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(
            update_theme_options_payload,
            theme_id=body.theme_id,
            options=body.options,
            theme_mode=body.theme_mode,
        )
        parts = []
        if body.theme_mode is not None:
            parts.append(f"外观模式={res['theme_mode']}")
        if body.options is not None:
            parts.append(f"皮肤 {res['theme_id']} 自定义选项已更新")
        if parts:
            record_operation(_req_source(user), "更新皮肤配置", "，".join(parts))
        return res
    except ThemeNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/themes/install/github", tags=["Themes"])
async def api_install_theme_github(body: InstallGithubThemeRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(
            install_theme_from_github_url,
            body.url,
            explicit_theme_id=body.theme_id,
        )
        record_operation(_req_source(user), "安装Web皮肤", f"GitHub 安装皮肤 {res['theme_id']} ({body.url})")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/themes/install/zip", tags=["Themes"])
async def api_install_theme_zip(
    file: UploadFile = File(...),
    theme_id: Optional[str] = Form(default=None),
    user: Dict = Depends(require_auth),
):
    filename = file.filename or "theme.zip"
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持上传 .zip 格式皮肤包")

    chunks = bytearray()
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_ZIP_UPLOAD_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"皮肤包体积超过上限（最大 {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)}MB）",
            )

    try:
        res = await asyncio.to_thread(
            install_theme_from_zip_bytes,
            bytes(chunks),
            filename=filename,
            explicit_theme_id=theme_id,
        )
        record_operation(_req_source(user), "安装Web皮肤", f"ZIP 安装皮肤 {res['theme_id']} ({filename})")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/themes/store", tags=["Themes"])
async def api_theme_store(
    force: bool = Query(default=False, description="是否绕过 5 分钟内存缓存强制拉取远程商店"),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(get_theme_store_payload, force)


@router.patch("/themes/store-url", tags=["Themes"])
async def api_update_theme_store_url(body: UpdateThemeStoreUrlRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(update_theme_store_url_payload, body.store_url)
        record_operation(
            _req_source(user),
            "更新皮肤商店地址",
            res["store_url"] or "已清空远程商店地址",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/themes/{theme_id}/preview", tags=["Themes"])
async def api_theme_preview(theme_id: str):
    """公开免登录读取皮肤预览图（支持 .svg/.png/.webp/.jpg）。"""
    preview = await asyncio.to_thread(get_theme_preview_file, theme_id)
    if not preview:
        raise HTTPException(status_code=404, detail="皮肤预览图不存在")
    file_path, media_type = preview
    headers = {
        "Cache-Control": "public, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return FileResponse(file_path, media_type=media_type, headers=headers)


@router.delete("/themes/{theme_id}", tags=["Themes"])
async def api_delete_theme(
    request: Request,
    theme_id: str,
    response: Response,
    user: Dict = Depends(require_auth),
):
    try:
        res = await asyncio.to_thread(delete_theme_payload, theme_id)
        response.delete_cookie(
            key=THEME_OVERRIDE_COOKIE_NAME,
            path="/",
            secure=is_https_request(request),
            httponly=True,
            samesite="lax",
        )
        fallback_target = res.get("fallback_theme") or FALLBACK_THEME_ID
        suffix = f"（已自动回退至 {fallback_target}）" if res.get("fallback_to_default") else ""
        record_operation(_req_source(user), "卸载Web皮肤", f"已卸载皮肤 {theme_id}{suffix}")
        return res
    except ThemeProtectionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ThemeNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── MCP (Model Context Protocol) Management ──────────────────────────────────

@router.get("/mcp/settings", tags=["MCP"])
async def api_get_mcp_settings(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(get_mcp_settings_payload)


@router.patch("/mcp/settings", tags=["MCP"])
async def api_update_mcp_settings(body: UpdateMcpSettingsRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(
            update_mcp_settings_payload,
            enabled=body.enabled,
            mode=body.mode,
            allow_destructive=body.allow_destructive,
            mask_sensitive=body.mask_sensitive,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    parts = []
    if body.enabled is not None:
        parts.append(f"服务={'开启' if res['enabled'] else '关闭'}")
    if body.mode is not None:
        parts.append(f"模式={res['mode']}")
    if body.allow_destructive is not None:
        parts.append(f"删源文件={'允许' if res['allow_destructive'] else '禁止'}")
    if body.mask_sensitive is not None:
        parts.append(f"隐私脱敏={'开启' if res['mask_sensitive'] else '关闭'}")
    if parts:
        record_operation(_req_source(user), "更新MCP配置", "，".join(parts))
    return res


@router.post("/mcp/token/rotate", tags=["MCP"])
async def api_rotate_mcp_token(
    body: Optional[RotateMcpTokenRequest] = Body(default=None),
    user: Dict = Depends(require_auth),
):
    use_web = bool(body.use_web_api_key) if body is not None else False
    try:
        res = await asyncio.to_thread(rotate_mcp_token_payload, use_web_api_key=use_web)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    record_operation(_req_source(user), "轮换MCP令牌", "已生成新的独立 MCP Token")
    return res


# ── Real-Time SSE Streams ────────────────────────────────────────────────────

@router.get("/events/stream", tags=["Real-Time SSE"])
async def api_events_stream(
    request: Request,
    once: bool = Query(default=False, description="仅推送首帧后关闭（用于测试）"),
    _: Dict = Depends(require_auth_sse),
):
    if not _acquire_sse_slot():
        raise HTTPException(
            status_code=429,
            detail=f"实时 SSE 连接数已达上限（最多 {SSE_MAX_CONCURRENT_CONNECTIONS} 个并发连接）",
        )

    async def _gen():
        try:
            last_ver = -1
            last_push = 0.0
            last_reauth = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                now = time.monotonic()
                if (now - last_reauth) >= SSE_REAUTH_INTERVAL_SECONDS:
                    last_reauth = now
                    if not _is_request_authenticated(request):
                        yield 'event: auth_expired\ndata: {"reason":"credentials_invalid"}\n\n'
                        break
                cur_ver = get_tracker_version()
                if cur_ver != last_ver or (now - last_push) >= 5.0:
                    snapshot = await asyncio.to_thread(
                        list_unified_tasks_payload,
                        "all",
                        200,
                        page=1,
                        page_size=50,
                    )
                    last_ver = cur_ver
                    last_push = now
                    yield f"event: tasks\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                    if once:
                        break
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.8)
        finally:
            _release_sse_slot()

    try:
        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception:
        _release_sse_slot()
        raise


@router.get("/logs/stream", tags=["Real-Time SSE"])
async def api_logs_stream(
    request: Request,
    lines: int = Query(default=100, ge=10, le=500),
    once: bool = Query(default=False, description="仅推送初始日志帧后关闭（用于测试）"),
    _: Dict = Depends(require_auth_sse),
):
    if not _acquire_sse_slot():
        raise HTTPException(
            status_code=429,
            detail=f"实时 SSE 连接数已达上限（最多 {SSE_MAX_CONCURRENT_CONNECTIONS} 个并发连接）",
        )

    async def _gen():
        try:
            initial = await asyncio.to_thread(read_log_tail, lines)
            yield f"event: log_init\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
            if once:
                return

            log_path = get_log_file_path()
            offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
            last_ping = time.monotonic()
            last_reauth = last_ping

            while True:
                if await request.is_disconnected():
                    break
                now = time.monotonic()
                if (now - last_reauth) >= SSE_REAUTH_INTERVAL_SECONDS:
                    last_reauth = now
                    if not _is_request_authenticated(request):
                        yield 'event: auth_expired\ndata: {"reason":"credentials_invalid"}\n\n'
                        break

                if os.path.exists(log_path):
                    size = os.path.getsize(log_path)
                    if size < offset:
                        offset = 0  # log rotated/truncated
                    if size > offset:
                        def _read_chunk_bounded(pos: int, max_bytes: int = SSE_LOG_CHUNK_BYTES):
                            with open(log_path, "rb") as f:
                                f.seek(pos)
                                raw = f.read(max_bytes)
                                if not raw:
                                    return [], pos
                                if len(raw) == max_bytes:
                                    last_nl = raw.rfind(b"\n")
                                    if last_nl != -1:
                                        raw = raw[: last_nl + 1]
                                new_pos = pos + len(raw)
                            text = raw.decode("utf-8", errors="replace")
                            out = [redact_log_secrets(ln) for ln in text.splitlines() if ln]
                            return out, new_pos

                        new_lines, offset = await asyncio.to_thread(_read_chunk_bounded, offset)
                        if new_lines:
                            yield f"event: log_append\ndata: {json.dumps({'lines': new_lines}, ensure_ascii=False)}\n\n"
                if now - last_ping >= 15.0:
                    last_ping = now
                    yield ": keepalive\n\n"
                await asyncio.sleep(1.0)
        finally:
            _release_sse_slot()

    try:
        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception:
        _release_sse_slot()
        raise
