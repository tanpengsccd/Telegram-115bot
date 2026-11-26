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

from app.core.open_115 import OpenAPI_115
from app.utils.logger import Logger
from app.utils.sqlitelib import *


# 自动识别固定用户数据目录（DATA_DIR 环境变量优先；否则容器内使用 /config，本地使用 config）
def _resolve_runtime_paths():
    env_data_dir = (os.environ.get("DATA_DIR") or "").strip()
    in_docker = os.path.exists("/.dockerenv")
    if env_data_dir:
        config_dir = env_data_dir
        temp_dir = (os.environ.get("TEMP_DIR") or "").strip() or ("/tmp" if in_docker else "tmp")
        app_dir = "/app" if in_docker and os.path.isdir("/app/images") else "app"
        is_debug = not in_docker
    elif in_docker:
        config_dir = "/config"
        temp_dir = "/tmp"
        app_dir = "/app"
        is_debug = False
    else:
        config_dir = "config"
        temp_dir = "tmp"
        app_dir = "app"
        is_debug = True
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

# aria2 客户端
aria2_client = None

# 用户消息收集缓冲区（用于合并短时间内的多条链接消息）
pending_messages_buffer = {}

# 全部持久用户数据均固定存放在 CONFIG 目录（100% 纯用户数据，方便脚本随时备份恢复）
CONFIG_FILE = os.path.join(CONFIG, "config.yaml")
STRATEGY_FILE = os.path.join(CONFIG, "crawling_strategy.yaml")
TG_SESSION_FILE = os.path.join(CONFIG, "user_session.session")
DB_FILE = os.path.join(CONFIG, "db.db")
TOKEN_FILE = os.path.join(CONFIG, "115_tokens.json")

# 运行日志独立存放在 TEMP 目录（不污染 config/ 持久用户数据目录）
LOG_FILE = os.path.join(TEMP, "115bot.log")
IMAGE_PATH = os.path.join(APP, "images")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"


def create_logger():
    """
    创建全局日志对象
    :return:
    """
    global logger
    import logging
    from typing import Dict
    # 日志级别映射字典
    LOG_LEVEL_MAP: Dict[str, int] = {
        'debug': logging.DEBUG,
        'info': logging.INFO,
        'warning': logging.WARNING,
        'error': logging.ERROR,
        'critical': logging.CRITICAL
    }
    log_level = bot_config.get('log_level', 'info').lower()
    log_level = LOG_LEVEL_MAP.get(log_level, logging.INFO)
    # 全局日志实例，输出到命令行和文件
    logger = Logger(level=log_level, debug_model=debug_mode)
    logger.info("Logger init success!")


def load_yaml_config():
    """
    读取并迁移配置文件；若 config.yaml 尚不存在，则以零配置默认值启动（进入 Web 初始化向导）。
    """
    global bot_config, CONFIG_FILE
    try:
        from app.core.config_store import load_config_from_disk
        bot_config = load_config_from_disk(CONFIG_FILE)
    except Exception as e:
        print(f"配置文件[{CONFIG_FILE}]格式有误，请检查: {e}")
        from app.core.config_store import build_default_config
        bot_config = build_default_config()


def get_bot_token():
    global CONFIG_FILE, bot_config
    if not bot_config:
        load_yaml_config()
    return str((bot_config or {}).get('bot_token') or "").strip()

def create_tmp():
    os.makedirs(CONFIG, exist_ok=True)
    if not os.path.exists(TEMP):
        os.makedirs(TEMP, mode=0o777, exist_ok=True)
        try:
            os.chmod(TEMP, 0o777)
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
    初始化115开放API客户端
    :return: bool - 初始化是否成功
    """
    global openapi_115, logger
    try:
        openapi_115 = OpenAPI_115()
        # 检查是否成功获取到token
        if openapi_115.access_token and openapi_115.refresh_token:
            user_info = openapi_115.get_user_info()
            if not isinstance(user_info, dict) or 'user_name' not in user_info:
                logger.error("115 OpenAPI客户端初始化失败: 无法获取用户信息（Token可能已失效，请发送 /auth 重新授权）")
                return False
            logger.info("115 OpenAPI客户端初始化成功")
            return True
        else:
            logger.error("115 OpenAPI客户端初始化失败: 无法获取有效的token")
            return False
    except Exception as e:
        logger.error(f"115 OpenAPI客户端初始化失败: {e}")
        openapi_115 = None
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

def init_aria2():
    from app.utils.aria2 import create_aria2_client
    global bot_config, aria2_client
    if not bot_config.get('aria2', {}).get('enable', False):
        logger.info("Aria2功能未启用，跳过Aria2客户端初始化。")
        aria2_client = None
        return
    aria2_client = create_aria2_client(
        host=bot_config.get('aria2').get('host', ''),
        port=bot_config.get('aria2').get('port', ''),
        secret=bot_config.get('aria2').get('rpc_secret', '')
    )
    if aria2_client:
        logger.info("Aria2客户端初始化完毕！")
    else:
        aria2_client = None

def init_db():
    with SqlLiteLib() as sqlite:
        # 创建表（如果不存在）
        # create_table_query = '''
        # CREATE TABLE IF NOT EXISTS subscribe (
        #     id INTEGER PRIMARY KEY AUTOINCREMENT,
        #     actor_name TEXT, -- 演员名称
        #     actor_id TEXT, -- 演员ID
        #     number TEXT, -- 相关编号
        #     pub_date DATETIME, -- 发布时间
        #     title TEXT, -- 标题
        #     post_url TEXT, -- 封面URL
        #     is_download TINYINT DEFAULT 0, -- 是否下载, 0或1, 默认0
        #     score REAL,
        #     magnet TEXT,
        #     sub_user INTEGER,
        #     pub_url TEXT,
        #     created_at DATETIME DEFAULT CURRENT_TIMESTAMP -- 创建时间，默认当前时间
        # );
        # '''
        # sqlite.execute_sql(create_table_query)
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

        # 批量任务管理表
        from app.core.batch_task_manager import initialize_batch_task_tables
        from app.core.config_store import (
            DB_SCHEMA_VERSION,
            is_config_in_active_data_dir,
            save_config_atomic,
            sync_legacy_db_settings_into_config,
        )
        from app.utils.sqlitelib import set_db_user_version

        # 从环境变量读取 RESET_SQL，默认为 False
        reset_sql = os.environ.get('RESET_SQL', 'false').lower() in ('true', '1', 'yes')
        initialize_batch_task_tables(reset_sql=reset_sql)
        from app.utils.operation_log import ensure_operation_log_table
        ensure_operation_log_table(sqlite)
        set_db_user_version(DB_SCHEMA_VERSION)

        # 旧版本升级：自动把旧 SQLite bot_setting 一次性同步进 config.yaml
        if os.path.exists(CONFIG_FILE) and is_config_in_active_data_dir():
            if sync_legacy_db_settings_into_config(bot_config):
                save_config_atomic(bot_config)

        logger.info(f"init DataBase success (schema v{DB_SCHEMA_VERSION}).")
        

def init_log():
    create_logger()


def init():
    """
    初始化应用程序
    注意：load_model() 已经在模块导入时调用，这里不再重复调用
    """
    global bot_config, logger
    load_yaml_config()
    create_logger()
    create_tmp()
    init_db()
    initialize_tg_usr_client()
    init_aria2()

if __name__ == "__main__":
    load_yaml_config()