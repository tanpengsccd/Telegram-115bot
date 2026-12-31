# -*- coding: utf-8 -*-
"""Hot-start / hot-stop / hot-restart lifecycle manager for the Telegram Bot polling thread."""

import asyncio
import html
import inspect
import os
import threading
import time
import traceback
from typing import Dict, Optional

from telegram import BotCommand, Update
from telegram.error import InvalidToken
from telegram.ext import Application, ContextTypes, TypeHandler
from telegram.helpers import escape_markdown
from telegram.request import HTTPXRequest

import init
from app.core.config_store import has_valid_tg_config
from app.utils import message_queue as mq
from app.utils.logger import redact_secret_text
from app.utils.reaction import REACTION_ERROR, REACTION_PROCESSING, set_message_reaction_safe
from app.version import BOT_VERSION

INVALID_TOKEN_ERROR_TEXT = "telegram_invalid_token: Bot Token 无效或已被吊销"


def _is_invalid_token_error(exc: BaseException) -> bool:
    if isinstance(exc, InvalidToken):
        return True
    cls_name = type(exc).__name__.lower()
    if "invalidtoken" in cls_name:
        return True
    low = str(exc or "").lower()
    return "rejected the token" in low or "invalid token" in low


def _sanitize_bot_error(exc: BaseException, token: str = "") -> str:
    if _is_invalid_token_error(exc):
        return INVALID_TOKEN_ERROR_TEXT
    raw = str(exc or "")
    if token and token in raw:
        raw = raw.replace(token, "[REDACTED_TG_TOKEN]")
    return redact_secret_text(raw)


def get_bot_menu():
    return [
        BotCommand("start", "打开主控面板"),
        BotCommand("status", "查看账号、配额、容量与目录"),
        BotCommand("tasks", "查看任务队列与磁力明细"),
        BotCommand("cloud_tasks", "管理115官方云端磁力任务"),
        BotCommand("extract", "115云端在线解压（预览后解压）"),
        BotCommand("log", "获取机器人运行日志文件"),
        BotCommand("minimal", "切换对话极简模式"),
        BotCommand("help", "完整使用说明"),
        BotCommand("rl", "查看重试列表"),
        BotCommand("reset_save_path", "重置记住的默认保存目录"),
        BotCommand("auth", "115扫码授权"),
        BotCommand("reload", "重载配置"),
        BotCommand("av", "指定番号下载"),
        BotCommand("sync", "同步指定目录，并创建软链"),
        BotCommand("q", "退出当前会话"),
    ]


def build_bot_request():
    """构造Bot API请求客户端；proxy仅在配置了HTTP_PROXY/HTTPS_PROXY时生效，否则直连"""
    import httpx
    proxy = (os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    return HTTPXRequest(
        connection_pool_size=8,
        proxy=proxy,
        connect_timeout=10,
        read_timeout=20,
        write_timeout=20,
        pool_timeout=10,
        httpx_kwargs={"limits": httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=15.0)},
    )


async def log_raw_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        init.logger.info(
            f"[RAW UPDATE] callback_query: data={update.callback_query.data!r}, "
            f"chat_id={update.effective_chat.id if update.effective_chat else None}, "
            f"user_id={update.effective_user.id if update.effective_user else None}"
        )
    elif update.message:
        msg = update.message
        init.logger.info(
            f"[RAW UPDATE] message: msg_id={msg.message_id}, "
            f"user_id={update.effective_user.id if update.effective_user else None}, "
            f"text_len={len(msg.text) if msg.text else 0}, "
            f"caption_len={len(msg.caption) if msg.caption else 0}, "
            f"has_doc={bool(msg.document)}, has_photo={bool(msg.photo)}, has_video={bool(msg.video)}, "
            f"forwarded={bool(msg.forward_origin)}"
        )


async def react_on_incoming_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    if not init.check_user(update.effective_user.id):
        return
    await set_message_reaction_safe(
        context.bot,
        update.effective_chat.id,
        update.message.message_id,
        REACTION_PROCESSING,
    )


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    from app.handlers.menu_handler import refresh_bottom_panel_if_exists, send_panel_result

    safe_err = _sanitize_bot_error(context.error) if context.error else ""
    if context.error and _is_invalid_token_error(context.error):
        init.logger.error(f"处理更新时发生异常: {safe_err}")
    else:
        error_details = redact_secret_text(
            "".join(traceback.format_exception(None, context.error, context.error.__traceback__))
        )
        init.logger.error(f"处理更新时发生异常: {safe_err}\n{error_details}")
    try:
        if update and getattr(update, "effective_chat", None) and getattr(update, "effective_user", None):
            if init.check_user(update.effective_user.id):
                chat_id = update.effective_chat.id
                err_text = html.escape(safe_err[:300])
                await send_panel_result(context.bot, chat_id, f"❌ 执行失败：<code>{err_text}</code>")
                await refresh_bottom_panel_if_exists(context.bot, chat_id)
                if getattr(update, "message", None):
                    await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
    except Exception as notify_err:
        init.logger.debug(f"发送异常反馈消息失败: {redact_secret_text(str(notify_err))}")


