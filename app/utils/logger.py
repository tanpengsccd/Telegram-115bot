# -*- coding: utf-8 -*-

import logging
from logging.handlers import RotatingFileHandler
import os
import re
from typing import Dict, Optional, Tuple

LOG_MAX_BYTES = 20 * 1024 * 1024  # 20 MB 单文件轮转上限
LOG_BACKUP_COUNT = 3

LOG_LEVEL_MAP: Dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}

_VALID_INT_LOG_LEVELS = frozenset(LOG_LEVEL_MAP.values())

_TG_BOT_TOKEN_RE = re.compile(r"(?<!\d)\d{6,15}:[A-Za-z0-9_-]{20,}")
_BEARER_TOKEN_RE = re.compile(r"(\bBearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_URL_EMBEDDED_AUTH_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@\"'<>?#]+):([^/\s\"'<>?#]+)@",
)
_URL_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:passkey|token|apikey|api_key|x-api-key|secret|auth|sig|signature|cookie|password|pwd|access_token|refresh_token|mcp_token|bot_token|session_secret)=)([^&#\s\"'<>]+)",
    re.IGNORECASE,
)
_COOKIE_KV_SECRET_RE = re.compile(
    r"(\b(?:UID|CID|SEID|KID)\s*(?:=|:)\s*[\"']?)([^;,\s\"'&}\]]+)([\"']?)",
    re.IGNORECASE,
)
_NAMED_SECRET_KV_RE = re.compile(
    r"([\"']?\b(?:access_token|refresh_token|api_key|apikey|x-api-key|bot_token|tg_api_hash|session_secret|mcp_token|passkey|token|secret|auth|sig|signature|cookie|password|pwd)\b[\"']?\s*(?:=|:)\s*[\"']?)(?!\[REDACTED|(?:true|false|null|none)\b)([^\"',\s&}\]>]+)([\"']?)",
    re.IGNORECASE,
)
_T115_API_KEY_RE = re.compile(r"\bt115_[0-9a-fA-F]{16,}\b")


def redact_secret_text(text: str) -> str:
    """脱敏日志正文与异常堆栈中的敏感凭据（Telegram Token、Bearer、URL 内嵌账密、查询参数、Cookie、API Key 等）。"""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return s
    s = _URL_EMBEDDED_AUTH_RE.sub(r"\1***:***@", s)
    s = _URL_SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", s)
    s = _TG_BOT_TOKEN_RE.sub("[REDACTED_TG_TOKEN]", s)
    s = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", s)
    s = _COOKIE_KV_SECRET_RE.sub(r"\1[REDACTED]\3", s)
    s = _NAMED_SECRET_KV_RE.sub(r"\1[REDACTED]\3", s)
    s = _T115_API_KEY_RE.sub("[REDACTED_API_KEY]", s)
    return s


def resolve_log_level(raw_level, default: int = logging.INFO) -> Tuple[int, Optional[str]]:
    """安全解析日志级别；对 None、非字符串或未知级别兜底回退 INFO 并返回告警文案。"""
    if isinstance(raw_level, bool):
        return default, f"检测到非法 log_level={raw_level!r}，已安全回退为 info"
    if isinstance(raw_level, int):
        if raw_level in _VALID_INT_LOG_LEVELS:
            return raw_level, None
        return default, f"检测到未知整型 log_level={raw_level!r}，已安全回退为 info"
    if isinstance(raw_level, str):
        cleaned = raw_level.strip().lower()
        if cleaned in LOG_LEVEL_MAP:
            return LOG_LEVEL_MAP[cleaned], None
        return default, f"检测到无效 log_level={raw_level!r}，已安全回退为 info"
    return default, f"检测到空值或非字符串 log_level={raw_level!r}，已安全回退为 info"


class SecretRedactingFilter(logging.Filter):
    """全局日志脱敏过滤器：同步脱敏日志消息与格式化后的 exc_text。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_secret_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        except Exception:
            if isinstance(record.msg, str):
                record.msg = redact_secret_text(record.msg)
        if getattr(record, "exc_text", None):
            record.exc_text = redact_secret_text(record.exc_text)
        return True


class SecretRedactingFormatter(logging.Formatter):
    """全局日志脱敏格式化器：对最终输出的完整日志行与异常堆栈执行统一脱敏。"""

    def formatException(self, ei) -> str:
        return redact_secret_text(super().formatException(ei))

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        if getattr(record, "exc_text", None):
            record.exc_text = redact_secret_text(record.exc_text)
        return redact_secret_text(rendered)


class Logger:
    def __init__(self, level=logging.INFO, debug_model=False):
        """
        日志类构造函数
        :param level: 日志级别（支持 int 或字符串，非法值安全回退 INFO）
        """
        resolved_level, warn_msg = resolve_log_level(level, default=logging.INFO)
        self.logger = logging.getLogger()
        self.logger.setLevel(resolved_level)
        if not any(isinstance(f, SecretRedactingFilter) for f in self.logger.filters):
            self.logger.addFilter(SecretRedactingFilter())

        fmt = SecretRedactingFormatter('[%(asctime)s] [%(levelname)s] %(message)s', '%Y-%m-%d %H:%M:%S')
        redact_filter = SecretRedactingFilter()

        # 设置控制台输出
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        ch.setLevel(resolved_level)
        ch.addFilter(redact_filter)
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
        fs.setLevel(resolved_level)
        fs.setFormatter(fmt)
        fs.addFilter(redact_filter)
        self.logger.addHandler(fs)

        if warn_msg:
            self.logger.warning(warn_msg)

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
