# -*- coding: utf-8 -*-

import logging
from logging.handlers import RotatingFileHandler
import os

LOG_MAX_BYTES = 20 * 1024 * 1024  # 20 MB 单文件轮转上限
LOG_BACKUP_COUNT = 3


class Logger:
    def __init__(self, level=logging.INFO, debug_model=False):
        """
        日志类构造函数
        :param level: 日志级别
        """
        self.logger = logging.getLogger()
        self.logger.setLevel(level)
        fmt = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s', '%Y-%m-%d %H:%M:%S')

        # 设置控制台输出
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        ch.setLevel(level)
        self.logger.addHandler(ch)

        # 运行日志独立存放于 tmp/115bot.log（追加轮转，保留最近 3 份 20MB 归档，不混入 config/）
        import init
        log_file = getattr(init, "LOG_FILE", None) or os.path.join(getattr(init, "TEMP", "tmp"), "115bot.log")
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        fs = RotatingFileHandler(
            log_file,
            mode='a',
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        fs.setLevel(level)
        fs.setFormatter(fmt)
        self.logger.addHandler(fs)

    def debug(self, message, *args, **kwargs):
        """
        调试消息
        :param message: 调试日志消息
        :return:
        """
        self.logger.debug(message, *args, **kwargs)

    def info(self, message, *args, **kwargs):
        """
        日志消息
        :param message: 日志消息
        :return:
        """
        self.logger.info(message, *args, **kwargs)

    def warn(self, message, *args, **kwargs):
        """
        告警消息
        :param message: 告警消息
        :return:
        """
        self.logger.warning(message, *args, **kwargs)
        
    def warning(self, message, *args, **kwargs):
        """
        告警消息
        :param message: 告警消息
        :return:
        """
        self.logger.warning(message, *args, **kwargs)

    def error(self, message, *args, **kwargs):
        """
        错误消息
        :param message: 错误消息
        :return:
        """
        self.logger.error(message, *args, **kwargs)

    def cri(self, message, *args, **kwargs):
        """
        关键消息
        :param message: 关键消息
        :return:
        """
        self.logger.critical(message, *args, **kwargs)

