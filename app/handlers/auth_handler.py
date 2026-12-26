# -*- coding: utf-8 -*-

import asyncio

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes, ConversationHandler

import init
from app.utils.reaction import REACTION_DONE, REACTION_ERROR, set_message_reaction_safe


async def auth_pkce_115(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return ConversationHandler.END
    usr_id = update.effective_user.id
    ok = False
    if init.check_user(usr_id):
        if not check_115_app_id():
            await update.message.reply_text("⚠️ 115开放平台APPID未配置！")
        elif init.openapi_115 is None:
            await update.message.reply_text("⚠️ 115客户端尚未初始化，请检查配置后重启机器人！")
        else:
            try:
                auth_ok = await asyncio.to_thread(
                    init.openapi_115.auth_pkce,
                    usr_id,
                    init.bot_config["115_app_id"],
                )
                if auth_ok is True:
                    ok = True
                    await update.message.reply_text("✅ 授权成功！")
                else:
                    await update.message.reply_text("⚠️ 授权失败或二维码已过期，请检查配置文件中的app_id后重试！")
            except Exception as e:
                init.logger.error(f"/auth 扫码授权异常: {e}")
                await update.message.reply_text(f"❌ 授权失败：{e}")
    else:
        await update.message.reply_text("⚠️ 对不起，您无权使用115机器人！")

    if update.message and update.effective_chat:
        await set_message_reaction_safe(
            context.bot,
            update.effective_chat.id,
            update.message.message_id,
            REACTION_DONE if ok else REACTION_ERROR,
        )
    return ConversationHandler.END


def check_115_app_id():
    api_key = (init.bot_config or {}).get("115_app_id")
    if api_key is None or str(api_key).strip() == "" or str(api_key).strip().lower() == "your_115_app_id":
        init.logger.error("115 Open APPID未配置!")
        return False
    return True


async def quit_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else 0
    if not init.check_user(user_id):
        if update.callback_query:
            await update.callback_query.answer("⚠️ 对不起，您无权使用115机器人！", show_alert=True)
        return ConversationHandler.END
    if update.callback_query:
        await update.callback_query.edit_message_text(text="🚪用户退出本次会话")
    elif update.effective_chat:
        await context.bot.send_message(chat_id=update.effective_chat.id, text="🚪用户退出本次会话")
    return ConversationHandler.END


def register_auth_handlers(application):
    auth_handler = ConversationHandler(
        entry_points=[CommandHandler("auth", auth_pkce_115)],
        states={},
        fallbacks=[CommandHandler("q", quit_conversation)],
    )
    application.add_handler(auth_handler)
    init.logger.info("✅ Auth处理器已注册")
