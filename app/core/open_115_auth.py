# -*- coding: utf-8 -*-
"""115 OpenAPI auth, rate-limit cooldown, HTTP session/transport, and token lifecycle mixin."""

import base64
from datetime import datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
import os
import re
import sys
import threading
import time
from typing import Optional

import qrcode
import requests
from requests.adapters import HTTPAdapter
from telegram.helpers import escape_markdown

import init
from app.utils.message_queue import add_task_to_queue

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post

DEFAULT_HTTP_TIMEOUT = (10, 30)
RATE_LIMIT_COOLDOWN_SECONDS = 60.0
RATE_LIMIT_ERROR_CODES = (770004, 429)
RATE_LIMIT_MESSAGE_HINTS = ("已达到当前访问上限",)

_rate_limit_cooldown_lock = threading.Lock()
_rate_limited_until: float = 0.0
_rate_limit_last_code: int = 770004
_rate_limit_last_message: str = ""


def _get_facade_attr(name: str, default):
    """允许测试通过 patch('app.core.open_115.<name>') 无缝拦截子模块调用。"""
    facade = sys.modules.get("app.core.open_115")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


class NonRetryableAPIError(Exception):
    """无需由 handle_token_expiry 重复重试的业务错误（如已处理过的 10008 重复任务错误）。"""

    def __init__(self, message: str, code=None, response=None):
        super().__init__(message)
        self.code = code
        self.response = response


class RateLimitAPIError(NonRetryableAPIError):
    """115 开放平台触发访问上限 / 限流错误（如 code=770004 或 HTTP 429），严禁重试。"""

    DEFAULT_CODE = 770004

    def __init__(self, message: str = None, code=DEFAULT_CODE, api_message: str = "", response=None):
        self.api_message = str(api_message or "")
        effective_code = self.DEFAULT_CODE if code is None else code
        if not message:
            message = (
                f"115 开放平台触发访问上限（code: {effective_code}），"
                "请稍后再试或排查同账号其他 115 应用的调用频率"
            )
        super().__init__(message, code=effective_code, response=response)


def _parse_api_code(raw_code):
    if isinstance(raw_code, bool) or raw_code is None:
        return None
    if isinstance(raw_code, int):
        return raw_code
    if isinstance(raw_code, str):
        s = raw_code.strip()
        if s.lstrip("-").isdigit():
            return int(s)
    return None


def _is_rate_limit_response(result, status_code=None) -> bool:
    """统一判定 115 API 响应是否命中访问上限 / 频率限制（code=770004、HTTP 429 或特定文案）。"""
    if status_code == 429:
        return True
    if not isinstance(result, dict):
        return False

    code = _parse_api_code(result.get("code"))
    if code is None:
        code = _parse_api_code(result.get("errno"))
    if code in RATE_LIMIT_ERROR_CODES:
        return True

    if result.get("state") is True and (code is None or code == 0):
        return False

    msg = str(result.get("message") or result.get("error") or "")
    if msg and any(hint in msg for hint in RATE_LIMIT_MESSAGE_HINTS):
        return True
    return False


is_rate_limit_response = _is_rate_limit_response


def reset_rate_limit_cooldown() -> None:
    """重置全局 770004/429 熔断冷却窗口（供单测或人工恢复使用）。"""
    global _rate_limited_until, _rate_limit_last_code, _rate_limit_last_message
    with _rate_limit_cooldown_lock:
        _rate_limited_until = 0.0
        _rate_limit_last_code = RateLimitAPIError.DEFAULT_CODE
        _rate_limit_last_message = ""


def _trigger_rate_limit_cooldown(
    code: int,
    api_message: str = "",
    cooldown_seconds: float = RATE_LIMIT_COOLDOWN_SECONDS,
) -> None:
    global _rate_limited_until, _rate_limit_last_code, _rate_limit_last_message
    until = time.monotonic() + max(0.0, float(cooldown_seconds))
    with _rate_limit_cooldown_lock:
        if until > _rate_limited_until:
            _rate_limited_until = until
        _rate_limit_last_code = int(code) if code is not None else RateLimitAPIError.DEFAULT_CODE
        _rate_limit_last_message = str(api_message or "")


