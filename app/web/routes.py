# -*- coding: utf-8 -*-
"""REST API v1 routes & Server-Sent Events (SSE) streams."""

import asyncio
import json
import os
import time
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.utils.operation_log import clear_operation_logs, list_recent_operations, record_operation
from app.utils.task_tracker import get_tracker_version
from app.web.auth import (
    authenticate_user,
    clear_session_cookie,
    get_web_username,
    require_auth,
    require_auth_sse,
    rotate_api_key,
    set_session_cookie,
    update_web_password,
)
from app.web.qr_auth import cancel_qr_session, get_qr_session_status, start_qr_session
from app.core.config_store import export_config_yaml, is_system_initialized
from app.core.tg_bot_manager import tg_bot_manager
from app.web.services import (
    batch_delete_cloud_tasks_payload,
    batch_delete_groups_payload,
    batch_retry_groups_payload,
    clear_cloud_tasks_payload,
    clear_groups_payload,
    complete_initial_setup_payload,
    delete_cloud_task_payload,
    delete_group_payload,
    get_cloud_tasks_payload,
    get_full_config_payload,
    get_group_detail_payload,
    get_live_task_payload,
    get_log_file_path,
    get_settings_payload,
    get_setup_status_payload,
    get_status_payload,
    import_config_yaml_payload,
    list_unified_tasks_payload,
    parse_raw_text_payload,
    parse_uploaded_file_payload,
    read_log_tail,
    reload_config_payload,
    reset_default_path_payload,
    retry_group_payload,
    save_full_config_payload,
    submit_download_payload,
    update_settings_payload,
)

router = APIRouter(prefix="/api/v1")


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
    flag: int = Field(..., description="1=全部任务记录, 2=失败任务, 4=已完成任务")


class BatchCloudDeleteRequest(BaseModel):
    info_hashes: List[str] = Field(..., min_length=1, description="要批量删除的 115 云端任务 info_hash 列表")
    delete_source: bool = Field(default=False, description="是否同时删除网盘源文件")


class BatchGroupsRequest(BaseModel):
    group_ids: List[str] = Field(..., min_length=1, description="要批量操作的任务组 ID 列表")


class UpdateSettingsRequest(BaseModel):
    auto_retry_enabled: Optional[bool] = None
    retry_max_wait_hours: Optional[int] = None
    notify_tg_on_web_download: Optional[bool] = None
    default_save_path: Optional[str] = None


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
    tg_enabled: bool = True
    bot_token: str = ""
    allowed_users: Optional[object] = None
    default_save_path: str = ""
    category_folder: Optional[List[Dict]] = None


# ── Public Health, Setup Wizard & Auth ───────────────────────────────────────

@router.get("/health", tags=["System"])
async def health():
    return {"ok": True, "ts": int(time.time())}


@router.get("/setup/status", tags=["Setup Wizard"])
async def api_setup_status():
    return await asyncio.to_thread(get_setup_status_payload)


@router.post("/setup/qr/start", tags=["Setup Wizard"])
async def api_setup_qr_start(body: SetupQrStartRequest):
    if is_system_initialized():
        raise HTTPException(status_code=409, detail="系统已完成初始化，请登录后在控制台扫码")
    try:
        return await asyncio.to_thread(start_qr_session, body.app_id_115)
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
async def api_setup_complete(body: SetupCompleteRequest, response: Response):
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
        set_session_cookie(response, res["username"])
        return res
    except PermissionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/auth/login", tags=["Auth"])
async def login(body: LoginRequest, response: Response):
    if not authenticate_user(body.username, body.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")
    username = get_web_username()
    set_session_cookie(response, username)
    return {"ok": True, "username": username}


@router.post("/auth/logout", tags=["Auth"])
async def logout(response: Response):
    clear_session_cookie(response)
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
    source: Optional[str] = Query(default=None, description="可选筛选来源：Web | API | TG"),
    _: Dict = Depends(require_auth),
):
    items = await asyncio.to_thread(list_recent_operations, limit, source)
    return {"items": items, "count": len(items)}


@router.delete("/operations", tags=["System"])
async def api_clear_operations(_: Dict = Depends(require_auth)):
    removed = await asyncio.to_thread(clear_operation_logs)
    return {"ok": True, "removed": removed}


@router.post("/115/qr/start", tags=["115 QR Auth"])
async def api_qr_start(_: Dict = Depends(require_auth)):
    try:
        return await asyncio.to_thread(start_qr_session)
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
    _: Dict = Depends(require_auth),
):
    content = await file.read()
    try:
        return await asyncio.to_thread(
            parse_uploaded_file_payload,
            file.filename or "upload.txt",
            content,
            file.content_type or "",
        )
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="无法解析文件编码（支持 UTF-8 / GB18030 / GBK / UTF-16）")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"解析文件失败: {e}")


