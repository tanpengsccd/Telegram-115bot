# -*- coding: utf-8 -*-
"""Unified Telegram document downloader supporting Bot API (<=19.5MB) and Telethon Bot MTProto (<100MB)."""

import asyncio
import os
import re
from typing import Any, Callable, Dict, Optional, Tuple
from weakref import WeakKeyDictionary

from telethon import TelegramClient, utils as telethon_utils

import init

BOT_API_SAFE_DOWNLOAD_BYTES = int(19.5 * 1024 * 1024)
MAX_ARCHIVE_SIZE_BYTES = 100 * 1024 * 1024
MTPROTO_MAX_CONCURRENT_DOWNLOADS = 2
MTPROTO_DOWNLOAD_TIMEOUT_SEC = 180.0

_BOT_URL_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")


class FileTooLargeError(ValueError):
    """Raised when a Telegram document meets or exceeds the allowed archive size limit."""

    def __init__(self, file_size: int, max_bytes: int = MAX_ARCHIVE_SIZE_BYTES):
        self.file_size = int(file_size)
        self.max_bytes = int(max_bytes)
        size_mb = self.file_size / (1024 * 1024)
        limit_mb = self.max_bytes / (1024 * 1024)
        super().__init__(
            f"当前仅支持小于 {limit_mb:.0f}MB 的压缩包解析（当前文件为 {size_mb:.1f} MB），请精简或拆分后发送。"
        )


class LargeFileDownloadUnavailableError(RuntimeError):
    """Raised when >19.5MB MTProto download is required but tg_api_id / tg_api_hash / bot_token are missing."""


# Per-event-loop state so Telethon client, asyncio.Lock & asyncio.Semaphore never cross event loops
_LOOP_STATE: "WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, Any]]" = WeakKeyDictionary()


def _extract_bot_id(bot_token: str) -> Optional[str]:
    """Extract numeric Telegram bot_id prefix from `bot_token` (`<digits>:<secret>`)."""
    token = str(bot_token or "").strip()
    if ":" not in token:
        return None
    prefix = token.split(":", 1)[0].strip()
    if prefix.isdigit():
        return prefix
    return None


def _read_configured_tg_secrets() -> Tuple[str, str]:
    cfg = getattr(init, "bot_config", None) or {}
    api_hash = str(cfg.get("tg_api_hash") or "").strip()
    bot_token = ""
    try:
        bot_token = str(init.get_bot_token() or "").strip()
    except Exception:
        bot_token = str(cfg.get("bot_token") or "").strip()
    return bot_token, api_hash


def get_bot_mtproto_session_path(bot_token: Optional[str] = None) -> str:
    """Return dedicated per-bot_id Telethon Bot session path inside init.CONFIG (never touches user_session.session)."""
    cfg_dir = getattr(init, "CONFIG", None) or "config"
    os.makedirs(cfg_dir, exist_ok=True)
    if bot_token is None:
        bot_token, _ = _read_configured_tg_secrets()
    bot_id = _extract_bot_id(bot_token or "")
    filename = f"bot_mtproto_{bot_id}.session" if bot_id else "bot_mtproto.session"
    return os.path.join(cfg_dir, filename)


def _get_loop_state() -> Dict[str, Any]:
    loop = asyncio.get_running_loop()
    state = _LOOP_STATE.get(loop)
    if state is None:
        state = {
            "lock": asyncio.Lock(),
            "download_sem": asyncio.Semaphore(MTPROTO_MAX_CONCURRENT_DOWNLOADS),
            "client": None,
            "client_key": None,
            "verified_key": None,
            "client_refs": {},
            "retired_clients": {},
        }
        _LOOP_STATE[loop] = state
    return state


def _redact_secrets(text: str, *, bot_token: str = "", api_hash: str = "") -> str:
    msg = str(text or "")
    for secret in (bot_token, api_hash):
        if secret and secret in msg:
            msg = msg.replace(secret, "***REDACTED***")
    msg = _BOT_URL_TOKEN_RE.sub("bot***REDACTED***", msg)
    return msg


def redact_tg_secrets(text: str) -> str:
    """Public sanitizer: reads bot_token / tg_api_hash from init.bot_config and masks secrets & Bot API URL tokens."""
    bot_token, api_hash = _read_configured_tg_secrets()
    return _redact_secrets(text, bot_token=bot_token, api_hash=api_hash)