def send_start_message(version: str = BOT_VERSION):
    if init.openapi_115 is None or not init.get_primary_user():
        return
    line1, line2, line3, line4 = init.openapi_115.welcome_message()
    if not line1:
        return
    line5 = escape_markdown(f"Telegram-115Bot {version} 启动成功！", version=2)
    if line1 and line2 and line3 and line4:
        formatted_message = (
            f"\n{line1}\n{line2}\n{line3}\n{line4}\n\n{line5}\n\n发送 `/start` 查看操作说明"
        )
        mq.add_task_to_queue(
            init.get_primary_user(),
            f"{init.IMAGE_PATH}/neuter010.png",
            message=formatted_message,
        )


def _register_all_handlers(application: Application) -> None:
    from app.handlers.auth_handler import register_auth_handlers
    from app.handlers.av_download_handler import register_av_download_handlers
    from app.handlers.cloud_extract_handler import register_cloud_extract_handlers
    from app.handlers.download_handler import register_download_handlers
    from app.handlers.menu_handler import register_fallback_handlers, register_menu_handlers
    from app.handlers.offline_task_handler import register_offline_task_handlers
    from app.handlers.sync_handler import register_sync_handlers
    from app.handlers.video_handler import register_video_handlers

    application.add_error_handler(on_error)
    application.add_handler(TypeHandler(Update, log_raw_update), group=-100)
    application.add_handler(TypeHandler(Update, react_on_incoming_message), group=-99)
    register_menu_handlers(application)
    register_auth_handlers(application)
    register_cloud_extract_handlers(application)
    register_download_handlers(application)
    register_av_download_handlers(application)
    register_offline_task_handlers(application)
    register_sync_handlers(application)
    register_video_handlers(application)
    register_fallback_handlers(application)


