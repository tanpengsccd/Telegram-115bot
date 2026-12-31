# -*- coding: utf-8 -*-
"""Facade & handler registration for the persistent bottom panel, task queue, 115 cloud manager, and log export.

Refactored into cohesive submodules (`menu_state`, `menu_views`, `menu_callbacks`) while
re-exporting every public/test symbol here for 100% backward compatibility.
"""

from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

import init
from app.handlers.menu_callbacks import (
    _check_authorized_message,
    cloud_tasks_command,
    handle_panel_callback,
    handle_unrecognized_message,
    help_command,
    log_command,
    minimal_command,
    reload_command,
    start_panel_command,
    status_command,
    tasks_command,
)
from app.handlers.menu_state import (
    BOT_VERSION,
    CLOUD_CACHE_MAX_ENTRIES,
    CLOUD_HASH_PREFIX_LEN,
    CLOUD_PAGE_DISPLAY_LIMIT,
    DEFAULT_PANEL_REFRESH_DEBOUNCE_SEC,
    DETAIL_FOLD_MIN_CHARS,
    DETAIL_FOLD_MIN_ITEMS,
    MAX_TG_LOG_BYTES,
    QUEUE_BUTTON_LIMIT,
    QUEUE_FILTERS,
    TASK_DETAIL_BUDGET_CHARS,
    TASK_DETAIL_MAX_ITEMS,
    TASK_DETAIL_PAGE_SIZE,
    TRUNCATED_LOG_TAIL_BYTES,
    TZ_CN,
    _CLOUD_CACHE_LOCK,
    _INFLIGHT_BG_RETRIES,
    _INFLIGHT_BG_RETRIES_LOCK,
    _QUEUE_ICONS,
    _acquire_bg_retry_lock,
    _cancel_pending_panel_refresh,
    _cloud_status_icon,
    _ensure_panel_state_map,
    _evict_cloud_cache_entry,
    _fmt_duration,
    _fmt_size,
    _fmt_ts,
    _fmt_wait,
    _get_panel_lock,
    _lookup_cloud_cache_entry,
    _make_cloud_hash_prefix,
    _norm_queue_filter,
    _release_bg_retry_lock,
    _reload_config_strict,
    _safe_delete_message,
    _safe_edit_query_html,
    _send_log_file,
    _store_cloud_cache_entries,
    ensure_bottom_panel,
    get_chat_panel_state,
    get_panel_refresh_debounce_sec,
    prepare_log_snapshot,
    refresh_bottom_panel_if_exists,
    reset_panel_states,
    schedule_bottom_panel_refresh,
    send_panel_result,
)
from app.handlers.menu_views import (
    _build_retry_message,
    _fetch_cloud_tasks_page,
    _get_local_batch_db_stats,
    _load_queue_groups,
    build_batch_group_detail_view,
    build_clear_queue_confirm_view,
    build_cloud_item_view,
    build_cloud_tasks_view,
    build_help_text,
    build_home_panel,
    build_retry_cap_view,
    build_status_text,
    build_task_detail_view,
    build_tasks_text,
    build_tasks_view,
    clear_queue_groups,
    extract_quota_reset_info,
)


def register_menu_handlers(application):
    """Register main control dialog, status, tasks, cloud tasks, log, minimal toggle, help, and reload."""
    application.add_handler(CommandHandler(["start", "menu"], start_panel_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("tasks", tasks_command))
    application.add_handler(CommandHandler("cloud_tasks", cloud_tasks_command))
    application.add_handler(CommandHandler("log", log_command))
    application.add_handler(CommandHandler("minimal", minimal_command))
    application.add_handler(CommandHandler("reload", reload_command))
    application.add_handler(CallbackQueryHandler(handle_panel_callback, pattern=r"^panel:"))
    init.logger.info("✅ Menu/Status/Tasks/CloudTasks/Log 面板处理器已注册")


def register_fallback_handlers(application):
    """Register catch-all handler LAST in group=0 (MESSAGE only) so no message is silently dropped."""
    application.add_handler(MessageHandler(filters.ALL & filters.UpdateType.MESSAGE, handle_unrecognized_message))
    init.logger.info("✅ 全局兜底消息反馈处理器已注册")
