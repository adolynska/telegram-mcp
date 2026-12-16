"""SQLite storage: the single source of truth for sync state.

Reliability rules enforced here:
  * (chat_id, message_id) is the PRIMARY KEY -> a message can never be stored twice.
  * A batch of messages, the chat cursor and the "dirty days" are written in ONE
    transaction. The cursor can therefore never point past a message that is not
    stored (no gaps), and a crash simply means the batch is fetched again
    (and deduplicated by the primary key).
  * A chat-day is marked dirty whenever it gets new/edited content; the dirty mark is
    removed only after its summary has been stored successfully.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence
from zoneinfo import ZoneInfo

from .models import ChatInfo, RawMessage
from .noise import noise_reason

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS chats (
    chat_id         INTEGER PRIMARY KEY,
    title           TEXT NOT NULL,
    type            TEXT NOT NULL,
    tracked         INTEGER NOT NULL DEFAULT 1,
    last_message_id INTEGER NOT NULL DEFAULT 0,   -- sync cursor
    last_synced_at  TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    date_utc    TEXT NOT NULL,
    day         TEXT NOT NULL,                    -- local calendar day (TIMEZONE)
    sender_id   INTEGER,
    sender_name TEXT,
    kind        TEXT NOT NULL,
    text        TEXT NOT NULL DEFAULT '',
    reply_to    INTEGER,
    edit_date   TEXT,
    noise       TEXT,                             -- NULL = signal, otherwise reason
    synced_at   TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS messages_by_day ON messages(chat_id, day);
CREATE TABLE IF NOT EXISTS dirty_days (
    chat_id INTEGER NOT NULL,
    day     TEXT NOT NULL,
    PRIMARY KEY (chat_id, day)
);
CREATE TABLE IF NOT EXISTS summaries (
    chat_id      INTEGER NOT NULL,
    day          TEXT NOT NULL,
    summary      TEXT NOT NULL,
    signal_count INTEGER NOT NULL,
    noise_count  INTEGER NOT NULL,
    source_hash  TEXT NOT NULL,                  -- hash of the input; same input => no LLM call
    model        TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (chat_id, day)
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,           -- chat:day:source message: stable across re-runs
    chat_id           INTEGER NOT NULL,
    day               TEXT NOT NULL,              -- day of the conversation
    source_message_id INTEGER NOT NULL DEFAULT 0,
    task              TEXT NOT NULL,
    owner             TEXT NOT NULL DEFAULT '',
    deadline_text     TEXT NOT NULL DEFAULT '',   -- as written in the chat
    deadline_date     TEXT NOT NULL DEFAULT '',   -- YYYY-MM-DD, counted from the message date
    status            TEXT NOT NULL,
    note              TEXT NOT NULL DEFAULT '',   -- what to clarify (missing owner / deadline)
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_by_day ON tasks(chat_id, day);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- What the program last wrote into human-editable sheet cells: if the sheet now holds
-- something else, a person changed it and the program leaves it alone.
CREATE TABLE IF NOT EXISTS sheet_written (
    row_key TEXT NOT NULL,
    col     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (row_key, col)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger       TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,                 -- running | ok | partial | failed | skipped
    new_messages  INTEGER NOT NULL DEFAULT 0,
    edited        INTEGER NOT NULL DEFAULT 0,
    summaries     INTEGER NOT NULL DEFAULT 0,
    details       TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class BatchResult:
    inserted: int
    edited: int
    duplicates: int


class Store:
    def __init__(self, path: Path | str, tz: ZoneInfo):
        self.path = str(path)
        self.tz = tz
        new_file = self.path != ":memory:" and not os.path.exists(self.path)
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        if new_file:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """IMMEDIATE transaction: takes the write lock up front (safe against parallel writers)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ---------- chats ----------
    def upsert_chat(self, info: ChatInfo, tracked: bool | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO chats(chat_id, title, type, tracked) VALUES (?,?,?,?)
                   ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, type=excluded.type""",
                (info.chat_id, info.title, info.type, 1 if tracked is None else int(tracked)),
            )
            if tracked is not None:
                c.execute("UPDATE chats SET tracked=? WHERE chat_id=?", (int(tracked), info.chat_id))

    def tracked_chats(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM chats WHERE tracked=1 ORDER BY title").fetchall()

    def all_chats(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM chats ORDER BY tracked DESC, title").fetchall()

    def get_chat(self, chat_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()

    def cursor(self, chat_id: int) -> int:
        row = self.conn.execute("SELECT last_message_id FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        return int(row[0]) if row else 0

    # ---------- messages ----------
    def local_day(self, dt: datetime) -> str:
        return dt.astimezone(self.tz).date().isoformat()

    def store_batch(self, chat_id: int, batch: Sequence[RawMessage], advance_cursor: bool) -> BatchResult:
        """Insert/update messages and (optionally) advance the cursor atomically."""
        inserted = edited = dupes = 0
        if not batch:
            return BatchResult(0, 0, 0)
        now = utcnow()
        with self.tx() as c:
            for m in batch:
                day = self.local_day(m.date)
                text = m.text or ""
                edit_date = m.edit_date.isoformat() if m.edit_date else None
                existing = c.execute(
                    "SELECT text, edit_date FROM messages WHERE chat_id=? AND message_id=?",
                    (chat_id, m.message_id),
                ).fetchone()
                if existing is None:
                    c.execute(
                        """INSERT INTO messages(chat_id, message_id, date_utc, day, sender_id, sender_name,
                               kind, text, reply_to, edit_date, noise, synced_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (chat_id, m.message_id, m.date.astimezone(timezone.utc).isoformat(), day,
                         m.sender_id, m.sender_name, m.kind, text, m.reply_to, edit_date,
                         noise_reason(m), now),
                    )
                    inserted += 1
                    c.execute("INSERT OR IGNORE INTO dirty_days(chat_id, day) VALUES (?,?)", (chat_id, day))
                elif existing["text"] != text:
                    c.execute(
                        "UPDATE messages SET text=?, edit_date=?, noise=? WHERE chat_id=? AND message_id=?",
                        (text, edit_date, noise_reason(m), chat_id, m.message_id),
                    )
                    edited += 1
                    c.execute("INSERT OR IGNORE INTO dirty_days(chat_id, day) VALUES (?,?)", (chat_id, day))
                else:
                    dupes += 1
            if advance_cursor:
                top = max(m.message_id for m in batch)
                # MAX() makes the cursor monotonic even if batches arrive out of order.
                c.execute(
                    "UPDATE chats SET last_message_id=MAX(last_message_id, ?), last_synced_at=? WHERE chat_id=?",
                    (top, now, chat_id),
                )
        return BatchResult(inserted, edited, dupes)

    def touch_chat(self, chat_id: int) -> None:
        with self.tx() as c:
            c.execute("UPDATE chats SET last_synced_at=? WHERE chat_id=?", (utcnow(), chat_id))

    def messages_for_day(self, chat_id: int, day: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM messages WHERE chat_id=? AND day=? ORDER BY message_id", (chat_id, day)
        ).fetchall()

    def recent_messages(self, chat_id: int, limit: int) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY message_id DESC LIMIT ?", (chat_id, limit)
        ).fetchall()
        return list(reversed(rows))

    # ---------- summaries ----------
    def dirty_days(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT d.chat_id, d.day, c.title FROM dirty_days d JOIN chats c USING(chat_id)
               ORDER BY d.day, d.chat_id"""
        ).fetchall()

    def summary(self, chat_id: int, day: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM summaries WHERE chat_id=? AND day=?", (chat_id, day)
        ).fetchone()

    def save_summary(self, chat_id: int, day: str, summary: str, signal: int, noise: int,
                     source_hash: str, model: str, tasks: list[dict] | None = None) -> None:
        """Summary, the day's tasks and the "export needed" flag in one transaction:
        either all of it is stored or none of it (then the day stays dirty and is retried)."""
        with self.tx() as c:
            if tasks is not None:
                c.execute("DELETE FROM tasks WHERE chat_id=? AND day=?", (chat_id, day))
                now = utcnow()
                for t in tasks:
                    c.execute(
                        """INSERT OR REPLACE INTO tasks(task_id, chat_id, day, source_message_id, task, owner,
                               deadline_text, deadline_date, status, note, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (t["task_id"], chat_id, day, t.get("source_message_id", 0), t["task"], t.get("owner", ""),
                         t.get("deadline_text", ""), t.get("deadline_date", ""), t["status"], t.get("note", ""), now),
                    )
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('export_pending', '1')")
            c.execute(
                """INSERT INTO summaries(chat_id, day, summary, signal_count, noise_count, source_hash, model, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id, day) DO UPDATE SET summary=excluded.summary,
                     signal_count=excluded.signal_count, noise_count=excluded.noise_count,
                     source_hash=excluded.source_hash, model=excluded.model, updated_at=excluded.updated_at""",
                (chat_id, day, summary, signal, noise, source_hash, model, utcnow()),
            )
            c.execute("DELETE FROM dirty_days WHERE chat_id=? AND day=?", (chat_id, day))

    def mark_recent_days_dirty(self, since_day: str) -> int:
        """Queue every tracked chat-day since `since_day` for re-summarising. Days whose
        summary is already current are skipped by the source-hash check, so this is safe."""
        with self.tx() as c:
            cur = c.execute(
                """INSERT OR IGNORE INTO dirty_days(chat_id, day)
                   SELECT DISTINCT m.chat_id, m.day FROM messages m JOIN chats ch USING(chat_id)
                   WHERE ch.tracked=1 AND m.day >= ?""",
                (since_day,),
            )
            return cur.rowcount

    def clear_dirty(self, chat_id: int, day: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM dirty_days WHERE chat_id=? AND day=?", (chat_id, day))

    def summaries(self, chat_id: int | None = None, since_day: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT s.*, c.title FROM summaries s JOIN chats c USING(chat_id) WHERE 1=1"
        args: list = []
        if chat_id is not None:
            q += " AND s.chat_id=?"
            args.append(chat_id)
        if since_day:
            q += " AND s.day>=?"
            args.append(since_day)
        return self.conn.execute(q + " ORDER BY s.day DESC, c.title", args).fetchall()

    # ---------- tasks / export state ----------
    def tasks(self, chat_id: int | None = None, since_day: str | None = None,
              only_unclear: bool = False) -> list[sqlite3.Row]:
        q = "SELECT t.*, c.title FROM tasks t JOIN chats c USING(chat_id) WHERE 1=1"
        args: list = []
        if chat_id is not None:
            q += " AND t.chat_id=?"
            args.append(chat_id)
        if since_day:
            q += " AND t.day>=?"
            args.append(since_day)
        if only_unclear:
            q += " AND (t.owner='' OR t.deadline_date='')"
        return self.conn.execute(q + " ORDER BY t.day, c.title, t.source_message_id, t.task_id", args).fetchall()

    def meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value))

    def sheet_written(self) -> dict[tuple[str, str], str]:
        return {(r[0], r[1]): r[2] for r in self.conn.execute("SELECT row_key, col, value FROM sheet_written")}

    def save_sheet_written(self, values: dict[tuple[str, str], str]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM sheet_written")
            c.executemany("INSERT INTO sheet_written(row_key, col, value) VALUES (?,?,?)",
                          [(k[0], k[1], v) for k, v in values.items()])

    # ---------- runs ----------
    def start_run(self, trigger: str) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO sync_runs(trigger, started_at, status) VALUES (?,?, 'running')", (trigger, utcnow())
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, new: int, edited: int, summaries: int, details: str) -> None:
        with self.tx() as c:
            c.execute(
                """UPDATE sync_runs SET finished_at=?, status=?, new_messages=?, edited=?, summaries=?, details=?
                   WHERE run_id=?""",
                (utcnow(), status, new, edited, summaries, details, run_id),
            )

    def log_skipped_run(self, trigger: str, reason: str) -> None:
        with self.tx() as c:
            now = utcnow()
            c.execute(
                "INSERT INTO sync_runs(trigger, started_at, finished_at, status, details) VALUES (?,?,?, 'skipped', ?)",
                (trigger, now, now, reason),
            )

    def runs(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM sync_runs ORDER BY run_id DESC LIMIT ?", (limit,)).fetchall()

    # ---------- integrity ----------
    def integrity_report(self) -> dict:
        c = self.conn
        dup = c.execute(
            "SELECT COUNT(*) FROM (SELECT chat_id, message_id FROM messages GROUP BY 1,2 HAVING COUNT(*)>1)"
        ).fetchone()[0]
        per_chat = [
            dict(r) for r in c.execute(
                """SELECT c.chat_id, c.title, c.last_message_id AS cursor,
                          COUNT(m.message_id) AS stored, SUM(m.noise IS NULL) AS signal,
                          MAX(m.message_id) AS max_stored
                   FROM chats c LEFT JOIN messages m USING(chat_id)
                   WHERE c.tracked=1 GROUP BY c.chat_id ORDER BY c.title"""
            ).fetchall()
        ]
        return {
            "total_messages": c.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "duplicate_keys": dup,
            "summaries": c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0],
            "pending_summaries": c.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0],
            "tasks": c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
            "chats": per_chat,
        }

    def stored_ids(self, chat_id: int, since_utc: str | None = None) -> set[int]:
        q, args = "SELECT message_id FROM messages WHERE chat_id=?", [chat_id]
        if since_utc:
            q += " AND date_utc>=?"
            args.append(since_utc)
        return {r[0] for r in self.conn.execute(q, args)}


def source_hash(rows: Sequence[sqlite3.Row]) -> str:
    h = hashlib.sha256()
    for r in rows:
        if r["noise"] is None:
            h.update(f"{r['message_id']}|{r['sender_name']}|{r['text']}\n".encode())
    return h.hexdigest()