@router.post("/files/submit", tags=["Downloads & Files"])
async def api_submit_file(
    file: UploadFile = File(...),
    save_path: Optional[str] = Form(default=None),
    custom_folder_name: Optional[str] = Form(default=None),
    notify_tg: Optional[bool] = Form(default=None),
    user: Dict = Depends(require_auth),
):
    """直接上传多格式链接文件并解析提交到 115 离线下载（面向自动化脚本与外部 API）。"""
    content = await file.read()
    try:
        parsed = await asyncio.to_thread(
            parse_uploaded_file_payload,
            file.filename or "upload.txt",
            content,
            file.content_type or "",
        )
        urls = [item["link"] for item in parsed["links"]]
        folder = (custom_folder_name or "").strip() or (
            parsed["suggested_folder_name"] if len(urls) > 1 else ""
        )
        result = await asyncio.to_thread(
            submit_download_payload,
            links=urls,
            save_path=save_path,
            custom_folder_name=folder,
            notify_tg=notify_tg,
        )
        result["doc_kind"] = parsed["doc_kind"]
        result["file_name"] = parsed["file_name"]
        record_operation(
            _req_source(user),
            "文件提交下载",
            f"{parsed['file_name']}（{result['accepted_count']} 条）→ {result['target_display_path']}",
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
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
    limit: int = Query(default=100, ge=1, le=500),
    _: Dict = Depends(require_auth),
):
    return await asyncio.to_thread(list_unified_tasks_payload, filter, limit)


@router.get("/tasks/live/{task_id}", tags=["Task Queue"])
async def api_get_live_task(task_id: str, _: Dict = Depends(require_auth)):
    data = get_live_task_payload(task_id)
    if not data:
        raise HTTPException(status_code=404, detail="实时任务不存在或已过期")
    return data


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
        record_operation(_req_source(user), "清空任务记录", f"清空 {res['removed']} 条{label}任务记录")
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


