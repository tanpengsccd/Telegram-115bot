# -*- coding: utf-8 -*-
"""Hot-start / hot-stop / hot-restart lifecycle manager for the Telegram Bot polling thread."""

import asyncio
import html
import os
import threading
import time
import traceback
from typing import Dict, Optional

from telegram import BotCommand, Update
from telegram.ext import Application, ContextTypes, TypeHandler
from telegram.helpers import escape_markdown
from telegram.request import HTTPXRequest

import init
from app.core.config_store import has_valid_tg_config
from app.utils import message_queue as mq
from app.utils.reaction import REACTION_ERROR, REACTION_PROCESSING, set_message_reaction_safe


def get_bot_menu():
    return [
        BotCommand("start", "打开主控面板"),
        BotCommand("status", "查看账号、配额、容量与目录"),
        BotCommand("tasks", "查看任务队列与磁力明细"),
        BotCommand("cloud_tasks", "管理115官方云端磁力任务"),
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

    error_details = "".join(traceback.format_exception(None, context.error, context.error.__traceback__))
    init.logger.error(f"处理更新时发生异常: {context.error}\n{error_details}")
    try:
        if update and getattr(update, "effective_chat", None) and getattr(update, "effective_user", None):
            if init.check_user(update.effective_user.id):
                chat_id = update.effective_chat.id
                err_text = html.escape(str(context.error)[:300])
                await send_panel_result(context.bot, chat_id, f"❌ 执行失败：<code>{err_text}</code>")
                await refresh_bottom_panel_if_exists(context.bot, chat_id)
                if getattr(update, "message", None):
                    await set_message_reaction_safe(context.bot, chat_id, update.message.message_id, REACTION_ERROR)
    except Exception as notify_err:
        init.logger.debug(f"发送异常反馈消息失败: {notify_err}")


def send_start_message(version: str = "v3.2.13"):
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
    from app.handlers.aria2_handler import register_aria2_handlers
    from app.handlers.auth_handler import register_auth_handlers
    from app.handlers.av_download_handler import register_av_download_handlers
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
    register_download_handlers(application)
    register_av_download_handlers(application)
    register_offline_task_handlers(application)
    register_aria2_handlers(application)
    register_sync_handlers(application)
    register_video_handlers(application)
    register_fallback_handlers(application)


class TelegramBotManager:
    """Manages an in-process Telegram Bot thread that can be hot-started, stopped, or restarted from Web UI."""

    def __init__(self):
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._running_token: str = ""
        self._state: str = "stopped"  # disabled | stopped | starting | running | error
        self._bot_username: str = ""
        self._last_error: str = ""
        self._started_at: Optional[int] = None

    def get_status(self) -> Dict:
        with self._lock:
            cfg = getattr(init, "bot_config", None) or {}
            enabled = cfg.get("tg_enabled", True) is not False
            has_token = has_valid_tg_config(cfg)
            state = self._state
            if not enabled:
                state = "disabled"
            elif not has_token and state not in ("running", "starting"):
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
        with self._lock:
            cfg = getattr(init, "bot_config", None) or {}
            if not has_valid_tg_config(cfg):
                self._state = "disabled" if cfg.get("tg_enabled") is False else "unconfigured"
                self._last_error = ""
                return self.get_status()

            token = str(cfg.get("bot_token") or "").strip()
            if self._thread is not None and self._thread.is_alive():
                if self._running_token == token:
                    return self.get_status()
                self.stop()

            self._running_token = token
            self._state = "starting"
            self._last_error = ""
            self._bot_username = ""

            t = threading.Thread(
                target=self._run_loop,
                args=(token,),
                name="tg-bot-runner",
                daemon=True,
            )
            self._thread = t
            t.start()
            return self.get_status()

    def stop(self, timeout: float = 10.0) -> Dict:
        with self._lock:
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
            self._thread = None
            self._loop = None
            self._stop_event = None
            self._running_token = ""
            self._bot_username = ""
            if self._state != "error":
                self._state = "stopped"
            return self.get_status()

    def restart(self) -> Dict:
        self.stop()
        return self.start()

    def sync_with_config(self) -> Dict:
        """Align running TG Bot state with current `init.bot_config` (hot-start / hot-stop / hot-restart)."""
        cfg = getattr(init, "bot_config", None) or {}
        if not has_valid_tg_config(cfg):
            self.stop()
            with self._lock:
                self._state = "disabled" if cfg.get("tg_enabled") is False else "unconfigured"
            return self.get_status()

        token = str(cfg.get("bot_token") or "").strip()
        with self._lock:
            is_alive = self._thread is not None and self._thread.is_alive()
            same_token = is_alive and self._running_token == token and self._state in ("starting", "running")
        if same_token:
            return self.get_status()
        return self.restart()

    def _run_loop(self, token: str) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._stop_event = stop_event

        try:
            loop.run_until_complete(self._serve(loop, token, stop_event))
        except Exception as e:
            err = str(e)
            if init.logger:
                init.logger.error(f"Telegram Bot 运行异常: {err}", exc_info=True)
            with self._lock:
                self._state = "error"
                self._last_error = err
        finally:
            mq.global_loop = None
            mq.global_bot = None
            mq.message_queue = None
            try:
                loop.close()
            except Exception:
                pass
            with self._lock:
                if self._state not in ("error", "disabled"):
                    self._state = "stopped"

    async def _serve(self, loop: asyncio.AbstractEventLoop, token: str, stop_event: asyncio.Event) -> None:
        mq.message_queue = None
        queue_task = loop.create_task(mq.queue_worker(loop, token))
        application = (
            Application.builder()
            .token(token)
            .request(build_bot_request())
            .get_updates_request(build_bot_request())
            .concurrent_updates(4)
            .build()
        )
        _register_all_handlers(application)

        try:
            await application.initialize()
            try:
                me = await application.bot.get_me()
                bot_username = f"@{me.username}" if getattr(me, "username", None) else ""
            except Exception:
                bot_username = ""

            try:
                await application.bot.set_my_commands(get_bot_menu())
                if init.logger:
                    init.logger.info("Bot菜单命令已设置!")
            except Exception as e:
                if init.logger:
                    init.logger.error(f"设置Bot菜单失败: {e}")

            await application.start()
            await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            with self._lock:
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
            queue_task.cancel()
            try:
                await queue_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass


tg_bot_manager = TelegramBotManager()
