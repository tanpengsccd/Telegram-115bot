# -*- coding: utf-8 -*-

import asyncio
import inspect
import threading
import time
from typing import Awaitable, Callable, Dict, Optional, Tuple

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes, ConversationHandler

import init
from app.utils.reaction import REACTION_DONE, REACTION_ERROR, set_message_reaction_safe

_AUTH_TASKS_LOCK = threading.Lock()
_ACTIVE_AUTH_TASKS: Dict[int, asyncio.Task] = {}
_ACTIVE_AUTH_VERSIONS: Dict[int, Optional[int]] = {}
_DEFAULT_OAUTH_TIMEOUT_SEC = 180.0


def _has_real_method(obj, method_name: str) -> bool:
    if obj is None:
        return False
    from unittest.mock import NonCallableMock
    if isinstance(obj, NonCallableMock):
        return method_name in getattr(obj, "_mock_children", {})
    return callable(getattr(obj, method_name, None))


def _begin_shared_oauth_session(client) -> Tuple[Optional[int], Optional[threading.Event]]:
    """Reserve a cross-TG/Web OAuth session version & cancel event synchronously BEFORE starting worker thread."""
    if _has_real_method(client, "begin_oauth_session"):
        try:
            ver, cancel_evt = client.begin_oauth_session()
            return int(ver), cancel_evt
        except Exception as e:
            if init.logger:
                init.logger.warn(f"预留统一 OAuth 会话版本失败: {e}")
    return None, None


def _cancel_shared_oauth_session(client, oauth_ver: Optional[int], cancel_evt: Optional[threading.Event] = None) -> None:
    """Propagate coroutine cancellation / timeout / failure immediately to the background OAuth worker thread."""
    if cancel_evt is not None:
        try:
            cancel_evt.set()
        except Exception:
            pass
    if _has_real_method(client, "cancel_oauth_session"):
        try:
            if oauth_ver is not None:
                client.cancel_oauth_session(int(oauth_ver))
            else:
                client.cancel_oauth_session()
        except Exception:
            pass


def _call_auth_pkce_compat(
    client,
    usr_id: int,
    app_id: str,
    *,
    oauth_ver: Optional[int],
    cancel_evt: Optional[threading.Event],
    deadline: float,
) -> bool:
    """Invoke `client.auth_pkce`, passing pre-reserved `oauth_session_version`, `cancel_event`, `deadline` when supported."""
    from unittest.mock import NonCallableMock
    fn = client.auth_pkce
    target_for_sig = fn
    if isinstance(fn, NonCallableMock):
        se = getattr(fn, "side_effect", None)
        target_for_sig = se if callable(se) else None
    kwargs = {}
    if target_for_sig is not None:
        try:
            sig = inspect.signature(target_for_sig)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if oauth_ver is not None and ("oauth_session_version" in params or has_var_kw):
                kwargs["oauth_session_version"] = int(oauth_ver)
            if cancel_evt is not None and ("cancel_event" in params or has_var_kw):
                kwargs["cancel_event"] = cancel_evt
            if "deadline" in params or has_var_kw:
                kwargs["deadline"] = float(deadline)
        except (TypeError, ValueError):
            kwargs = {}
    if kwargs:
        return bool(fn(usr_id, app_id, **kwargs))
    return bool(fn(usr_id, app_id))


def reset_active_auth_tasks() -> None:
    """Cancel and clear active `/auth` background tasks and their reserved OAuth sessions (for tests & shutdown)."""
    with _AUTH_TASKS_LOCK:
        tasks = list(_ACTIVE_AUTH_TASKS.values())
        versions = list(_ACTIVE_AUTH_VERSIONS.values())
        _ACTIVE_AUTH_TASKS.clear()
        _ACTIVE_AUTH_VERSIONS.clear()
    client = getattr(init, "openapi_115", None)
    if client is not None:
        if versions:
            for ver in versions:
                _cancel_shared_oauth_session(client, ver)
        else:
            _cancel_shared_oauth_session(client, None)
    for t in tasks:
        if not t.done():
            t.cancel()


