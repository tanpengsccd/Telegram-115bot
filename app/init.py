# -*- coding: utf-8 -*-

import os
import yaml
import sys
import shutil
from typing import Optional
from telethon import TelegramClient


# 模块路径现在通过 Dockerfile 中的 PYTHONPATH 环境变量设置
# 为了兼容本地开发，添加后备路径设置
def _ensure_module_paths():
    """
    确保模块路径可用，兼容多种部署环境
    - 原始Docker环境：PYTHONPATH已设置
    - 本地开发环境：自动添加项目路径
    - 其他容器环境：智能检测并添加必要路径
    """
    current_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.dirname(current_dir)

    sub_dirs = [
        os.path.join(current_dir, 'utils'),
        os.path.join(current_dir, 'core'),
        os.path.join(current_dir, 'handlers'),
    ]

    # 检测是否在 /app/app 这种嵌套结构中
    if current_dir.endswith('/app/app') or current_dir.endswith('\\app\\app'):
        # 在嵌套app目录中，需要添加上层app目录到路径
        upper_app_dir = os.path.dirname(current_dir)  # /app
        required_paths = [upper_app_dir, current_dir, parent_dir, *sub_dirs]
    else:
        # 标准结构
        required_paths = [current_dir, parent_dir, *sub_dirs]

    for path in required_paths:
        if path not in sys.path:
            sys.path.insert(0, path)

    # 调试信息：显示添加的路径（仅在debug模式下）
    if os.environ.get('DEBUG_PATHS'):
        print(f"Current directory: {current_dir}")
        print(f"Added paths to sys.path: {required_paths}")
        print(f"Current sys.path: {sys.path[:5]}...")  # 只显示前5个路径

# 执行路径检查
_ensure_module_paths()

from app.core.open_115 import OpenAPI_115, RateLimitAPIError
_REAL_OPENAPI_115_CLS = OpenAPI_115
from app.utils.logger import Logger
from app.utils.sqlitelib import *


# 自动识别固定用户数据目录（优先显式环境变量 DATA_DIR / TEMP_DIR / APP_DIR，再回落 /.dockerenv）
def _resolve_runtime_paths():
    env_data_dir = (os.environ.get("DATA_DIR") or "").strip()
    env_temp_dir = (os.environ.get("TEMP_DIR") or "").strip()
    env_app_dir = (os.environ.get("APP_DIR") or "").strip()
    in_docker = os.path.exists("/.dockerenv")

    if env_data_dir:
        config_dir = env_data_dir
    elif in_docker:
        config_dir = "/config"
    else:
        config_dir = "config"

    if env_temp_dir:
        temp_dir = env_temp_dir
    elif in_docker:
        temp_dir = "/tmp"
    else:
        temp_dir = "tmp"

    if env_app_dir:
        app_dir = env_app_dir
    elif in_docker:
        app_dir = "/srv/app/app" if os.path.isdir("/srv/app/app") else "/app"
    else:
        app_dir = "app"

    env_debug = (os.environ.get("DEBUG_MODE") or "").strip().lower()
    if env_debug in ("1", "true", "yes", "on"):
        is_debug = True
    elif env_debug in ("0", "false", "no", "off"):
        is_debug = False
    else:
        is_debug = not (in_docker or bool(env_data_dir and env_app_dir))
    return is_debug, config_dir, temp_dir, app_dir


debug_mode, CONFIG, TEMP, APP = _resolve_runtime_paths()

# 全局日志
logger: Optional[Logger] = None

# 全局配置
bot_config = dict()

# 115开放API对象
openapi_115 = None

# Tg 用户客户端
tg_user_client: Optional[TelegramClient] = None

# 用户消息收集缓冲区（用于合并短时间内的多条链接消息）
pending_messages_buffer = {}