def _check_rate_limit_cooldown() -> None:
    with _rate_limit_cooldown_lock:
        remaining = _rate_limited_until - time.monotonic()
        if remaining > 0:
            code = _rate_limit_last_code
            api_msg = _rate_limit_last_message
        else:
            return
    if getattr(init, "logger", None):
        init.logger.warn(
            f"[API] 处于 115 访问上限冷却窗口（剩余 {remaining:.1f}s），跳过外部请求直接熔断 (code={code})"
        )
    raise RateLimitAPIError(code=code, api_message=api_msg)


def _raise_if_rate_limited(result, status_code=None) -> None:
    """若命中 115 开放平台访问上限，触发进程级冷却窗口并立即抛出不可重试的 RateLimitAPIError。"""
    if not _is_rate_limit_response(result, status_code=status_code):
        return

    code = None
    api_message = ""
    if isinstance(result, dict):
        code = _parse_api_code(result.get("code"))
        if code is None:
            code = _parse_api_code(result.get("errno"))
        api_message = str(result.get("message") or result.get("error") or "")
    elif result is not None:
        api_message = str(result)

    if code is None or code == 0:
        code = 429 if status_code == 429 else RateLimitAPIError.DEFAULT_CODE

    _trigger_rate_limit_cooldown(code=code, api_message=api_message)
    if getattr(init, "logger", None):
        init.logger.warn(
            f"[API] 115 开放平台触发访问上限 (code={code}, http_status={status_code}): {api_message}"
        )
    raise RateLimitAPIError(code=code, api_message=api_message, response=result)


def handle_token_expiry(func):
    """装饰器：统一处理API调用中的token过期情况（带快照防并发重复刷新）"""

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        max_retries = 2  # 最大重试次数
        response = None
        for attempt in range(max_retries):
            try:
                used_token = getattr(self, "access_token", "")
                response = func(self, *args, **kwargs)

                if isinstance(response, dict):
                    _raise_if_rate_limited(response)
                if isinstance(response, dict) and "code" in response:
                    if response["code"] == 40140125:
                        if attempt < max_retries - 1:
                            init.logger.info("Token需要刷新，正在重试...")
                            if self.refresh_access_token(failed_access_token=used_token):
                                continue
                            init.logger.warn("Token刷新失败，请发送 /auth 重新扫码授权！")
                            return None
                        else:
                            init.logger.warn("Token刷新后仍然失败")
                            return None
                    elif response["code"] in [40140116, 40140119]:
                        init.logger.warn("Access token 已过期，请重新授权！")
                        return None
                    elif response["code"] == 40140118:
                        init.logger.warn("开发者认证已过期，请到115开放平台重新授权！")
                        return None
                    elif response["code"] == 40140110:
                        init.logger.warn("应用已过期，请到115开放平台重新授权！")
                        return None
                    elif response["code"] == 40140109:
                        init.logger.warn("应用被停用，请到115开放平台查询详细信息！")
                        return None
                    elif response["code"] == 40140108:
                        init.logger.warn("应用审核未通过，请稍后再试！")
                        return None

                return response

            except (NonRetryableAPIError, ValueError):
                raise
            except Exception as e:
                if attempt < max_retries - 1:
                    init.logger.warn(f"API调用失败，正在重试: {e}")
                    continue
                else:
                    init.logger.warn(f"API调用最终失败: {e}")
                    raise

        return response

    return wrapper