async def _run_auth_pkce_background(
    bot,
    chat_id: int,
    origin_msg_id: Optional[int],
    usr_id: int,
    app_id: str,
    *,
    client,
    oauth_ver: Optional[int],
    cancel_evt: Optional[threading.Event],
    deadline: float,
    on_complete: Optional[Callable[[bool, Optional[Exception]], Awaitable[None]]] = None,
) -> None:
    """
    Run blocking 115 PKCE QR polling in a supervised background task with pre-reserved OAuth version.
    On `CancelledError`, timeout, or failure, IMMEDIATELY cancels `oauth_ver` & sets `cancel_evt` so the
    worker thread is blocked from committing tokens via `commit_oauth_tokens()` (R4 R3-P1-02).
    """
    ok = False
    err_obj: Optional[Exception] = None
    try:
        remaining = max(1.0, float(deadline) - time.time())
        auth_ok = await asyncio.wait_for(
            asyncio.to_thread(
                _call_auth_pkce_compat,
                client,
                usr_id,
                app_id,
                oauth_ver=oauth_ver,
                cancel_evt=cancel_evt,
                deadline=deadline,
            ),
            timeout=remaining + 10.0,
        )
        if auth_ok is True:
            ok = True
            if on_complete is None:
                await bot.send_message(chat_id=chat_id, text="✅ 授权成功！")
        else:
            _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
            if on_complete is None:
                await bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ 授权失败或二维码已过期，请检查配置文件中的app_id后重试！",
                )
    except asyncio.CancelledError:
        # 立即向后台工作线程传递取消信号并作废预留版本，杜绝被取消协程的后台线程仍成功落盘 Token！
        _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
        if init.logger:
            init.logger.info(f"/auth 后台扫码授权任务被取消，已作废 OAuth 会话 (user_id={usr_id}, v={oauth_ver})")
        raise
    except asyncio.TimeoutError as te:
        err_obj = te
        _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
        if init.logger:
            init.logger.warn(f"/auth 后台扫码授权超时，已作废 OAuth 会话 (user_id={usr_id}, v={oauth_ver})")
        if on_complete is None:
            try:
                await bot.send_message(chat_id=chat_id, text="⚠️ 扫码授权超时，请重新发起 /auth。")
            except Exception:
                pass
    except Exception as e:
        err_obj = e
        _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
        if init.logger:
            init.logger.error(f"/auth 扫码授权异常: {e}")
        if on_complete is None:
            try:
                await bot.send_message(chat_id=chat_id, text=f"❌ 授权失败：{e}")
            except Exception:
                pass
    finally:
        if on_complete is not None:
            try:
                await on_complete(ok, err_obj)
            except Exception as cb_err:
                if init.logger:
                    init.logger.warn(f"/auth 授权完成回调异常: {cb_err}")
        if origin_msg_id is not None:
            try:
                await set_message_reaction_safe(
                    bot,
                    chat_id,
                    origin_msg_id,
                    REACTION_DONE if ok else REACTION_ERROR,
                )
            except Exception:
                pass


def _make_auth_done_callback(
    usr_id: int,
    client=None,
    oauth_ver: Optional[int] = None,
    cancel_evt: Optional[threading.Event] = None,
):
    def _on_done(task: asyncio.Task) -> None:
        with _AUTH_TASKS_LOCK:
            if _ACTIVE_AUTH_TASKS.get(usr_id) is task:
                _ACTIVE_AUTH_TASKS.pop(usr_id, None)
                _ACTIVE_AUTH_VERSIONS.pop(usr_id, None)
        try:
            if task.cancelled():
                _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
                return
            exc = task.exception()
            if exc is not None:
                _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
                if init.logger:
                    init.logger.error(f"/auth 后台任务未捕获异常 (user_id={usr_id}): {exc}")
        except asyncio.CancelledError:
            _cancel_shared_oauth_session(client, oauth_ver, cancel_evt)
        except Exception:
            pass

    return _on_done


