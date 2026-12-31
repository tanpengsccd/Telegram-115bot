# -*- coding: utf-8 -*-
"""Persistent bot settings (stored in SQLite) such as the retry max-wait cap configurable from the panel."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

import init
from app.utils.sqlitelib import SqlLiteLib

_TZ_CN = timezone(timedelta(hours=8))
_DAILY_USAGE_LOCK = threading.Lock()

# 第一次（对话内）等待时长：与对话内 10 分钟无进度早停一致；之后每次重新添加磁力等待时间翻倍
BASE_RETRY_WAIT_SECONDS = 600
# 面板可选的「重试最长等待上限」（小时）：24h → 48h → 96h → 192h(8天) → 384h(16天)
RETRY_CAP_OPTIONS_HOURS = (24, 48, 96, 192, 384)
DEFAULT_RETRY_MAX_WAIT_HOURS = 24
RETRY_CAP_SETTING_KEY = "retry_max_wait_hours"
AUTO_RETRY_SETTING_KEY = "auto_retry_enabled"
DEFAULT_AUTO_RETRY_ENABLED = False

# 自动重试整体预算与积压策略单真源配置
RETRY_BUDGET_PER_ROUND_KEY = "retry_budget_per_round"
DEFAULT_RETRY_BUDGET_PER_ROUND = 20
MIN_RETRY_BUDGET_PER_ROUND = 1
MAX_RETRY_BUDGET_PER_ROUND = 500
RETRY_BUDGET_PER_ROUND_OPTIONS = (10, 20, 50, 100)

RETRY_BUDGET_DAILY_KEY = "retry_budget_daily"
DEFAULT_RETRY_BUDGET_DAILY = 100
MIN_RETRY_BUDGET_DAILY = 0
MAX_RETRY_BUDGET_DAILY = 5000
RETRY_BUDGET_DAILY_OPTIONS = (50, 100, 200, 500)

RETRY_QUOTA_RESERVE_KEY = "retry_quota_reserve"
DEFAULT_RETRY_QUOTA_RESERVE = 50
MIN_RETRY_QUOTA_RESERVE = 0
MAX_RETRY_QUOTA_RESERVE = 2000
RETRY_QUOTA_RESERVE_OPTIONS = (0, 50, 100, 200)

RETRY_BACKLOG_STRATEGY_KEY = "retry_backlog_strategy"
DEFAULT_RETRY_BACKLOG_STRATEGY = "newest_first"
RETRY_BACKLOG_STRATEGIES = ("newest_first", "oldest_first", "recent_only_7d")
RETRY_BACKLOG_STRATEGY_META = {
    "newest_first": {
        "value": "newest_first",
        "label": "新任务优先",
        "description": "优先重试最近添加失败的任务组，避免被历史积压任务饿死",
    },
    "oldest_first": {
        "value": "oldest_first",
        "label": "旧任务优先",
        "description": "按到期时间从早到晚依次消化历史积压任务",
    },
    "recent_only_7d": {
        "value": "recent_only_7d",
        "label": "仅重试近 7 天",
        "description": "仅自动重试最近 7 天内创建的任务组，更早历史积压留待手动处理",
    },
}
RETRY_DAILY_USAGE_KEY = "auto_retry_daily_usage"


def ensure_settings_table(sqlite) -> None:
    sqlite.execute_sql(
        """
        CREATE TABLE IF NOT EXISTS bot_setting (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at INTEGER
        )
        """
    )


def _settings_table_exists(sqlite) -> bool:
    return bool(sqlite.query_one(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'bot_setting'"
    ))


def get_setting(key: str, default=None):
    try:
        with SqlLiteLib() as sqlite:
            if not _settings_table_exists(sqlite):
                return default
            rows = sqlite.query_all("SELECT value FROM bot_setting WHERE key = ?", (key,))
            return rows[0]["value"] if rows else default
    except Exception:
        return default


def set_setting(key: str, value) -> None:
    with SqlLiteLib() as sqlite:
        ensure_settings_table(sqlite)
        sqlite.execute_sql(
            "INSERT OR REPLACE INTO bot_setting (key, value, updated_at) VALUES (?, ?, ?)",
            (key, str(value), int(time.time())),
        )


def delete_setting(key: str) -> bool:
    try:
        with SqlLiteLib() as sqlite:
            if not _settings_table_exists(sqlite):
                return False
            exists = sqlite.query_one("SELECT COUNT(*) FROM bot_setting WHERE key = ?", (key,)) or 0
            if exists:
                sqlite.execute_sql("DELETE FROM bot_setting WHERE key = ?", (key,))
                return True
    except Exception:
        pass
    return False


def _escape_like_prefix(prefix: str) -> str:
    """转义 SQLite LIKE 通配符（\\, %, _），防止按前缀删除时误匹配无关配置键。"""
    escaped = str(prefix).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def delete_settings_by_prefix(prefix: str) -> bool:
    if not prefix:
        return False
    pattern = _escape_like_prefix(prefix)
    try:
        with SqlLiteLib() as sqlite:
            if not _settings_table_exists(sqlite):
                return False
            exists = sqlite.query_one(
                "SELECT COUNT(*) FROM bot_setting WHERE key LIKE ? ESCAPE '\\'",
                (pattern,),
            ) or 0
            if exists:
                sqlite.execute_sql(
                    "DELETE FROM bot_setting WHERE key LIKE ? ESCAPE '\\'",
                    (pattern,),
                )
                return True
    except Exception:
        pass
    return False


def normalize_retry_cap_hours(value) -> int:
    """Snap any value to the nearest allowed option (24h..384h)."""
    try:
        hours = int(float(value))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_MAX_WAIT_HOURS
    for option in RETRY_CAP_OPTIONS_HOURS:
        if hours <= option:
            return option
    return RETRY_CAP_OPTIONS_HOURS[-1]


def get_retry_max_wait_hours() -> int:
    """读取重试最长等待上限（以 config.yaml / init.bot_config 为单真源，兼容纯 DB 隔离单测）。"""
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and RETRY_CAP_SETTING_KEY in cfg and cfg.get(RETRY_CAP_SETTING_KEY) is not None:
        return normalize_retry_cap_hours(cfg.get(RETRY_CAP_SETTING_KEY))
    value = get_setting(RETRY_CAP_SETTING_KEY)
    if value is not None:
        return normalize_retry_cap_hours(value)
    return DEFAULT_RETRY_MAX_WAIT_HOURS


def get_retry_max_wait_seconds() -> int:
    return get_retry_max_wait_hours() * 3600


def set_retry_max_wait_hours(hours) -> int:
    normalized = normalize_retry_cap_hours(hours)
    set_setting(RETRY_CAP_SETTING_KEY, normalized)
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(RETRY_CAP_SETTING_KEY, normalized))
    except Exception:
        pass
    return normalized


def format_retry_cap_label(hours: Optional[int] = None) -> str:
    hours = normalize_retry_cap_hours(hours if hours is not None else get_retry_max_wait_hours())
    if hours <= 24:
        return f"{hours}小时"
    return f"{hours}小时（{hours // 24}天）"


def format_wait_duration(seconds) -> str:
    """Human readable duration, e.g. '1天2小时', '1小时20分', '20分钟'."""
    try:
        seconds = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        seconds = 0
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours:
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    if minutes:
        return f"{minutes}分钟"
    return "不到1分钟"


def _parse_bool_flag(raw, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if text in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    return default


def is_auto_retry_enabled() -> bool:
    """Return whether background automatic retry is enabled (config.yaml is single source of truth; defaults to False)."""
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and AUTO_RETRY_SETTING_KEY in cfg and cfg.get(AUTO_RETRY_SETTING_KEY) is not None:
        return _parse_bool_flag(cfg.get(AUTO_RETRY_SETTING_KEY), DEFAULT_AUTO_RETRY_ENABLED)
    value = get_setting(AUTO_RETRY_SETTING_KEY)
    if value is not None:
        return _parse_bool_flag(value, DEFAULT_AUTO_RETRY_ENABLED)
    return DEFAULT_AUTO_RETRY_ENABLED


def set_auto_retry_enabled(enabled: bool) -> bool:
    flag = bool(enabled)
    set_setting(AUTO_RETRY_SETTING_KEY, "1" if flag else "0")
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(AUTO_RETRY_SETTING_KEY, flag))
    except Exception:
        pass
    return flag


def build_retry_wait_chain_str(cap_hours: Optional[int] = None) -> Tuple[str, int]:
    """Return (formatted doubling wait chain string, total attempt count) for a cap."""
    hours = normalize_retry_cap_hours(cap_hours if cap_hours is not None else get_retry_max_wait_hours())
    cap_seconds = hours * 3600
    waits = []
    wait = BASE_RETRY_WAIT_SECONDS
    while True:
        waits.append(wait)
        if wait >= cap_seconds:
            break
        wait = min(wait * 2, cap_seconds)
    return " → ".join(format_wait_duration(w) for w in waits), len(waits)


def build_auto_retry_guide_text(cap_hours: Optional[int] = None) -> str:
    """Build detailed HTML usage guide sent whenever the user enables auto-retry."""
    hours = normalize_retry_cap_hours(cap_hours if cap_hours is not None else get_retry_max_wait_hours())
    chain, attempt_count = build_retry_wait_chain_str(hours)
    per_round = get_retry_budget_per_round()
    daily_limit = get_retry_budget_daily()
    reserve = get_retry_quota_reserve()
    strat = get_retry_backlog_strategy()
    strat_label = RETRY_BACKLOG_STRATEGY_META[strat]["label"]
    return (
        "🔁 <b>已开启自动重试机制</b>\n\n"
        "<b>📖 自动重试使用说明：</b>\n"
        "1. <b>触发条件</b>：离线任务在对话内超时，或连续 <b>10 分钟</b>无进度变化时，会自动转入后台重试队列。\n"
        "2. <b>2 倍指数退避</b>：每轮自动重新向 115 提交未完成的磁力，且本轮等待时间是上一轮的 <b>2 倍</b>，尽量减少 115 接口调用频率。\n"
        f"3. <b>当前最长等待上限</b>：<b>{format_retry_cap_label(hours)}</b>（共 {attempt_count} 次尝试）\n"
        f"   等待序列：<code>{chain}</code>\n"
        f"4. <b>配额预算保护</b>：每轮最多提交 <b>{per_round}</b> 条｜每日上限 <b>{daily_limit}</b> 条｜保留 <b>{reserve}</b> 配额给手动下载｜积压策略：<b>{strat_label}</b>。\n"
        "5. <b>结果通知</b>：后台补全成功或达到上限最终失败时，都会自动发送通知并<b>引用你最初添加任务的消息</b>（无新增进展时不刷屏）。\n"
        "6. <b>随时管理</b>：在「📥 任务队列 → 待重试」可查看每条任务是第几次尝试、下次重试时间，也可随时在 Web 设置页或本面板调整预算、上限或关闭开关。"
    )


def _clamp_int_setting(value, *, default: int, min_val: int, max_val: int, strict: bool = False, field_name: str = "") -> int:
    if isinstance(value, bool):
        if strict:
            raise ValueError(f"字段 {field_name or 'value'} 必须为整数（不允许布尔值）")
        return default
    try:
        if strict and not isinstance(value, int):
            raise ValueError(f"字段 {field_name or 'value'} 必须为整数")
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"字段 {field_name or 'value'} 必须为 {min_val}-{max_val} 的整数") from exc
        return default
    if strict and not (min_val <= parsed <= max_val):
        raise ValueError(f"字段 {field_name or 'value'} 必须在 {min_val}-{max_val} 之间，收到 {parsed}")
    return max(min_val, min(max_val, parsed))


def normalize_retry_budget_per_round(value, *, strict: bool = False) -> int:
    return _clamp_int_setting(
        value,
        default=DEFAULT_RETRY_BUDGET_PER_ROUND,
        min_val=MIN_RETRY_BUDGET_PER_ROUND,
        max_val=MAX_RETRY_BUDGET_PER_ROUND,
        strict=strict,
        field_name=RETRY_BUDGET_PER_ROUND_KEY,
    )


def normalize_retry_budget_daily(value, *, strict: bool = False) -> int:
    return _clamp_int_setting(
        value,
        default=DEFAULT_RETRY_BUDGET_DAILY,
        min_val=MIN_RETRY_BUDGET_DAILY,
        max_val=MAX_RETRY_BUDGET_DAILY,
        strict=strict,
        field_name=RETRY_BUDGET_DAILY_KEY,
    )


def normalize_retry_quota_reserve(value, *, strict: bool = False) -> int:
    return _clamp_int_setting(
        value,
        default=DEFAULT_RETRY_QUOTA_RESERVE,
        min_val=MIN_RETRY_QUOTA_RESERVE,
        max_val=MAX_RETRY_QUOTA_RESERVE,
        strict=strict,
        field_name=RETRY_QUOTA_RESERVE_KEY,
    )


def normalize_retry_backlog_strategy(value, *, strict: bool = False) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in RETRY_BACKLOG_STRATEGIES:
            return cleaned
    if strict:
        raise ValueError(
            f"字段 {RETRY_BACKLOG_STRATEGY_KEY} 必须为 {', '.join(RETRY_BACKLOG_STRATEGIES)} 之一，收到 {value!r}"
        )
    return DEFAULT_RETRY_BACKLOG_STRATEGY


def get_retry_budget_per_round() -> int:
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and RETRY_BUDGET_PER_ROUND_KEY in cfg and cfg.get(RETRY_BUDGET_PER_ROUND_KEY) is not None:
        return normalize_retry_budget_per_round(cfg.get(RETRY_BUDGET_PER_ROUND_KEY))
    value = get_setting(RETRY_BUDGET_PER_ROUND_KEY)
    if value is not None:
        return normalize_retry_budget_per_round(value)
    return DEFAULT_RETRY_BUDGET_PER_ROUND


def set_retry_budget_per_round(value) -> int:
    normalized = normalize_retry_budget_per_round(value, strict=True)
    set_setting(RETRY_BUDGET_PER_ROUND_KEY, normalized)
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(RETRY_BUDGET_PER_ROUND_KEY, normalized))
    except Exception:
        pass
    return normalized


def get_retry_budget_daily() -> int:
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and RETRY_BUDGET_DAILY_KEY in cfg and cfg.get(RETRY_BUDGET_DAILY_KEY) is not None:
        return normalize_retry_budget_daily(cfg.get(RETRY_BUDGET_DAILY_KEY))
    value = get_setting(RETRY_BUDGET_DAILY_KEY)
    if value is not None:
        return normalize_retry_budget_daily(value)
    return DEFAULT_RETRY_BUDGET_DAILY


def set_retry_budget_daily(value) -> int:
    normalized = normalize_retry_budget_daily(value, strict=True)
    set_setting(RETRY_BUDGET_DAILY_KEY, normalized)
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(RETRY_BUDGET_DAILY_KEY, normalized))
    except Exception:
        pass
    return normalized


def get_retry_quota_reserve() -> int:
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and RETRY_QUOTA_RESERVE_KEY in cfg and cfg.get(RETRY_QUOTA_RESERVE_KEY) is not None:
        return normalize_retry_quota_reserve(cfg.get(RETRY_QUOTA_RESERVE_KEY))
    value = get_setting(RETRY_QUOTA_RESERVE_KEY)
    if value is not None:
        return normalize_retry_quota_reserve(value)
    return DEFAULT_RETRY_QUOTA_RESERVE


def set_retry_quota_reserve(value) -> int:
    normalized = normalize_retry_quota_reserve(value, strict=True)
    set_setting(RETRY_QUOTA_RESERVE_KEY, normalized)
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(RETRY_QUOTA_RESERVE_KEY, normalized))
    except Exception:
        pass
    return normalized


def get_retry_backlog_strategy() -> str:
    cfg = getattr(init, "bot_config", None)
    if isinstance(cfg, dict) and RETRY_BACKLOG_STRATEGY_KEY in cfg and cfg.get(RETRY_BACKLOG_STRATEGY_KEY) is not None:
        return normalize_retry_backlog_strategy(cfg.get(RETRY_BACKLOG_STRATEGY_KEY))
    value = get_setting(RETRY_BACKLOG_STRATEGY_KEY)
    if value is not None:
        return normalize_retry_backlog_strategy(value)
    return DEFAULT_RETRY_BACKLOG_STRATEGY


def set_retry_backlog_strategy(value) -> str:
    normalized = normalize_retry_backlog_strategy(value, strict=True)
    set_setting(RETRY_BACKLOG_STRATEGY_KEY, normalized)
    try:
        from app.core.config_store import update_config_fields
        update_config_fields(lambda cfg: cfg.__setitem__(RETRY_BACKLOG_STRATEGY_KEY, normalized))
    except Exception:
        pass
    return normalized


def _today_cn_str(now: Optional[int] = None) -> str:
    ts = int(time.time()) if now is None else int(now)
    return datetime.fromtimestamp(ts, tz=_TZ_CN).strftime("%Y-%m-%d")


def get_retry_daily_usage(now: Optional[int] = None) -> Dict:
    """Read today's persisted auto-retry submission usage (Asia/Shanghai calendar day)."""
    today = _today_cn_str(now)
    default_usage = {"date": today, "used": 0, "rounds": 0, "last_run_at": None}
    raw = get_setting(RETRY_DAILY_USAGE_KEY)
    if not raw:
        return default_usage
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or str(parsed.get("date") or "") != today:
            return default_usage
        used = max(0, int(parsed.get("used") or 0))
        rounds = max(0, int(parsed.get("rounds") or 0))
        last_run = parsed.get("last_run_at")
        last_run_at = int(last_run) if isinstance(last_run, (int, float)) and last_run > 0 else None
        return {"date": today, "used": used, "rounds": rounds, "last_run_at": last_run_at}
    except Exception:
        return default_usage


