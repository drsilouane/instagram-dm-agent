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
                    name TEXT, phone TEXT, email TEXT, interest TEXT,
                    updated_at REAL NOT NULL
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
    def upsert_lead(self, user_id: str, name: str, phone: str, email: str, interest: str) -> bool:
        """Merge new non-empty fields into the lead. Returns True if anything changed."""
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM leads WHERE user_id=?", (user_id,)).fetchone()
            old = dict(row) if row else {"name": "", "phone": "", "email": "", "interest": ""}
            new = {
                "name": name or old["name"] or "",
                "phone": phone or old["phone"] or "",
                "email": email or old["email"] or "",
                "interest": interest or old["interest"] or "",
            }
            if row and all(new[k] == (old[k] or "") for k in new):
                return False
            if not any(new.values()):
                return False
            self._db.execute(
                "INSERT INTO leads(user_id, name, phone, email, interest, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, phone=excluded.phone, "
                "email=excluded.email, interest=excluded.interest, updated_at=excluded.updated_at",
                (user_id, new["name"], new["phone"], new["email"], new["interest"], time.time()),
            )
            return True

    def leads(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM leads ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]
