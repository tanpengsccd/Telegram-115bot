# -*- coding: utf-8 -*-
"""FastAPI application assembly, MCP Streamable HTTP endpoint, dynamic Theme Plugin SPA serving, and embedded Uvicorn thread launcher."""

import os
import threading
import urllib.parse
from typing import Dict, Optional, Tuple

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import init
from app.core.config_store import is_system_initialized
from app.core.cloud_extract_115 import CloudExtractError
from app.core.open_115 import RateLimitAPIError
from app.version import BOT_VERSION, get_build_meta
from app.web.auth import SESSION_COOKIE_NAME, _verify_credentials, ensure_web_credentials, is_https_request
from app.web.config import get_web_config, is_web_enabled
from app.web.mcp import mcp_router
from app.web.routes import router as api_router
from app.web.themes import (
    BYPASS_QUERY_ALIASES,
    FALLBACK_THEME_ID,
    IMMUTABLE_CACHE_HEADERS,
    NO_CACHE_HEADERS,
    OFFICIAL_THEME_IDS,
    THEME_OVERRIDE_COOKIE_NAME,
    get_media_type_for_path,
    is_hashed_asset_filename,
    resolve_effective_theme_info,
    resolve_fallback_theme,
    resolve_theme_dir,
    rewrite_theme_index_html,
    safe_join_under,
    validate_theme_id,
)

_ROOT_NON_SCRIPT_PWA_FILES = frozenset({
    "manifest.webmanifest",
    "icon.svg",
    "favicon.ico",
    "apple-touch-icon.png",
})
_ROOT_PWA_FALLBACK_FILES = frozenset({
    "manifest.webmanifest",
    "sw.js",
    "icon.svg",
    "favicon.ico",
})
_ALLOWED_SCOPED_THEME_EXTENSIONS = frozenset({
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".woff2",
    ".woff",
    ".ttf",
    ".otf",
    ".eot",
    ".svg",
    ".png",
    ".webp",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".avif",
    ".webmanifest",
    ".json",
})
_FORBIDDEN_THEME_FILENAMES = frozenset({
    "theme.json",
    "_meta.json",
})
_SVG_CSP_HEADER = "default-src 'none'; style-src 'unsafe-inline'"
_EXTERNAL_THEME_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

_CSRF_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CSRF_EXEMPT_PATHS = frozenset({
    "/api/v1/auth/login",
    "/api/v1/setup/qr/start",
    "/api/v1/setup/complete",
    "/mcp",
})
_CSRF_SIMPLE_CONTENT_TYPES = frozenset({
    "",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
})

_web_thread: Optional[threading.Thread] = None
_web_server = None


def _is_allowed_scoped_theme_asset(file_path: str) -> bool:
    basename = os.path.basename(file_path).lower()
    if basename in _FORBIDDEN_THEME_FILENAMES:
        return False
    ext = os.path.splitext(basename)[1].lower()
    return ext in _ALLOWED_SCOPED_THEME_EXTENSIONS


def _parse_origin_tuple(url_text: str) -> Optional[Tuple[str, str, int]]:
    raw = (url_text or "").strip()
    if not raw or raw.lower() == "null":
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            return None
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
        return (scheme, parsed.hostname.lower(), port)
    except ValueError:
        return None


def _resolve_target_origin_tuple(request: Request) -> Optional[Tuple[str, str, int]]:
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    scheme = fwd_proto if fwd_proto in ("http", "https") else (request.url.scheme or "http").lower()
    fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    raw_host = fwd_host or (request.headers.get("Host") or "").strip() or (request.url.netloc or "").strip()
    if not raw_host:
        return None
    try:
        parsed = urllib.parse.urlsplit(f"{scheme}://{raw_host}")
        if not parsed.hostname:
            return None
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
        return (scheme, parsed.hostname.lower(), port)
    except ValueError:
        return None


def _is_same_origin_request(candidate_url: str, request: Request) -> bool:
    cand = _parse_origin_tuple(candidate_url)
    target = _resolve_target_origin_tuple(request)
    if cand is None or target is None:
        return False
    return cand == target


def _has_explicit_header_auth(request: Request) -> bool:
    if (request.headers.get("X-API-Key") or "").strip():
        return True
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr:
        parts = auth_hdr.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return True
    return False


