from collections import defaultdict
from datetime import datetime, timedelta
from html import escape

from fastapi import APIRouter, Depends, Request
from httpx import AsyncClient
from loguru import logger

from ban_bot.gpt import check_spam
from schemas import TelegramMessage, TelegramRequest
from settings import Settings
from utils import create_verify_token_function

settings = Settings()

user_call_log = defaultdict(list)

# (chat id, user id) -> {message id: when it was judged spam}. Kept in memory: after a
# restart the next spam counts as the first one, so it is deleted and reported, not banned.
# Keyed by message because Telegram resends an update when we answer too slowly.
spam_verdicts: dict[tuple[int, int], dict[int, datetime]] = defaultdict(dict)

def can_call(user_id, max_calls, time_period):
    current_time = datetime.now()
    call_times = user_call_log[user_id]

    call_times = [t for t in call_times if current_time - t < timedelta(seconds=time_period)]

    user_call_log[user_id] = call_times

    if len(call_times) < max_calls:
        user_call_log[user_id].append(current_time)
        return True
    else:
        return False



router = APIRouter(prefix="/ban_bot")


verify_token = create_verify_token_function(settings.x_telegram_spam_bot_header)

if settings.env == "prod":
    dependencies = [Depends(verify_token)]
else:
    dependencies = []


async def call_telegram(method: str, **params) -> bool:
    async with AsyncClient(timeout=60) as client:
        response = await client.post(
            f"https://api.telegram.org/bot{settings.telegram_spam_bot_token}/{method}", json=params
        )
    if response.status_code != 200:
        logger.error(f"Telegram {method} failed: {response.text}")
    return response.status_code == 200


def ban(chat_id: int, user_id: int):
    return call_telegram("banChatMember", chat_id=chat_id, user_id=user_id, revoke_messages=True)


def report_keyboard(chat_id: int, user_id: int, decision: str | None = None) -> dict:
    """Buttons under a report. After a decision only the way to undo it is left."""
    buttons = {
        None: [("Забанить", "ban"), ("Не спам", "ok")],
        "ban": [("✅ Забанен. Разбанить", "ok")],
        "ok": [("✅ Не спам. Забанить", "ban")],
    }[decision]
    return {"inline_keyboard": [[
        {"text": text, "callback_data": f"{action}:{chat_id}:{user_id}"} for text, action in buttons
    ]]}


async def handle_spam(message: TelegramMessage, text: str, answer: str):
    """Delete the message and report it; ban only after repeated spam."""
    chat, user = message.chat, message.from_
    now = datetime.now()
    window = timedelta(hours=settings.spam_window_hours)
    recent = {m: t for m, t in spam_verdicts[chat.id, user.id].items() if now - t < window}
    if message.message_id in recent:
        return
    recent[message.message_id] = now
    spam_verdicts[chat.id, user.id] = recent

    deleted = await call_telegram("deleteMessage", chat_id=chat.id, message_id=message.message_id)
    banned = len(recent) >= settings.ban_after_spam_verdicts and await ban(chat.id, user.id)
    logger.info(f"Spam {len(recent)} from {user.id} in {chat.id}: deleted={deleted}, banned={banned}")

    if settings.spam_admin_chat_id is None:
        return
    title = "Спам удалён" if deleted else "Спам, удалить не получилось"
    title += ", автор забанен" if banned else f", {len(recent)}-й за {settings.spam_window_hours} ч"
    username = f" @{user.username}" if user.username else ""
    reason = answer.split("Verdict:")[0].replace("Reason:", "", 1).strip()
    await call_telegram(
        "sendMessage",
        chat_id=settings.spam_admin_chat_id,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
        reply_markup=report_keyboard(chat.id, user.id, "ban" if banned else None),
        text=(
            f"<b>{title}</b>\n"
            f"Чат: {escape(chat.title or str(chat.id))}\n"
            f'Автор: <a href="tg://user?id={user.id}">{escape(user.first_name or str(user.id))}</a>{username}\n'
            f"Причина: {escape(reason[:500])}\n\n"
            f"<blockquote>{escape(text[:2000])}</blockquote>"
        ),
    )


async def handle_callback(callback: dict):
    """A button under a spam report."""
    report = callback.get("message") or {}
    if settings.spam_admin_chat_id is None or report.get("chat", {}).get("id") != settings.spam_admin_chat_id:
        logger.warning(f"Ignored a button press outside the admin chat: {callback.get('from')}")
        return
    action, chat_id, user_id = callback["data"].split(":")
    chat_id, user_id = int(chat_id), int(user_id)

    if action == "ban":
        done = await ban(chat_id, user_id)
    else:
        spam_verdicts.pop((chat_id, user_id), None)
        # without only_if_banned Telegram removes a member who is still in the chat
        done = await call_telegram("unbanChatMember", chat_id=chat_id, user_id=user_id, only_if_banned=True)
    logger.info(f"Admin chose {action} for {user_id} in {chat_id}: done={done}")

    await call_telegram(
        "answerCallbackQuery", callback_query_id=callback["id"], text="Готово" if done else "Не получилось, смотри лог"
    )
    if done:
        await call_telegram(
            "editMessageReplyMarkup",
            chat_id=settings.spam_admin_chat_id,
            message_id=report["message_id"],
            reply_markup=report_keyboard(chat_id, user_id, action),
        )


async def handle_message(r: dict):
    logger.info(f"Received request: {r}")
    msg = TelegramRequest(**r)
    message = msg.message
    if message.chat.type == "private" or message.chat.id == settings.spam_admin_chat_id:
        return

    # Collect all text content for spam scoring
    parts = []
    if message.text:
        parts.append(message.text)
    if message.caption:
        parts.append(message.caption)
    if message.quote and message.quote.text:
        parts.append(message.quote.text)

    # Extract URLs from text_link entities (hidden links)
    for entity_list in [message.entities, message.caption_entities]:
        if entity_list:
            for e in entity_list:
                if e.type == "text_link" and e.url:
                    parts.append(e.url)

    combined_text = "\n".join(parts)
    if not combined_text:
        return

    chat_id = message.chat.id
    if not can_call(chat_id, 10, 60):
        logger.info(f"Too many calls from {chat_id}")
        return

    is_spam, reason = await check_spam(combined_text)
    logger.info(f"Is spam: {is_spam}, reason: {reason}, user: {message.from_}")
    if is_spam:
        await handle_spam(message, combined_text, reason)


@router.post("/webhook", dependencies=dependencies)
async def webhook(request: Request):
    r = await request.json()
    try:
        if "callback_query" in r:
            await handle_callback(r["callback_query"])
        else:
            await handle_message(r)
    except Exception as e:
        logger.error(f"Error: {e}")
    return {"status": "ok"}