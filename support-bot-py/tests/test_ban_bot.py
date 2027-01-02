import json
from datetime import timedelta

import pytest
import respx

from ban_bot import ban_bot

CHAT, USER, ADMIN = -1001, 55, 777


@pytest.fixture
def telegram(monkeypatch):
    """Records Telegram calls as (method, params) and answers ok, except for methods in `failing`."""
    calls, failing = [], set()

    def answer(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append((method, json.loads(request.content)))
        return respx.MockResponse(400 if method in failing else 200, json={"ok": method not in failing})

    async def check_spam(text):
        if "boom" in text:
            raise RuntimeError("OpenAI is down")
        return "buy" in text, "Reason: an <ad>.\nVerdict: " + ("Yes" if "buy" in text else "No")

    monkeypatch.setattr(ban_bot, "check_spam", check_spam)
    monkeypatch.setattr(ban_bot.settings, "spam_admin_chat_id", ADMIN)
    monkeypatch.setattr(ban_bot.settings, "telegram_spam_bot_token", "spamtoken")
    ban_bot.spam_verdicts.clear()
    ban_bot.user_call_log.clear()
    with respx.mock as mock:
        mock.post(url__regex=r"https://api\.telegram\.org/botspamtoken/.*").mock(side_effect=answer)
        mock.route(host="test").pass_through()
        calls_and_failing = type("T", (), {"calls": calls, "failing": failing, "methods": lambda s: [m for m, _ in calls]})
        yield calls_and_failing()


async def send(client, text, message_id=1, chat=CHAT, kind="supergroup"):
    await client.post("/ban_bot/webhook", json={"update_id": 1, "message": {
        "message_id": message_id, "date": 0, "text": text, "chat": {"id": chat, "type": kind, "title": "ETNA"},
        "from": {"id": USER, "is_bot": False, "first_name": "<Bob>", "username": "bob"}}})


async def press(client, data, chat=ADMIN):
    await client.post("/ban_bot/webhook", json={"update_id": 2, "callback_query": {
        "id": "cb", "data": data, "from": {"id": ADMIN}, "message": {"message_id": 9, "chat": {"id": chat}}}})


async def test_first_spam_is_deleted_and_reported_without_ban(client, telegram):
    await send(client, "buy <now>")
    assert telegram.methods() == ["deleteMessage", "sendMessage"]
    report = telegram.calls[1][1]
    assert report["chat_id"] == ADMIN
    assert "&lt;Bob&gt;" in report["text"] and "buy &lt;now&gt;" in report["text"] and "an &lt;ad&gt;." in report["text"]
    buttons = report["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [f"ban:{CHAT}:{USER}", f"ok:{CHAT}:{USER}"]


async def test_second_spam_within_window_bans(client, telegram):
    await send(client, "buy", 1)
    await send(client, "hello", 2)
    await send(client, "buy", 3)
    assert telegram.methods() == ["deleteMessage", "sendMessage", "deleteMessage", "banChatMember", "sendMessage"]
    assert "автор забанен" in telegram.calls[-1][1]["text"]


async def test_old_spam_and_resent_updates_do_not_count(client, telegram):
    await send(client, "buy", 1)
    await send(client, "buy", 1)  # Telegram resends an update it got no answer for
    ban_bot.spam_verdicts[CHAT, USER][1] -= timedelta(hours=25)
    await send(client, "buy", 2)
    assert telegram.methods() == ["deleteMessage", "sendMessage"] * 2


async def test_buttons(client, telegram):
    await send(client, "buy", 1)
    telegram.calls.clear()
    await press(client, f"ban:{CHAT}:{USER}")
    assert telegram.methods() == ["banChatMember", "answerCallbackQuery", "editMessageReplyMarkup"]
    telegram.calls.clear()
    await press(client, f"ok:{CHAT}:{USER}")
    assert telegram.calls[0] == ("unbanChatMember", {"chat_id": CHAT, "user_id": USER, "only_if_banned": True})
    telegram.calls.clear()
    await send(client, "buy", 2)  # "not spam" cleared the first verdict
    assert "banChatMember" not in telegram.methods()


async def test_failed_ban_is_not_reported_as_done(client, telegram):
    telegram.failing.add("banChatMember")
    await press(client, f"ban:{CHAT}:{USER}")
    assert telegram.methods() == ["banChatMember", "answerCallbackQuery"]
    await send(client, "buy", 1)
    await send(client, "buy", 2)
    assert "забанен" not in telegram.calls[-1][1]["text"]


async def test_ignored_updates(client, telegram):
    await press(client, f"ban:{CHAT}:{USER}", chat=123)  # a button outside the admin chat
    await send(client, "boom buy")  # OpenAI error
    await send(client, "hello")
    await send(client, "buy", chat=ADMIN)
    await send(client, "buy", chat=USER, kind="private")
    assert telegram.calls == []


async def test_works_without_admin_chat(client, telegram, monkeypatch):
    monkeypatch.setattr(ban_bot.settings, "spam_admin_chat_id", None)
    await send(client, "buy", 1)
    await send(client, "buy", 2)
    await press(client, f"ban:{CHAT}:{USER}")
    assert telegram.methods() == ["deleteMessage", "deleteMessage", "banChatMember"]