def record_retry_daily_usage(
    submitted_count: int,
    *,
    round_increment: bool = False,
    now: Optional[int] = None,
) -> Dict:
    """Atomically increment today's persisted auto-retry submission counter in SQLite."""
    ts = int(time.time()) if now is None else int(now)
    today = _today_cn_str(ts)
    delta = max(0, int(submitted_count or 0))
    with _DAILY_USAGE_LOCK:
        with SqlLiteLib() as sqlite:
            ensure_settings_table(sqlite)
            with sqlite.transaction():
                rows = sqlite.query_all("SELECT value FROM bot_setting WHERE key = ?", (RETRY_DAILY_USAGE_KEY,))
                cur = {"date": today, "used": 0, "rounds": 0, "last_run_at": None}
                if rows and rows[0].get("value"):
                    try:
                        parsed = json.loads(rows[0]["value"])
                        if isinstance(parsed, dict) and str(parsed.get("date") or "") == today:
                            cur["used"] = max(0, int(parsed.get("used") or 0))
                            cur["rounds"] = max(0, int(parsed.get("rounds") or 0))
                            if isinstance(parsed.get("last_run_at"), (int, float)):
                                cur["last_run_at"] = int(parsed["last_run_at"])
                    except Exception:
                        pass
                cur["used"] += delta
                if round_increment:
                    cur["rounds"] += 1
                if delta > 0 or round_increment:
                    cur["last_run_at"] = ts
                sqlite.execute_strict(
                    "INSERT OR REPLACE INTO bot_setting (key, value, updated_at) VALUES (?, ?, ?)",
                    (RETRY_DAILY_USAGE_KEY, json.dumps(cur, ensure_ascii=False), ts),
                )
                return cur


