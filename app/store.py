"""SQLite storage: conversations, leads, and which messages the bot itself sent."""

import sqlite3
import threading
import time
from dataclasses import dataclass


@dataclass
class Message:
    role: str  # "user" or "assistant"
    text: str
    created_at: float
    source: str  # "user", "bot" or "human"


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
                "ai_failures": count("SELECT COUNT(*) FROM events WHERE created_at>=? AND kind='ai_failure'"),
                "new_leads": count("SELECT COUNT(*) FROM leads WHERE updated_at>=?"),
                "languages": group("language", "reply"),
                "intents": group("intent", "reply"),
                "courses_recommended": group("course", "recommendation"),
                "handoff_reasons": group("category", "handoff"),
                "keywords_sent": group("course", "keyword"),
            }

    def leads(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM leads ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]
