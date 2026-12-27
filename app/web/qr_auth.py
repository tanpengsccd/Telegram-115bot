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
from typing import Any, Dict, List, Optional, Set, Tuple

import qrcode
import requests

import init
from app.core.open_115 import RateLimitAPIError, _raise_if_rate_limited

_lock = threading.RLock()
_sessions: Dict[str, Dict] = {}
_ip_start_timestamps: Dict[str, List[float]] = {}
_inflight_starts: int = 0
_session_version_seq: int = 0
_active_session_version: int = 0
# Module-level unified OAuth reservation coordinator (R6 R3-P1-02):
# Guarantees every Web QR reservation has a real monotonic version + cancel event even when `init.openapi_115 is None`!
_local_oauth_seq: int = 0
_local_active_oauth_ver: int = 0
_local_cancelled_vers: Set[int] = set()
_local_oauth_events: Dict[int, threading.Event] = {}
_reservation_origin: Dict[int, Tuple[Any, int]] = {}  # id(cancel_evt) -> (origin_client_or_None, version)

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


class _OAuthSessionSupersededError(RuntimeError):
    """Raised when unified TG/Web OAuth coordinator rejects a stale/cancelled/expired commit."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _has_real_method(obj, method_name: str) -> bool:
    if obj is None:
        return False
    from unittest.mock import NonCallableMock
    if isinstance(obj, NonCallableMock):
        return method_name in getattr(obj, "_mock_children", {})
    return callable(getattr(obj, method_name, None))


def _begin_shared_oauth_session():
    """
    Register Web QR session with unified `OpenAPI_115` OAuth coordinator when initialized, OR
    with the module-level fallback OAuth coordinator when `init.openapi_115 is None` (R6 R3-P1-02).
    ALWAYS returns `(positive_int_version, threading.Event)` — NEVER `(None, None)`!
    """
    global _local_oauth_seq, _local_active_oauth_ver
    client = getattr(init, "openapi_115", None)
    if _has_real_method(client, "begin_oauth_session"):
        try:
            ver, cancel_evt = client.begin_oauth_session()
            ver_int = int(ver)
            if cancel_evt is None:
                cancel_evt = threading.Event()
            with _lock:
                # Supersede any earlier clientless fallback reservations
                _local_oauth_seq += 1
                _local_active_oauth_ver = _local_oauth_seq
                for old_evt in list(_local_oauth_events.values()):
                    try:
                        old_evt.set()
                    except Exception:
                        pass
                _local_oauth_events.clear()
                _reservation_origin[id(cancel_evt)] = (client, ver_int)
                if len(_reservation_origin) > 128:
                    _reservation_origin.pop(next(iter(_reservation_origin)), None)
            return ver_int, cancel_evt
        except Exception:
            pass

    with _lock:
        _local_oauth_seq += 1
        ver_int = _local_oauth_seq
        _local_active_oauth_ver = ver_int
        for old_v, old_evt in list(_local_oauth_events.items()):
            _local_cancelled_vers.add(old_v)
            try:
                old_evt.set()
            except Exception:
                pass
        _local_oauth_events.clear()
        cancel_evt = threading.Event()
        _local_oauth_events[ver_int] = cancel_evt
        _reservation_origin[id(cancel_evt)] = (None, ver_int)
        if len(_reservation_origin) > 128:
            _reservation_origin.pop(next(iter(_reservation_origin)), None)
        if len(_local_cancelled_vers) > 256:
            _local_cancelled_vers.clear()
    return ver_int, cancel_evt


def _cancel_shared_oauth_session(
    oauth_ver: Optional[int],
    cancel_evt: Optional[threading.Event] = None,
) -> None:
    if cancel_evt is not None:
        try:
            cancel_evt.set()
        except Exception:
            pass
    origin_client = None
    with _lock:
        if cancel_evt is not None and id(cancel_evt) in _reservation_origin:
            origin_client, orig_v = _reservation_origin[id(cancel_evt)]
            if oauth_ver is None:
                oauth_ver = orig_v
        if origin_client is None and oauth_ver is not None:
            _local_cancelled_vers.add(int(oauth_ver))
            evt_rec = _local_oauth_events.pop(int(oauth_ver), None)
            if evt_rec is not None:
                try:
                    evt_rec.set()
                except Exception:
                    pass
    if oauth_ver is None:
        return
    target_client = origin_client if origin_client is not None else getattr(init, "openapi_115", None)
    if origin_client is not None or (cancel_evt is None and target_client is not None):
        if _has_real_method(target_client, "cancel_oauth_session"):
            try:
                target_client.cancel_oauth_session(int(oauth_ver))
            except Exception:
                pass


def _check_reservation_valid_locked(
    oauth_ver: Optional[int],
    cancel_evt: Optional[threading.Event],
    deadline: Optional[float],
) -> Tuple[bool, str]:
    """Must be called under `_lock`. Verify a reserved Web OAuth session is still active, uncancelled, unexpired, and not superseded."""
    if cancel_evt is not None and cancel_evt.is_set():
        return False, "session_cancelled"
    if deadline is not None and time.time() >= float(deadline):
        return False, "session_expired"
    origin_info = _reservation_origin.get(id(cancel_evt)) if cancel_evt is not None else None
    origin_client = origin_info[0] if origin_info is not None else None
    eff_ver = origin_info[1] if origin_info is not None else oauth_ver

    if origin_client is not None:
        cur_shared_ver = getattr(origin_client, "_oauth_session_version", None)
        if isinstance(cur_shared_ver, int) and not isinstance(cur_shared_ver, bool):
            if eff_ver is not None and cur_shared_ver != int(eff_ver):
                return False, "session_superseded"
        cancelled_set = getattr(origin_client, "_oauth_cancelled_versions", None)
        if isinstance(cancelled_set, (set, frozenset)) and eff_ver is not None and int(eff_ver) in cancelled_set:
            return False, "session_cancelled"
        active_client = getattr(init, "openapi_115", None)
        if active_client is not None and active_client is not origin_client:
            other_ver = getattr(active_client, "_oauth_session_version", None)
            if isinstance(other_ver, int) and not isinstance(other_ver, bool) and other_ver > 0:
                return False, "session_superseded"
    else:
        if eff_ver is not None:
            if int(eff_ver) in _local_cancelled_vers:
                return False, "session_cancelled"
            if _local_active_oauth_ver and int(eff_ver) != _local_active_oauth_ver:
                return False, "session_superseded"
        active_client = getattr(init, "openapi_115", None)
        if active_client is not None:
            other_ver = getattr(active_client, "_oauth_session_version", None)
            if isinstance(other_ver, int) and not isinstance(other_ver, bool) and other_ver > 0:
                return False, "session_superseded"
    return True, "ok"


def reserve_web_oauth_session(
    timeout_sec: float = 180.0,
) -> Tuple[int, threading.Event, float]:
    """
    Synchronously reserve unified OAuth session version, cancel event, and deadline on the
    calling coroutine thread BEFORE dispatching `asyncio.to_thread(start_qr_session, ...)` (R6 R3-P1-02).
    ALWAYS returns a real positive `int` version + `threading.Event` even when `init.openapi_115 is None`!
    """
    oauth_ver, cancel_evt = _begin_shared_oauth_session()
    deadline = time.time() + max(5.0, float(timeout_sec))
    return int(oauth_ver), cancel_evt, deadline


def cancel_reserved_web_oauth_session(
    oauth_ver: Optional[int],
    cancel_evt: Optional[threading.Event] = None,
    *,
    reason: str = "Web 授权请求已取消",
) -> None:
    """
    Immediately invalidate ONLY the specified pre-reserved Web OAuth session (sets `cancel_evt`,
    cancels unified/fallback coordinator version, and marks only matching registered `_sessions` cancelled).
    """
    global _session_version_seq, _active_session_version
    _cancel_shared_oauth_session(oauth_ver, cancel_evt)
    now_ts = time.time()
    with _lock:
        bumped = False
        for sess in _sessions.values():
            if cancel_evt is not None:
                matched = sess.get("oauth_cancel_event") is cancel_evt
            else:
                matched = oauth_ver is not None and sess.get("oauth_version") == oauth_ver
            if matched and sess.get("status") in _ACTIVE_STATUSES:
                sess["status"] = "cancelled"
                sess["message"] = reason
                sess["finished_at"] = now_ts
                evt = sess.get("oauth_cancel_event")
                if evt is not None:
                    evt.set()
                if int(sess.get("version") or 0) == _active_session_version:
                    bumped = True
        if bumped:
            _session_version_seq += 1
            _active_session_version = _session_version_seq


def cancel_active_qr_sessions_for_external_oauth(reason: str = "已被其他端发起的新扫码授权替代") -> int:
    """Cancel all active Web QR sessions and pending clientless reservations when Telegram `/auth` starts a newer OAuth session."""
    global _session_version_seq, _active_session_version, _local_oauth_seq, _local_active_oauth_ver
    cancelled = 0
    now_ts = time.time()
    with _lock:
        _local_oauth_seq += 1
        _local_active_oauth_ver = _local_oauth_seq
        for old_v, old_evt in list(_local_oauth_events.items()):
            _local_cancelled_vers.add(old_v)
            try:
                old_evt.set()
            except Exception:
                pass
        _local_oauth_events.clear()
        for sess in _sessions.values():
            if sess.get("status") in _ACTIVE_STATUSES:
                sess["status"] = "cancelled"
                sess["message"] = reason
                sess["finished_at"] = now_ts
                evt = sess.get("oauth_cancel_event")
                if evt is not None:
                    evt.set()
                cancelled += 1
        if cancelled:
            _session_version_seq += 1
            _active_session_version = _session_version_seq
    return cancelled


def _redact_qr_log(text: str) -> str:
    try:
        from app.web.mcp import redact_log_secrets
        return redact_log_secrets(str(text or ""))
    except Exception:
        return "[REDACTED]"


def reset_qr_sessions() -> None:
    """Clear in-memory QR sessions, fallback coordinator state, and per-IP rate-limit buckets (for unit tests)."""
    global _inflight_starts, _session_version_seq, _active_session_version
    global _local_oauth_seq, _local_active_oauth_ver
    with _lock:
        _sessions.clear()
        _ip_start_timestamps.clear()
        _inflight_starts = 0
        _session_version_seq = 0
        _active_session_version = 0
        _local_oauth_seq = 0
        _local_active_oauth_ver = 0
        _local_cancelled_vers.clear()
        _local_oauth_events.clear()
        _reservation_origin.clear()


def _is_session_still_valid_locked(session_id: str, expected_version: int, deadline: float) -> bool:
    """Must be called under `_lock`. Verify session is still active, uncancelled, unexpired, and unreplaced across TG & Web."""
    now = time.time()
    if now >= deadline:
        return False
    sess = _sessions.get(session_id)
    if not sess:
        return False
    sess_deadline = sess.get("deadline")
    if sess_deadline is not None and now >= float(sess_deadline):
        return False
    if sess.get("status") not in _ACTIVE_STATUSES:
        return False
    sess_ver = int(sess.get("version") or 0)
    if expected_version and sess_ver != expected_version:
        return False
    if _active_session_version and sess_ver != _active_session_version:
        return False
    # Unified cross-TG/Web + clientless fallback OAuth reservation check
    ok_res, _ = _check_reservation_valid_locked(
        sess.get("oauth_version"),
        sess.get("oauth_cancel_event"),
        sess_deadline if sess_deadline is not None else deadline,
    )
    if not ok_res:
        return False
    return True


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


def _apply_qr_tokens(
    access_token: str,
    refresh_token: str,
    *,
    oauth_version: Optional[int] = None,
    deadline: Optional[float] = None,
    cancel_event: Optional[threading.Event] = None,
    session_id: Optional[str] = None,
    session_version: int = 0,
) -> None:
    """
    Safely initialize (if needed) and persist `init.openapi_115` tokens through the unified
    cross-TG/Web `commit_oauth_tokens()` coordinator (or lock-guarded fallback when `init.openapi_115`
    was initially `None`), strictly enforcing `(oauth_version, cancel_event, deadline)` BEFORE and
    AFTER any potentially blocking `OpenAPI_115.create_empty()` call (R6 R3-P1-02)!
    """
    from app.core.open_115 import OpenAPI_115

    def _assert_still_valid_locked() -> None:
        ok_res, res_reason = _check_reservation_valid_locked(oauth_version, cancel_event, deadline)
        if not ok_res:
            raise _OAuthSessionSupersededError(res_reason)
        if session_id is not None:
            eff_dl = float(deadline) if deadline is not None else (time.time() + 180.0)
            if not _is_session_still_valid_locked(session_id, session_version, eff_dl):
                if deadline is not None and time.time() >= float(deadline):
                    raise _OAuthSessionSupersededError("session_expired")
                raise _OAuthSessionSupersededError("session_cancelled")

    # 1. Pre-check BEFORE touching OpenAPI_115.create_empty() (zero side effects if already cancelled!)
    with _lock:
        _assert_still_valid_locked()
        origin_info = _reservation_origin.get(id(cancel_event)) if cancel_event is not None else None
        origin_client = origin_info[0] if origin_info is not None else None
        existing_client = getattr(init, "openapi_115", None)

    created_new_client = False
    client = existing_client
    if client is None:
        create_empty = getattr(OpenAPI_115, "create_empty", None)
        if callable(create_empty):
            # Run potentially blocking client creation OUTSIDE `_lock` so concurrent cancel never deadlocks!
            client = create_empty()
            created_new_client = True
        else:
            # Legacy fallback if create_empty unavailable: STILL re-check under lock right before saving!
            with _lock:
                _assert_still_valid_locked()
                if cancel_event is not None and cancel_event.is_set():
                    raise _OAuthSessionSupersededError("session_cancelled")
                if deadline is not None and time.time() >= float(deadline):
                    raise _OAuthSessionSupersededError("session_expired")
                save_res = OpenAPI_115.save_token_to_file(access_token, refresh_token, init.TOKEN_FILE)
                if save_res is False:
                    raise RuntimeError("115 Token 持久化写入磁盘失败，请检查 config 目录权限后重试")
                init.openapi_115 = OpenAPI_115()
            return

    # 2. Re-check under `_lock` AFTER `create_empty()` returned (catches cancellation during client init!)
    with _lock:
        _assert_still_valid_locked()
        # If another thread installed a client while we were creating `client`, re-evaluate!
        if created_new_client and getattr(init, "openapi_115", None) is not None:
            client = init.openapi_115
            created_new_client = False
            _assert_still_valid_locked()

        if (
            not created_new_client
            and origin_client is client
            and oauth_version is not None
            and _has_real_method(client, "commit_oauth_tokens")
        ):
            committed, reason = client.commit_oauth_tokens(
                int(oauth_version),
                access_token,
                refresh_token,
                deadline=deadline,
                cancel_event=cancel_event,
                persist=True,
            )
            if not committed:
                if reason in ("session_superseded", "session_cancelled", "session_expired"):
                    raise _OAuthSessionSupersededError(reason)
                raise RuntimeError(f"115 Token 持久化写入磁盘失败，请检查 config 目录权限后重试（{reason}）")
            return

        if _has_real_method(client, "begin_oauth_session") and _has_real_method(client, "commit_oauth_tokens"):
            # Client was initialized freshly (origin_client was None): bind via client's own commit_oauth_tokens
            # while passing our caller's `cancel_event` and `deadline`!
            new_ver, _ = client.begin_oauth_session()
            _assert_still_valid_locked()
            committed, reason = client.commit_oauth_tokens(
                int(new_ver),
                access_token,
                refresh_token,
                deadline=deadline,
                cancel_event=cancel_event,
                persist=True,
            )
            if not committed:
                if reason in ("session_superseded", "session_cancelled", "session_expired"):
                    raise _OAuthSessionSupersededError(reason)
                raise RuntimeError(f"115 Token 持久化写入磁盘失败，请检查 config 目录权限后重试（{reason}）")
            if created_new_client:
                init.openapi_115 = client
            return

        # Mock / legacy client without commit_oauth_tokens: final atomic check right before set_tokens
        _assert_still_valid_locked()
        set_tokens_fn = getattr(client, "set_tokens", None)
        if callable(set_tokens_fn):
            persisted = set_tokens_fn(access_token, refresh_token, persist=True)
            if persisted is False or getattr(client, "_persist_pending", False) is True:
                raise RuntimeError("115 Token 持久化写入磁盘失败，请检查 config 目录权限后重试")
        else:
            client.access_token = access_token
            client.refresh_token = refresh_token
            save_fn = getattr(client, "save_token_to_file", None) or OpenAPI_115.save_token_to_file
            save_res = save_fn(access_token, refresh_token, init.TOKEN_FILE)
            if save_res is False:
                raise RuntimeError("115 Token 持久化写入磁盘失败，请检查 config 目录权限后重试")
        if created_new_client:
            init.openapi_115 = client


def _poll_qr_session(session_id: str) -> None:
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": init.USER_AGENT,
    }
    with _lock:
        sess0 = _sessions.get(session_id)
        deadline = float(sess0.get("deadline")) if (sess0 and sess0.get("deadline")) else (time.time() + 180)

    while time.time() < deadline:
        with _lock:
            sess = _sessions.get(session_id)
            if not sess or sess["status"] in _TERMINAL_STATUSES:
                return
            session_version = int(sess.get("version") or 0)
            if _active_session_version and session_version != _active_session_version:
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
                    if _is_session_still_valid_locked(session_id, session_version, deadline):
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
                    if not _is_session_still_valid_locked(session_id, session_version, deadline):
                        return
                    _sessions[session_id]["status"] = "scanned"
                    _sessions[session_id]["message"] = "已扫码，请在 115 App 内点击确认授权"
                time.sleep(1.5)
                continue
            if st == 2:
                with _lock:
                    if not _is_session_still_valid_locked(session_id, session_version, deadline):
                        return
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
                    # Snapshot reservation metadata under lock, then call `_apply_qr_tokens` (which performs
                    # lock-free client init + lock-guarded pre/post verification & atomic commit, R6 R3-P1-02!)
                    with _lock:
                        if not _is_session_still_valid_locked(session_id, session_version, deadline):
                            if init.logger:
                                init.logger.info(
                                    f"Web 115 扫码会话 ({session_id}) 已取消/过期/被新会话替代，已丢弃迟到的 Token 响应"
                                )
                            return
                        sess_snap = _sessions[session_id]
                        oauth_ver_now = sess_snap.get("oauth_version")
                        oauth_evt_now = sess_snap.get("oauth_cancel_event")
                        sess_dl_now = float(sess_snap.get("deadline") or deadline)

                    try:
                        _apply_qr_tokens(
                            access_token,
                            refresh_token,
                            oauth_version=oauth_ver_now,
                            deadline=sess_dl_now,
                            cancel_event=oauth_evt_now,
                            session_id=session_id,
                            session_version=session_version,
                        )
                    except _OAuthSessionSupersededError as sup_err:
                        with _lock:
                            sess_now = _sessions.get(session_id)
                            if sess_now and sess_now.get("status") in _ACTIVE_STATUSES:
                                sess_now["status"] = "expired" if sup_err.reason == "session_expired" else "cancelled"
                                sess_now["message"] = (
                                    "二维码等待超时，请重新生成"
                                    if sup_err.reason == "session_expired"
                                    else "已被更新的扫码授权会话替代或取消，已丢弃旧凭据"
                                )
                                sess_now["finished_at"] = time.time()
                        if init.logger:
                            init.logger.info(
                                f"Web 115 扫码会话 ({session_id}) 在提交阶段被统一 OAuth 协调器拒绝 ({sup_err.reason})"
                            )
                        return
                    except Exception as persist_err:
                        with _lock:
                            sess_now = _sessions.get(session_id)
                            if sess_now and sess_now.get("status") in _ACTIVE_STATUSES:
                                sess_now["status"] = "error"
                                sess_now["message"] = f"115 授权凭据持久化失败，请检查磁盘/权限后重试：{persist_err}"
                                sess_now["finished_at"] = time.time()
                        if init.logger:
                            init.logger.error(
                                f"❌ Web 115 扫码换取 Token 成功但落盘持久化失败，拒绝标记 authorized: {_redact_qr_log(persist_err)}"
                            )
                        return

                    with _lock:
                        sess_now = _sessions.get(session_id)
                        if sess_now and sess_now.get("status") in _ACTIVE_STATUSES:
                            sess_now["status"] = "authorized"
                            sess_now["message"] = "115 授权成功！"
                            sess_now["finished_at"] = time.time()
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
                    return
                else:
                    if init.logger:
                        init.logger.warn(
                            f"Web 115 扫码换取 Token 失败 (HTTP {token_resp.status_code}): {_redact_qr_log(token_res)}"
                        )
                    with _lock:
                        if _is_session_still_valid_locked(session_id, session_version, deadline):
                            _sessions[session_id]["status"] = "error"
                            _sessions[session_id]["message"] = "换取 115 授权凭据失败，请重新生成二维码后再试"
                            _sessions[session_id]["finished_at"] = time.time()
                    return
        except RateLimitAPIError as e:
            if init.logger:
                init.logger.warn(f"Web 115 扫码状态轮询触发访问上限，中止轮询: {_redact_qr_log(e)}")
            with _lock:
                if _is_session_still_valid_locked(session_id, session_version, deadline):
                    _sessions[session_id]["status"] = "error"
                    _sessions[session_id]["message"] = "115 开放平台触发访问上限，请稍后再试"
                    _sessions[session_id]["finished_at"] = time.time()
            return
        except Exception as e:
            if init.logger:
                init.logger.warn(f"Web 115 扫码状态轮询异常: {_redact_qr_log(e)}")
            time.sleep(2)

    expired_oauth_ver: Optional[int] = None
    expired_oauth_evt: Optional[threading.Event] = None
    with _lock:
        sess = _sessions.get(session_id)
        if sess and sess.get("status") in _ACTIVE_STATUSES:
            sess["status"] = "expired"
            sess["message"] = "二维码等待超时，请重新生成"
            sess["finished_at"] = time.time()
            evt = sess.get("oauth_cancel_event")
            if evt is not None:
                evt.set()
            expired_oauth_ver = sess.get("oauth_version")
            expired_oauth_evt = evt
    _cancel_shared_oauth_session(expired_oauth_ver, expired_oauth_evt)


def start_qr_session(
    app_id_override: Optional[str] = None,
    *,
    client_ip: str = "unknown",
    pre_reserved_oauth_version: Optional[int] = None,
    pre_reserved_cancel_event: Optional[threading.Event] = None,
    pre_reserved_deadline: Optional[float] = None,
) -> Dict:
    """
    Start a new 115 PKCE QR authorization session with pre-reserved monotonic version,
    active cap, auto-cancel of waiting sessions, and per-IP rate limit.
    R5 R3-P1-02: Accepts pre-reserved `(pre_reserved_oauth_version, pre_reserved_cancel_event,
    pre_reserved_deadline)` reserved synchronously on the FastAPI route coroutine BEFORE thread
    dispatch so cancelling the coroutine immediately aborts QR registration & token commit!
    """
    global _inflight_starts, _session_version_seq, _active_session_version

    has_prereserved = (
        pre_reserved_oauth_version is not None
        or pre_reserved_cancel_event is not None
        or pre_reserved_deadline is not None
    )
    app_id = str(app_id_override or (init.bot_config or {}).get("115_app_id") or "").strip()
    if not app_id or app_id.lower() == "your_115_app_id":
        if has_prereserved:
            cancel_reserved_web_oauth_session(pre_reserved_oauth_version, pre_reserved_cancel_event)
        raise ValueError("请先填写有效的 115_app_id")

    ip_key = str(client_ip or "unknown").strip() or "unknown"
    now_wall = time.time()
    now_mono = time.monotonic()

    try:
        with _lock:
            # 0. R6 R3-P1-02: Verify our OWN pre-reserved validity FIRST — BEFORE pruning/cancelling ANY
            #    other active/waiting sessions or mutating `_active_session_version`! A delayed/cancelled/
            #    expired worker thread MUST exit immediately without disturbing newer waiting sessions!
            if has_prereserved:
                res_ok, res_reason = _check_reservation_valid_locked(
                    pre_reserved_oauth_version,
                    pre_reserved_cancel_event,
                    pre_reserved_deadline,
                )
                if not res_ok:
                    raise _OAuthSessionSupersededError(res_reason)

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
                    old_evt = old_sess.get("oauth_cancel_event")
                    if old_evt is not None:
                        old_evt.set()

            # 3. Enforce global concurrent active session cap (<= 2)
            active_count = sum(1 for s in _sessions.values() if s.get("status") in _ACTIVE_STATUSES)
            if (active_count + _inflight_starts) >= _MAX_ACTIVE_SESSIONS:
                raise QrRateLimitError(
                    f"当前活跃扫码会话已达上限（最多 {_MAX_ACTIVE_SESSIONS} 个），请先完成或取消现有扫码",
                    retry_after=30,
                )

            # 4. Reuse caller pre-reserved OAuth version/cancel_event/deadline when supplied;
            #    otherwise reserve synchronously here BEFORE any network call!
            _session_version_seq += 1
            reserved_version = _session_version_seq
            _active_session_version = reserved_version
            had_client_at_start = getattr(init, "openapi_115", None) is not None
            if has_prereserved:
                oauth_version = pre_reserved_oauth_version
                oauth_cancel_event = pre_reserved_cancel_event or threading.Event()
                reserved_deadline = (
                    float(pre_reserved_deadline) if pre_reserved_deadline is not None else (now_wall + 180.0)
                )
            else:
                oauth_version, oauth_cancel_event = _begin_shared_oauth_session()
                reserved_deadline = now_wall + 180.0

            _ip_start_timestamps.setdefault(ip_key, []).append(now_mono)
            _inflight_starts += 1
    except _OAuthSessionSupersededError:
        raise
    except Exception:
        if has_prereserved:
            cancel_reserved_web_oauth_session(pre_reserved_oauth_version, pre_reserved_cancel_event)
        raise

    should_poll = False
    registered = False
    try:
        # Abort before network call if already cancelled/expired while queued in thread pool
        if (oauth_cancel_event is not None and oauth_cancel_event.is_set()) or time.time() > reserved_deadline:
            raise RuntimeError("扫码授权会话在发起前已取消或超时")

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
        created_ts = time.time()
        eff_deadline = min(created_ts + 180.0, reserved_deadline)
        with _lock:
            superseded = _active_session_version != reserved_version
            ok_res_post, _ = _check_reservation_valid_locked(oauth_version, oauth_cancel_event, eff_deadline)
            if not ok_res_post:
                superseded = True
            record = {
                "session_id": session_id,
                "version": reserved_version,
                "oauth_version": oauth_version,
                "oauth_cancel_event": oauth_cancel_event,
                "had_client_at_start": had_client_at_start,
                "uid": data["uid"],
                "time": data["time"],
                "sign": data["sign"],
                "verifier": verifier,
                "qr_data_url": qr_data_url,
                "status": "cancelled" if superseded else "waiting",
                "message": (
                    "已被更新的扫码会话替代或取消，旧二维码已自动取消"
                    if superseded
                    else "请打开 115 App 扫描上方二维码"
                ),
                "created_at": created_ts,
                "deadline": eff_deadline,
                "finished_at": created_ts if superseded else None,
            }
            _sessions[session_id] = record
            _prune_old_sessions(created_ts)
            registered = True
            should_poll = not superseded
    finally:
        if not registered or not should_poll:
            _cancel_shared_oauth_session(oauth_version, oauth_cancel_event)
        with _lock:
            _inflight_starts = max(0, _inflight_starts - 1)

    if should_poll:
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
    """Cancel an in-flight QR session immediately across Web & unified OAuth coordinator (never touches existing tokens)."""
    global _session_version_seq, _active_session_version
    oauth_ver_to_cancel: Optional[int] = None
    oauth_evt_to_cancel: Optional[threading.Event] = None
    with _lock:
        sess = _sessions.get(session_id)
        if not sess:
            return False
        if sess["status"] in _ACTIVE_STATUSES:
            sess["status"] = "cancelled"
            sess["message"] = "已取消扫码，原有 115 授权保持不变"
            sess["finished_at"] = time.time()
            evt = sess.get("oauth_cancel_event")
            if evt is not None:
                evt.set()
            oauth_ver_to_cancel = sess.get("oauth_version")
            oauth_evt_to_cancel = evt
            if int(sess.get("version") or 0) == _active_session_version:
                _session_version_seq += 1
                _active_session_version = _session_version_seq
        else:
            return False
    _cancel_shared_oauth_session(oauth_ver_to_cancel, oauth_evt_to_cancel)
    return True
