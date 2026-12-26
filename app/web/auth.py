# -*- coding: utf-8 -*-
"""Authentication for Web UI (PBKDF2 password + HttpOnly HMAC session cookie) and REST API (Bearer / X-API-Key)."""

import base64
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from fastapi import Cookie, Header, HTTPException, Request, Response, status

import init
from app.core.config_store import is_system_initialized
from app.utils.bot_settings import get_setting, set_setting
from app.web.config import get_web_config

SESSION_COOKIE_NAME = "tg115_session"
SESSION_TTL_SECONDS = 30 * 86400
PBKDF2_ITERATIONS = 200_000

WEB_USERNAME_KEY = "web_username"
WEB_PASSWORD_HASH_KEY = "web_password_hash"
WEB_SESSION_SECRET_KEY = "web_session_secret"
WEB_API_KEY_KEY = "web_api_key"

_PLACEHOLDER_PASSWORDS = {"", "your_web_password", "change_me_password", "changeme"}
_PLACEHOLDER_API_KEYS = {"", "your_api_key", "your_web_api_key", "change_me_api_key"}

# Precomputed dummy PBKDF2-SHA256 hash (16-byte salt + 32-byte digest) for constant-time user lookup
_DUMMY_PASSWORD_HASH = (
    f"pbkdf2_sha256${PBKDF2_ITERATIONS}$"
    "AAAAAAAAAAAAAAAAAAAAAA==$"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)

# Sliding-window brute-force protection for Web login & password change
AUTH_RATE_LIMIT_WINDOW_SECONDS = 300
AUTH_RATE_LIMIT_MAX_FAILURES = 5
AUTH_RATE_LIMIT_LOCKOUT_SECONDS = 120
_AUTH_RATE_LIMIT_MAX_BUCKETS = 2048

_auth_rl_lock = threading.Lock()
# key: (client_ip, username_lower) -> {"failures": [monotonic_ts, ...], "locked_until": float}
_auth_rl_state: Dict[Tuple[str, str], Dict] = {}


def is_https_request(request: Optional[Request]) -> bool:
    """Detect whether the current HTTP request arrived over HTTPS (directly or via reverse proxy)."""
    if request is None:
        return False
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if fwd_proto:
        return fwd_proto == "https"
    return (request.url.scheme or "").lower() == "https"


def extract_client_ip(request: Optional[Request]) -> str:
    """Return peer IP from socket metadata (never trust spoofable X-Forwarded-For for rate limiting)."""
    if request is not None and request.client and request.client.host:
        return str(request.client.host).strip()
    return "unknown"


def _prune_auth_rl_locked(now: float) -> None:
    cutoff = now - AUTH_RATE_LIMIT_WINDOW_SECONDS
    stale_keys = []
    for k, entry in _auth_rl_state.items():
        failures = [ts for ts in entry.get("failures", []) if ts >= cutoff]
        entry["failures"] = failures
        locked_until = float(entry.get("locked_until", 0.0))
        if not failures and locked_until <= now:
            stale_keys.append(k)
    for k in stale_keys:
        _auth_rl_state.pop(k, None)
    # Hard upper bound against memory exhaustion under random username/IP spraying
    while len(_auth_rl_state) > _AUTH_RATE_LIMIT_MAX_BUCKETS:
        oldest_key = next(iter(_auth_rl_state))
        _auth_rl_state.pop(oldest_key, None)


def check_auth_rate_limit(client_ip: str, username: str) -> Optional[int]:
    """Return remaining lockout seconds if (client_ip, username) is currently locked, else None."""
    key = (str(client_ip or "unknown").strip(), str(username or "").strip().lower())
    now = time.monotonic()
    with _auth_rl_lock:
        entry = _auth_rl_state.get(key)
        if not entry:
            return None
        locked_until = float(entry.get("locked_until", 0.0))
        if locked_until > now:
            return max(1, int(locked_until - now + 0.999))
        return None


