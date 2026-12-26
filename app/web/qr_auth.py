# -*- coding: utf-8 -*-
"""Web-oriented 115 PKCE QR-code authorization session manager."""

import base64
import hashlib
import io
import os
import secrets
import threading
import time
import uuid
from typing import Dict, List, Optional

import qrcode
import requests

import init
from app.core.open_115 import RateLimitAPIError, _raise_if_rate_limited

_lock = threading.Lock()
_sessions: Dict[str, Dict] = {}
_ip_start_timestamps: Dict[str, List[float]] = {}
_inflight_starts: int = 0

_SESSION_TTL_SECONDS = 300
_TERMINAL_SESSION_TTL_SECONDS = 60
_MAX_STORED_SESSIONS = 20
_MAX_ACTIVE_SESSIONS = 2
_QR_IP_WINDOW_SECONDS = 300
_QR_IP_MAX_STARTS = 6
_QR_IP_MAX_BUCKETS = 1024

_TERMINAL_STATUSES = frozenset({"authorized", "expired", "error", "cancelled"})
_ACTIVE_STATUSES = frozenset({"waiting", "scanned"})


class QrRateLimitError(RuntimeError):
    """Raised when QR auth session creation exceeds global active cap or per-IP rate limit."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _redact_qr_log(text: str) -> str:
    try:
        from app.web.mcp import redact_log_secrets
        return redact_log_secrets(str(text or ""))
    except Exception:
        return "[REDACTED]"


def reset_qr_sessions() -> None:
    """Clear in-memory QR sessions and per-IP rate-limit buckets (for unit tests)."""
    global _inflight_starts
    with _lock:
        _sessions.clear()
        _ip_start_timestamps.clear()
        _inflight_starts = 0


def _generate_pkce_pair():
    if init.openapi_115 is not None and hasattr(init.openapi_115, "get_challenge"):
        return init.openapi_115.get_challenge()
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _prune_old_sessions(now: Optional[float] = None) -> None:
    """Prune expired terminal (60s) & active (300s) sessions and enforce the 20-entry dict cap."""
    cur = time.time() if now is None else now
    stale = []
    for sid, s in _sessions.items():
        st = s.get("status")
        created_at = float(s.get("created_at") or 0.0)
        finished_at = float(s.get("finished_at") or created_at)
        if st in _TERMINAL_STATUSES and (cur - finished_at) >= _TERMINAL_SESSION_TTL_SECONDS:
            stale.append(sid)
        elif (cur - created_at) >= _SESSION_TTL_SECONDS:
            stale.append(sid)
    for sid in stale:
        _sessions.pop(sid, None)

    # Enforce hard storage cap (20): evict oldest terminal sessions first, then oldest overall
    while len(_sessions) > _MAX_STORED_SESSIONS:
        terminal_items = [
            (sid, float(s.get("finished_at") or s.get("created_at") or 0.0))
            for sid, s in _sessions.items()
            if s.get("status") in _TERMINAL_STATUSES
        ]
        if terminal_items:
            victim_sid = min(terminal_items, key=lambda x: x[1])[0]
        else:
            victim_sid = min(_sessions.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0))[0]
        _sessions.pop(victim_sid, None)


def _prune_ip_buckets_locked(now_mono: float) -> None:
    cutoff = now_mono - _QR_IP_WINDOW_SECONDS
    stale_ips = []
    for ip, stamps in _ip_start_timestamps.items():
        kept = [ts for ts in stamps if ts >= cutoff]
        if kept:
            _ip_start_timestamps[ip] = kept
        else:
            stale_ips.append(ip)
    for ip in stale_ips:
        _ip_start_timestamps.pop(ip, None)
    while len(_ip_start_timestamps) > _QR_IP_MAX_BUCKETS:
        oldest_ip = next(iter(_ip_start_timestamps))
        _ip_start_timestamps.pop(oldest_ip, None)


def _render_qr_data_url(qr_data: str) -> str:
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=8,
        border=2,
    )
    qr.add_data(qr_data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _apply_qr_tokens(access_token: str, refresh_token: str) -> None:
    """Safely initialize (if needed) and update `init.openapi_115` tokens without bypassing `__init__`."""
    from app.core.open_115 import OpenAPI_115

    client = init.openapi_115
    if client is None:
        create_empty = getattr(OpenAPI_115, "create_empty", None)
        if callable(create_empty):
            client = create_empty()
        else:
            # Backward-compatible fallback if OpenAPI_115.create_empty() is unavailable:
            # persist TOKEN_FILE atomically first, then initialize via normal __init__.
            OpenAPI_115.save_token_to_file(access_token, refresh_token, init.TOKEN_FILE)
            client = OpenAPI_115()
        init.openapi_115 = client

    set_tokens_fn = getattr(client, "set_tokens", None)
    if callable(set_tokens_fn):
        set_tokens_fn(access_token, refresh_token, persist=True)
    else:
        client.access_token = access_token
        client.refresh_token = refresh_token
        save_fn = getattr(client, "save_token_to_file", None) or OpenAPI_115.save_token_to_file
        save_fn(access_token, refresh_token, init.TOKEN_FILE)


def _poll_qr_session(session_id: str) -> None:
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": init.USER_AGENT,
    }
    deadline = time.time() + 180
    while time.time() < deadline:
        with _lock:
            sess = _sessions.get(session_id)
            if not sess or sess["status"] in ("authorized", "expired", "error", "cancelled"):
                return
            params = {"uid": sess["uid"], "time": sess["time"], "sign": sess["sign"]}
            verifier = sess["verifier"]

        try:
            resp = requests.get("https://qrcodeapi.115.com/get/status/", params=params, timeout=15)
            try:
                res = resp.json()
            except Exception:
                res = {"code": resp.status_code, "message": getattr(resp, "text", "")}
            _raise_if_rate_limited(res, status_code=resp.status_code)
            if resp.status_code != 200:
                time.sleep(2)
                continue
            if res.get("state") == 0:
                with _lock:
                    if session_id in _sessions:
                        _sessions[session_id]["status"] = "expired"
                        _sessions[session_id]["message"] = "二维码已过期，请点击刷新重新生成"
                        _sessions[session_id]["finished_at"] = time.time()
                return

            status_data = res.get("data") if isinstance(res, dict) else None
            st = status_data.get("status") if isinstance(status_data, dict) else None
            if st is None:
                time.sleep(2)
                continue
            if st == 1:
                with _lock:
                    if session_id in _sessions:
                        _sessions[session_id]["status"] = "scanned"
                        _sessions[session_id]["message"] = "已扫码，请在 115 App 内点击确认授权"
                time.sleep(1.5)
                continue
            if st == 2:
                token_resp = requests.post(
                    "https://passportapi.115.com/open/deviceCodeToToken",
                    headers=headers,
                    data={"uid": params["uid"], "code_verifier": verifier},
                    timeout=15,
                )
                try:
                    token_res = token_resp.json()
                except Exception:
                    token_res = {"code": token_resp.status_code, "message": getattr(token_resp, "text", "")}
                _raise_if_rate_limited(token_res, status_code=token_resp.status_code)
                token_data = token_res.get("data") if isinstance(token_res, dict) else None
                if token_resp.status_code == 200 and isinstance(token_data, dict) and token_data.get("access_token"):
                    access_token = token_data["access_token"]
                    refresh_token = token_data["refresh_token"]
                    _apply_qr_tokens(access_token, refresh_token)
                    try:
                        from app.web.services import invalidate_cloud_tasks_cache, invalidate_status_cache
                        from app.utils.operation_log import record_operation
                        invalidate_status_cache()
                        invalidate_cloud_tasks_cache()
                        record_operation("Web", "115 扫码授权", "通过 Web 端扫码完成 115 账号授权")
                    except Exception:
                        pass
                    if init.logger:
                        init.logger.info("✅ Web 端 115 PKCE 扫码授权成功，Token 已保存")
                    with _lock:
                        if session_id in _sessions:
                            _sessions[session_id]["status"] = "authorized"
                            _sessions[session_id]["message"] = "115 授权成功！"
                            _sessions[session_id]["finished_at"] = time.time()
                    return
                else:
                    if init.logger:
                        init.logger.warn(
                            f"Web 115 扫码换取 Token 失败 (HTTP {token_resp.status_code}): {_redact_qr_log(token_res)}"
                        )
                    with _lock:
                        if session_id in _sessions:
                            _sessions[session_id]["status"] = "error"
                            _sessions[session_id]["message"] = "换取 115 授权凭据失败，请重新生成二维码后再试"
                            _sessions[session_id]["finished_at"] = time.time()
                    return
        except RateLimitAPIError as e:
            if init.logger:
                init.logger.warn(f"Web 115 扫码状态轮询触发访问上限，中止轮询: {_redact_qr_log(e)}")
            with _lock:
                if session_id in _sessions:
                    _sessions[session_id]["status"] = "error"
                    _sessions[session_id]["message"] = "115 开放平台触发访问上限，请稍后再试"
                    _sessions[session_id]["finished_at"] = time.time()
            return
        except Exception as e:
            if init.logger:
                init.logger.warn(f"Web 115 扫码状态轮询异常: {_redact_qr_log(e)}")
            time.sleep(2)

    with _lock:
        if session_id in _sessions and _sessions[session_id]["status"] in _ACTIVE_STATUSES:
            _sessions[session_id]["status"] = "expired"
            _sessions[session_id]["message"] = "二维码等待超时，请重新生成"
            _sessions[session_id]["finished_at"] = time.time()


def start_qr_session(app_id_override: Optional[str] = None, *, client_ip: str = "unknown") -> Dict:
    """Start a new 115 PKCE QR authorization session with active cap, auto-cancel, and per-IP rate limit."""
    global _inflight_starts

    app_id = str(app_id_override or (init.bot_config or {}).get("115_app_id") or "").strip()
    if not app_id or app_id.lower() == "your_115_app_id":
        raise ValueError("请先填写有效的 115_app_id")

    ip_key = str(client_ip or "unknown").strip() or "unknown"
    now_wall = time.time()
    now_mono = time.monotonic()

    with _lock:
        _prune_old_sessions(now_wall)
        _prune_ip_buckets_locked(now_mono)

        # 1. Per-IP sliding-window rate limit
        stamps = _ip_start_timestamps.get(ip_key, [])
        if len(stamps) >= _QR_IP_MAX_STARTS:
            retry_after = max(1, int(_QR_IP_WINDOW_SECONDS - (now_mono - stamps[0]) + 0.999))
            raise QrRateLimitError("请求 115 二维码过于频繁，请稍后再试", retry_after=retry_after)

        # 2. Auto-cancel any previous `waiting` session so re-opening QR modal never leaks poll threads
        for old_sess in _sessions.values():
            if old_sess.get("status") == "waiting":
                old_sess["status"] = "cancelled"
                old_sess["message"] = "已发起新的扫码会话，旧二维码已自动取消"
                old_sess["finished_at"] = now_wall

        # 3. Enforce global concurrent active session cap (<= 2)
        active_count = sum(1 for s in _sessions.values() if s.get("status") in _ACTIVE_STATUSES)
        if (active_count + _inflight_starts) >= _MAX_ACTIVE_SESSIONS:
            raise QrRateLimitError(
                f"当前活跃扫码会话已达上限（最多 {_MAX_ACTIVE_SESSIONS} 个），请先完成或取消现有扫码",
                retry_after=30,
            )

        _ip_start_timestamps.setdefault(ip_key, []).append(now_mono)
        _inflight_starts += 1

    try:
        verifier, challenge = _generate_pkce_pair()
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": init.USER_AGENT,
        }
        resp = requests.post(
            "https://passportapi.115.com/open/authDeviceCode",
            headers=headers,
            data={
                "client_id": app_id,
                "code_challenge": challenge,
                "code_challenge_method": "sha256",
            },
            timeout=15,
        )
        try:
            res = resp.json()
        except Exception:
            res = {"code": resp.status_code, "message": getattr(resp, "text", "")}
        _raise_if_rate_limited(res, status_code=resp.status_code)
        if resp.status_code != 200:
            if init.logger:
                init.logger.warn(
                    f"请求 115 授权二维码失败 (HTTP {resp.status_code}): {_redact_qr_log(res)}"
                )
            raise RuntimeError("请求 115 授权二维码失败，请稍后重试")
        data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(data, dict) or not data.get("uid") or not data.get("qrcode"):
            if init.logger:
                init.logger.warn(f"115 授权二维码返回数据异常: {_redact_qr_log(res)}")
            raise RuntimeError("115 开放平台返回异常数据，请检查 AppID 配置后重试")

        qr_data_url = _render_qr_data_url(data["qrcode"])
        session_id = uuid.uuid4().hex[:12]
        record = {
            "session_id": session_id,
            "uid": data["uid"],
            "time": data["time"],
            "sign": data["sign"],
            "verifier": verifier,
            "qr_data_url": qr_data_url,
            "status": "waiting",
            "message": "请打开 115 App 扫描上方二维码",
            "created_at": time.time(),
            "finished_at": None,
        }
        with _lock:
            _sessions[session_id] = record
            _prune_old_sessions(time.time())
    finally:
        with _lock:
            _inflight_starts = max(0, _inflight_starts - 1)

    t = threading.Thread(target=_poll_qr_session, args=(session_id,), daemon=True)
    t.start()

    return {
        "session_id": session_id,
        "qr_data_url": qr_data_url,
        "status": record["status"],
        "message": record["message"],
    }


def get_qr_session_status(session_id: str) -> Optional[Dict]:
    with _lock:
        _prune_old_sessions()
        sess = _sessions.get(session_id)
        if not sess:
            return None
        return {
            "session_id": sess["session_id"],
            "status": sess["status"],
            "message": sess["message"],
            "qr_data_url": sess["qr_data_url"],
        }


def cancel_qr_session(session_id: str) -> bool:
    """Cancel an in-flight QR session immediately (never touches existing 115 tokens)."""
    with _lock:
        sess = _sessions.get(session_id)
        if not sess:
            return False
        if sess["status"] in _ACTIVE_STATUSES:
            sess["status"] = "cancelled"
            sess["message"] = "已取消扫码，原有 115 授权保持不变"
            sess["finished_at"] = time.time()
            return True
        return False