# 全部持久用户数据均固定存放在 CONFIG 目录（100% 纯用户数据，方便脚本随时备份恢复）
CONFIG_FILE = os.path.join(CONFIG, "config.yaml")
STRATEGY_FILE = os.path.join(CONFIG, "crawling_strategy.yaml")
TG_SESSION_FILE = os.path.join(CONFIG, "user_session.session")
DB_FILE = os.path.join(CONFIG, "db.db")
TOKEN_FILE = os.path.join(CONFIG, "115_tokens.json")
COOKIE_FILE = os.path.join(CONFIG, "115_cookie.json")

# 运行日志独立存放在 TEMP 目录（不污染 config/ 持久用户数据目录）
LOG_FILE = os.path.join(TEMP, "115bot.log")
IMAGE_PATH = os.path.join(APP, "images")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"


def create_logger():
    """
    创建全局日志对象（对 None、非字符串或非法 log_level 安全兜底回退 'info' 并告警）
    :return:
    """
    global logger
    import logging
    from app.utils.logger import resolve_log_level

    cfg = bot_config if isinstance(bot_config, dict) else {}
    raw_level = cfg.get('log_level', 'info') if 'log_level' in cfg else 'info'
    log_level, warn_msg = resolve_log_level(raw_level, default=logging.INFO)
    # 全局日志实例，输出到命令行和文件
    logger = Logger(level=log_level, debug_model=debug_mode)
    if warn_msg:
        logger.warn(warn_msg)
    logger.info("Logger init success!")


def load_yaml_config(strict: bool = False):
    """
    读取并迁移配置文件；若 config.yaml 尚不存在，则以零配置默认值启动（进入 Web 初始化向导）。
    strict=True 时解析失败直接抛异常并保持原内存 bot_config 不变（不降级清零）。
    """
    global bot_config, CONFIG_FILE
    previous_config = bot_config
    try:
        from app.core.config_store import load_config_from_disk
        bot_config = load_config_from_disk(CONFIG_FILE)
        return bot_config
    except Exception as e:
        bot_config = previous_config
        if strict:
            raise
        print(f"配置文件[{CONFIG_FILE}]格式有误，请检查: {e}")
        if not isinstance(bot_config, dict) or not bot_config:
            from app.core.config_store import build_default_config
            bot_config = build_default_config()
        return bot_config


def get_bot_token():
    global CONFIG_FILE, bot_config
    if not bot_config:
        load_yaml_config()
    return str((bot_config or {}).get('bot_token') or "").strip()

def create_tmp():
    os.makedirs(CONFIG, exist_ok=True)
    abs_temp = os.path.abspath(TEMP)
    real_temp = os.path.realpath(abs_temp)
    is_system_tmp = abs_temp in ("/tmp", "/var/tmp") or real_temp in ("/tmp", "/var/tmp", "/private/tmp")
    if not os.path.exists(TEMP):
        if is_system_tmp:
            os.makedirs(TEMP, exist_ok=True)
        else:
            os.makedirs(TEMP, mode=0o750, exist_ok=True)
            try:
                os.chmod(TEMP, 0o750)
            except Exception:
                pass
    elif not is_system_tmp:
        try:
            os.chmod(TEMP, 0o750)
        except Exception:
            pass

def initialize_tg_usr_client():
    """
    初始化Tg用户客户端
    :return: bool - 初始化是否成功
    """
    global tg_user_client, bot_config, logger
    try:
        if not (bot_config.get('tg_api_id') and bot_config.get('tg_api_hash') and bot_config.get('bot_name')):
            logger.warn("缺少必要的Telegram API配置 (tg_api_id & tg_api_hash & bot_name), 无法使用视频上传功能。")
            tg_user_client = None
            return False
            
        api_id = bot_config['tg_api_id']
        api_hash = bot_config['tg_api_hash']

        # 检查并验证session文件
        if not create_tg_session_file():
            logger.warn("Session文件不可用，视频上传功能将被禁用。")
            tg_user_client = None
            return False
        
        # 创建客户端实例
        tg_user_client = TelegramClient(TG_SESSION_FILE, api_id, api_hash)
        logger.info(f"Telegram User Client 初始化成功，session路径: {TG_SESSION_FILE}")
        return True
        
    except Exception as e:
        logger.error(f"Telegram User Client initialization failed: {e}")
        tg_user_client = None
        return False
    