class TelegramBotManager:
    """Manages an in-process Telegram Bot thread that can be hot-started, stopped, or restarted from Web UI."""

    def __init__(self):
        # 生命周期操作锁（start/stop/restart/sync_with_config 串行化；绝不在 _run_loop/_serve 中获取以防 join 死锁）
        self._op_lock = threading.RLock()
        self._lock = threading.RLock()
        self._generation: int = 0
        self._stop_requested: bool = False
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._running_token: str = ""
        self._state: str = "stopped"  # disabled | stopped | starting | running | error
        self._bot_username: str = ""
        self._last_error: str = ""
        self._started_at: Optional[int] = None

    @property
    def stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    @stop_requested.setter
    def stop_requested(self, value: bool) -> None:
        with self._lock:
            self._stop_requested = bool(value)

    def get_status(self) -> Dict:
        with self._lock:
            cfg = getattr(init, "bot_config", None) or {}
            enabled = cfg.get("tg_enabled", True) is not False
            has_token = has_valid_tg_config(cfg)
            state = self._state
            if not enabled and (self._thread is None or not self._thread.is_alive()):
                state = "disabled"
            elif not has_token and state not in ("running", "starting", "error"):
                state = "unconfigured"
            return {
                "state": state,
                "enabled": enabled,
                "has_token": has_token,
                "running": self._thread is not None and self._thread.is_alive() and self._state in ("starting", "running"),
                "bot_username": self._bot_username,
                "last_error": self._last_error,
                "started_at": self._started_at,
            }

    def start(self) -> Dict:
        with self._op_lock:
            cfg = getattr(init, "bot_config", None) or {}
            if not has_valid_tg_config(cfg):
                with self._lock:
                    if self._thread is None or not self._thread.is_alive():
                        self._state = "disabled" if cfg.get("tg_enabled") is False else "unconfigured"
                        self._last_error = ""
                return self.get_status()

            token = str(cfg.get("bot_token") or "").strip()
            with self._lock:
                alive = self._thread is not None and self._thread.is_alive()
                same_running = (
                    alive
                    and not self._stop_requested
                    and self._running_token == token
                    and self._state in ("starting", "running")
                )
            if same_running:
                return self.get_status()

            if alive:
                self.stop()
                with self._lock:
                    if self._thread is not None and self._thread.is_alive():
                        if init.logger:
                            init.logger.error("拒绝启动新的 Telegram Bot 线程：旧线程停止超时仍在运行")
                        self._state = "error"
                        self._last_error = "旧 Telegram Bot 线程停止超时，拒绝重入启动"
                        return self.get_status()

            with self._lock:
                self._generation += 1
                my_gen = self._generation
                self._stop_requested = False
                self._running_token = token
                self._state = "starting"
                self._last_error = ""
                self._bot_username = ""
                self._loop = None
                self._stop_event = None

                t = threading.Thread(
                    target=self._run_loop,
                    args=(token, my_gen),
                    name=f"tg-bot-runner-{my_gen}",
                    daemon=True,
                )
                self._thread = t
                t.start()
            return self.get_status()

    def stop(self, timeout: float = 10.0) -> Dict:
        with self._op_lock:
            with self._lock:
                self._stop_requested = True
                thread = self._thread
                loop = self._loop
                stop_event = self._stop_event
                if loop is not None and stop_event is not None and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(stop_event.set)
                    except Exception:
                        pass

            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=timeout)

            with self._lock:
                if thread is not None and thread.is_alive():
                    # 超时仍未退出：绝不清空 _thread/_loop/_stop_event，防止后续重入双开轮询线程
                    if init.logger:
                        init.logger.error(
                            f"停止 Telegram Bot 超时 ({timeout}s)，旧线程仍在运行，保留线程句柄拒绝重入"
                        )
                    self._last_error = f"停止 Telegram Bot 超时 ({timeout}s)，旧线程尚未退出"
                    return self.get_status()

                self._thread = None
                self._loop = None
                self._stop_event = None
                self._running_token = ""
                self._bot_username = ""
                if self._state != "error":
                    self._state = "stopped"
                return self.get_status()

    def restart(self) -> Dict:
        with self._op_lock:
            self.stop()
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    self._state = "error"
                    self._last_error = "旧 Telegram Bot 线程停止超时，已中止重启"
                    return self.get_status()
            return self.start()

    def sync_with_config(self) -> Dict:
        """Align running TG Bot state with current `init.bot_config` (hot-start / hot-stop / hot-restart)."""
        with self._op_lock:
            cfg = getattr(init, "bot_config", None) or {}
            if not has_valid_tg_config(cfg):
                self.stop()
                with self._lock:
                    if self._thread is None or not self._thread.is_alive():
                        self._state = "disabled" if cfg.get("tg_enabled") is False else "unconfigured"
                return self.get_status()

            token = str(cfg.get("bot_token") or "").strip()
            with self._lock:
                is_alive = self._thread is not None and self._thread.is_alive()
                same_token = (
                    is_alive
                    and not self._stop_requested
                    and self._running_token == token
                    and self._state in ("starting", "running")
                )
            if same_token:
                return self.get_status()
            return self.restart()

    def _run_loop(self, token: str, my_gen: Optional[int] = None) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        with self._lock:
            if my_gen is None:
                my_gen = self._generation
            if my_gen != self._generation or self._stop_requested:
                try:
                    loop.close()
                except Exception:
                    pass
                if my_gen == self._generation and self._state not in ("error", "disabled"):
                    self._state = "stopped"
                return
            self._loop = loop
            self._stop_event = stop_event

        try:
            loop.run_until_complete(self._serve(loop, token, stop_event, my_gen))
        except InvalidToken:
            safe_err = INVALID_TOKEN_ERROR_TEXT
            if init.logger:
                init.logger.error(f"Telegram Bot 启动失败: {safe_err}")
            with self._lock:
                if my_gen == self._generation:
                    self._state = "error"
                    self._last_error = safe_err
        except Exception as e:
            safe_err = _sanitize_bot_error(e, token)
            if init.logger:
                if _is_invalid_token_error(e):
                    init.logger.error(f"Telegram Bot 启动失败: {safe_err}")
                else:
                    tb_text = traceback.format_exc()
                    if token and token in tb_text:
                        tb_text = tb_text.replace(token, "[REDACTED_TG_TOKEN]")
                    tb_text = redact_secret_text(tb_text)
                    init.logger.error(f"Telegram Bot 运行异常: {safe_err}\n{tb_text}")
            with self._lock:
                if my_gen == self._generation:
                    self._state = "error"
                    self._last_error = safe_err
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with self._lock:
                if my_gen == self._generation:
                    mq.global_loop = None
                    mq.global_bot = None
                    mq.message_queue = None
                    self._loop = None
                    self._stop_event = None
                    if self._state not in ("error", "disabled"):
                        self._state = "stopped"

    async def _serve(
        self,
        loop: asyncio.AbstractEventLoop,
        token: str,
        stop_event: asyncio.Event,
        my_gen: Optional[int] = None,
    ) -> None:
        mq.message_queue = None
        mq.global_bot = None
        mq.global_loop = None

        queue_ready = asyncio.Event()
        supports_ready_event = False
        try:
            sig = inspect.signature(mq.queue_worker)
            params = sig.parameters
            supports_ready_event = (
                "ready_event" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        except (TypeError, ValueError):
            supports_ready_event = False

        if supports_ready_event:
            queue_task = loop.create_task(mq.queue_worker(loop, token, ready_event=queue_ready))
        else:
            queue_task = loop.create_task(mq.queue_worker(loop, token))

        def _on_queue_worker_done(done_task: asyncio.Task) -> None:
            if not queue_ready.is_set():
                queue_ready.set()
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                if mq.global_loop is loop:
                    mq.global_loop = None
                    mq.global_bot = None
                    mq.message_queue = None
                if init.logger:
                    init.logger.error(f"Telegram 消息队列消费者异常退出: {_sanitize_bot_error(exc, token)}")

        queue_task.add_done_callback(_on_queue_worker_done)

        application = (
            Application.builder()
            .token(token)
            .request(build_bot_request())
            .get_updates_request(build_bot_request())
            .concurrent_updates(False)
            .build()
        )
        _register_all_handlers(application)

        try:
            await application.initialize()
            try:
                me = await application.bot.get_me()
                bot_username = f"@{me.username}" if getattr(me, "username", None) else ""
            except InvalidToken:
                raise
            except Exception as me_err:
                if _is_invalid_token_error(me_err):
                    raise InvalidToken(INVALID_TOKEN_ERROR_TEXT) from None
                bot_username = ""

            if supports_ready_event:
                try:
                    await asyncio.wait_for(queue_ready.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    if init.logger:
                        init.logger.error("等待 Telegram 消息队列消费者初始化就绪超时，已撤销队列引用防止静默积压")
                    queue_task.cancel()
                if queue_task.done() and not queue_task.cancelled():
                    q_exc = queue_task.exception()
                    if q_exc is not None:
                        if _is_invalid_token_error(q_exc):
                            raise InvalidToken(INVALID_TOKEN_ERROR_TEXT) from None
                        if init.logger:
                            init.logger.warn(
                                f"消息队列初始化失败，将保持队列关闭状态直至下次重启: {_sanitize_bot_error(q_exc, token)}"
                            )

            try:
                await application.bot.set_my_commands(get_bot_menu())
                if init.logger:
                    init.logger.info("Bot菜单命令已设置!")
            except InvalidToken:
                raise
            except Exception as e:
                if _is_invalid_token_error(e):
                    raise InvalidToken(INVALID_TOKEN_ERROR_TEXT) from None
                if init.logger:
                    init.logger.error(f"设置Bot菜单失败: {_sanitize_bot_error(e, token)}")

            with self._lock:
                aborted = self._stop_requested or (my_gen is not None and my_gen != self._generation)
            if aborted or stop_event.is_set():
                return

            await application.start()
            await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            with self._lock:
                if my_gen is None or my_gen == self._generation:
                    self._state = "running"
                    self._bot_username = bot_username
                    self._started_at = int(time.time())
                    self._last_error = ""

            if init.logger:
                init.logger.info(f"✅ Telegram Bot 已热启动并在线 ({bot_username or 'Bot'})")

            # 如果 115 已就绪，异步推送启动欢迎消息
            if init.openapi_115 is not None and init.openapi_115.access_token and init.openapi_115.refresh_token:
                try:
                    await asyncio.to_thread(send_start_message)
                except Exception:
                    pass

            await stop_event.wait()
        finally:
            if init.logger:
                init.logger.info("正在停止 Telegram Bot 轮询...")
            try:
                if application.updater and application.updater.running:
                    await application.updater.stop()
            except Exception:
                pass
            try:
                await application.stop()
            except Exception:
                pass
            try:
                await application.shutdown()
            except Exception:
                pass
            try:
                from app.utils.tg_file_downloader import close_bot_mtproto_client
                await close_bot_mtproto_client()
            except Exception as mt_err:
                if init.logger:
                    init.logger.debug(f"关闭 MTProto 客户端跳过或异常: {mt_err}")
            if not queue_task.done():
                queue_task.cancel()
            try:
                await queue_task
            except asyncio.CancelledError:
                pass
            except Exception as q_stop_err:
                if init.logger:
                    init.logger.debug(f"停止消息队列消费者时捕获异常: {_sanitize_bot_error(q_stop_err, token)}")
            if mq.global_loop is loop:
                mq.global_loop = None
                mq.global_bot = None
                mq.message_queue = None


tg_bot_manager = TelegramBotManager()