def get_retry_budget_status(now: Optional[int] = None, *, include_backlog_counts: bool = True) -> Dict:
    """Single-source snapshot of auto-retry budget settings, today's consumption, and backlog totals."""
    ts = int(time.time()) if now is None else int(now)
    per_round = get_retry_budget_per_round()
    daily_limit = get_retry_budget_daily()
    reserve = get_retry_quota_reserve()
    strategy = get_retry_backlog_strategy()
    usage = get_retry_daily_usage(now=ts)
    daily_used = int(usage.get("used") or 0)
    daily_remaining = max(0, daily_limit - daily_used)

    backlog_groups = 0
    backlog_items = 0
    due_items = 0
    if include_backlog_counts:
        try:
            from app.core.batch_task_manager import get_queue_groups_summary
            summary = get_queue_groups_summary(now=ts)
            backlog_groups = int((summary.get("counts") or {}).get("retry") or 0)
            backlog_items = int(summary.get("failed_items") or 0)
            due_items = int(summary.get("due_retry_items") or 0)
        except Exception:
            pass

    return {
        "per_round": per_round,
        "daily_limit": daily_limit,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "daily_rounds": int(usage.get("rounds") or 0),
        "daily_date": usage.get("date") or _today_cn_str(ts),
        "last_run_at": usage.get("last_run_at"),
        "quota_reserve": reserve,
        "backlog_strategy": strategy,
        "backlog_strategy_label": RETRY_BACKLOG_STRATEGY_META[strategy]["label"],
        "backlog_groups": backlog_groups,
        "backlog_items": backlog_items,
        "due_items": due_items,
    }