def _resolve_mtproto_credentials() -> Tuple[int, str, str]:
    cfg = getattr(init, "bot_config", None) or {}
    raw_api_id = cfg.get("tg_api_id")
    bot_token, api_hash = _read_configured_tg_secrets()

    try:
        api_id = int(str(raw_api_id).strip()) if raw_api_id not in (None, "") else 0
    except (TypeError, ValueError):
        api_id = 0

    if api_id <= 0 or not api_hash or not bot_token:
        raise LargeFileDownloadUnavailableError(
            "文件体积超过 20MB，需要通过 Telegram MTProto 通道下载；"
            "请在 config.yaml 中正确配置 tg_api_id、tg_api_hash 与 bot_token 后重试，"
            "或将文件拆分至 20MB 以内发送。"
        )
    return api_id, api_hash, bot_token


def _remove_session_files(session_path: str) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        p = f"{session_path}{suffix}"
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


async def _verify_client_bot_identity(client: TelegramClient, expected_bot_id: Optional[int]) -> bool:
    """Return True if client's authorized identity matches expected_bot_id (or if check is unavailable in mock)."""
    if expected_bot_id is None:
        return True
    get_me = getattr(client, "get_me", None)
    if not callable(get_me):
        return True
    me = await get_me()
    actual_id = getattr(me, "id", None)
    if isinstance(actual_id, int) and not isinstance(actual_id, bool):
        return actual_id == expected_bot_id
    return True


async def _retire_or_disconnect_client_locked(
    state: Dict[str, Any],
    client: Optional[TelegramClient],
) -> None:
    """若该客户端仍被其他并行下载持有引用，则标记为退休待最后一个使用者释放后再断开，绝不中断并发下载。"""
    if client is None:
        return
    refs_map = state.setdefault("client_refs", {})
    retired_map = state.setdefault("retired_clients", {})
    cid = id(client)
    if refs_map.get(cid, 0) > 0:
        retired_map[cid] = client
        return
    retired_map.pop(cid, None)
    try:
        await client.disconnect()
    except Exception:
        pass


async def _ensure_mtproto_client(
    state: Dict[str, Any],
    api_id: int,
    api_hash: str,
    bot_token: str,
) -> TelegramClient:
    session_path = get_bot_mtproto_session_path(bot_token)
    bot_id_str = _extract_bot_id(bot_token)
    expected_bot_id = int(bot_id_str) if bot_id_str else None
    client_key = (session_path, api_id, api_hash, bot_token)
    client: Optional[TelegramClient] = state.get("client")

    if client is not None and state.get("client_key") != client_key:
        old_client = client
        client = None
        state["client"] = None
        state["client_key"] = None
        state["verified_key"] = None
        await _retire_or_disconnect_client_locked(state, old_client)

    if client is None:
        client = TelegramClient(session_path, api_id, api_hash)
        state["client"] = client
        state["client_key"] = client_key
        state["verified_key"] = None

    if not client.is_connected():
        await client.start(bot_token=bot_token)
        state["verified_key"] = None
    else:
        is_auth = True
        check_fn = getattr(client, "is_user_authorized", None)
        if callable(check_fn):
            try:
                is_auth = bool(await check_fn())
            except Exception:
                is_auth = False
        if not is_auth:
            await client.start(bot_token=bot_token)
            state["verified_key"] = None

    if state.get("verified_key") != client_key:
        if not await _verify_client_bot_identity(client, expected_bot_id):
            if init.logger:
                init.logger.warn("Telethon Bot 会话身份与当前 bot_token 不一致，清理旧 session 并重新登录")
            old_client = client
            state["client"] = None
            state["client_key"] = None
            state["verified_key"] = None
            await _retire_or_disconnect_client_locked(state, old_client)
            _remove_session_files(session_path)
            client = TelegramClient(session_path, api_id, api_hash)
            await client.start(bot_token=bot_token)
            if not await _verify_client_bot_identity(client, expected_bot_id):
                try:
                    await client.disconnect()
                except Exception:
                    pass
                state["client"] = None
                state["client_key"] = None
                state["verified_key"] = None
                raise RuntimeError("MTProto Bot 会话身份与当前 bot_token 不一致，请检查配置。")
            state["client"] = client
            state["client_key"] = client_key
        state["verified_key"] = client_key

    return client


async def _acquire_mtproto_client_locked(
    state: Dict[str, Any],
    api_id: int,
    api_hash: str,
    bot_token: str,
) -> TelegramClient:
    client = await _ensure_mtproto_client(state, api_id, api_hash, bot_token)
    refs_map = state.setdefault("client_refs", {})
    cid = id(client)
    refs_map[cid] = refs_map.get(cid, 0) + 1
    return client