def record_auth_failure(client_ip: str, username: str) -> Optional[int]:
    """
    Record an authentication failure in the sliding window.
    Returns lockout duration (seconds) if the failure threshold is reached and lockout starts, else None.
    """
    key = (str(client_ip or "unknown").strip(), str(username or "").strip().lower())
    now = time.monotonic()
    cutoff = now - AUTH_RATE_LIMIT_WINDOW_SECONDS
    with _auth_rl_lock:
        _prune_auth_rl_locked(now)
        entry = _auth_rl_state.setdefault(key, {"failures": [], "locked_until": 0.0})
        failures: List[float] = [ts for ts in entry.get("failures", []) if ts >= cutoff]
        failures.append(now)
        entry["failures"] = failures
        if len(failures) >= AUTH_RATE_LIMIT_MAX_FAILURES:
            entry["locked_until"] = now + AUTH_RATE_LIMIT_LOCKOUT_SECONDS
            return AUTH_RATE_LIMIT_LOCKOUT_SECONDS
        return None


def clear_auth_failures(client_ip: str, username: str) -> None:
    """Clear recorded failures & lockout after a successful authentication."""
    key = (str(client_ip or "unknown").strip(), str(username or "").strip().lower())
    with _auth_rl_lock:
        _auth_rl_state.pop(key, None)


