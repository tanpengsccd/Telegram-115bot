# -*- coding: utf-8 -*-
"""Facade & handler registration for Telegram download links, documents, archives, and batch execution.

Refactored into cohesive submodules (`download_helpers`, `download_batch`, `download_confirm`,
`download_single`) with unreachable legacy dead code & Aria2 removed, while re-exporting all
active public symbols for 100% backward compatibility.
"""

import time

import requests
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

import init
from app.handlers.download_batch import (
    POLL_MISSING_GRACE_ROUNDS,
    _create_batch_dir_with_status,
    _download_tasks_batch_impl,
    download_executor,
    download_tasks_batch,
    generate_batch_summary_caption,
    generate_error_log_file,
    shutdown_download_executor,
)
from app.handlers.download_confirm import (
    DEFAULT_FILE_CONFIRM_AUTO_TIMEOUT_SEC,
    _MAX_COMPLETED_CONFIRM_IDS,
    _build_archive_empty_report_html,
    _build_archive_preview_caption_html,
    _build_category_selection_markup,
    _build_file_confirm_keyboard,
    _build_sub_category_selection_markup,
    _cancel_confirm_timer,
    _edit_callback_notice,
    _get_completed_confirm_ids,
    _get_pending_file_confirmations,
    _mark_confirm_completed,
    _register_pending_submission,
    _schedule_confirm_auto_download,
    finalize_download_submission,
    get_file_confirm_auto_timeout_sec,
    handle_file_confirm_callback,
)
from app.handlers.download_helpers import (
    DOWNLOAD_LINK_FILTER,
    LINK_DOCUMENT_FILTER,
    LINK_PROTOCOL_RE,
    DownloadLinkFilter,
    DownloadUrlType,
    LinkDocumentFilter,
    _DEFAULT_SAVE_PATH_PREFIX,
    _PARSER_KIND_TO_URL_TYPE,
    _PENDING_TASKS_MAX_SIZE,
    _PENDING_TASKS_TTL_SEC,
    _build_quota_summary_lines,
    _clip_caption_safe,
    _ensure_bot_session,
    _ensure_user_last_save_map,
    _get_pending_tasks,
    _redact_tg_error,
    _register_pending_task,
    clear_user_last_save_path,
    create_strm_file,
    extract_folder_name_from_text,
    extract_links_from_lines,
    extract_message_text_and_entity_links,
    extract_txt_created_time_str,
    get_default_save_path,
    get_user_last_save_path,
    is_valid_link,
    line_contains_link,
    notice_emby_scan_library,
    remember_user_last_save_path,
    sanitize_folder_name,
    save_failed_download_to_db,
)
from app.handlers.download_single import (
    _handle_archive_document,
    handle_download_failure,
    handle_manual_rename,
    handle_manual_rename_callback,
    handle_retry_callback,
    handle_txt_file,
    reset_save_path_command,
    start_d_command,
    trigger_batch_download_after_delay,
)
from app.utils.reaction import schedule_reactions_batch


def register_download_handlers(application):
    """Register all active download command, message, document, and prefixed callback handlers."""
    application.add_handler(CommandHandler("reset_save_path", reset_save_path_command))

    # 纯文本 / 媒体配文 / 超链接实体下载入口（直挂 MessageHandler，移除历史不可达 ConversationHandler 状态机）
    application.add_handler(
        MessageHandler(
            DOWNLOAD_LINK_FILTER & ~filters.COMMAND & filters.UpdateType.MESSAGE,
            start_d_command,
        )
    )

    # 文档与压缩包链接处理器（优先级 group=-1，支持 .txt/.csv/.html/.htm/.xlsx/.xls/.torrent/.zip/.rar/.7z/.tar*）
    application.add_handler(
        MessageHandler(
            LINK_DOCUMENT_FILTER & filters.UpdateType.MESSAGE,
            handle_txt_file,
        ),
        group=-1,
    )

    # 多链接文件确认及独立分类选择回调（全部显式前缀，严禁注册无 pattern 的全局 CallbackQueryHandler）
    application.add_handler(
        CallbackQueryHandler(
            handle_file_confirm_callback,
            pattern=r"^(fconfirm|fcat|fsub|fcat_back|fcancel):",
        )
    )

    # 独立回调处理器（重命名 / 重试 / 取消）
    application.add_handler(CallbackQueryHandler(handle_manual_rename_callback, pattern=r"^rename_"))
    application.add_handler(CallbackQueryHandler(handle_retry_callback, pattern=r"^retry_"))
    application.add_handler(CallbackQueryHandler(handle_download_failure, pattern=r"^cancel_download$"))

    # 手动重命名文本回复（较低优先级 group=1）
    application.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND
            & ~filters.Regex(r"(magnet:|ed2k://|ED2K://|thunder://)")
            & filters.UpdateType.MESSAGE,
            handle_manual_rename,
        ),
        group=1,
    )
    init.logger.info("✅ Downloader处理器已注册")