def initialize_115open():
    """
    初始化115开放API客户端（先在局部构造并校验，失败绝不将现役 openapi_115 置 None）
    :return: bool - 初始化是否成功
    """
    global openapi_115, logger
    previous_client = openapi_115
    has_active_real_client = (
        isinstance(previous_client, _REAL_OPENAPI_115_CLS)
        and bool(getattr(previous_client, "access_token", ""))
        and bool(getattr(previous_client, "refresh_token", ""))
    )
    try:
        candidate = OpenAPI_115()
        # 检查是否成功获取到token
        if candidate.access_token and candidate.refresh_token:
            try:
                user_info = candidate.get_user_info()
            except RateLimitAPIError as e:
                openapi_115 = candidate
                if logger:
                    logger.warn(f"115 OpenAPI 启动校验触发访问上限，保留已加载 Token 客户端待稍后恢复: {e}")
                return True
            except Exception as e:
                if not has_active_real_client:
                    openapi_115 = candidate
                if logger:
                    logger.warn(f"115 OpenAPI 启动校验遇临时异常，保留已加载 Token 客户端待后续自动恢复: {e}")
                return False
            if not isinstance(user_info, dict) or 'user_name' not in user_info:
                if logger:
                    logger.error("115 OpenAPI客户端初始化失败: 无法获取用户信息（Token可能已失效，请发送 /auth 重新授权）")
                if not has_active_real_client:
                    openapi_115 = candidate
                return False
            openapi_115 = candidate
            if logger:
                logger.info("115 OpenAPI客户端初始化成功")
            return True
        else:
            if logger:
                logger.error("115 OpenAPI客户端初始化失败: 无法获取有效的token")
            if previous_client is None:
                openapi_115 = candidate
            return False
    except Exception as e:
        if logger:
            logger.error(f"115 OpenAPI客户端初始化失败: {e}")
        return False


def check_user(user_id):
    global bot_config
    from app.core.config_store import normalize_allowed_users
    users = normalize_allowed_users((bot_config or {}).get('allowed_user'))
    try:
        return int(user_id) in users
    except (TypeError, ValueError):
        return False


def get_primary_user():
    """
    获取主用户ID (用于系统消息发送)
    如果配置了多个用户，返回第一个用户；未配置时返回 None
    """
    global bot_config
    from app.core.config_store import normalize_allowed_users
    users = normalize_allowed_users((bot_config or {}).get('allowed_user'))
    return users[0] if users else None


def get_all_users():
    """
    获取所有授权用户ID列表
    """
    global bot_config
    from app.core.config_store import normalize_allowed_users
    return normalize_allowed_users((bot_config or {}).get('allowed_user'))

def create_tg_session_file():
    """
    创建或验证Telegram session文件
    如果session文件存在但已过期，会重新创建
    """
    tg_api_id = bot_config.get('tg_api_id', "")
    tg_api_hash = bot_config.get('tg_api_hash', "")
    
    if not (tg_api_id and tg_api_hash):
        logger.error("缺少 tg_api_id 或 tg_api_hash 配置")
        return False
    
    # 检查session文件是否存在
    if os.path.exists(TG_SESSION_FILE):
        logger.info("检测到现有session文件")
        
        # 检查session文件是否为空或损坏
        try:
            file_size = os.path.getsize(TG_SESSION_FILE)
            if file_size == 0:
                logger.warn("Session文件为空，删除并提示重新创建")
                os.remove(TG_SESSION_FILE)
            else:
                logger.info("Session文件存在且不为空，假定有效")
                return True
        except Exception as e:
            logger.error(f"检查session文件时出错: {e}")
            # 删除可能损坏的session文件
            if os.path.exists(TG_SESSION_FILE):
                os.remove(TG_SESSION_FILE)
    
    # session文件不存在或无效时的提示
    if not os.path.exists(TG_SESSION_FILE):
        logger.warn("Session文件不存在，无法使用大视频转存功能！")
        logger.warn("请手动运行 create_tg_session_file.py 脚本来创建session文件。")
        logger.warn("或者将现有的 user_session.session 文件放置到 config 目录中。")
        logger.info("注意: 如果session文件过期，在实际使用时会自动重新授权")
        return False
    
    return True

