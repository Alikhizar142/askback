"""SQLite store shared by the webhook process and every agent's MCP process.

Status: queued -> sending -> sent -> answered. Also: expired, failed.
"""
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .config import home

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, agent TEXT NOT NULL, body TEXT NOT NULL,
  options TEXT NOT NULL, status TEXT NOT NULL, wamid TEXT, answer TEXT,
  selected TEXT, error TEXT, created REAL NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL NOT NULL);
"""
ID_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or home() / "askback.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def add(self, kind, agent, body, options, ttl) -> str:
        now = time.time()
        while True:
            qid = "".join(secrets.choice(ID_CHARS) for _ in range(5))
            try:
                with self.db() as c:
                    c.execute(
                        "INSERT INTO questions(id,kind,agent,body,options,status,created,expires)"
                        " VALUES (?,?,?,?,?,'queued',?,?)",
                        (qid, kind, agent, body, json.dumps(options), now, now + ttl))
                return qid
            except sqlite3.IntegrityError:
                continue

    def _rows(self, sql, args=()):
        with self.db() as c:
            c.execute("UPDATE questions SET status='expired' WHERE expires<?"
                      " AND status IN ('queued','sending','sent')", (time.time(),))
            rows = [dict(r) for r in c.execute(sql, args)]
        for r in rows:
            r["options"] = json.loads(r["options"])
        return rows

    def get(self, qid):
        rows = self._rows("SELECT * FROM questions WHERE id=?", (qid,))
        return rows[0] if rows else None

    def by_wamid(self, wamid):
        rows = self._rows("SELECT * FROM questions WHERE wamid=?", (wamid,)) if wamid else []
        return rows[0] if rows else None

    def queued(self):
        return self._rows("SELECT * FROM questions WHERE status='queued' ORDER BY created")

    def open_questions(self):
        return self._rows("SELECT * FROM questions WHERE status='sent' AND kind='question' ORDER BY created")

    def claim(self, qid) -> bool:
        """Only one process may send a given question."""
        with self.db() as c:
            return c.execute("UPDATE questions SET status='sending' WHERE id=? AND status='queued'",
                             (qid,)).rowcount == 1

    def mark_sent(self, qid, wamid):
        with self.db() as c:  # keep an answer that raced ahead of us
            c.execute("UPDATE questions SET wamid=?, status=CASE status WHEN 'sending' THEN 'sent'"
                      " ELSE status END WHERE id=?", (wamid, qid))

    def requeue(self, qid):
        with self.db() as c:
            c.execute("UPDATE questions SET status='queued' WHERE id=? AND status IN ('sending','sent')", (qid,))

    def fail(self, qid, error):
        with self.db() as c:
            c.execute("UPDATE questions SET status='failed', error=? WHERE id=?"
                      " AND status IN ('queued','sending','sent')", (error, qid))

    def answer(self, qid, text, selected=None) -> bool:
        """First answer wins. An expired question can't be answered."""
        with self.db() as c:
            return c.execute(
                "UPDATE questions SET status='answered', answer=?, selected=? WHERE id=?"
                " AND status IN ('sending','sent') AND expires>=?",
                (text, selected, qid, time.time())).rowcount == 1

    def first_time(self, message_id) -> bool:
        """WhatsApp redelivers webhooks, so handle each message once."""
        with self.db() as c:
            c.execute("DELETE FROM seen WHERE at<?", (time.time() - 14 * 86400,))
            return c.execute("INSERT OR IGNORE INTO seen VALUES (?,?)",
                             (message_id, time.time())).rowcount == 1

    def get_meta(self, key) -> float:
        with self.db() as c:
            row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else 0.0

    def set_meta(self, key, value):
        with self.db() as c:
            c.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, value))

    def claim_nudge(self, every: float) -> bool:
        """True for one process per interval, so several agents send one nudge."""
        now = time.time()
        with self.db() as c:
            c.execute("INSERT OR IGNORE INTO meta VALUES ('nudge',0)")
            return c.execute("UPDATE meta SET value=? WHERE key='nudge' AND value<?",
                             (now, now - every)).rowcount == 1
