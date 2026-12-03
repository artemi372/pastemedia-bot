"""Store the bot state in a small SQLite database (data/bot.db).

The shared tables (known chats, settings, the auto-deletion queue) come
from botkit's KitStore. The bot's own tables:

1. media: Telegram file_ids of everything uploaded to the storage
   channel, so a video is uploaded there once, not after every restart
   or for every kind of link to it.
2. recent: the latest videos in each group, so a repeated link points
   to the earlier message instead of sending the video again.
3. bans: users who may not use the bot, and why.
4. blocked: posts the bot won't download.
5. uploads: who requested each stored video (for a week), so the
   author can ban whoever downloads forbidden content.
6. warnings: rules a user broke (/warn); WARN_LIMIT of them is a ban.
   They expire after WARN_MAX_AGE unless the user is banned.
7. group_links: the latest links posted in each group and how they
   went, for /retry (a bot can't read a group's history itself).

Before botkit this lived in state.json and media_cache.json; they are
imported once and kept as *.imported.
"""

import json
import logging
import time
from pathlib import Path
from typing import Any

from botkit import KitStore, chat_kind

log = logging.getLogger("bot")

BASE = Path(__file__).parent
DB_PATH = BASE / "data" / "bot.db"
# Entries per media kind; the oldest are dropped.
MEDIA_LIMIT = 5000
# Videos remembered per group, and for how long.
RECENT_LIMIT = 50
RECENT_MAX_AGE = 7 * 24 * 60 * 60
# Who requested an upload is kept this long.
UPLOADS_MAX_AGE = 7 * 24 * 60 * 60
# Links remembered per group for /retry; the oldest are dropped.
GROUP_LINKS_LIMIT = 30
# A warning expires after this long, unless it led to a ban (the ban
# message lists it; /unban clears it).
WARN_MAX_AGE = 90 * 24 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    kind     TEXT,                -- "videos" or "albums"
    key      TEXT,                -- media_key() of the post
    value    TEXT,                -- file_id, or album items as JSON
    saved_at INTEGER,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS recent (
    chat_id    INTEGER,
    key        TEXT,              -- "<topic>:<media key>"
    message_id INTEGER,
    posted_at  INTEGER,
    PRIMARY KEY (chat_id, key)
);
CREATE TABLE IF NOT EXISTS bans (
    user_id  INTEGER PRIMARY KEY,
    kind     TEXT,                -- "abuse", or "request": asked for it
    reason   TEXT,
    at       INTEGER,
    appealed INTEGER DEFAULT 0,   -- when the last appeal was sent
    lang     TEXT                 -- to answer the appeal in
);
CREATE TABLE IF NOT EXISTS blocked (
    key    TEXT PRIMARY KEY,
    reason TEXT,
    at     INTEGER
);
CREATE TABLE IF NOT EXISTS uploads (
    message_id INTEGER PRIMARY KEY,  -- in the storage channel
    user_id    INTEGER,
    at         INTEGER
);
CREATE TABLE IF NOT EXISTS warnings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    rule       TEXT,              -- a key of WARN_RULES in bot.py
    note       TEXT,              -- the author's own words, if any
    message_id INTEGER,           -- the stored media, 0 if none
    at         INTEGER
);
CREATE INDEX IF NOT EXISTS warnings_user ON warnings (user_id);
CREATE TABLE IF NOT EXISTS group_links (
    chat_id    INTEGER,
    message_id INTEGER,           -- the message with the link
    thread_id  INTEGER,           -- forum topic, 0 if none
    user_id    INTEGER,
    username   TEXT,
    full_name  TEXT,
    text       TEXT,              -- the message text (for the caption)
    status     TEXT,              -- working, ok, failed, unsupported
    at         INTEGER,           -- when the link was posted
    updated_at INTEGER,           -- when the status last changed
    PRIMARY KEY (chat_id, message_id)
);
"""


class Storage(KitStore):
    """The bot's SQLite database."""

    def __init__(self, path: Path = DB_PATH):
        """Open the database and create its tables."""
        super().__init__(path)
        self.db.executescript(SCHEMA)

    # ── Media cache ──
    def media_get(self, kind: str, key: str) -> Any:
        """Return a cached file_id (or album items), or None."""
        row = self.db.execute(
            "SELECT value FROM media WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        return json.loads(row["value"]) if row else None

    def media_put(self, kind: str, key: str, value: Any) -> None:
        """Save a file_id (or album items); drop the oldest extra."""
        self.db.execute(
            "INSERT OR REPLACE INTO media VALUES (?, ?, ?, ?)",
            (kind, key, json.dumps(value), int(time.time())),
        )
        self.db.execute(
            "DELETE FROM media WHERE kind=? AND key NOT IN ("
            "SELECT key FROM media WHERE kind=? "
            "ORDER BY saved_at DESC, rowid DESC LIMIT ?)",
            (kind, kind, MEDIA_LIMIT),
        )
        self.db.commit()

    def media_drop(self, key: str) -> None:
        """Forget the cached file_ids of a post: never reuse them."""
        self.db.execute("DELETE FROM media WHERE key=?", (key,))
        self.db.commit()

    # ── Recent videos in groups ──
    def earlier_post(self, chat_id: int, key: str) -> int | None:
        """Return the id of a recent message with the same media."""
        row = self.db.execute(
            "SELECT message_id, posted_at FROM recent "
            "WHERE chat_id=? AND key=?",
            (chat_id, key),
        ).fetchone()
        if row and time.time() - row["posted_at"] < RECENT_MAX_AGE:
            return row["message_id"]
        return None

    def remember_post(self, chat_id: int, key: str, message_id: int) -> None:
        """Save the message with some media as the latest one."""
        self.db.execute(
            "INSERT OR REPLACE INTO recent VALUES (?, ?, ?, ?)",
            (chat_id, key, message_id, int(time.time())),
        )
        self.db.execute(
            "DELETE FROM recent WHERE chat_id=? AND key NOT IN ("
            "SELECT key FROM recent WHERE chat_id=? "
            "ORDER BY posted_at DESC, rowid DESC LIMIT ?)",
            (chat_id, chat_id, RECENT_LIMIT),
        )
        self.db.commit()

    # ── Links posted in groups (for /retry) ──
    def link_log(self, msg, status: str) -> None:
        """Remember a link message of a group with its status."""
        user = msg.from_user
        now = int(time.time())
        thread = msg.message_thread_id if msg.is_topic_message else 0
        self.db.execute(
            "INSERT INTO group_links VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (chat_id, message_id) DO UPDATE SET "
            "status=excluded.status, updated_at=excluded.updated_at",
            (
                msg.chat.id,
                msg.message_id,
                thread or 0,
                user.id if user else None,
                user.username if user else None,
                user.full_name if user else None,
                (msg.text or "")[:4096],
                status,
                int(msg.date.timestamp()) if msg.date else now,
                now,
            ),
        )
        self.db.execute(
            "DELETE FROM group_links WHERE chat_id=? AND message_id NOT IN ("
            "SELECT message_id FROM group_links WHERE chat_id=? "
            "ORDER BY message_id DESC LIMIT ?)",
            (msg.chat.id, msg.chat.id, GROUP_LINKS_LIMIT),
        )
        self.db.commit()

    def link_status(self, chat_id: int, message_id: int, status: str) -> None:
        """Change the status of a remembered link message."""
        self.db.execute(
            "UPDATE group_links SET status=?, updated_at=? "
            "WHERE chat_id=? AND message_id=?",
            (status, int(time.time()), chat_id, message_id),
        )
        self.db.commit()

    def last_links(
        self, chat_id: int, thread_id: int, limit: int = 3
    ) -> list[dict]:
        """Return the latest link messages of a topic, oldest first.

        thread_id 0 means the whole group without topics (or the
        General topic of a forum).
        """
        rows = self.db.execute(
            "SELECT * FROM group_links WHERE chat_id=? AND thread_id=? "
            "ORDER BY message_id DESC LIMIT ?",
            (chat_id, thread_id, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def move_recent(self, old_id: int, new_id: int) -> None:
        """Move the recent videos after a group became a supergroup.

        botkit moves the chat itself and its settings (/cleanup too).
        """
        # Messages of the old group can't be replied to any more.
        self.db.execute("DELETE FROM group_links WHERE chat_id=?", (old_id,))
        self.db.execute(
            "UPDATE OR IGNORE recent SET chat_id=? WHERE chat_id=?",
            (new_id, old_id),
        )
        self.db.execute("DELETE FROM recent WHERE chat_id=?", (old_id,))
        self.db.commit()

    # ── Bans ──
    def ban_of(self, user_id: int | None) -> dict | None:
        """Return the ban of a user, or None if they aren't banned."""
        if user_id is None:
            return None
        row = self.db.execute(
            "SELECT * FROM bans WHERE user_id=?", (user_id,)
        ).fetchone()
        return dict(row) if row else None

    def ban(self, user_id: int, reason: str, kind: str = "abuse") -> None:
        """Put a user on the ban list.

        kind "request" is for users who asked the bot to stop
        processing their data: their settings are deleted too, and
        they can lift the ban themselves with /appeal.
        """
        self.db.execute(
            "INSERT OR REPLACE INTO bans (user_id, kind, reason, at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, kind, reason, int(time.time())),
        )
        self.db.commit()
        if kind == "request":
            self.forget_chat(user_id)

    def update_ban(self, user_id: int, **fields) -> None:
        """Change fields of a ban: appealed or lang."""
        for name, value in fields.items():
            if name not in ("appealed", "lang"):
                raise ValueError(f"unknown ban field: {name}")
            self.db.execute(
                f"UPDATE bans SET {name}=? WHERE user_id=?", (value, user_id)
            )
        self.db.commit()

    def unban(self, user_id: int) -> bool:
        """Lift a ban; tell whether the user was banned.

        The user's warnings go too: an unbanned user starts again from
        zero, not one warning away from the next ban.
        """
        cur = self.db.execute("DELETE FROM bans WHERE user_id=?", (user_id,))
        self.db.execute("DELETE FROM warnings WHERE user_id=?", (user_id,))
        self.db.commit()
        return cur.rowcount > 0

    def bans(self, limit: int = 50) -> list[dict]:
        """Return the latest bans."""
        rows = self.db.execute(
            "SELECT * FROM bans ORDER BY at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Warnings ──
    def add_warning(
        self, user_id: int, rule: str, note: str = "", message_id: int = 0
    ) -> bool:
        """Warn a user; tell whether it is a new warning.

        The same rule for the same stored media counts once, so a
        double tap on a button doesn't warn twice.
        """
        if (
            message_id
            and self.db.execute(
                "SELECT 1 FROM warnings "
                "WHERE user_id=? AND rule=? AND message_id=?",
                (user_id, rule, message_id),
            ).fetchone()
        ):
            return False
        self.db.execute(
            "INSERT INTO warnings (user_id, rule, note, message_id, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, rule, note, message_id, int(time.time())),
        )
        self.db.commit()
        return True

    def expire_warnings(self) -> None:
        """Delete expired warnings (not those of banned users)."""
        self.db.execute(
            "DELETE FROM warnings WHERE at < ? "
            "AND user_id NOT IN (SELECT user_id FROM bans)",
            (int(time.time()) - WARN_MAX_AGE,),
        )
        self.db.commit()

    def warnings(self, user_id: int) -> list[dict]:
        """Return a user's current warnings, oldest first."""
        self.expire_warnings()
        rows = self.db.execute(
            "SELECT * FROM warnings WHERE user_id=? ORDER BY id",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def drop_last_warning(self, user_id: int) -> dict | None:
        """Take back a user's latest warning and return it."""
        self.expire_warnings()
        row = self.db.execute(
            "SELECT * FROM warnings WHERE user_id=? ORDER BY id DESC",
            (user_id,),
        ).fetchone()
        if row is None:
            return None
        self.db.execute("DELETE FROM warnings WHERE id=?", (row["id"],))
        self.db.commit()
        return dict(row)

    def warned(self, limit: int = 50) -> list[dict]:
        """Return users with warnings: user_id, count, last warning."""
        self.expire_warnings()
        rows = self.db.execute(
            "SELECT user_id, COUNT(*) AS count, MAX(at) AS at "
            "FROM warnings GROUP BY user_id ORDER BY at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Blocked posts ──
    def is_blocked(self, key: str) -> bool:
        """Tell whether a post is on the block list."""
        return (
            self.db.execute(
                "SELECT 1 FROM blocked WHERE key=?", (key,)
            ).fetchone()
            is not None
        )

    def block(self, key: str, reason: str) -> None:
        """Never download a post again."""
        self.db.execute(
            "INSERT OR REPLACE INTO blocked VALUES (?, ?, ?)",
            (key, reason, int(time.time())),
        )
        self.db.commit()

    def unblock(self, key: str) -> bool:
        """Allow a post again; tell whether it was blocked."""
        cur = self.db.execute("DELETE FROM blocked WHERE key=?", (key,))
        self.db.commit()
        return cur.rowcount > 0

    def blocked(self, limit: int = 50) -> list[dict]:
        """Return the latest blocked posts."""
        rows = self.db.execute(
            "SELECT * FROM blocked ORDER BY at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Who requested each upload ──
    def remember_upload(
        self, message_ids: list[int], user_id: int | None
    ) -> None:
        """Save who requested the media uploaded to the storage."""
        if not user_id:
            return
        now = int(time.time())
        self.db.executemany(
            "INSERT OR REPLACE INTO uploads VALUES (?, ?, ?)",
            [(m, user_id, now) for m in message_ids],
        )
        self.db.execute(
            "DELETE FROM uploads WHERE at < ?", (now - UPLOADS_MAX_AGE,)
        )
        self.db.commit()

    def uploader_of(self, message_id: int) -> int | None:
        """Return who requested a storage message, if still known."""
        row = self.db.execute(
            "SELECT user_id, at FROM uploads WHERE message_id=?",
            (message_id,),
        ).fetchone()
        if row and time.time() - row["at"] <= UPLOADS_MAX_AGE:
            return row["user_id"]
        return None

    # ── One-time import of the old JSON files ──
    def import_json(self, base: Path = BASE) -> None:
        """Import state.json and media_cache.json, once.

        The files are renamed to *.imported afterwards, so nothing is
        lost if something went wrong.
        """
        state_file = base / "state.json"
        if state_file.exists():
            try:
                self._import_state(json.loads(state_file.read_text("utf-8")))
            except Exception:
                log.exception("couldn't import %s", state_file)
            else:
                state_file.rename(state_file.with_suffix(".json.imported"))
                log.info("imported %s", state_file.name)
        cache_file = base / "media_cache.json"
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text("utf-8"))
                now = int(time.time())
                for kind in ("videos", "albums"):
                    # Oldest first, so the newest get the latest time.
                    for i, (key, value) in enumerate(
                        data.get(kind, {}).items()
                    ):
                        self.db.execute(
                            "INSERT OR IGNORE INTO media VALUES (?, ?, ?, ?)",
                            (kind, key, json.dumps(value), now - 10**6 + i),
                        )
                self.db.commit()
            except Exception:
                log.exception("couldn't import %s", cache_file)
            else:
                cache_file.rename(cache_file.with_suffix(".json.imported"))
                log.info("imported %s", cache_file.name)

    def _import_state(self, state: dict) -> None:
        """Move the contents of the old state.json into the database."""
        now = int(time.time())

        def chat(chat_id: int, **fields) -> None:
            self.db.execute(
                "INSERT OR IGNORE INTO chats (chat_id, kind, seen_at) "
                "VALUES (?, ?, ?)",
                (chat_id, chat_kind(chat_id), now),
            )
            for name, value in fields.items():
                self.db.execute(
                    f"UPDATE chats SET {name}=? WHERE chat_id=?",
                    (value, chat_id),
                )

        bans = state.get("bans", {})
        for raw, lang in state.get("groups", {}).items():
            chat(int(raw), hint=lang)
        for raw, settings in state.get("chats", {}).items():
            fields = {}
            if settings.get("lang"):
                fields["lang"] = settings["lang"]
            if settings.get("notices") is False:
                fields["notices"] = 0
            chat(int(raw), **fields)
            if settings.get("cleanup"):
                self.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES (?, ?)",
                    (f"cleanup:{raw}", settings["cleanup"]),
                )
        for raw, lang in state.get("known_users", {}).items():
            if raw not in bans:
                chat(int(raw), hint=lang)
        for raw, settings in state.get("users", {}).items():
            if raw not in bans and settings.get("lang"):
                chat(int(raw), lang=settings["lang"])
        for raw, posts in state.get("recent", {}).items():
            for key, (message_id, at) in posts.items():
                self.db.execute(
                    "INSERT OR REPLACE INTO recent VALUES (?, ?, ?, ?)",
                    (int(raw), key, message_id, at),
                )
        for raw, ban in bans.items():
            self.db.execute(
                "INSERT OR REPLACE INTO bans VALUES (?, ?, ?, ?, ?, ?)",
                (
                    int(raw),
                    ban.get("kind", "abuse"),
                    ban.get("reason", ""),
                    ban.get("at", now),
                    ban.get("appealed", 0),
                    ban.get("lang"),
                ),
            )
        for key, entry in state.get("blocked", {}).items():
            self.db.execute(
                "INSERT OR REPLACE INTO blocked VALUES (?, ?, ?)",
                (key, entry.get("reason", ""), entry.get("at", now)),
            )
        for raw, (user_id, at) in state.get("uploads", {}).items():
            self.db.execute(
                "INSERT OR REPLACE INTO uploads VALUES (?, ?, ?)",
                (int(raw), user_id, at),
            )
        notices = state.get("restart_notices", {})
        if notices:
            # The notices of the last run are deleted on the next start.
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES (?, ?)",
                (
                    "kit:status",
                    json.dumps(
                        {
                            "kind": "reload",
                            "msgs": [[int(c), m] for c, m in notices.items()],
                        }
                    ),
                ),
            )
        self.db.commit()
