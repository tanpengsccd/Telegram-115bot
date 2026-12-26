# -*- coding: utf-8 -*-

import asyncio
import inspect
import os
import re
import time

from telegram import Bot, ReplyParameters
from telegram.error import RetryAfter
from telegram.request import HTTPXRequest

import init

# 全局消息队列（延迟初始化）
message_queue = None
# 全局变量，用于存储事件循环和Bot实例
global_loop = None
global_bot = None

_QUEUE_DRAIN_TIMEOUT_SEC = 5.0
_TG_TEXT_MAX_CHARS = 4096

_USER_UNREACHABLE_ERRORS = (
    "Forbidden: bot was blocked by the user",
    "Bad Request: chat not found",
    "Bad Request: user is deactivated",
)

_NON_RETRYABLE_ERRORS = (
    *_USER_UNREACHABLE_ERRORS,
    "Invalid file http url specified: url host is empty",
    "Invalid file http url specified",
    "Bad Request: invalid file URL",
    "Bad Request: wrong file identifier/HTTP URL specified",
)


def add_task_to_queue(
    sub_user,
    post_url,
    message,
    keyboard=None,
    retry_count=0,
    reply_to_message_id=None,
    parse_mode="MarkdownV2",
):
    """向消息队列中添加任务（线程安全 + 同事件循环防死锁，支持引用原消息与自定义 parse_mode）"""
    global global_loop, message_queue
    if global_loop is None or message_queue is None:
        init.logger.error("事件循环或消息队列尚未初始化，无法添加任务到队列")
        return False

    payload = (sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, parse_mode)
    try:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is global_loop:
            message_queue.put_nowait(payload)
            init.logger.debug(
                f"任务已同步入队(同loop): {sub_user}, {post_url}, reply={reply_to_message_id}, parse_mode={parse_mode}"
            )
            return True

        future = asyncio.run_coroutine_threadsafe(message_queue.put(payload), global_loop)
        future.result(timeout=30)
        init.logger.debug(
            f"任务已添加到队列: {sub_user}, {post_url}, reply={reply_to_message_id}, parse_mode={parse_mode}, {message}"
        )
        return True
    except TimeoutError:
        init.logger.error(f"添加任务到队列超时: {sub_user}, {post_url}, {message}")
        return False
    except Exception as e:
        init.logger.error(f"添加任务到队列失败: {e}")
        return False


def send_document_via_bot(chat_id, file_path, caption="", reply_to_message_id=None, reply_markup=None, parse_mode=None):
    """线程安全地发送文档消息（优先复用全局 Bot + 事件循环以继承代理/连接池，并支持引用原消息）"""
    global global_loop, global_bot
    reply_params = (
        ReplyParameters(message_id=reply_to_message_id, allow_sending_without_reply=True)
        if reply_to_message_id
        else None
    )

    async def _send(bot_instance):
        send_kwargs = dict(
            chat_id=chat_id,
            caption=caption,
            reply_parameters=reply_params,
            reply_markup=reply_markup,
            read_timeout=30,
            write_timeout=30,
            connect_timeout=10,
            pool_timeout=10,
        )
        if parse_mode:
            send_kwargs["parse_mode"] = parse_mode
        with open(file_path, "rb") as f:
            await bot_instance.send_document(document=f, **send_kwargs)

    if global_loop is not None and global_bot is not None:
        future = asyncio.run_coroutine_threadsafe(_send(global_bot), global_loop)
        future.result(timeout=60)
        return True

    import httpx

    proxy = (os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    request = HTTPXRequest(
        connection_pool_size=4,
        proxy=proxy,
        connect_timeout=10,
        pool_timeout=10,
        httpx_kwargs={"limits": httpx.Limits(max_keepalive_connections=4, max_connections=8, keepalive_expiry=15.0)},
    )
    bot = Bot(token=init.get_bot_token(), request=request)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_send(bot))
    finally:
        try:
            res = bot.shutdown()
            if inspect.isawaitable(res):
                loop.run_until_complete(res)
        except Exception:
            pass
        loop.close()
    return True


def _unpack_task_data(task_data):
    """兼容不同参数数量的队列任务元组。"""
    if len(task_data) == 3:
        sub_user, post_url, message = task_data
        return sub_user, post_url, message, None, 0, None, "MarkdownV2"
    if len(task_data) == 4:
        sub_user, post_url, message, keyboard = task_data
        return sub_user, post_url, message, keyboard, 0, None, "MarkdownV2"
    if len(task_data) == 5:
        sub_user, post_url, message, keyboard, retry_count = task_data
        return sub_user, post_url, message, keyboard, retry_count, None, "MarkdownV2"
    if len(task_data) == 6:
        sub_user, post_url, message, keyboard, retry_count, reply_to_message_id = task_data
        return sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, "MarkdownV2"
    sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, parse_mode = task_data[:7]
    if parse_mode == "":
        parse_mode = None
    return sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, parse_mode