def _require_request_auth(request: Request) -> Dict:
    """Verify Web session Cookie / X-API-Key / Bearer auth without mutating uninitialized config."""
    if not is_system_initialized():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录或 API Key 无效",
        )
    return _verify_credentials(
        request.cookies.get(SESSION_COOKIE_NAME),
        request.headers.get("X-API-Key"),
        request.headers.get("Authorization"),
    )


def _is_request_authenticated(request: Request) -> bool:
    try:
        _require_request_auth(request)
        return True
    except HTTPException:
        return False


def _resolve_cookie_override_theme(request: Request) -> Optional[str]:
    """
    Resolve an emergency bypass (`obsidian-prism` / `default` / `builtin`) or authenticated preview
    theme from request cookies. Anonymous requests may only use safe official bypass; preview
    overrides require valid Web auth.
    """
    raw = (
        request.cookies.get(THEME_OVERRIDE_COOKIE_NAME)
        or request.cookies.get("tg115_theme_preview")
        or ""
    ).strip()
    if not raw:
        return None
    if raw.lower() in BYPASS_QUERY_ALIASES:
        fb = resolve_fallback_theme()
        return fb[0] if fb else FALLBACK_THEME_ID

    candidate = raw[len("preview:"):].strip() if raw.startswith("preview:") else raw
    if not candidate:
        return None
    if not _is_request_authenticated(request):
        return None
    if resolve_theme_dir(candidate):
        return candidate
    return None


def _build_asset_file_response(
    file_path: str,
    *,
    asset_rel_path: str,
    is_namespaced: bool,
    extra_headers: Optional[Dict[str, str]] = None,
) -> FileResponse:
    basename = os.path.basename(file_path)
    ext = os.path.splitext(basename)[1].lower()
    norm_rel = asset_rel_path.lstrip("/")
    headers: Dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
    }

    if ext == ".svg":
        headers["Content-Security-Policy"] = _SVG_CSP_HEADER

    if basename in ("index.html", "sw.js", "manifest.webmanifest"):
        headers.update(NO_CACHE_HEADERS)
    elif is_namespaced and norm_rel.startswith("assets/"):
        if is_hashed_asset_filename(file_path):
            headers.update(IMMUTABLE_CACHE_HEADERS)
        else:
            headers["Cache-Control"] = "public, max-age=3600"
    elif not is_namespaced and norm_rel.startswith("assets/"):
        # Un-namespaced `/assets/*` can switch across themes; avoid stale immutable caching
        headers["Cache-Control"] = "no-cache"
        headers["Vary"] = "Cookie"

    if extra_headers:
        headers.update(extra_headers)

    media_type = get_media_type_for_path(file_path)
    return FileResponse(file_path, media_type=media_type, headers=headers)