@router.post("/cloud/tasks/batch-delete", tags=["115 Cloud Tasks"])
async def api_batch_delete_cloud_tasks(body: BatchCloudDeleteRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(batch_delete_cloud_tasks_payload, body.info_hashes, body.delete_source)
        mode = "含源文件" if body.delete_source else "仅删记录"
        record_operation(
            _req_source(user),
            "批量删除115云端任务",
            f"共 {res['total']} 条（{mode}）：成功 {res['deleted']}，失败 {res['failed']}",
            status="ok" if res["failed"] == 0 else "warn",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.delete("/cloud/tasks/{info_hash}", tags=["115 Cloud Tasks"])
async def api_delete_cloud_task(
    info_hash: str,
    delete_source: bool = Query(default=False),
    user: Dict = Depends(require_auth),
):
    try:
        res = await asyncio.to_thread(delete_cloud_task_payload, info_hash, delete_source)
        mode = "含源文件" if delete_source else "仅删记录"
        record_operation(_req_source(user), "删除115云端任务", f"{info_hash[:12]}...（{mode}）", status="ok" if res["ok"] else "error")
        return res
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post("/cloud/tasks/clear", tags=["115 Cloud Tasks"])
async def api_clear_cloud_tasks(body: ClearCloudRequest, user: Dict = Depends(require_auth)):
    try:
        res = await asyncio.to_thread(clear_cloud_tasks_payload, body.flag)
        label = {1: "全部任务记录", 2: "失败任务", 4: "已完成任务"}.get(body.flag, f"flag={body.flag}")
        record_operation(_req_source(user), "清空115云端任务", f"清空云端{label}", status="ok" if res["ok"] else "error")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


# ── Settings & Logs ──────────────────────────────────────────────────────────

@router.get("/settings", tags=["Settings & Logs"])
async def api_get_settings(_: Dict = Depends(require_auth)):
    return await asyncio.to_thread(get_settings_payload)


@router.patch("/settings", tags=["Settings & Logs"])
async def api_update_settings(body: UpdateSettingsRequest, user: Dict = Depends(require_auth)):
    res = await asyncio.to_thread(
        update_settings_payload,
        auto_retry_enabled=body.auto_retry_enabled,
        retry_max_wait_hours=body.retry_max_wait_hours,
        notify_tg_on_web_download=body.notify_tg_on_web_download,
        default_save_path=body.default_save_path,
    )
    parts = []
    if body.auto_retry_enabled is not None:
        parts.append(f"自动重试={'开启' if body.auto_retry_enabled else '关闭'}")
    if body.retry_max_wait_hours is not None:
        parts.append(f"重试上限={res['retry_max_wait_label']}")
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
    res = await asyncio.to_thread(reload_config_payload)
    record_operation(_req_source(user), "重载配置", "从磁盘热重载 config.yaml")
    return res


@router.post("/settings/password", tags=["Settings & Logs"])
async def api_change_password(
    body: ChangePasswordRequest,
    response: Response,
    user: Dict = Depends(require_auth),
):
    if not authenticate_user(user["username"], body.current_password):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    try:
        update_web_password(body.new_password, body.new_username)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    new_user = get_web_username()
    set_session_cookie(response, new_user)
    record_operation(_req_source(user), "修改登录密码", f"更新 Web 账号「{new_user}」登录凭据")
    return {"ok": True, "username": new_user}


@router.post("/settings/api-key/rotate", tags=["Settings & Logs"])
async def api_rotate_key(user: Dict = Depends(require_auth)):
    new_key = await asyncio.to_thread(rotate_api_key)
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
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/tg/status", tags=["Telegram Bot"])
async def api_tg_status(_: Dict = Depends(require_auth)):
    return tg_bot_manager.get_status()


@router.post("/tg/restart", tags=["Telegram Bot"])
async def api_tg_restart(user: Dict = Depends(require_auth)):
    st = await asyncio.to_thread(tg_bot_manager.sync_with_config)
    record_operation(_req_source(user), "热重启 TG Bot", f"当前状态：{st.get('state')}")
    return st


@router.get("/config/export", tags=["Configuration"])
async def api_export_config(user: Dict = Depends(require_auth)):
    yaml_text = await asyncio.to_thread(export_config_yaml)
    record_operation(_req_source(user), "导出配置", "导出版本化 config.yaml")
    return Response(
        content=yaml_text,
        media_type="application/x-yaml; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="config.yaml"'},
    )


@router.post("/config/import", tags=["Configuration"])
async def api_import_config(
    response: Response,
    file: UploadFile = File(...),
    user: Dict = Depends(require_auth),
):
    raw = await file.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="config.yaml 必须为 UTF-8 编码文本")
    try:
        res = await asyncio.to_thread(import_config_yaml_payload, text)
        set_session_cookie(response, get_web_username())
        record_operation(_req_source(user), "导入配置", f"导入 {file.filename or 'config.yaml'} 并热生效")
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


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
    return FileResponse(
        path=log_path,
        filename="115bot.log",
        media_type="text/plain; charset=utf-8",
    )


# ── Real-Time SSE Streams ────────────────────────────────────────────────────

@router.get("/events/stream", tags=["Real-Time SSE"])
async def api_events_stream(
    request: Request,
    once: bool = Query(default=False, description="仅推送首帧后关闭（用于测试）"),
    _: Dict = Depends(require_auth_sse),
):
    async def _gen():
        last_ver = -1
        last_push = 0.0
        while True:
            if await request.is_disconnected():
                break
            cur_ver = get_tracker_version()
            now = time.monotonic()
            if cur_ver != last_ver or (now - last_push) >= 5.0:
                snapshot = await asyncio.to_thread(list_unified_tasks_payload, "all", 100)
                last_ver = cur_ver
                last_push = now
                yield f"event: tasks\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                if once:
                    break
            else:
                yield ": keepalive\n\n"
            await asyncio.sleep(0.8)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/logs/stream", tags=["Real-Time SSE"])
async def api_logs_stream(
    request: Request,
    lines: int = Query(default=100, ge=10, le=500),
    once: bool = Query(default=False, description="仅推送初始日志帧后关闭（用于测试）"),
    _: Dict = Depends(require_auth_sse),
):
    async def _gen():
        initial = await asyncio.to_thread(read_log_tail, lines)
        yield f"event: log_init\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
        if once:
            return

        log_path = get_log_file_path()
        offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        last_ping = time.monotonic()

        while True:
            if await request.is_disconnected():
                break
            if os.path.exists(log_path):
                size = os.path.getsize(log_path)
                if size < offset:
                    offset = 0  # log rotated/truncated
                if size > offset:
                    def _read_chunk(pos: int):
                        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(pos)
                            chunk = f.read()
                            return chunk, f.tell()

                    chunk, offset = await asyncio.to_thread(_read_chunk, offset)
                    new_lines = [ln for ln in chunk.splitlines() if ln]
                    if new_lines:
                        yield f"event: log_append\ndata: {json.dumps({'lines': new_lines}, ensure_ascii=False)}\n\n"
            now = time.monotonic()
            if now - last_ping >= 15.0:
                last_ping = now
                yield ": keepalive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