def start_tg_oauth_background(
    bot,
    chat_id: int,
    origin_msg_id: Optional[int],
    usr_id: int,
    app_id: str,
    *,
    timeout_sec: float = _DEFAULT_OAUTH_TIMEOUT_SEC,
    on_complete: Optional[Callable[[bool, Optional[Exception]], Awaitable[None]]] = None,
) -> Tuple[bool, Optional[asyncio.Task], Optional[int]]:
    """
    Unified TG OAuth entrypoint shared by `/auth` command and `panel:auth` menu button (R4 R3-P1-02):
    - Single-flight check under `_AUTH_TASKS_LOCK` (NO `await` inside lock);
    - Synchronously pre-reserves unified OAuth version & cancel event BEFORE spawning worker thread;
    - Cancels any active Web QR session so TG/Web request ordering is strictly preserved.
    Returns `(started: bool, task: Optional[asyncio.Task], oauth_ver: Optional[int])`.
    """
    client = getattr(init, "openapi_115", None)
    if client is None:
        return False, None, None

    with _AUTH_TASKS_LOCK:
        existing = _ACTIVE_AUTH_TASKS.get(usr_id)
        if existing is not None and not existing.done():
            return False, existing, _ACTIVE_AUTH_VERSIONS.get(usr_id)

        # Pre-reserve unified OAuth version & deadline SYNCHRONOUSLY before creating task/thread!
        oauth_ver, cancel_evt = _begin_shared_oauth_session(client)
        deadline = time.time() + max(5.0, float(timeout_sec))

        bg_task = asyncio.create_task(
            _run_auth_pkce_background(
                bot,
                chat_id,
                origin_msg_id,
                usr_id,
                app_id,
                client=client,
                oauth_ver=oauth_ver,
                cancel_evt=cancel_evt,
                deadline=deadline,
                on_complete=on_complete,
            )
        )
        _ACTIVE_AUTH_TASKS[usr_id] = bg_task
        _ACTIVE_AUTH_VERSIONS[usr_id] = oauth_ver
        bg_task.add_done_callback(
            _make_auth_done_callback(usr_id, client=client, oauth_ver=oauth_ver, cancel_evt=cancel_evt)
        )

    # Notify Web QR auth sessions outside `_AUTH_TASKS_LOCK` (zero lock inversion risk)
    try:
        from app.web import qr_auth as _qr_auth
        cancel_web_fn = getattr(_qr_auth, "cancel_active_qr_sessions_for_external_oauth", None)
        if callable(cancel_web_fn):
            cancel_web_fn(reason="Telegram 端已发起新的 115 扫码授权，当前 Web 二维码已自动取消")
    except Exception:
        pass

    return True, bg_task, oauth_ver


async def auth_pkce_115(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return ConversationHandler.END
    usr_id = update.effective_user.id
    chat_id = update.effective_chat.id if update.effective_chat else usr_id
    msg_id = getattr(update.message, "message_id", None)

    if not init.check_user(usr_id):
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")
        if update.effective_chat and msg_id is not None:
            await set_message_reaction_safe(context.bot, chat_id, msg_id, REACTION_ERROR)
        return ConversationHandler.END

    if not check_115_app_id():
        await update.message.reply_text("⚠️ 115开放平台APPID未配置！")
        if update.effective_chat and msg_id is not None:
            await set_message_reaction_safe(context.bot, chat_id, msg_id, REACTION_ERROR)
        return ConversationHandler.END

    if init.openapi_115 is None:
        await update.message.reply_text("⚠️ 115客户端尚未初始化，请检查配置后重启机器人！")
        if update.effective_chat and msg_id is not None:
            await set_message_reaction_safe(context.bot, chat_id, msg_id, REACTION_ERROR)
        return ConversationHandler.END

    app_id = str((init.bot_config or {}).get("115_app_id") or "").strip()
    started, _, _ = start_tg_oauth_background(context.bot, chat_id, msg_id, usr_id, app_id)

    # NEVER hold `_AUTH_TASKS_LOCK` across `await` (eliminates event-loop deadlock on duplicate `/auth`!)
    if not started:
        await update.message.reply_text("⏳ 已有进行中的 115 扫码授权任务，请扫描当前二维码或等待其超时后再试。")
        return ConversationHandler.END

    await update.message.reply_text("🔄 已在后台启动 115 扫码授权（二维码即将发送），期间可正常操作取消按钮与其他指令。")
    return ConversationHandler.END


def check_115_app_id():
    api_key = (init.bot_config or {}).get("115_app_id")
    if api_key is None or str(api_key).strip() == "" or str(api_key).strip().lower() == "your_115_app_id":
        init.logger.error("115 Open APPID未配置!")
        return False
    return True


async def quit_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        if update.callback_query:
            await update.callback_query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END
    if update.callback_query:
        await update.callback_query.edit_message_text(text="🚪用户退出本次会话")
    elif update.effective_chat:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="🚪用户退出本次会话")
    return ConversationHandler.END


def register_auth_handlers(application):
    auth_handler = ConversationHandler(
        entry_points=[CommandHandler("auth", auth_pkce_115)],
        states={},
        fallbacks=[CommandHandler("q", quit_conversation)],
    )
    application.add_handler(auth_handler)
    init.logger.info("✅ Auth处理器已注册")
