"""SQLite storage: conversations, leads, and which messages the bot itself sent."""

import sqlite3
import threading
import time
from dataclasses import dataclass

AD_MARK = "[Conversation started from an Instagram ad"


@dataclass
class Message:
    role: str  # "user" or "assistant"
    text: str
    created_at: float
    source: str  # "user", "bot", "human" or "auto" (automatic reply of an ad)


@dataclass
class WaitingChat:
    user_id: str
    last_user_id: int
    last_user_at: float
    last_sent_at: float
    steps: int  # follow-ups already done since the customer's last message


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    source TEXT NOT NULL,
                    text TEXT NOT NULL,
                    mid TEXT UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id, id);
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    paused_until REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS leads (
                    user_id TEXT PRIMARY KEY,
                    name TEXT, phone TEXT, email TEXT, interest TEXT, profession TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    language TEXT, intent TEXT, course TEXT, category TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_time ON events(created_at);
                CREATE TABLE IF NOT EXISTS follow_ups (
                    user_id TEXT PRIMARY KEY,
                    after_id INTEGER NOT NULL,  -- the customer message these follow-ups belong to
                    steps INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS keyword_sent (
                    user_id TEXT NOT NULL,
                    keyword TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (user_id, keyword)
                );
                CREATE TABLE IF NOT EXISTS comments_seen (
                    comment_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_sent (
                    mid TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );
                """
            )

    # ---------- messages ----------
    def add_message(self, user_id: str, role: str, source: str, text: str, mid: str | None) -> bool:
        """Returns False if this message id was already stored (duplicate webhook delivery)."""
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO messages(user_id, role, source, text, mid, created_at) VALUES (?,?,?,?,?,?)",
                    (user_id, role, source, text, mid, time.time()),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def history(self, user_id: str, limit: int) -> list[Message]:
        with self._lock:
            rows = self._db.execute(
                "SELECT role, text, created_at, source FROM messages WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [Message(r["role"], r["text"], r["created_at"], r["source"]) for r in reversed(rows)]

    # ---------- follow-ups ----------
    def waiting_chats(self, since: float) -> list[WaitingChat]:
        """Chats where we (bot or team) had the last word and the customer has been silent, oldest first.

        Paused chats and chats handed to the team since the customer's last message are left out.
        """
        now = time.time()
        with self._lock:
            rows = self._db.execute(
                """
                SELECT u.user_id, u.id AS last_user_id, u.created_at AS last_user_at,
                       l.created_at AS last_sent_at,
                       CASE WHEN f.after_id = u.id THEN f.steps ELSE 0 END AS steps
                FROM (SELECT user_id, MAX(id) AS id, created_at FROM messages
                      WHERE role='user' GROUP BY user_id) u
                JOIN (SELECT user_id, MAX(id) AS id, created_at, source FROM messages
                      WHERE source!='auto' GROUP BY user_id) l ON l.user_id = u.user_id
                LEFT JOIN follow_ups f ON f.user_id = u.user_id
                LEFT JOIN users p ON p.user_id = u.user_id
                WHERE u.created_at >= ? AND l.source IN ('bot', 'human') AND COALESCE(p.paused_until, 0) <= ?
                  AND NOT EXISTS (SELECT 1 FROM events e WHERE e.user_id = u.user_id
                                  AND e.kind = 'handoff' AND e.created_at >= u.created_at)
                ORDER BY u.created_at
                """,
                (since, now),
            ).fetchall()
        return [WaitingChat(**dict(r)) for r in rows]

    def set_follow_up_steps(self, user_id: str, after_id: int, steps: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO follow_ups(user_id, after_id, steps) VALUES (?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET after_id=excluded.after_id, steps=excluded.steps",
                (user_id, after_id, steps),
            )

    def ad_message_at(self, user_id: str) -> float | None:
        """When the customer last wrote from an ad, or None if they did not come from one."""
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(created_at) FROM messages WHERE user_id=? AND role='user' AND text LIKE ?",
                (user_id, AD_MARK + "%"),
            ).fetchone()
            if row[0] is None:  # no ad id on the message, but the ad's automatic reply was seen
                row = self._db.execute(
                    "SELECT MIN(created_at) FROM messages WHERE user_id=? AND role='user' AND EXISTS "
                    "(SELECT 1 FROM messages WHERE user_id=? AND source='auto')",
                    (user_id, user_id),
                ).fetchone()
        return row[0]

    # ---------- bot-sent ids (to tell our echoes from a human's) ----------
    def mark_bot_sent(self, mid: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO bot_sent(mid, created_at) VALUES (?,?)", (mid, time.time()))

    def is_bot_sent(self, mid: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM bot_sent WHERE mid=?", (mid,)).fetchone() is not None

    # ---------- keyword campaign ----------
    def first_keyword_send(self, user_id: str, keyword: str) -> bool:
        """Records that this person got this resource. False if they already had it."""
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO keyword_sent(user_id, keyword, created_at) VALUES (?,?,?)",
                    (user_id, keyword, time.time()),
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def comment_seen(self, comment_id: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM comments_seen WHERE comment_id=?", (comment_id,)).fetchone() is not None

    def keyword_already_sent(self, user_id: str, keyword: str) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM keyword_sent WHERE user_id=? AND keyword=?", (user_id, keyword)
            ).fetchone() is not None

    def new_comment(self, comment_id: str) -> bool:
        """False if this comment was already handled (Meta can deliver a webhook twice)."""
        try:
            with self._lock, self._db:
                self._db.execute(
                    "INSERT INTO comments_seen(comment_id, created_at) VALUES (?,?)", (comment_id, time.time())
                )
            return True
        except sqlite3.IntegrityError:
            return False

    # ---------- pause (human takeover) ----------
    def pause(self, user_id: str, hours: float) -> None:
        until = time.time() + hours * 3600
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO users(user_id, paused_until) VALUES (?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET paused_until=excluded.paused_until",
                (user_id, until),
            )

    def resume(self, user_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE users SET paused_until=0 WHERE user_id=?", (user_id,))

    def is_paused(self, user_id: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT paused_until FROM users WHERE user_id=?", (user_id,)).fetchone()
        return bool(row) and row["paused_until"] > time.time()

    # ---------- leads ----------
    LEAD_FIELDS = ("name", "phone", "email", "interest", "profession")

    def upsert_lead(self, user_id: str, **fields: str) -> bool:
        """Merge new non-empty fields into the lead. Returns True if anything changed."""
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM leads WHERE user_id=?", (user_id,)).fetchone()
            old = {k: (row[k] if row else "") or "" for k in self.LEAD_FIELDS}
            new = {k: (fields.get(k) or "").strip() or old[k] for k in self.LEAD_FIELDS}
            if new == old or not any(new.values()):
                return False
            self._db.execute(
                "INSERT INTO leads(user_id, name, phone, email, interest, profession, updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, "
                "phone=excluded.phone, email=excluded.email, interest=excluded.interest, "
                "profession=excluded.profession, updated_at=excluded.updated_at",
                (user_id, *(new[k] for k in self.LEAD_FIELDS), time.time()),
            )
            return True

    # ---------- analytics ----------
    def log_event(self, user_id: str, kind: str, language: str = "", intent: str = "",
                  course: str = "", category: str = "") -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO events(user_id, kind, language, intent, course, category, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (user_id, kind, language, intent, course, category, time.time()),
            )

    def stats(self, days: float = 30) -> dict:
        """Counts for the last N days: conversations, replies, handoffs, languages, intents, courses."""
        since = time.time() - days * 86400
        with self._lock:
            def count(sql: str, *args) -> int:
                return self._db.execute(sql, (since, *args)).fetchone()[0]

            def group(column: str, kind: str) -> dict:
                rows = self._db.execute(
                    f"SELECT {column}, COUNT(*) FROM events WHERE created_at>=? AND kind=? AND {column}!='' "
                    f"GROUP BY {column} ORDER BY COUNT(*) DESC",
                    (since, kind),
                ).fetchall()
                return {r[0]: r[1] for r in rows}

            return {
                "days": days,
                "conversations": count("SELECT COUNT(DISTINCT user_id) FROM messages WHERE created_at>=? AND role='user'"),
                "messages_received": count("SELECT COUNT(*) FROM messages WHERE created_at>=? AND role='user'"),
                "ai_replies": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='reply'"),
                "handoffs": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='handoff'"),
                "follow_ups": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='follow_up'"),
                "ai_failures": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='ai_failure'"),
                "send_errors": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='error'"),
                "new_leads": count("SELECT COUNT(*) FROM leads WHERE updated_at>=?"),
                "languages": group("language", "reply"),
                "intents": group("intent", "reply"),
                "courses_recommended": group("course", "recommendation"),
                "handoff_reasons": group("category", "handoff"),
                "keywords_sent": group("course", "keyword"),
            }

    # ---------- nightly report ----------
    def get_value(self, key: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def set_value(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def chats_since(self, since: float) -> dict[str, list[Message]]:
        """Every message of the chats that had activity since `since`, oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT user_id, role, text, created_at, source FROM messages WHERE created_at>=? ORDER BY id",
                (since,),
            ).fetchall()
        chats: dict[str, list[Message]] = {}
        for r in rows:
            chats.setdefault(r["user_id"], []).append(Message(r["role"], r["text"], r["created_at"], r["source"]))
        return chats

    def stage_counts(self, since: float) -> dict[str, int]:
        """How many different people reached each step, as they told the agent."""
        with self._lock:
            rows = self._db.execute(
                "SELECT category, COUNT(DISTINCT user_id) FROM events WHERE kind='stage' AND created_at>=? "
                "GROUP BY category",
                (since,),
            ).fetchall()
        return {r[0]: r[1] for r in rows}

    def leads(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM leads ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]