def _is_parse_or_length_error(err: Exception) -> bool:
    lower = str(err or "").lower()
    return "can't parse entities" in lower or "too long" in lower


def _is_user_unreachable_error(err: Exception) -> bool:
    msg = str(err or "")
    return any(tok in msg for tok in _USER_UNREACHABLE_ERRORS)


def _truncate_plain_text(text: str, limit: int = _TG_TEXT_MAX_CHARS) -> str:
    raw = str(text or "")
    if len(raw) <= limit:
        return raw
    suffix = "\n...(消息过长已截断)"
    return raw[: max(0, limit - len(suffix))] + suffix


async def _send_text_with_downgrade(bot, sub_user, message, *, parse_mode, keyboard, reply_params):
    """Send text message; downgrade to parse_mode=None (with truncation) on entity parse or length errors."""
    try:
        await bot.send_message(
            chat_id=sub_user,
            text=message,
            parse_mode=parse_mode,
            reply_markup=keyboard,
            reply_parameters=reply_params,
            read_timeout=30,
            write_timeout=30,
            connect_timeout=10,
            pool_timeout=10,
        )
    except RetryAfter:
        raise
    except Exception as e:
        if not _is_parse_or_length_error(e):
            raise
        init.logger.warn(f"消息格式/长度异常 ({e})，降级为纯文本 (parse_mode=None) 重发")
        await bot.send_message(
            chat_id=sub_user,
            text=_truncate_plain_text(message),
            parse_mode=None,
            reply_markup=keyboard,
            reply_parameters=reply_params,
            read_timeout=30,
            write_timeout=30,
            connect_timeout=10,
            pool_timeout=10,
        )


async def _deliver_task(bot, task_data):
    sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, parse_mode = _unpack_task_data(task_data)
    retry_suffix = f" (重试 {retry_count}/3)" if retry_count > 0 else ""

    display_link = post_url
    if not display_link and message:
        link_patterns = [
            r"(https?://[^\s\]]+)",
            r"(ftp://[^\s\]]+)",
            r"(ed2k://[^\s\]]+)",
            r"(magnet:\?[^\s\]]+)",
            r"(thunder://[^\s\]]+)",
        ]
        for pattern in link_patterns:
            link_match = re.search(pattern, message, re.IGNORECASE)
            if link_match:
                found_link = link_match.group(1)
                display_link = found_link[:100] + "..." if len(found_link) > 100 else found_link
                break
    init.logger.info(
        f"从消息队列中取出任务{retry_suffix}: 用户[{sub_user}], 链接[{display_link}], 消息[{message}]"
    )

    if keyboard:
        init.logger.info(f"键盘数据: {keyboard}")
        for row in keyboard.inline_keyboard:
            for button in row:
                if button.callback_data:
                    byte_len = len(button.callback_data.encode("utf-8"))
                    if byte_len > 64:
                        init.logger.error(
                            f"按钮数据过长: {byte_len} bytes - {button.callback_data[:100]}..."
                        )

    reply_params = (
        ReplyParameters(message_id=reply_to_message_id, allow_sending_without_reply=True)
        if reply_to_message_id
        else None
    )

    if post_url:
        try:
            await bot.send_photo(
                chat_id=sub_user,
                photo=post_url,
                caption=message,
                parse_mode=parse_mode,
                reply_markup=keyboard,
                reply_parameters=reply_params,
                read_timeout=30,
                write_timeout=30,
                connect_timeout=10,
                pool_timeout=10,
            )
        except RetryAfter:
            raise
        except Exception as photo_err:
            if _is_user_unreachable_error(photo_err):
                raise
            init.logger.warn(f"send_photo 失败 ({photo_err})，已降级为纯文本消息发送以免丢失通知")
            await _send_text_with_downgrade(
                bot,
                sub_user,
                message,
                parse_mode=parse_mode,
                keyboard=keyboard,
                reply_params=reply_params,
            )
    else:
        await _send_text_with_downgrade(
            bot,
            sub_user,
            message,
            parse_mode=parse_mode,
            keyboard=keyboard,
            reply_params=reply_params,
        )

    init.logger.info(f"消息已发送至 {sub_user}")


async def _drain_queue_bounded(bot, timeout_sec: float = _QUEUE_DRAIN_TIMEOUT_SEC):
    """Best-effort bounded drain of already-enqueued tasks when worker is cancelled."""
    global message_queue
    if message_queue is None:
        return
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while not message_queue.empty():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            task_data = message_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        try:
            await asyncio.wait_for(_deliver_task(bot, task_data), timeout=min(remaining, 3.0))
        except Exception as drain_err:
            init.logger.warn(f"退出排空队列任务失败: {drain_err}")
        finally:
            try:
                message_queue.task_done()
            except Exception:
                pass


