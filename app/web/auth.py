# -*- coding: utf-8 -*-
"""Authentication for Web UI (PBKDF2 password + HttpOnly HMAC session cookie) and REST API (Bearer / X-API-Key)."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Cookie, Header, HTTPException, Request, Response, status

import init
from app.core.config_store import atomic_write_text, is_system_initialized
from app.utils.bot_settings import get_setting, set_setting
from app.web.config import get_web_config

SESSION_COOKIE_NAME = "tg115_session"
SESSION_TTL_SECONDS = 30 * 86400
PBKDF2_ITERATIONS = 200_000
BOOTSTRAP_PASSWORD_FILENAME = ".web_initial_password"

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


def _safe_compare_digest(a: str, b: str) -> bool:
    """Constant-time string comparison encoded as UTF-8 bytes (safe for non-ASCII usernames/tokens)."""
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def get_bootstrap_password_file_path() -> str:
    """Return owner-only (0o600) file path for one-time auto-generated initial Web password."""
    cfg_file = getattr(init, "CONFIG_FILE", None)
    if cfg_file:
        cfg_dir = os.path.dirname(os.path.abspath(str(cfg_file)))
    else:
        cfg_dir = os.path.abspath(str(getattr(init, "CONFIG", "config") or "config"))
    return os.path.join(cfg_dir, BOOTSTRAP_PASSWORD_FILENAME)


def clear_bootstrap_password_file() -> bool:
    """Remove the one-time initial password file if present."""
    path = get_bootstrap_password_file_path()
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError as e:
        if init.logger:
            init.logger.warn(f"清理初始密码文件失败 ({path}): {e}")
    return False


def _web_cfg_dict() -> Dict:
    cfg = getattr(init, "bot_config", None) or {}
    raw = cfg.get("web") if isinstance(cfg, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _sync_web_fields_to_config(**fields) -> None:
    """Atomically persist Web auth fields to config.yaml; propagate any write failure (never silent)."""
    from app.core.config_store import update_config_fields

    def _mut(cfg):
        web = cfg.setdefault("web", {})
        for k, v in fields.items():
            if v is not None:
                web[k] = v

    update_config_fields(_mut)


def _safe_sync_sqlite_setting(key: str, value: str, *, context_desc: str = "") -> None:
    """Best-effort sync of authoritative YAML auth state into SQLite cache (never blocks login on SQLite write errors)."""
    try:
        if get_setting(key) != value:
            set_setting(key, value)
    except Exception as cache_err:
        if init.logger:
            hint = f"（{context_desc}）" if context_desc else ""
            init.logger.warn(f"⚠️ 同步 Web 认证字段 {key} 至 SQLite 缓存失败{hint}，将继续以 config.yaml 为真源: {cache_err}")


def _strict_str_field(val: Any) -> str:
    """R9 P1-10: Only accept genuine `str` values; never stringify YAML bool/list/dict credentials."""
    if type(val) is str:
        return val.strip()
    return ""


def _get_or_create_session_secret() -> str:
    cfg_secret = _strict_str_field(_web_cfg_dict().get("session_secret"))
    if cfg_secret:
        _safe_sync_sqlite_setting(WEB_SESSION_SECRET_KEY, cfg_secret, context_desc="session_secret")
        return cfg_secret
    try:
        stored = _strict_str_field(get_setting(WEB_SESSION_SECRET_KEY))
    except Exception:
        stored = ""
    if stored:
        return stored
    secret = secrets.token_hex(32)
    _sync_web_fields_to_config(session_secret=secret)
    _safe_sync_sqlite_setting(WEB_SESSION_SECRET_KEY, secret, context_desc="new session_secret")
    return str(secret)


def get_web_username() -> str:
    cfg_user = _strict_str_field(_web_cfg_dict().get("username"))
    if cfg_user:
        return cfg_user
    try:
        stored = _strict_str_field(get_setting(WEB_USERNAME_KEY))
    except Exception:
        stored = ""
    if stored:
        return stored
    return get_web_config()["username"]


def ensure_web_credentials(*, allow_auto_generate_password: bool = True) -> Dict[str, Optional[str]]:
    """
    Ensure username, PBKDF2 password hash, session secret, and API Key exist.
    Prefers `config.yaml` (`web.password_hash` / `web.api_key`) as the authoritative source,
    persisting YAML atomically BEFORE updating SQLite cache.
    SQLite cache repair is degradable (logs warning on failure) so persistent SQLite errors
    NEVER lock out administrators after YAML credentials are committed (R4 P1-11).
    """
    cfg = get_web_config()
    web_raw = _web_cfg_dict()
    generated_password: Optional[str] = None
    bootstrap_password_file: Optional[str] = None

    try:
        stored_user = _strict_str_field(get_setting(WEB_USERNAME_KEY))
    except Exception:
        stored_user = ""
    username = _strict_str_field(web_raw.get("username")) or stored_user or cfg["username"] or "admin"
    _safe_sync_sqlite_setting(WEB_USERNAME_KEY, username, context_desc="username")

    try:
        stored_pwd_hash = _strict_str_field(get_setting(WEB_PASSWORD_HASH_KEY))
    except Exception:
        stored_pwd_hash = ""
    pwd_hash = _strict_str_field(web_raw.get("password_hash")) or stored_pwd_hash
    if not pwd_hash:
        raw_pwd = cfg["password"]
        if raw_pwd and raw_pwd.lower() not in _PLACEHOLDER_PASSWORDS:
            pwd_hash = hash_password(raw_pwd)
            _sync_web_fields_to_config(username=username, password="", password_hash=pwd_hash, initialized=True)
            _safe_sync_sqlite_setting(WEB_PASSWORD_HASH_KEY, pwd_hash, context_desc="legacy password migration")
        elif allow_auto_generate_password:
            generated_password = secrets.token_urlsafe(12)
            pwd_hash = hash_password(generated_password)
            bootstrap_password_file = get_bootstrap_password_file_path()
            bootstrap_content = (
                "# Telegram-115Bot 一次性 Web 初始登录凭据（权限 0600，登录成功或改密后自动删除）\n"
                f"username={username}\n"
                f"password={generated_password}\n"
            )
            # 先将一次性初始密码原子落盘（0o600），确认写盘成功后再提交 YAML 哈希与 initialized=True；
            # 仅当 YAML 提交本身失败时才清理领取文件！若 YAML 提交成功后 SQLite 缓存写失败，
            # 必须保留 .web_initial_password 领取文件并告警，彻底杜绝管理员自锁！
            atomic_write_text(bootstrap_password_file, bootstrap_content)
            try:
                _sync_web_fields_to_config(username=username, password="", password_hash=pwd_hash, initialized=True)
            except Exception:
                clear_bootstrap_password_file()
                raise
            try:
                set_setting(WEB_PASSWORD_HASH_KEY, pwd_hash)
            except Exception as cache_err:
                if init.logger:
                    init.logger.warn(
                        f"⚠️ 初始 Web 密码哈希已提交至 config.yaml，但写入 SQLite 缓存失败"
                        f"（已保留 {bootstrap_password_file} 供领取登录，待下次登录/重启自动修复缓存）: {cache_err}"
                    )
            # Never emit plaintext password to stderr or application logs!
            try:
                print(
                    f"[Telegram-115Bot] 已为 Web 账号「{username}」生成一次性初始密码并写入受限文件（0600）: "
                    f"{bootstrap_password_file}（登录成功或修改密码后自动删除）",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass
            if init.logger:
                init.logger.warn(
                    f"⚠️ 未在 config.yaml 配置 web.password，已为 Web 账号「{username}」自动生成一次性初始密码"
                    f"并保存至受限文件 {bootstrap_password_file}（权限 0600，未输出明文；登录或改密后自动删除）"
                )
    else:
        # 已有 YAML 哈希分支的 SQLite 缓存修复可安全降级，绝不因缓存写失败阻断正常密码验证与登录！
        _safe_sync_sqlite_setting(WEB_PASSWORD_HASH_KEY, pwd_hash, context_desc="existing YAML password_hash cache repair")

    _get_or_create_session_secret()

    raw_yaml_api_key = web_raw.get("api_key")
    api_key = _strict_str_field(raw_yaml_api_key)
    if api_key.lower() in _PLACEHOLDER_API_KEYS:
        api_key = ""
    if not api_key:
        try:
            api_key = _strict_str_field(get_setting(WEB_API_KEY_KEY))
        except Exception:
            api_key = ""
    if not api_key:
        raw_key = cfg["api_key"]
        if raw_key and raw_key.lower() not in _PLACEHOLDER_API_KEYS:
            api_key = raw_key
        else:
            api_key = f"t115_{secrets.token_hex(20)}"
    if _strict_str_field(raw_yaml_api_key) != api_key:
        _sync_web_fields_to_config(api_key=api_key)
    _safe_sync_sqlite_setting(WEB_API_KEY_KEY, api_key, context_desc="api_key")

    return {
        "username": str(username),
        "api_key": str(api_key),
        "generated_password": generated_password,
        "bootstrap_password_file": bootstrap_password_file,
    }


ensure_web_auth_initialized = ensure_web_credentials


def get_api_key() -> str:
    if not is_system_initialized():
        return ""
    ensure_web_credentials(allow_auto_generate_password=False)
    web_key = _strict_str_field(_web_cfg_dict().get("api_key"))
    if web_key and web_key.lower() not in _PLACEHOLDER_API_KEYS:
        return web_key
    return _strict_str_field(get_setting(WEB_API_KEY_KEY))


def rotate_session_secret() -> str:
    """Atomically persist a new `web.session_secret` BEFORE updating SQLite to revoke all active sessions."""
    new_secret = secrets.token_hex(32)
    _sync_web_fields_to_config(session_secret=new_secret)
    set_setting(WEB_SESSION_SECRET_KEY, new_secret)
    return new_secret


def rotate_api_key() -> str:
    """Atomically persist a new `web.api_key` BEFORE updating SQLite cache."""
    ensure_web_credentials(allow_auto_generate_password=False)
    new_key = f"t115_{secrets.token_hex(20)}"
    _sync_web_fields_to_config(api_key=new_key)
    set_setting(WEB_API_KEY_KEY, new_key)
    return new_key


def update_web_password(new_password: str, new_username: Optional[str] = None) -> None:
    if not new_password or len(new_password) < 6:
        raise ValueError("新密码长度不能少于 6 位")
    ensure_web_credentials(allow_auto_generate_password=False)
    final_user = (new_username or "").strip() or get_web_username()
    new_hash = hash_password(new_password)
    new_secret = secrets.token_hex(32)
    # Persist authoritative YAML config FIRST; abort without touching SQLite if persistence fails
    _sync_web_fields_to_config(
        username=final_user,
        password="",
        password_hash=new_hash,
        session_secret=new_secret,
        initialized=True,
    )
    set_setting(WEB_USERNAME_KEY, final_user)
    set_setting(WEB_PASSWORD_HASH_KEY, new_hash)
    set_setting(WEB_SESSION_SECRET_KEY, new_secret)
    clear_bootstrap_password_file()


def apply_imported_web_credentials() -> None:
    """
    Sync already-hashed web auth fields from imported `init.bot_config['web']` into SQLite cache.
    Plaintext passwords are hashed BEFORE atomic YAML write in `import_config_yaml`; if a direct caller
    still passes plaintext `web.password` or changes credentials without rotating `session_secret`,
    unconditionally force-rotate `session_secret` and persist atomically WITHOUT swallowing write errors.
    """
    web_raw = _web_cfg_dict()
    need_persist = False
    updates: Dict[str, str] = {}

    old_user = _strict_str_field(get_setting(WEB_USERNAME_KEY))
    old_hash = _strict_str_field(get_setting(WEB_PASSWORD_HASH_KEY))
    old_secret = _strict_str_field(get_setting(WEB_SESSION_SECRET_KEY))

    new_user = _strict_str_field(web_raw.get("username"))
    if new_user:
        set_setting(WEB_USERNAME_KEY, new_user)

    new_hash = ""
    raw_pwd_hash = _strict_str_field(web_raw.get("password_hash"))
    raw_pwd_plain = _strict_str_field(web_raw.get("password"))
    if raw_pwd_hash:
        new_hash = raw_pwd_hash
        set_setting(WEB_PASSWORD_HASH_KEY, new_hash)
        if raw_pwd_plain:
            updates["password"] = ""
            need_persist = True
    elif raw_pwd_plain and raw_pwd_plain.lower() not in _PLACEHOLDER_PASSWORDS:
        new_hash = hash_password(raw_pwd_plain)
        updates["password_hash"] = new_hash
        updates["password"] = ""
        need_persist = True
        set_setting(WEB_PASSWORD_HASH_KEY, new_hash)

    creds_changed = bool(
        (new_user and old_user and new_user != old_user)
        or (new_hash and old_hash and new_hash != old_hash)
    )
    incoming_secret = _strict_str_field(web_raw.get("session_secret"))
    if creds_changed and (not incoming_secret or (old_secret and incoming_secret == old_secret)):
        incoming_secret = secrets.token_hex(32)
        updates["session_secret"] = incoming_secret
        need_persist = True

    if incoming_secret:
        set_setting(WEB_SESSION_SECRET_KEY, incoming_secret)
    raw_imp_api_key = _strict_str_field(web_raw.get("api_key"))
    if raw_imp_api_key and raw_imp_api_key.lower() not in _PLACEHOLDER_API_KEYS:
        set_setting(WEB_API_KEY_KEY, raw_imp_api_key)

    if need_persist:
        _sync_web_fields_to_config(**updates)


def authenticate_user(username: str, password: str) -> bool:
    if not is_system_initialized():
        return False
    ensure_web_credentials()
    expected_user = get_web_username()
    stored_hash = _strict_str_field(_web_cfg_dict().get("password_hash")) or _strict_str_field(
        get_setting(WEB_PASSWORD_HASH_KEY)
    )
    user_ok = _safe_compare_digest(str(username or "").strip(), expected_user)
    # Always run PBKDF2 against a valid dummy hash when username does not match to eliminate timing oracle
    target_hash = stored_hash if (user_ok and stored_hash) else _DUMMY_PASSWORD_HASH
    pwd_ok = verify_password(password or "", target_hash)
    ok = bool(user_ok and pwd_ok)
    if ok:
        clear_bootstrap_password_file()
    return ok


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
        if not _safe_compare_digest(sig_b64, expected_sig):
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
    if x_api_key and expected_api_key and _safe_compare_digest(x_api_key.strip(), expected_api_key):
        return {"username": get_web_username(), "auth_type": "api_key"}

    # 2. Authorization: Bearer <api_key>
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            bearer = parts[1].strip()
            if expected_api_key and _safe_compare_digest(bearer, expected_api_key):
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