def reset_auth_rate_limiter() -> None:
    """Reset all in-memory authentication rate-limit buckets (for unit tests)."""
    with _auth_rl_lock:
        _auth_rl_state.clear()


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt_bytes = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt_bytes).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    try:
        scheme, iters_str, salt_b64, hash_b64 = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iters_str)
        salt_bytes = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(hash_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, iterations)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def _web_cfg_dict() -> Dict:
    cfg = getattr(init, "bot_config", None) or {}
    raw = cfg.get("web") if isinstance(cfg, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _sync_web_fields_to_config(**fields) -> None:
    try:
        from app.core.config_store import update_config_fields
        def _mut(cfg):
            web = cfg.setdefault("web", {})
            for k, v in fields.items():
                if v is not None:
                    web[k] = v
        update_config_fields(_mut)
    except Exception:
        pass


def _get_or_create_session_secret() -> str:
    secret = str(_web_cfg_dict().get("session_secret") or "").strip() or get_setting(WEB_SESSION_SECRET_KEY)
    if not secret:
        secret = secrets.token_hex(32)
        set_setting(WEB_SESSION_SECRET_KEY, secret)
        _sync_web_fields_to_config(session_secret=secret)
    return str(secret)


def get_web_username() -> str:
    cfg_user = str(_web_cfg_dict().get("username") or "").strip()
    stored = get_setting(WEB_USERNAME_KEY)
    if stored:
        return str(stored)
    if cfg_user:
        return cfg_user
    return get_web_config()["username"]


def ensure_web_credentials(*, allow_auto_generate_password: bool = True) -> Dict[str, Optional[str]]:
    """
    Ensure username, PBKDF2 password hash, session secret, and API Key exist.
    Prefers `config.yaml` (`web.password_hash` / `web.api_key`) for portable single-file restore,
    while syncing with SQLite `bot_setting` for backward compatibility.
    """
    cfg = get_web_config()
    web_raw = _web_cfg_dict()
    generated_password: Optional[str] = None

    username = str(web_raw.get("username") or "").strip() or get_setting(WEB_USERNAME_KEY) or cfg["username"] or "admin"
    if get_setting(WEB_USERNAME_KEY) != username:
        set_setting(WEB_USERNAME_KEY, username)

    pwd_hash = str(web_raw.get("password_hash") or "").strip() or str(get_setting(WEB_PASSWORD_HASH_KEY) or "").strip()
    if not pwd_hash:
        raw_pwd = cfg["password"]
        if raw_pwd and raw_pwd.lower() not in _PLACEHOLDER_PASSWORDS:
            pwd_hash = hash_password(raw_pwd)
            set_setting(WEB_PASSWORD_HASH_KEY, pwd_hash)
            _sync_web_fields_to_config(username=username, password="", password_hash=pwd_hash, initialized=True)
        elif allow_auto_generate_password:
            generated_password = secrets.token_urlsafe(10)
            pwd_hash = hash_password(generated_password)
            # Never persist plaintext initial password to log files; print once to stderr console only.
            try:
                print(
                    f"[Telegram-115Bot] 首次自动生成的 Web 账号「{username}」初始密码: {generated_password}（登录后请立即修改）",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass
            if init.logger:
                init.logger.warn(
                    f"⚠️ 未在 config.yaml 配置 web.password，已为 Web 账号「{username}」自动生成随机初始密码"
                    "（仅输出至标准错误控制台，未写入日志文件；登录后请在设置页修改）"
                )
            set_setting(WEB_PASSWORD_HASH_KEY, pwd_hash)
            _sync_web_fields_to_config(username=username, password="", password_hash=pwd_hash, initialized=True)
    else:
        if get_setting(WEB_PASSWORD_HASH_KEY) != pwd_hash:
            set_setting(WEB_PASSWORD_HASH_KEY, pwd_hash)

    _get_or_create_session_secret()

    api_key = str(web_raw.get("api_key") or "").strip()
    if api_key.lower() in _PLACEHOLDER_API_KEYS:
        api_key = ""
    if not api_key:
        api_key = str(get_setting(WEB_API_KEY_KEY) or "").strip()
    if not api_key:
        raw_key = cfg["api_key"]
        if raw_key and raw_key.lower() not in _PLACEHOLDER_API_KEYS:
            api_key = raw_key
        else:
            api_key = f"t115_{secrets.token_hex(20)}"
    if get_setting(WEB_API_KEY_KEY) != api_key:
        set_setting(WEB_API_KEY_KEY, api_key)
    if str(web_raw.get("api_key") or "").strip() != api_key:
        _sync_web_fields_to_config(api_key=api_key)

    return {
        "username": str(username),
        "api_key": str(api_key),
        "generated_password": generated_password,
    }


def get_api_key() -> str:
    if not is_system_initialized():
        return ""
    ensure_web_credentials(allow_auto_generate_password=False)
    web_key = str(_web_cfg_dict().get("api_key") or "").strip()
    if web_key and web_key.lower() not in _PLACEHOLDER_API_KEYS:
        return web_key
    return str(get_setting(WEB_API_KEY_KEY) or "")


def rotate_session_secret() -> str:
    """Rotate `web.session_secret` and atomically persist to revoke all active sessions across devices."""
    new_secret = secrets.token_hex(32)
    set_setting(WEB_SESSION_SECRET_KEY, new_secret)
    _sync_web_fields_to_config(session_secret=new_secret)
    return new_secret


def rotate_api_key() -> str:
    ensure_web_credentials(allow_auto_generate_password=False)
    new_key = f"t115_{secrets.token_hex(20)}"
    set_setting(WEB_API_KEY_KEY, new_key)
    _sync_web_fields_to_config(api_key=new_key)
    return new_key


def update_web_password(new_password: str, new_username: Optional[str] = None) -> None:
    if not new_password or len(new_password) < 6:
        raise ValueError("新密码长度不能少于 6 位")
    ensure_web_credentials(allow_auto_generate_password=False)
    final_user = (new_username or "").strip() or get_web_username()
    new_hash = hash_password(new_password)
    new_secret = secrets.token_hex(32)
    set_setting(WEB_USERNAME_KEY, final_user)
    set_setting(WEB_PASSWORD_HASH_KEY, new_hash)
    set_setting(WEB_SESSION_SECRET_KEY, new_secret)
    _sync_web_fields_to_config(
        username=final_user,
        password="",
        password_hash=new_hash,
        session_secret=new_secret,
        initialized=True,
    )


def apply_imported_web_credentials() -> None:
    """Sync web auth fields from newly imported `init.bot_config['web']` into SQLite cache and hash plaintext passwords on disk."""
    web_raw = _web_cfg_dict()
    password_hashed_from_plaintext = False
    if web_raw.get("username"):
        set_setting(WEB_USERNAME_KEY, str(web_raw["username"]).strip())
    if web_raw.get("password_hash"):
        set_setting(WEB_PASSWORD_HASH_KEY, str(web_raw["password_hash"]).strip())
        if web_raw.get("password"):
            web_raw["password"] = ""
            password_hashed_from_plaintext = True
    elif web_raw.get("password") and str(web_raw["password"]).strip().lower() not in _PLACEHOLDER_PASSWORDS:
        h = hash_password(str(web_raw["password"]).strip())
        set_setting(WEB_PASSWORD_HASH_KEY, h)
        web_raw["password_hash"] = h
        web_raw["password"] = ""
        password_hashed_from_plaintext = True
    if web_raw.get("session_secret"):
        set_setting(WEB_SESSION_SECRET_KEY, str(web_raw["session_secret"]).strip())
    if web_raw.get("api_key") and str(web_raw["api_key"]).strip().lower() not in _PLACEHOLDER_API_KEYS:
        set_setting(WEB_API_KEY_KEY, str(web_raw["api_key"]).strip())

    if password_hashed_from_plaintext:
        try:
            from app.core.config_store import is_config_in_active_data_dir, save_config_atomic
            if is_config_in_active_data_dir():
                save_config_atomic(init.bot_config)
        except Exception:
            pass


def authenticate_user(username: str, password: str) -> bool:
    if not is_system_initialized():
        return False
    ensure_web_credentials()
    expected_user = get_web_username()
    stored_hash = str(_web_cfg_dict().get("password_hash") or "").strip() or str(get_setting(WEB_PASSWORD_HASH_KEY) or "")
    user_ok = hmac.compare_digest(str(username or "").strip(), expected_user)
    # Always run PBKDF2 against a valid dummy hash when username does not match to eliminate timing oracle
    target_hash = stored_hash if (user_ok and stored_hash) else _DUMMY_PASSWORD_HASH
    pwd_ok = verify_password(password or "", target_hash)
    return bool(user_ok and pwd_ok)


def create_session_token(username: str) -> str:
    now = int(time.time())
    payload = {"u": username, "iat": now, "exp": now + SESSION_TTL_SECONDS}
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    secret = _get_or_create_session_secret().encode("utf-8")
    sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_session_token(token: Optional[str]) -> Optional[Dict]:
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        secret = _get_or_create_session_secret().encode("utf-8")
        expected_sig = _b64url_encode(hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if not payload.get("u"):
            return None
        return payload
    except Exception:
        return None


def set_session_cookie(response: Response, username: str, request: Optional[Request] = None) -> str:
    token = create_session_token(username)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=is_https_request(request),
        samesite="lax",
        path="/",
    )
    return token


def clear_session_cookie(response: Response, request: Optional[Request] = None) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        secure=is_https_request(request),
        httponly=True,
        samesite="lax",
    )


def _verify_credentials(
    session_cookie: Optional[str],
    x_api_key: Optional[str],
    authorization: Optional[str],
) -> Dict:
    if not is_system_initialized():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="系统尚未完成初始化，请先通过初始化向导配置账号",
        )
    ensure_web_credentials()
    expected_api_key = get_api_key()

    # 1. X-API-Key header
    if x_api_key and expected_api_key and hmac.compare_digest(x_api_key.strip(), expected_api_key):
        return {"username": get_web_username(), "auth_type": "api_key"}

    # 2. Authorization: Bearer <api_key>
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer = parts[1].strip()
            if expected_api_key and hmac.compare_digest(bearer, expected_api_key):
                return {"username": get_web_username(), "auth_type": "api_key"}
            # Also accept a valid session token as Bearer if needed
            session_payload = verify_session_token(bearer)
            if session_payload:
                return {"username": session_payload["u"], "auth_type": "session"}

    # 3. HttpOnly Session Cookie
    session_payload = verify_session_token(session_cookie)
    if session_payload:
        return {"username": session_payload["u"], "auth_type": "session"}

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未登录或 API Key 无效",
    )


def require_auth(
    tg115_session: Optional[str] = Cookie(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> Dict:
    return _verify_credentials(tg115_session, x_api_key, authorization)


def require_auth_sse(
    tg115_session: Optional[str] = Cookie(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> Dict:
    """Authenticate SSE endpoints strictly via Cookie or Header (query `?api_key=` removed for security)."""
    return _verify_credentials(tg115_session, x_api_key, authorization)