class _Initial115AccountSnapshotMiddleware:
    """
    Pure ASGI outermost middleware (R10 R7-P0-01):
    Synchronously captures the active 115 account snapshot on the event-loop thread at request
    arrival BEFORE FastAPI executes any sync dependency (`require_auth` via threadpool) or
    `asyncio.to_thread()` queueing (`verify_mcp_token`, business handlers), preventing empty->B
    or A->B cross-account mutations during threadpool starvation!
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            from app.web.services import _capture_active_115_account_snapshot
            state = scope.setdefault("state", {})
            if "initial_115_account_snapshot" not in state:
                state["initial_115_account_snapshot"] = _capture_active_115_account_snapshot()
        await self.app(scope, receive, send)


def create_web_app() -> FastAPI:
    cfg = get_web_config()
    docs_enabled = bool(cfg.get("docs_enabled", False))
    app = FastAPI(
        title="Telegram-115Bot Web & API",
        description="Telegram-115Bot 统一管理后台、外部 REST API 与原生 Streamable HTTP MCP 服务端",
        version=BOT_VERSION,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.build_meta = get_build_meta()

    @app.middleware("http")
    async def csrf_protection_middleware(request: Request, call_next):
        method = request.method.upper()
        path = request.url.path
        if (
            method in _CSRF_MUTATING_METHODS
            and path not in _CSRF_EXEMPT_PATHS
            and bool((request.cookies.get(SESSION_COOKIE_NAME) or "").strip())
            and not _has_explicit_header_auth(request)
        ):
            origin = (request.headers.get("Origin") or "").strip()
            referer = (request.headers.get("Referer") or "").strip()
            x_req_with = (request.headers.get("X-Requested-With") or "").strip()
            raw_ct = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()

            origin_same = False
            if origin:
                if not _is_same_origin_request(origin, request):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF 校验失败：Origin 与目标服务不同源"},
                    )
                origin_same = True
            elif referer:
                if not _is_same_origin_request(referer, request):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF 校验失败：Referer 与目标服务不同源"},
                    )

            if raw_ct in _CSRF_SIMPLE_CONTENT_TYPES and not (origin_same or x_req_with):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF 校验失败：跨站简单请求必须携带同源 Origin 或 X-Requested-With 请求头"},
                )

        return await call_next(request)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    cors_origins = [str(o).strip() for o in (cfg.get("cors_origins") or []) if str(o).strip()]
    if cors_origins:
        has_wildcard = any(o == "*" for o in cors_origins)
        allow_creds = not has_wildcard
        if has_wildcard and init.logger:
            init.logger.warn(
                "检测到 web.cors_origins 包含通配符 '*'，已自动将 allow_credentials 降级为 False（严禁 '*' 与凭据共存）"
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=allow_creds,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # Mount REST API v1 and Streamable HTTP MCP endpoints strictly BEFORE SPA catch-all
    app.include_router(api_router)
    app.include_router(mcp_router)

    # Register outermost pure ASGI snapshot middleware LAST so it wraps CORS, CSRF, routing,
    # FastAPI sync Depends(require_auth) threadpool dispatch, and MCP auth queueing!
    app.add_middleware(_Initial115AccountSnapshotMiddleware)

    @app.exception_handler(RateLimitAPIError)
    async def rate_limit_exception_handler(request: Request, exc: RateLimitAPIError):
        return JSONResponse(
            status_code=429,
            content={
                "detail": str(exc),
                "error": "rate_limited",
                "code": exc.code,
                "message": str(exc),
            },
        )

    @app.exception_handler(CloudExtractError)
    async def cloud_extract_exception_handler(request: Request, exc: CloudExtractError):
        headers: Dict[str, str] = {}
        retry_after = exc.extra.get("retry_after")
        if exc.status_code == 429 and retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": exc.message,
                "error": exc.code,
                "code": exc.code,
                "message": exc.message,
                **exc.extra,
            },
            headers=headers,
        )

    @app.get("/__themes/{theme_id}/{asset_path:path}", include_in_schema=False)
    async def serve_theme_scoped_asset(theme_id: str, asset_path: str, request: Request):
        entry = resolve_theme_dir(theme_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Theme not found")
        theme_source, theme_dir = entry
        target_file = safe_join_under(theme_dir, asset_path)
        if not target_file:
            raise HTTPException(status_code=404, detail="Theme asset not found")

        _, effective_id, _, _ = resolve_effective_theme_info()
        allowed_theme_ids = {effective_id}
        cookie_override = _resolve_cookie_override_theme(request)
        if cookie_override:
            allowed_theme_ids.add(cookie_override)
        q_theme = (request.query_params.get("theme") or "").strip().lower()
        if q_theme in BYPASS_QUERY_ALIASES:
            fb = resolve_fallback_theme()
            allowed_theme_ids.add(fb[0] if fb else FALLBACK_THEME_ID)

        # WebKit/Safari ApplicationManifestLoader strips cookies even with crossorigin="use-credentials":
        # allow read-only non-script PWA metadata for official built-in themes ONLY (JS/CSS & third-party stay gated).
        norm_asset_rel = asset_path.lstrip("/")
        is_official_public_pwa = (
            theme_source == "official"
            and theme_id in OFFICIAL_THEME_IDS
            and norm_asset_rel in _ROOT_NON_SCRIPT_PWA_FILES
        )

        # Support direct authenticated `GET /?theme_preview=<id>` without setting any preview cookie
        # (preserves P1-02 CSRF defense): allow same-site authenticated asset requests for installed/official
        # themes while keeping anonymous & cross-site requests strictly blocked (403).
        sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        is_authed_same_site_preview = (
            sec_fetch_site != "cross-site" and _is_request_authenticated(request)
        )

        if (
            theme_id not in allowed_theme_ids
            and not is_official_public_pwa
            and not is_authed_same_site_preview
        ):
            raise HTTPException(status_code=403, detail="禁止访问未激活且未鉴权预览的皮肤资源")

        if not _is_allowed_scoped_theme_asset(target_file):
            raise HTTPException(status_code=403, detail="禁止直接访问该类型皮肤文件")

        if not os.path.isfile(target_file):
            raise HTTPException(status_code=404, detail="Theme asset not found")

        private_headers: Optional[Dict[str, str]] = None
        if theme_id != effective_id and not is_official_public_pwa:
            private_headers = {
                "Cache-Control": "private, no-cache",
                "Vary": "Cookie, Authorization, X-API-Key",
            }
        return _build_asset_file_response(
            target_file,
            asset_rel_path=asset_path,
            is_namespaced=True,
            extra_headers=private_headers,
        )

    @app.get("/assets/{asset_path:path}", include_in_schema=False)
    async def serve_dynamic_assets(asset_path: str, request: Request):
        q_theme = (request.query_params.get("theme") or "").strip().lower()
        if q_theme in BYPASS_QUERY_ALIASES:
            fb = resolve_fallback_theme()
            target_theme_id = fb[0] if fb else FALLBACK_THEME_ID
        else:
            cookie_override = _resolve_cookie_override_theme(request)
            if cookie_override:
                target_theme_id = cookie_override
            else:
                _, target_theme_id, _, _ = resolve_effective_theme_info()

        entry = resolve_theme_dir(target_theme_id)
        if not entry:
            fb = resolve_fallback_theme()
            if fb:
                entry = ("official", fb[1])
        if not entry:
            raise HTTPException(status_code=404, detail="Asset not found")

        _, theme_dir = entry
        target_file = safe_join_under(theme_dir, f"assets/{asset_path}")
        if not target_file:
            raise HTTPException(status_code=404, detail="Asset not found")
        if not _is_allowed_scoped_theme_asset(target_file):
            raise HTTPException(status_code=403, detail="禁止直接访问该类型皮肤文件")
        if not os.path.isfile(target_file):
            raise HTTPException(status_code=404, detail="Asset not found")
        return _build_asset_file_response(
            target_file,
            asset_rel_path=f"assets/{asset_path}",
            is_namespaced=False,
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str, request: Request):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        if full_path == "__themes" or full_path.startswith("__themes/"):
            raise HTTPException(status_code=404, detail="Theme asset not found")
        if full_path == "mcp" or full_path.startswith("mcp/"):
            raise HTTPException(status_code=404, detail="MCP endpoint not found")
        if full_path in ("docs", "redoc", "openapi.json") or full_path.startswith(("docs/", "redoc/")):
            raise HTTPException(status_code=404, detail="API docs are disabled")

        q_theme = (request.query_params.get("theme") or "").strip().lower()
        q_preview = (request.query_params.get("theme_preview") or "").strip()

        fell_back = False
        override_cookie_to_set: Optional[str] = None
        clear_override_cookie = False
        resolved_source = "official"

        if q_theme in BYPASS_QUERY_ALIASES:
            fb = resolve_fallback_theme()
            if fb:
                resolved_theme_id, resolved_theme_dir = fb
            else:
                resolved_theme_id = FALLBACK_THEME_ID
                resolved_theme_dir = ""
            resolved_source = "official"
            override_cookie_to_set = resolved_theme_id
        elif q_preview:
            # Never write preview Cookie on GET requests (CSRF mitigation); use POST /api/v1/themes/preview instead.
            _require_request_auth(request)
            try:
                preview_id = validate_theme_id(q_preview, allow_normalize=False)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            entry = resolve_theme_dir(preview_id)
            if not entry:
                raise HTTPException(status_code=404, detail=f"预览皮肤不存在或缺少 index.html: {preview_id}")
            preview_source, preview_dir = entry
            preview_index = safe_join_under(preview_dir, "index.html")
            if not preview_index or not os.path.isfile(preview_index):
                raise HTTPException(status_code=404, detail=f"预览皮肤缺少 index.html: {preview_id}")
            resolved_theme_id = preview_id
            resolved_theme_dir = preview_dir
            resolved_source = preview_source
        else:
            raw_override = (
                request.cookies.get(THEME_OVERRIDE_COOKIE_NAME)
                or request.cookies.get("tg115_theme_preview")
                or ""
            ).strip()

            # Honor authenticated POST-initiated preview cookie (`preview:<id>`) across SPA & root non-script PWA files
            preview_applied = False
            if raw_override.startswith("preview:"):
                cookie_override = _resolve_cookie_override_theme(request)
                if cookie_override:
                    override_entry = resolve_theme_dir(cookie_override)
                    if override_entry:
                        ov_src, ov_dir = override_entry
                        ov_index = safe_join_under(ov_dir, "index.html")
                        if ov_index and os.path.isfile(ov_index):
                            resolved_theme_id = cookie_override
                            resolved_theme_dir = ov_dir
                            resolved_source = ov_src
                            preview_applied = True
                if not preview_applied:
                    clear_override_cookie = True

            if not preview_applied:
                # For root static asset requests during emergency bypass, honor bypass cookie
                if full_path and full_path != "index.html" and raw_override.lower() in BYPASS_QUERY_ALIASES:
                    cookie_override = _resolve_cookie_override_theme(request)
                    if cookie_override:
                        override_entry = resolve_theme_dir(cookie_override)
                        if override_entry:
                            ov_src, ov_dir = override_entry
                            norm_root = full_path.lstrip("/")
                            root_base = os.path.basename(norm_root).lower()
                            if root_base in _FORBIDDEN_THEME_FILENAMES:
                                raise HTTPException(status_code=403, detail="禁止访问皮肤元数据文件")
                            override_candidate = safe_join_under(ov_dir, norm_root)
                            if override_candidate and os.path.isfile(override_candidate):
                                return _build_asset_file_response(
                                    override_candidate,
                                    asset_rel_path=norm_root,
                                    is_namespaced=False,
                                )

                configured_active, resolved_theme_id, resolved_theme_dir, fell_back = resolve_effective_theme_info()
                active_entry = resolve_theme_dir(resolved_theme_id)
                resolved_source = active_entry[0] if active_entry else "official"
                if fell_back and init.logger:
                    init.logger.warn(
                        f"激活皮肤 '{configured_active}' 不存在或缺少 index.html，已自动降级渲染官方皮肤 '{resolved_theme_id}'"
                    )
                if request.cookies.get(THEME_OVERRIDE_COOKIE_NAME) and not raw_override.startswith("preview:"):
                    clear_override_cookie = True

        extra_headers: Dict[str, str] = {}
        if fell_back:
            extra_headers["X-Theme-Fallback"] = resolved_theme_id

        # Serve root-level static assets with strict external-theme isolation
        if full_path and full_path != "index.html":
            norm_root = full_path.lstrip("/")
            root_base = os.path.basename(norm_root).lower()
            root_ext = os.path.splitext(root_base)[1].lower()

            if root_base in _FORBIDDEN_THEME_FILENAMES:
                raise HTTPException(status_code=403, detail="禁止直接访问皮肤元数据文件")

            if resolved_source != "official":
                # External installed themes MUST NEVER serve .js / .mjs / sw.js at root `/` (prevents SW scope hijacking)
                if root_base == "sw.js" or root_ext in (".js", ".mjs"):
                    raise HTTPException(status_code=403, detail="外部安装皮肤禁止在根路径提供脚本或 Service Worker")

                if norm_root in _ROOT_NON_SCRIPT_PWA_FILES:
                    if resolved_theme_dir:
                        candidate = safe_join_under(resolved_theme_dir, norm_root)
                        if candidate and os.path.isfile(candidate):
                            return _build_asset_file_response(
                                candidate,
                                asset_rel_path=norm_root,
                                is_namespaced=False,
                                extra_headers=extra_headers,
                            )
                    fb = resolve_fallback_theme()
                    if fb and fb[0] != resolved_theme_id:
                        fb_candidate = safe_join_under(fb[1], norm_root)
                        if fb_candidate and os.path.isfile(fb_candidate):
                            return _build_asset_file_response(
                                fb_candidate,
                                asset_rel_path=norm_root,
                                is_namespaced=False,
                                extra_headers=extra_headers,
                            )
            else:
                if resolved_theme_dir and root_ext not in (".html", ".htm"):
                    candidate = safe_join_under(resolved_theme_dir, norm_root)
                    if candidate and os.path.isfile(candidate):
                        return _build_asset_file_response(
                            candidate,
                            asset_rel_path=norm_root,
                            is_namespaced=False,
                            extra_headers=extra_headers,
                        )
                if norm_root in _ROOT_PWA_FALLBACK_FILES:
                    fb = resolve_fallback_theme()
                    if fb and fb[0] != resolved_theme_id:
                        fb_candidate = safe_join_under(fb[1], norm_root)
                        if fb_candidate and os.path.isfile(fb_candidate):
                            return _build_asset_file_response(
                                fb_candidate,
                                asset_rel_path=norm_root,
                                is_namespaced=False,
                                extra_headers=extra_headers,
                            )

        index_file = safe_join_under(resolved_theme_dir, "index.html") if resolved_theme_dir else None
        if not index_file or not os.path.isfile(index_file):
            fb = resolve_fallback_theme()
            if fb and fb[0] != resolved_theme_id:
                if init.logger:
                    init.logger.warn(
                        f"皮肤 '{resolved_theme_id}' 缺少 index.html，已自动降级渲染官方皮肤 '{fb[0]}'"
                    )
                resolved_theme_id, resolved_theme_dir = fb
                resolved_source = "official"
                extra_headers["X-Theme-Fallback"] = resolved_theme_id
                index_file = safe_join_under(resolved_theme_dir, "index.html")

        response_headers = {
            **NO_CACHE_HEADERS,
            "X-Content-Type-Options": "nosniff",
            **extra_headers,
        }
        if resolved_source != "official":
            response_headers["Content-Security-Policy"] = _EXTERNAL_THEME_CSP_HEADER

        if index_file and os.path.isfile(index_file):
            with open(index_file, "r", encoding="utf-8") as f:
                raw_html = f.read()
            rewritten_html = rewrite_theme_index_html(raw_html, resolved_theme_id)
            resp = HTMLResponse(content=rewritten_html, status_code=200, headers=response_headers)
        else:
            resp = HTMLResponse(
                "<html><body style='font-family:sans-serif;padding:2rem'>"
                "<h2>Telegram-115Bot Web API 已运行</h2>"
                "<p>官方皮肤尚未构建到 <code>app/web/themes/obsidian-prism/</code>。可先访问 <a href='/docs'>/docs</a> 调试 REST API。</p>"
                "</body></html>",
                status_code=200,
                headers=response_headers,
            )

        secure_cookie = is_https_request(request)
        if override_cookie_to_set:
            resp.set_cookie(
                key=THEME_OVERRIDE_COOKIE_NAME,
                value=override_cookie_to_set,
                max_age=3600,
                httponly=True,
                secure=secure_cookie,
                samesite="lax",
                path="/",
            )
        elif clear_override_cookie:
            resp.delete_cookie(
                key=THEME_OVERRIDE_COOKIE_NAME,
                path="/",
                secure=secure_cookie,
                httponly=True,
                samesite="lax",
            )

        return resp

    return app


def start_web_server_in_thread() -> Optional[threading.Thread]:
    """Start embedded Uvicorn server inside a daemon thread (used when running via app/115bot.py)."""
    global _web_thread, _web_server

    if not is_web_enabled():
        if init.logger:
            init.logger.info("Web/API 服务未启用（web.enabled=false）")
        return None

    if _web_thread is not None and _web_thread.is_alive():
        return _web_thread

    if is_system_initialized():
        ensure_web_credentials()
    elif init.logger:
        init.logger.info("系统尚未完成初始化，跳过自动生成 Web 凭据，等待通过初始化向导完成配置")
    cfg = get_web_config()
    host = cfg["host"]
    port = cfg["port"]

    import uvicorn

    web_app = create_web_app()
    uv_config = uvicorn.Config(
        web_app,
        host=host,
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    # Prevent Uvicorn from overriding main thread's SIGINT/SIGTERM handlers
    server.install_signal_handlers = lambda: None
    _web_server = server

    def _run():
        try:
            if init.logger:
                init.logger.info(f"🌐 Web 管理端与 REST API 已启动: http://{host}:{port}（文档: /docs | MCP: /mcp）")
            server.run()
        except Exception as e:
            if init.logger:
                init.logger.error(f"Web/API 服务运行异常: {e}", exc_info=True)

    _web_thread = threading.Thread(target=_run, name="web-api-server", daemon=True)
    _web_thread.start()
    return _web_thread
