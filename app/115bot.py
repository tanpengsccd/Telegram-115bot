# -*- coding: utf-8 -*-

import json
import logging
import os
import signal
import time

# 导入 init 模块（此时 __init__.py 已经设置了模块路径）
import init

from telegram.helpers import escape_markdown
from app.handlers.menu_handler import build_help_text
from app.core.config_store import has_valid_tg_config
from app.core.scheduler import shutdown_scheduler, start_scheduler
from app.core.tg_bot_manager import (
    build_bot_request,
    get_bot_menu,
    log_raw_update,
    on_error,
    react_on_incoming_message,
    send_start_message,
    tg_bot_manager,
)


def get_version(md_format=False):
    version = "v3.2.13"
    if md_format:
        return escape_markdown(version, version=2)
    return version


def get_help_info():
    return build_help_text()


def update_logger_level():
    # 禁用 HTTP 库的冗余日志
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    logging.getLogger('urllib3.connectionpool').setLevel(logging.WARNING)
    # 禁用 Telegram 库的冗余日志
    logging.getLogger('telegram').setLevel(logging.WARNING)
    logging.getLogger('telegram.ext.Application').setLevel(logging.WARNING)
    logging.getLogger('telegram.ext.Updater').setLevel(logging.WARNING)
    logging.getLogger('telegram.Bot').setLevel(logging.WARNING)


def main():
    init.init()
    update_logger_level()

    # 初始化 115 OpenAPI（零配置或 Token 过期时优雅降级，用户可在 Web 初始化向导或 /auth 扫码授权）
    is_115_ready = init.initialize_115open()
    if not is_115_ready:
        init.logger.warn("115 尚未授权或 Token 已失效，程序将继续启动以便通过 Web 控制台或 /auth 扫码授权。")

    # 启动后台定时任务调度器（BackgroundScheduler 幂等防重入）
    start_scheduler()
    init.logger.info("定时任务调度器启动成功！")

    # 若已配置有效的 Telegram bot_token，热启动 Telegram Bot 线程；否则纯 Web 模式待命
    if has_valid_tg_config():
        tg_bot_manager.start()
    else:
        init.logger.info("ℹ️ 尚未配置有效的 Telegram bot_token，程序将以纯 Web 模式运行，可随时在 Web 控制台完成配置并热启动 TG Bot。")

    # 启动 Web 控制台与 REST API 服务
    from app.web.app import create_web_app
    from app.web.config import get_web_config, is_web_enabled
    from app.core.config_store import is_system_initialized
    from app.web.auth import ensure_web_credentials

    try:
        if is_web_enabled():
            if is_system_initialized():
                ensure_web_credentials()
            cfg = get_web_config()
            host = cfg["host"]
            port = cfg["port"]
            import uvicorn

            init.logger.info(f"🌐 Web 控制台与 REST API 已启动: http://{host}:{port}（Swagger 文档: /docs）")
            web_app = create_web_app()
            # log_config=None 防止 Uvicorn dictConfig 清除根 Logger 的 tmp/115bot.log FileHandler
            uvicorn.run(web_app, host=host, port=port, log_config=None, access_log=False)
        else:
            init.logger.info("Web 控制台未启用（web.enabled=false），仅运行 Telegram Bot。")
            stop_flag = False

            def _handle_sig(*_):
                nonlocal stop_flag
                stop_flag = True

            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)
            while not stop_flag:
                time.sleep(1)
    except KeyboardInterrupt:
        init.logger.info("程序已被用户终止（Ctrl+C）。")
    finally:
        tg_bot_manager.stop()
        try:
            shutdown_scheduler(wait=True)
        except Exception as sched_err:
            if init.logger:
                init.logger.warn(f"关闭定时任务调度器异常: {sched_err}")
        try:
            from app.handlers.download_handler import shutdown_download_executor
            shutdown_download_executor()
        except Exception as dl_err:
            if init.logger:
                init.logger.warn(f"关闭下载线程池异常: {dl_err}")
        if init.logger:
            init.logger.info("程序已停止运行。")


if __name__ == '__main__':
    main()