class OpenAPI115AuthMixin:
    """115 OpenAPI 认证、会话连接池、限速与账号信息 Mixin。"""

    @staticmethod
    def _build_http_session() -> requests.Session:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    def _init_runtime_state(self) -> None:
        self.access_token = ""
        self.refresh_token = ""
        self.base_url = "https://proapi.115.com"
        self._token_lock = threading.RLock()
        self._rate_limit_lock = threading.Lock()
        self._last_request_time = 0.0
        self._rate_limit_interval = 1.0  # 秒
        self._offline_page1_cache_lock = threading.Lock()
        self._offline_page1_cache_ts = 0.0
        self._offline_page1_cache_data = None
        self._offline_page1_cache_ttl = 3.0  # 秒
        self._session = self._build_http_session()

    @classmethod
    def create_empty(cls):
        """创建已完成全部锁与连接池初始化、空 Token 且零磁盘/网络/扫码副作用的实例。"""
        instance = cls.__new__(cls)
        instance._init_runtime_state()
        return instance

    def _get_token_lock(self) -> threading.RLock:
        lock = getattr(self, "_token_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._token_lock = lock
        return lock

    def _get_session(self) -> requests.Session:
        session = getattr(self, "_session", None)
        if session is None:
            session = self._build_http_session()
            self._session = session
        return session

    def _http_get(self, url: str, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_HTTP_TIMEOUT)
        if requests.get is not _ORIG_REQUESTS_GET:
            return requests.get(url, **kwargs)
        return self._get_session().get(url, **kwargs)

    def _http_post(self, url: str, **kwargs):
        kwargs.setdefault("timeout", DEFAULT_HTTP_TIMEOUT)
        if requests.post is not _ORIG_REQUESTS_POST:
            return requests.post(url, **kwargs)
        return self._get_session().post(url, **kwargs)

    def set_tokens(self, access_token: str, refresh_token: str, persist: bool = True) -> None:
        """持 _token_lock 原子更新内存 Token，并在 persist=True 时以 0o600 原子写入 TOKEN_FILE。"""
        with self._get_token_lock():
            self.access_token = str(access_token or "").strip()
            self.refresh_token = str(refresh_token or "").strip()
            if persist:
                self.save_token_to_file(self.access_token, self.refresh_token, init.TOKEN_FILE)

    def get_token(self):
        """从本地 TOKEN_FILE 或 config.yaml 加载已有 Token（绝不在 __init__ 内同步调 auth_pkce 阻塞）。"""
        with self._get_token_lock():
            if self.refresh_token and self.access_token:
                return
            if os.path.exists(init.TOKEN_FILE):
                file_access, file_refresh = self._load_token_from_file()
                if file_access or file_refresh:
                    self.access_token = file_access
                    self.refresh_token = file_refresh
                    return

            _access_token = str((init.bot_config or {}).get("access_token") or "").strip()
            _refresh_token = str((init.bot_config or {}).get("refresh_token") or "").strip()
            if (
                _access_token
                and _refresh_token
                and _access_token.lower() != "your_access_token"
                and _refresh_token.lower() != "your_refresh_token"
            ):
                if getattr(init, "logger", None):
                    init.logger.info("使用配置文件中的access_token和refresh_token")
                self.set_tokens(_access_token, _refresh_token, persist=True)

    def auth_pkce(self, sub_user, app_id) -> bool:
        """执行 115 PKCE 二维码授权；仅成功换取并写入新 Token 时返回 True，超时/过期/失败返回 False。"""
        header = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": init.USER_AGENT,
        }
        verifier, challenge = self.get_challenge()
        data = {
            "client_id": app_id,
            "code_challenge": challenge,
            "code_challenge_method": "sha256",
        }
        try:
            response = self._http_post(
                "https://passportapi.115.com/open/authDeviceCode",
                headers=header,
                data=data,
                timeout=DEFAULT_HTTP_TIMEOUT,
            )
            try:
                res = response.json()
            except Exception:
                res = {"code": response.status_code, "message": getattr(response, "text", "")}
        except RateLimitAPIError:
            raise
        except Exception as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"获取二维码请求异常: {e}")
            return False

        _raise_if_rate_limited(res, status_code=response.status_code)
        if response.status_code == 200 and isinstance(res, dict) and isinstance(res.get("data"), dict):
            uid = res["data"].get("uid")
            check_time = res["data"].get("time")
            qr_data = res["data"].get("qrcode")
            sign = res["data"].get("sign")
            if not (uid and qr_data):
                if getattr(init, "logger", None):
                    init.logger.warn(f"获取二维码数据不完整: {res}")
                return False
        else:
            if getattr(init, "logger", None):
                init.logger.warn(f"获取二维码失败: {response.status_code} - {getattr(response, 'text', '')}")
            return False

        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(qr_data)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white")
        save_path = os.path.join(init.IMAGE_PATH, "qrcode.png")
        os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
        if os.path.exists(save_path):
            os.remove(save_path)
        img.save(save_path)

        enqueue_fn = _get_facade_attr("add_task_to_queue", add_task_to_queue)
        enqueue_fn(sub_user, save_path, "请用115APP扫码授权！")

        time.sleep(5)
        params = {
            "uid": uid,
            "time": check_time,
            "sign": sign,
        }
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            try:
                response = self._http_get(
                    "https://qrcodeapi.115.com/get/status/",
                    params=params,
                    timeout=DEFAULT_HTTP_TIMEOUT,
                )
                try:
                    res = response.json()
                except Exception:
                    res = {"code": response.status_code, "message": getattr(response, "text", "")}
            except RateLimitAPIError:
                raise
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"查询二维码扫码状态异常: {e}")
                time.sleep(2)
                continue

            _raise_if_rate_limited(res, status_code=response.status_code)
            if response.status_code == 200:
                if isinstance(res, dict) and res.get("state") == 0:
                    if getattr(init, "logger", None):
                        init.logger.info("二维码已失效...")
                    return False
                status_data = res.get("data") if isinstance(res, dict) else None
                if not isinstance(status_data, dict) or status_data.get("status") is None:
                    if getattr(init, "logger", None):
                        init.logger.info("等待扫码...")
                    time.sleep(2)
                    continue
                if status_data["status"] == 1:
                    time.sleep(1)
                    continue
                elif status_data["status"] == 2:
                    if getattr(init, "logger", None):
                        init.logger.info("二维码扫码成功，正在获取access_token...")
                    time.sleep(1)
                    try:
                        token_resp = self._http_post(
                            "https://passportapi.115.com/open/deviceCodeToToken",
                            headers=header,
                            data={
                                "uid": uid,
                                "code_verifier": verifier,
                            },
                            timeout=DEFAULT_HTTP_TIMEOUT,
                        )
                        try:
                            token_res = token_resp.json()
                        except Exception:
                            token_res = {"code": token_resp.status_code, "message": getattr(token_resp, "text", "")}
                    except RateLimitAPIError:
                        raise
                    except Exception as e:
                        if getattr(init, "logger", None):
                            init.logger.warn(f"换取 access_token 请求异常: {e}")
                        break

                    _raise_if_rate_limited(token_res, status_code=token_resp.status_code)
                    token_data = token_res.get("data") if isinstance(token_res, dict) else None
                    if (
                        token_resp.status_code == 200
                        and isinstance(token_data, dict)
                        and token_data.get("access_token")
                        and token_data.get("refresh_token")
                    ):
                        self.expires_in = token_data.get("expires_in")
                        self.set_tokens(token_data["access_token"], token_data["refresh_token"], persist=True)
                        if getattr(init, "logger", None):
                            init.logger.info("access_token获取成功！")
                        return True
                    else:
                        if getattr(init, "logger", None):
                            init.logger.warn(f"换取 access_token 失败，退出扫码轮询: {token_res}")
                        break
                else:
                    time.sleep(2)
            else:
                time.sleep(2)

        if getattr(init, "logger", None):
            init.logger.warn("二维码扫码授权未完成或已超时")
        return False

    def _load_token_from_file(self):
        if os.path.exists(init.TOKEN_FILE):
            try:
                with open(init.TOKEN_FILE, "r", encoding="utf-8") as f:
                    tokens = json.load(f)
                    if isinstance(tokens, dict):
                        return tokens.get("access_token", ""), tokens.get("refresh_token", "")
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"读取Token文件失败: {e}")
        return "", ""

    def refresh_access_token(self, failed_access_token: Optional[str] = None) -> bool:
        """持 _token_lock 串行刷新 Access Token，双检去重防止并发重复刷新导致旧 refresh_token 失效。"""
        with self._get_token_lock():
            if (
                failed_access_token is not None
                and self.access_token
                and self.access_token != failed_access_token
            ):
                if getattr(init, "logger", None):
                    init.logger.info("检测到内存中 Access token 已更新，跳过重复刷新")
                return True

            file_access_token, file_refresh_token = self._load_token_from_file()
            if file_refresh_token and file_refresh_token != self.refresh_token:
                if getattr(init, "logger", None):
                    init.logger.info("发现本地Token文件已更新，加载新Token...")
                self.access_token = file_access_token
                self.refresh_token = file_refresh_token
                return True

            if not self.refresh_token:
                if not file_refresh_token:
                    if getattr(init, "logger", None):
                        init.logger.warn("请先进行授权，获取refresh_token！")
                    enqueue_fn = _get_facade_attr("add_task_to_queue", add_task_to_queue)
                    enqueue_fn(
                        init.get_primary_user(),
                        f"{init.IMAGE_PATH}/male023.png",
                        "请先进行授权，获取refresh_token！",
                    )
                    return False
                self.access_token = file_access_token
                self.refresh_token = file_refresh_token

            header = {
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": init.USER_AGENT,
            }
            url = "https://passportapi.115.com/open/refreshToken"
            data = {"refresh_token": self.refresh_token}
            try:
                response = self._http_post(url, headers=header, data=data, timeout=DEFAULT_HTTP_TIMEOUT)
                try:
                    res = response.json()
                except Exception:
                    res = {"code": response.status_code, "message": getattr(response, "text", "")}
            except RateLimitAPIError:
                raise
            except Exception as e:
                if getattr(init, "logger", None):
                    init.logger.warn(f"Access token 刷新请求失败: {e}")
                return False
            _raise_if_rate_limited(res, status_code=response.status_code)
            token_data = res.get("data") if isinstance(res, dict) else None
            if (
                response.status_code == 200
                and isinstance(token_data, dict)
                and token_data.get("access_token")
                and token_data.get("refresh_token")
            ):
                self.set_tokens(token_data["access_token"], token_data["refresh_token"], persist=True)
                if getattr(init, "logger", None):
                    init.logger.info("Access token 更新成功.")
                return True
            else:
                if getattr(init, "logger", None):
                    init.logger.warn(f"Access token 更新失败: {res}")
                return False

    def _get_headers(self):
        with self._get_token_lock():
            token = self.access_token
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": init.USER_AGENT,
        }

    def _make_api_request(self, method: str, url: str, params=None, data=None, headers=None):
        """统一的API请求方法（含全局 770004 冷却熔断、monotonic 限速、连接池与超时保护）"""
        _check_rate_limit_cooldown()

        if headers is None:
            headers = self._get_headers()

        with self._rate_limit_lock:
            current_time = time.monotonic()
            if self._last_request_time > 0:
                time_since_last_request = current_time - self._last_request_time
                if time_since_last_request < self._rate_limit_interval:
                    sleep_time = self._rate_limit_interval - time_since_last_request
                    init.logger.debug(f"[Rate Limit] Waiting {sleep_time:.2f}s to respect 1 req/s limit")
                    time.sleep(sleep_time)
            self._last_request_time = time.monotonic()

        url_path = url.replace(self.base_url, "")
        if params:
            param_str = "&".join([f"{k}={v}" for k, v in params.items()])
            init.logger.info(f"[API] {method} {url_path}?{param_str}")
        else:
            init.logger.info(f"[API] {method} {url_path}")

        is_debug = getattr(getattr(init.logger, "logger", None), "level", 20) <= 10
        is_sensitive_endpoint = "/open/upload/get_token" in url_path

        if is_debug:
            init.logger.debug("═" * 50)
            init.logger.debug(f"➤ {method.upper()} {url}")
            if params:
                param_lines = [f"{k}={v}" for k, v in params.items()]
                init.logger.debug(f"  Query: {', '.join(param_lines)}")
            if data:
                init.logger.debug(f"  Data: {data}")

        if method.upper() == "GET":
            response = self._http_get(url, headers=headers, params=params, timeout=DEFAULT_HTTP_TIMEOUT)
        elif method.upper() == "POST":
            response = self._http_post(url, headers=headers, data=data, timeout=DEFAULT_HTTP_TIMEOUT)
        else:
            raise ValueError(f"不支持的HTTP方法: {method}")

        elapsed_obj = getattr(response, "elapsed", None)
        elapsed_ms = int(elapsed_obj.total_seconds() * 1000) if elapsed_obj is not None else 0

        status_icon = "✓" if response.status_code == 200 else "✗"
        init.logger.info(f"[API] {status_icon} {response.status_code} ({elapsed_ms}ms)")

        if is_debug:
            init.logger.debug(f"✓ Status: {response.status_code} {getattr(response, 'reason', '')} ({elapsed_ms}ms)")

        if response.status_code == 200:
            result = response.json()

            if is_debug:
                if is_sensitive_endpoint:
                    init.logger.debug("  Response: <redacted upload credentials>")
                else:
                    try:
                        formatted_json = json.dumps(result, indent=2, ensure_ascii=False)
                        if len(formatted_json) > 2000:
                            formatted_json = formatted_json[:2000] + "\n  ... (truncated)"
                        init.logger.debug(f"  Response:\n{formatted_json}")
                    except Exception:
                        init.logger.debug(f"  Response: {result}")
                init.logger.debug("═" * 50)

            _raise_if_rate_limited(result, status_code=response.status_code)
            return result
        else:
            resp_text = getattr(response, "text", "")
            init.logger.warn(f"API请求失败: {response.status_code} - {resp_text}")
            if is_debug:
                init.logger.debug("═" * 50)
            err_payload = {"code": response.status_code, "message": resp_text}
            try:
                parsed_err = response.json()
                if isinstance(parsed_err, dict):
                    err_payload = parsed_err
            except Exception:
                pass
            _raise_if_rate_limited(err_payload, status_code=response.status_code)
            return {"code": response.status_code, "message": resp_text}

    @handle_token_expiry
    def get_user_info(self):
        """获取用户信息"""
        url = f"{self.base_url}/open/user/info"
        response = self._make_api_request("GET", url)
        _raise_if_rate_limited(response)

        if isinstance(response, dict) and response.get("code") == 0:
            init.logger.info(f"获取用户信息成功: {response}")
            return response["data"]
        else:
            init.logger.warn(f"获取用户信息失败: {response}")
            if isinstance(response, dict) and response.get("code") == 40140125:
                return response
            return None

    def welcome_message(self):
        """欢迎消息"""
        try:
            user_info = self.get_user_info()
            if not isinstance(user_info, dict) or "rt_space_info" not in user_info:
                return "", "", "", ""
            quota_info = self.get_quota_info()
        except RateLimitAPIError as e:
            if getattr(init, "logger", None):
                init.logger.warn(f"生成欢迎消息时触发 115 访问上限，跳过推送: {e}")
            return "", "", "", ""
        user_name = user_info.get("user_name", "")
        rt_space = user_info.get("rt_space_info", {})
        total_space = rt_space.get("all_total", {}).get("size_format", "未知")
        used_space = rt_space.get("all_use", {}).get("size_format", "未知")
        remaining_space = rt_space.get("all_remain", {}).get("size_format", "未知")
        vip_info = user_info.get("vip_info", {})
        expire_date = datetime.fromtimestamp(
            vip_info.get("expire", 0),
            tz=timezone(timedelta(hours=8)),
        ).strftime("%Y-%m-%d %H:%M:%S")
        line1 = escape_markdown(f"👋 [{user_name}]您好， 欢迎使用Telegram-115Bot！", version=2)
        line2 = escape_markdown(f"会员等级：{vip_info.get('level_name', '')}；到期时间：{expire_date}", version=2)
        line3 = escape_markdown(f"总空间：{total_space} 已用：{used_space} 剩余：{remaining_space}", version=2)
        if isinstance(quota_info, dict) and "used" in quota_info and "count" in quota_info:
            quota_text = f"{quota_info['used']}/{quota_info['count']}"
        else:
            quota_text = "未知"
        line4 = escape_markdown(f"离线配额：{quota_text}", version=2)
        return line1, line2, line3, line4

    @staticmethod
    def save_token_to_file(access_token: str, refresh_token: str, file_path: str):
        """将access_token和refresh_token原子写入文件（防止外部热备份拿到半截JSON）"""
        from app.core.config_store import atomic_write_text

        payload = json.dumps({"access_token": access_token, "refresh_token": refresh_token}, ensure_ascii=False)
        atomic_write_text(file_path, payload)
        if init.logger:
            init.logger.info(f"Tokens saved atomically to {file_path}")

    @staticmethod
    def get_challenge():
        random_bytes = os.urandom(64)
        verifier = base64.urlsafe_b64encode(random_bytes).rstrip(b"=").decode("utf-8")
        verifier = re.sub(r"[^A-Za-z0-9\-._~]", "", verifier)[:64]
        sha256_hash = hashlib.sha256(verifier.encode("utf-8")).digest()
        challenge = base64.urlsafe_b64encode(sha256_hash).rstrip(b"=").decode("utf-8")
        return verifier, challenge
