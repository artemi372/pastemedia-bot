"""Test /retry: the group link log and the resending of failed links."""

import asyncio
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# bot.py reads its config on import; tests need no real token.
os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("STORAGE_CHAT_ID", "-100")

from aiogram import Bot  # noqa: E402
from aiogram.types import Chat, Message, User  # noqa: E402

import bot  # noqa: E402
from storage import Storage  # noqa: E402

CHAT = Chat(id=-1001, type="supergroup", is_forum=True)
TIKTOK = "https://vm.tiktok.com/ZN8xdNeHj/"
SHARE = "https://www.instagram.com/share/BAZcuVeSvv"


def message(mid, text, thread=None, user_id=7):
    """Build a group message as Telegram would send it."""
    return Message(
        message_id=mid,
        date=datetime.fromtimestamp(time.time()),
        chat=CHAT,
        from_user=User(
            id=user_id, is_bot=False, first_name="Ivan", username="ivan"
        ),
        text=text,
        message_thread_id=thread,
        is_topic_message=bool(thread) or None,
    )


def test_last_links_per_topic(tmp_path):
    """Links are kept per topic, the latest ones, oldest first."""
    db = Storage(tmp_path / "bot.db")
    for mid in range(1, 6):
        db.link_log(message(mid, TIKTOK, thread=5), "failed")
    db.link_log(message(9, TIKTOK), "ok")
    db.link_status(CHAT.id, 4, "ok")
    rows = db.last_links(CHAT.id, 5, 3)
    assert [r["message_id"] for r in rows] == [3, 4, 5]
    assert [r["status"] for r in rows] == ["failed", "ok", "failed"]
    assert [r["message_id"] for r in db.last_links(CHAT.id, 0)] == [9]


def test_stored_message_restores_sender_and_topic(tmp_path):
    """A logged message comes back with its sender, text and topic."""
    db = Storage(tmp_path / "bot.db")
    db.link_log(message(3, f"look {TIKTOK}", thread=5), "failed")
    row = db.last_links(CHAT.id, 5)[0]
    old = bot.stored_message(Bot("123:test"), CHAT, row)
    assert old.message_id == 3
    assert old.text == f"look {TIKTOK}"
    assert old.message_thread_id == 5 and old.is_topic_message
    assert old.from_user.id == 7 and old.from_user.username == "ivan"


def test_retry_resends_only_what_failed(tmp_path, monkeypatch):
    """Delivered links stay; failed and now readable ones are redone."""
    db = Storage(tmp_path / "bot.db")
    monkeypatch.setattr(bot, "db", db)
    monkeypatch.setattr(bot, "retry_used", {})
    db.link_log(message(1, TIKTOK), "ok")
    db.link_log(message(2, SHARE), "unsupported")
    db.link_log(message(3, "https://www.tiktok.com/@a/video/1"), "failed")

    redone = []

    async def fake_process(b, msg, quiet=False):
        redone.append(msg.message_id)
        return "ok" if msg.message_id == 2 else "failed"

    answers = []

    async def fake_reply(msg, text, ttl, **kwargs):
        answers.append(text)

    monkeypatch.setattr(bot, "process_group_link", fake_process)
    monkeypatch.setattr(bot, "reply", fake_reply)
    asyncio.run(bot.on_retry(message(10, "/retry"), Bot("123:test")))
    assert redone == [2, 3]
    lines = answers[0].splitlines()
    assert "✅" in lines[1] and "🔄" in lines[2] and "❌" in lines[3]

    # Right after, /retry only asks to wait.
    asyncio.run(bot.on_retry(message(11, "/retry"), Bot("123:test")))
    assert redone == [2, 3] and "⏳" in answers[1]