async def _release_mtproto_client_locked(
    state: Dict[str, Any],
    client: Optional[TelegramClient],
    *,
    mark_broken: bool = False,
) -> None:
    if client is None:
        return
    refs_map = state.setdefault("client_refs", {})
    retired_map = state.setdefault("retired_clients", {})
    cid = id(client)

    if mark_broken:
        if state.get("client") is client:
            state["client"] = None
            state["client_key"] = None
            state["verified_key"] = None
        retired_map[cid] = client

    remaining = max(0, refs_map.get(cid, 1) - 1)
    if remaining > 0:
        refs_map[cid] = remaining
        return

    refs_map.pop(cid, None)
    retired_client = retired_map.pop(cid, None)
    if retired_client is not None:
        try:
            await retired_client.disconnect()
        except Exception:
            pass


async def _reset_mtproto_client(
    state: Dict[str, Any],
    *,
    expected_client: Optional[TelegramClient] = None,
) -> None:
    client = state.get("client")
    if expected_client is not None and client is not expected_client:
        return
    state["client"] = None
    state["client_key"] = None
    state["verified_key"] = None
    await _retire_or_disconnect_client_locked(state, client)


async def close_bot_mtproto_client() -> None:
    """Gracefully disconnect the cached Telethon Bot client for the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    state = _LOOP_STATE.get(loop)
    if not state:
        return
    lock: asyncio.Lock = state["lock"]
    async with lock:
        await _reset_mtproto_client(state)


def _is_channel_chat_id(chat_id: int) -> bool:
    """Return True for Telegram supergroup/channel marked IDs (-100xxxxxxxxxx)."""
    return int(chat_id) <= -1000000000000


def _extract_strict_int(val: Any) -> Optional[int]:
    """仅接受严格 Python int（拒绝 bool、float、字符串与 MagicMock）。"""
    return val if type(val) is int else None


def _resolve_message_chat_id(msg: Any) -> Tuple[Optional[int], bool]:
    """
    严格提取 MTProto 消息归属会话 ID，返回 (chat_id_or_None, is_contradictory)：
    - 同时核查 peer_id（经 telethon_utils.get_peer_id 解析）与 chat_id；
    - 任一字段存在但类型非法、或两者均存在却数值矛盾 -> 判为矛盾拒绝；
    - 两者皆缺失 -> 返回 (None, False)，调用方必须 fail-closed 拒绝！
    """
    peer_chat_id: Optional[int] = None
    raw_peer = getattr(msg, "peer_id", None)
    if raw_peer is not None:
        try:
            resolved = telethon_utils.get_peer_id(raw_peer)
            peer_chat_id = _extract_strict_int(resolved)
        except Exception:
            return None, True
        if peer_chat_id is None:
            return None, True

    attr_chat_id: Optional[int] = None
    raw_chat_id = getattr(msg, "chat_id", None)
    if raw_chat_id is not None:
        attr_chat_id = _extract_strict_int(raw_chat_id)
        if attr_chat_id is None:
            return None, True

    if peer_chat_id is not None and attr_chat_id is not None:
        if peer_chat_id != attr_chat_id:
            return None, True
        return peer_chat_id, False
    if peer_chat_id is not None:
        return peer_chat_id, False
    if attr_chat_id is not None:
        return attr_chat_id, False
    return None, False


def validate_fetched_media_message(
    msg: Any,
    *,
    expected_chat_id: int,
    expected_message_id: int,
    media_validator: Optional[Callable[[Any], bool]] = None,
) -> Tuple[bool, str]:
    """
    严格核验 MTProto 查回的候选消息身份（杜绝错 chat、缺失 chat_id、错 message_id 或被篡改媒体放行）：
    1. msg 非空且包含 media；
    2. msg.id 为严格 int 且等于 expected_message_id；
    3. 必须明确存在且一致的 chat_id / peer_id，并严格等于 expected_chat_id；
    4. 若提供 media_validator，则必须返回 True。
    """
    if msg is None or not getattr(msg, "media", None):
        return False, "missing_media"

    exp_msg_id = _extract_strict_int(expected_message_id)
    exp_chat_id = _extract_strict_int(expected_chat_id)
    if exp_msg_id is None or exp_chat_id is None:
        return False, "invalid_expected_ids"

    actual_msg_id = _extract_strict_int(getattr(msg, "id", None))
    if actual_msg_id is None or actual_msg_id != exp_msg_id:
        return False, f"message_id_mismatch:{actual_msg_id!r}!={exp_msg_id}"

    actual_chat_id, contradictory = _resolve_message_chat_id(msg)
    if contradictory or actual_chat_id is None:
        return False, "missing_or_contradictory_chat_id"
    if actual_chat_id != exp_chat_id:
        return False, f"chat_id_mismatch:{actual_chat_id}!={exp_chat_id}"

    if media_validator is not None:
        try:
            if not bool(media_validator(msg)):
                return False, "media_validator_rejected"
        except Exception as e:
            return False, f"media_validator_error:{type(e).__name__}"

    return True, "ok"


_validate_fetched_media_message = validate_fetched_media_message


async def _fetch_media_message(
    client: TelegramClient,
    chat_id: int,
    message_id: int,
    *,
    bot_token: str = "",
    api_hash: str = "",
    media_validator: Optional[Callable[[Any], bool]] = None,
):
    msg = None
    try:
        msg = await client.get_messages(chat_id, ids=message_id)
    except Exception as e:
        if init.logger:
            safe = _redact_secrets(str(e), bot_token=bot_token, api_hash=api_hash)
            init.logger.warn(f"Telethon get_messages(chat_id) 失败: {safe}")
        msg = None

    if isinstance(msg, list):
        msg = msg[0] if msg else None

    if msg is not None:
        valid, reason = validate_fetched_media_message(
            msg,
            expected_chat_id=chat_id,
            expected_message_id=message_id,
            media_validator=media_validator,
        )
        if valid:
            return msg
        if init.logger:
            init.logger.warn(
                f"Telethon get_messages(chat_id) 返回消息未通过严格身份核验 ({reason})，已拒绝使用"
            )

    # Fallback for private chats and basic groups (non -100 channels/supergroups):
    # fetch by global message_id without requiring cached InputPeer, then strictly verify id + chat_id + media_validator.
    if not _is_channel_chat_id(chat_id):
        try:
            msg2 = await client.get_messages(None, ids=message_id)
            if isinstance(msg2, list):
                msg2 = msg2[0] if msg2 else None
            if msg2 is not None:
                valid2, reason2 = validate_fetched_media_message(
                    msg2,
                    expected_chat_id=chat_id,
                    expected_message_id=message_id,
                    media_validator=media_validator,
                )
                if valid2:
                    return msg2
                if init.logger:
                    init.logger.warn(
                        f"Telethon get_messages(None) 回退消息未通过严格身份核验 ({reason2})，已拒绝使用"
                    )
        except Exception as e:
            if init.logger:
                safe = _redact_secrets(str(e), bot_token=bot_token, api_hash=api_hash)
                init.logger.warn(f"Telethon get_messages(None) 回退查询失败: {safe}")

    return None


async def _stream_download_msg_to_path(
    client: TelegramClient,
    msg,
    dest_path: str,
    max_bytes: int,
) -> str:
    """Stream media chunks to disk via client.iter_download(), enforcing max_bytes strictly."""
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    total_written = 0
    try:
        with open(dest_path, "wb") as fp:
            async for chunk in client.iter_download(msg.media):
                if not chunk:
                    continue
                total_written += len(chunk)
                if total_written >= max_bytes:
                    raise FileTooLargeError(total_written, max_bytes=max_bytes)
                fp.write(chunk)
    except BaseException:
        try:
            if os.path.exists(dest_path):
                os.remove(dest_path)
        except OSError:
            pass
        raise

    if not os.path.exists(dest_path):
        raise RuntimeError("MTProto 文件下载完成但目标文件不存在。")
    return dest_path


async def _download_via_telethon_bot(
    dest_path: str,
    *,
    chat_id: int,
    message_id: int,
    max_bytes: int = MAX_ARCHIVE_SIZE_BYTES,
    media_validator: Optional[Callable[[Any], bool]] = None,
) -> str:
    api_id, api_hash, bot_token = _resolve_mtproto_credentials()
    state = _get_loop_state()
    lock: asyncio.Lock = state["lock"]
    sem: asyncio.Semaphore = state["download_sem"]

    async with sem:
        last_err: Optional[Exception] = None
        for attempt in range(2):
            client: Optional[TelegramClient] = None
            mark_broken = False
            try:
                # Hold state["lock"] strictly for client init / ref-count acquire
                async with lock:
                    client = await _acquire_mtproto_client_locked(state, api_id, api_hash, bot_token)

                msg = await _fetch_media_message(
                    client,
                    chat_id,
                    message_id,
                    bot_token=bot_token,
                    api_hash=api_hash,
                    media_validator=media_validator,
                )
                if msg is None or not getattr(msg, "media", None):
                    raise RuntimeError("无法通过 Telegram MTProto 定位该文件消息，请重新发送后重试。")

                # Pre-download size check from MTProto message metadata
                msg_file = getattr(msg, "file", None)
                raw_msg_size = getattr(msg_file, "size", None)
                if raw_msg_size is not None:
                    try:
                        msg_size = int(raw_msg_size)
                    except (TypeError, ValueError):
                        msg_size = None
                    if msg_size is not None and msg_size >= max_bytes:
                        raise FileTooLargeError(msg_size, max_bytes=max_bytes)

                saved_path = await asyncio.wait_for(
                    _stream_download_msg_to_path(client, msg, dest_path, max_bytes),
                    timeout=MTPROTO_DOWNLOAD_TIMEOUT_SEC,
                )
                return saved_path
            except (FileTooLargeError, LargeFileDownloadUnavailableError):
                raise
            except asyncio.TimeoutError:
                timeout_msg = f"MTProto 下载超时（超过 {int(MTPROTO_DOWNLOAD_TIMEOUT_SEC)} 秒），请稍后重试。"
                if init.logger:
                    init.logger.error(f"Telethon Bot 下载文件超时: {timeout_msg}")
                raise RuntimeError(f"大文件下载失败：{timeout_msg}") from None
            except Exception as e:
                last_err = e
                safe_err = _redact_secrets(str(e), bot_token=bot_token, api_hash=api_hash)
                if attempt == 0 and any(
                    tok in safe_err.lower()
                    for tok in ("disconnect", "connection", "reset", "broken pipe", "timeout", "closed")
                ):
                    if init.logger:
                        init.logger.warn(f"Telethon Bot 下载连接中断，尝试重连重试: {safe_err}")
                    mark_broken = True
                    continue
                if init.logger:
                    init.logger.error(f"Telethon Bot 下载文件失败: {safe_err}")
                raise RuntimeError(f"大文件下载失败：{safe_err}") from None
            finally:
                if client is not None:
                    async with lock:
                        await _release_mtproto_client_locked(state, client, mark_broken=mark_broken)

        safe_err = _redact_secrets(str(last_err or "未知错误"), bot_token=bot_token, api_hash=api_hash)
        raise RuntimeError(f"大文件下载失败：{safe_err}") from None


async def download_telegram_document_to_path(
    bot,
    document,
    dest_path: str,
    *,
    chat_id: int,
    message_id: int,
    max_bytes: int = MAX_ARCHIVE_SIZE_BYTES,
    media_validator: Optional[Callable[[Any], bool]] = None,
) -> Tuple[str, str]:
    """
    Download a Telegram Document to `dest_path` using the optimal safe channel.

    Routing:
      1. `file_size >= max_bytes` (default 100MB): immediately raises `FileTooLargeError` with 0 download calls.
      2. `file_size <= 19.5MB` (or unknown): tries Bot API (`bot.get_file` -> `download_to_drive`);
         automatically falls back to Telethon Bot MTProto if Telegram responds with "file is too big".
      3. `19.5MB < file_size < 100MB`: directly downloads via Telethon Bot MTProto (`bot_mtproto_{bot_id}.session`).

    Returns:
        (saved_path, method) where method is "bot_api" or "telethon_bot".
    """
    raw_size = getattr(document, "file_size", None)
    file_size: Optional[int] = None
    if raw_size is not None:
        try:
            file_size = int(raw_size)
        except (TypeError, ValueError):
            file_size = None

    if file_size is not None and file_size >= max_bytes:
        raise FileTooLargeError(file_size, max_bytes=max_bytes)

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)

    if file_size is None or file_size <= BOT_API_SAFE_DOWNLOAD_BYTES:
        try:
            tg_file = await bot.get_file(document.file_id)
            await tg_file.download_to_drive(custom_path=dest_path)
            if os.path.exists(dest_path):
                actual_size = os.path.getsize(dest_path)
                if actual_size >= max_bytes:
                    try:
                        os.remove(dest_path)
                    except OSError:
                        pass
                    raise FileTooLargeError(actual_size, max_bytes=max_bytes)
            return dest_path, "bot_api"
        except FileTooLargeError:
            raise
        except Exception as e:
            safe_err = redact_tg_secrets(str(e))
            if "file is too big" not in safe_err.lower():
                raise RuntimeError(safe_err) from None
            if init.logger:
                init.logger.info("Bot API 返回 file is too big，自动切换 Telethon Bot 模式下载")

    saved_path = await _download_via_telethon_bot(
        dest_path,
        chat_id=chat_id,
        message_id=message_id,
        max_bytes=max_bytes,
        media_validator=media_validator,
    )
    return saved_path, "telethon_bot"