def init_db():
    from app.core.batch_task_manager import initialize_batch_task_tables, migrate_legacy_offline_tasks
    from app.core.config_store import (
        DB_SCHEMA_VERSION,
        get_last_loaded_config_version,
        is_config_in_active_data_dir,
        mark_legacy_db_settings_migrated,
        save_config_atomic,
        sync_legacy_db_settings_into_config,
    )
    from app.utils.operation_log import ensure_operation_log_table
    from app.utils.sqlitelib import configure_db_journal_mode, set_db_user_version

    # 从环境变量读取 RESET_SQL，默认为 False
    reset_sql = os.environ.get('RESET_SQL', 'false').lower() in ('true', '1', 'yes')

    # 单连接完成建表、journal_mode 与 schema version，彻底消除嵌套子连接
    with SqlLiteLib() as sqlite:
        configure_db_journal_mode("DELETE", sqlite_conn=sqlite)
        create_table_query = '''
        CREATE TABLE IF NOT EXISTS offline_task (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT, -- 任务标题
            save_path TEXT, -- 保存路径
            magnet TEXT, -- 磁力链接
            is_download TINYINT DEFAULT 0, -- 是否下载, 0或1, 默认0
            retry_count INTEGER DEFAULT 1, -- 重试次数
            completed_at DATETIME, -- 完成时间
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP -- 创建时间，默认当前时间
        );
        '''
        sqlite.execute_sql(create_table_query)

        # 复用同一 sqlite 连接初始化批量任务表，不在连接内嵌套打开新连接
        initialize_batch_task_tables(reset_sql=reset_sql, sqlite=sqlite, run_migration=False)
        ensure_operation_log_table(sqlite, db_path=DB_FILE)
        set_db_user_version(DB_SCHEMA_VERSION, sqlite_conn=sqlite)

    # 关闭初始化连接后再执行旧数据迁移与配置同步，杜绝连接嵌套与锁竞争
    try:
        migrated = migrate_legacy_offline_tasks()
        if migrated and logger:
            logger.info(f"📦 已将 {migrated} 条旧版 /rl 重试记录迁移到统一任务队列")
    except Exception as e:
        if logger:
            logger.warn(f"迁移旧版重试记录失败: {e}")

    # 启动期扫描进程异常退出遗留的孤立 pending 子项（若 115 客户端已就绪则立即核对云端状态恢复）
    try:
        if openapi_115 is not None:
            from app.core.batch_task_retry import recover_orphaned_pending_tasks
            recover_orphaned_pending_tasks(startup=True)
    except Exception as e:
        if logger:
            logger.warn(f"启动恢复孤立 pending 任务失败: {e}")

    # 仅在旧版本（old_ver < CONFIG_VERSION）且迁移标记未完成时执行一次同步，确立 config.yaml 为单真源
    if os.path.exists(CONFIG_FILE) and is_config_in_active_data_dir():
        old_ver = get_last_loaded_config_version()
        if sync_legacy_db_settings_into_config(bot_config, old_ver=old_ver):
            save_config_atomic(bot_config)
    elif is_config_in_active_data_dir():
        mark_legacy_db_settings_migrated()

    if logger:
        logger.info(f"init DataBase success (schema v{DB_SCHEMA_VERSION}).")
        

def init_log():
    create_tmp()
    create_logger()


def init():
    """
    初始化应用程序
    注意：确保 create_tmp() 先于 create_logger() 执行，避免日志目录权限/不存在问题。
    """
    global bot_config, logger
    load_yaml_config()
    create_tmp()
    create_logger()
    init_db()
    initialize_tg_usr_client()

if __name__ == "__main__":
    load_yaml_config()