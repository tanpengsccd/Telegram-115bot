# -*- coding: utf-8 -*-

import json
import logging
import os
import signal
import sys
import time
from typing import Any, Dict, Optional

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
from app.version import BOT_VERSION, get_build_meta


def get_version(md_format=False):
    version = BOT_VERSION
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


def _write_bootstrap_password_file(password: str, username: str = "admin") -> str:
    """原子写入 0o600 权限的首次 Web 初始密码凭据文件（严禁打印明文密码至 stderr 或日志）。"""
    cfg_dir = getattr(init, "CONFIG", None) or "config"
    os.makedirs(cfg_dir, exist_ok=True)
    target_path = os.path.join(cfg_dir, ".web_initial_password")
    tmp_path = f"{target_path}.tmp.{os.getpid()}"
    content = (
        f"username={username}\n"
        f"password={password}\n"
        "# 首次登录 Web 控制台后请立即修改密码并删除此文件。\n"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except Exception:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
        os.chmod(target_path, 0o600)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return target_path


def handle_web_auth_bootstrap(auth_result: Any) -> Optional[str]:
    """
    安全处理 Web 鉴权引导返回值：
    - 绝对禁止将明文密码写入 stderr 或任何日志；
    - 若包含 bootstrap_password_file，仅输出文件路径与领取方式；
    - 若仅含 bootstrap_password / generated_password，则写入 0o600 文件 config/.web_initial_password 并仅提示路径。
    """
    if not isinstance(auth_result, dict):
        return None
    username = str(auth_result.get("username") or "admin").strip() or "admin"
    pwd_file = str(auth_result.get("bootstrap_password_file") or "").strip()
    plain_pwd = str(
        auth_result.get("bootstrap_password")
        or auth_result.get("generated_password")
        or ""
    ).strip()

    if pwd_file:
        notice = (
            f"[Telegram-115Bot] 已为 Web 账号「{username}」生成一次性初始密码，"
            f"请查看仅属主可读凭据文件: {pwd_file}（登录后请立即修改密码并清理该文件）"
        )
        try:
            print(notice, file=sys.stderr, flush=True)
        except Exception:
            pass
        if init.logger:
            init.logger.warn(
                f"🔐 Web 账号「{username}」一次性初始密码已保存至 0600 凭据文件: {pwd_file}（未输出明文）"
            )
        return pwd_file

    if plain_pwd:
        written_path = _write_bootstrap_password_file(plain_pwd, username=username)
        notice = (
            f"[Telegram-115Bot] 已为 Web 账号「{username}」生成一次性初始密码，"
            f"请查看仅属主可读凭据文件: {written_path}（权限 0600，登录后请立即修改密码并删除该文件）"
        )
        try:
            print(notice, file=sys.stderr, flush=True)
        except Exception:
            pass
        if init.logger:
            init.logger.warn(
                f"🔐 Web 账号「{username}」一次性初始密码已写入 0600 凭据文件: {written_path}（未输出明文）"
            )
        return written_path

    return None


def main():
    init.init()
    update_logger_level()

    # 初始化 115 OpenAPI（零配置或 Token 过期时优雅降级，用户可在 Web 初始化向导或 /auth 扫码授权）
    is_115_ready = init.initialize_115open()
    if not is_115_ready:
        init.logger.warn("115 尚未授权或 Token 已失效，程序将继续启动以便通过 Web 控制台或 /auth 扫码授权。")
    else:
        try:
            from app.core.batch_task_retry import recover_orphaned_pending_tasks
            recover_orphaned_pending_tasks(startup=True)
        except Exception as rec_err:
            if init.logger:
                init.logger.warn(f"启动扫描遗留 pending 任务失败: {rec_err}")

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
    import app.web.auth as web_auth

    try:
        if is_web_enabled():
            if is_system_initialized():
                init_auth_fn = getattr(web_auth, "ensure_web_auth_initialized", None) or getattr(
                    web_auth, "ensure_web_credentials"
                )
                auth_res = init_auth_fn()
                handle_web_auth_bootstrap(auth_res)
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