async def queue_worker(loop, token):
    global global_loop, message_queue, global_bot
    """后台队列处理任务"""
    global_loop = loop

    if message_queue is None:
        message_queue = asyncio.Queue()

    import httpx

    proxy = (os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    request = HTTPXRequest(
        connection_pool_size=8,
        proxy=proxy,
        connect_timeout=10,
        pool_timeout=10,
        httpx_kwargs={"limits": httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=15.0)},
    )
    bot = Bot(token=token, request=request)
    global_bot = bot
    init.logger.info("消息队列线程启动成功！")

    try:
        while True:
            task_data = await message_queue.get()
            task_marked_done = False
            sub_user, post_url, message, keyboard, retry_count, reply_to_message_id, parse_mode = _unpack_task_data(
                task_data
            )
            try:
                await _deliver_task(bot, task_data)
                message_queue.task_done()
                task_marked_done = True
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                if not task_marked_done:
                    try:
                        message_queue.task_done()
                    except Exception:
                        pass
                raise
            except RetryAfter as e:
                raw_retry_after = getattr(e, "retry_after", 5)
                try:
                    if hasattr(raw_retry_after, "total_seconds"):
                        wait_sec = float(raw_retry_after.total_seconds()) + 1.0
                    else:
                        wait_sec = float(raw_retry_after) + 1.0
                except (TypeError, ValueError):
                    wait_sec = 6.0
                init.logger.warn(
                    f"触发 Telegram RetryAfter 限流 (尝试 {retry_count + 1}/3): "
                    f"retry_after={raw_retry_after}s，等待 {wait_sec:.1f}s 后重试"
                )
                try:
                    if retry_count < 2:
                        await message_queue.put(
                            (sub_user, post_url, message, keyboard, retry_count + 1, reply_to_message_id, parse_mode)
                        )
                        message_queue.task_done()
                        task_marked_done = True
                        await asyncio.sleep(wait_sec)
                    else:
                        init.logger.error(f"❌ RetryAfter 重试次数已达上限，放弃消息: 用户[{sub_user}]")
                        message_queue.task_done()
                        task_marked_done = True
                except Exception as retry_err:
                    init.logger.error(f"RetryAfter 重试处理失败: {retry_err}")
                    if not task_marked_done:
                        try:
                            message_queue.task_done()
                            task_marked_done = True
                        except Exception:
                            pass
            except Exception as e:
                error_msg = str(e)
                is_timeout = "Timed out" in error_msg or "TimeoutError" in error_msg
                if is_timeout:
                    init.logger.warn(
                        f"消息发送超时 (尝试 {retry_count + 1}/3): {error_msg}，但消息可能已成功发送"
                    )
                else:
                    init.logger.warn(f"队列任务处理失败 (尝试 {retry_count + 1}/3): {error_msg}")

                try:
                    should_retry = not any(tok in error_msg for tok in _NON_RETRYABLE_ERRORS)
                    if not should_retry:
                        init.logger.error(f"❌ 遇到不可重试错误，直接放弃: {error_msg}")

                    if should_retry and retry_count < 2:
                        new_retry_count = retry_count + 1
                        await message_queue.put(
                            (sub_user, post_url, message, keyboard, new_retry_count, reply_to_message_id, parse_mode)
                        )
                        init.logger.info(f"任务已重新入队，将进行第 {new_retry_count + 1} 次尝试")
                        message_queue.task_done()
                        task_marked_done = True
                        retry_delay = 5 * (2 ** retry_count)
                        await asyncio.sleep(retry_delay)
                    else:
                        if should_retry:
                            init.logger.error(
                                f"❌ 任务重试次数已达上限，放弃重试: 用户[{sub_user}], 错误: {error_msg}"
                            )
                        else:
                            init.logger.error(
                                f"❌ 任务因不可重试错误直接放弃: 用户[{sub_user}], 错误: {error_msg}"
                            )
                        init.logger.error(f"❌ 失败消息内容: {message}")
                        message_queue.task_done()
                        task_marked_done = True
                except Exception as retry_error:
                    init.logger.error(f"重试处理失败: {retry_error}")
                    if not task_marked_done:
                        try:
                            message_queue.task_done()
                            task_marked_done = True
                        except Exception:
                            pass
    except asyncio.CancelledError:
        await _drain_queue_bounded(bot)
        raise
    finally:
        shutdown_fn = getattr(bot, "shutdown", None)
        if callable(shutdown_fn):
            try:
                res = shutdown_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception as shutdown_err:
                if init.logger:
                    init.logger.debug(f"关闭消息队列 Bot 连接池失败: {shutdown_err}")
