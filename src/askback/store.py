"""Store shared by the webhook process and every agent's MCP process.

SQLite by default. Set DATABASE_URL to use PostgreSQL, for hosts without a lasting disk.

Question status: queued -> sending -> sent -> answered. Also: expired, failed.
Inbox status: held (we asked which agent it is for) -> new -> read.
"""
import json
import os
import re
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
  selected TEXT, error TEXT, created DOUBLE PRECISION NOT NULL, expires DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS clients (
  name TEXT PRIMARY KEY, provider TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS activity (
  session TEXT PRIMARY KEY, provider TEXT NOT NULL, project TEXT NOT NULL,
  state TEXT NOT NULL, task TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY, session TEXT NOT NULL, seen_at DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS inbox (
  id TEXT PRIMARY KEY, agent TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
  wamid TEXT NOT NULL, created DOUBLE PRECISION NOT NULL);
"""
ALIVE = 12 * 3600  # an agent that hasn't checked in for this long counts as closed
KEEP_INBOX = 14 * 86400
ID_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes


def slug(name) -> str:
    """The name you type after @. At most 20 characters, to fit a WhatsApp button."""
    return re.sub(r"[\W_]+", "-", name.lower()).strip("-")[:20].strip("-") or "agent"


def new_id() -> str:
    return "".join(secrets.choice(ID_CHARS) for _ in range(5))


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
            qid = new_id()
            with self.db() as c:
                if c.execute(
                        "INSERT INTO questions(id,kind,agent,body,options,status,created,expires)"
                        " VALUES (?,?,?,?,?,'queued',?,?) ON CONFLICT DO NOTHING",
                        (qid, kind, agent, body, json.dumps(options), now, now + ttl)).rowcount == 1:
                    return qid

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
            return c.execute("INSERT INTO seen VALUES (?,?) ON CONFLICT DO NOTHING",
                             (message_id, time.time())).rowcount == 1

    def get_meta(self, key) -> float:
        with self.db() as c:
            row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else 0.0

    def set_meta(self, key, value):
        with self.db() as c:
            c.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, value))

    def claim_nudge(self, every: float) -> bool:
        """True for one process per interval, so several agents send one nudge."""
        now = time.time()
        with self.db() as c:
            c.execute("INSERT INTO meta VALUES ('nudge',0) ON CONFLICT DO NOTHING")
            return c.execute("UPDATE meta SET value=? WHERE key='nudge' AND value<?",
                             (now, now - every)).rowcount == 1

    # Agents that check for messages

    def touch(self, name, provider=None):
        with self.db() as c:
            c.execute("INSERT INTO agents VALUES (?,'',?) ON CONFLICT(name) DO UPDATE SET seen_at=excluded.seen_at",
                      (name, time.time()))
            if provider:
                c.execute("INSERT INTO clients VALUES (?,?) ON CONFLICT(name) DO UPDATE SET provider=excluded.provider",
                          (name, provider))

    def register(self, project, session) -> str:
        """Give each open session its own name: shop, then shop-2."""
        base, now, n = slug(project)[:17].strip("-"), time.time(), 1
        with self.db() as c:
            row = c.execute("SELECT name FROM agents WHERE session=?", (session,)).fetchone()
            if row:
                c.execute("UPDATE agents SET seen_at=? WHERE name=?", (now, row["name"]))
                return row["name"]
            while True:
                name = base if n == 1 else f"{base}-{n}"
                if c.execute("INSERT INTO agents VALUES (?,?,?) ON CONFLICT(name) DO UPDATE"
                             " SET session=excluded.session, seen_at=excluded.seen_at"
                             " WHERE agents.session='' OR agents.seen_at<?",
                             (name, session, now, now - ALIVE)).rowcount == 1:
                    return name
                n += 1

    def release(self, project, session):
        """The session closed. Its unread messages wait for the project's next session."""
        base = slug(project)[:17].strip("-")
        with self.db() as c:
            row = c.execute("SELECT name FROM agents WHERE session=?", (session,)).fetchone()
            if not row:
                return
            c.execute("DELETE FROM activity WHERE session=?", (session,))
            if row["name"] == base:
                c.execute("UPDATE agents SET session='', seen_at=0 WHERE name=?", (base,))
            else:
                c.execute("UPDATE inbox SET agent=? WHERE agent=? AND status='new'", (base, row["name"]))
                c.execute("DELETE FROM agents WHERE name=?", (row["name"],))

    def heartbeat(self, sessions):
        now = time.time()
        with self.db() as c:
            for name, info in sessions.items():
                sid = info["id"]
                if not c.execute("UPDATE agents SET seen_at=? WHERE name=? AND session=?",
                                 (now, name, sid)).rowcount:
                    continue
                c.execute("INSERT INTO activity VALUES (?,?,?,?,?,?) ON CONFLICT(session) DO UPDATE SET "
                          "provider=excluded.provider, project=excluded.project, state=excluded.state, "
                          "task=excluded.task, updated=excluded.updated",
                          (sid, info["provider"], info["project"], info["state"], info["task"][:120], now))

    def dashboard(self):
        with self.db() as c:
            return [dict(r) for r in c.execute(
                "SELECT a.name,a.session,a.seen_at,COALESCE(b.provider,c.provider) AS provider,b.project,b.state,b.task,b.updated FROM agents a "
                "LEFT JOIN activity b ON a.session=b.session LEFT JOIN clients c ON a.name=c.name WHERE a.seen_at>? ORDER BY a.name",
                (time.time() - ALIVE,))]

    def agents(self) -> list[dict]:
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM agents ORDER BY seen_at DESC, name")]

    def live_agents(self) -> list[dict]:
        return [a for a in self.agents() if a["seen_at"] > time.time() - ALIVE]

    # Messages you send to an agent without being asked

    def put(self, body, wamid, agent="", *, choosing=False) -> str:
        """Without an agent, the message is held until you pick one."""
        now = time.time()
        status = "choosing" if choosing else ("new" if agent else "held")
        while True:
            mid = new_id()
            with self.db() as c:
                c.execute("DELETE FROM inbox WHERE created<?", (now - KEEP_INBOX,))
                if c.execute("INSERT INTO inbox VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                             (mid, agent, body, status, wamid, now)).rowcount == 1:
                    return mid

    def choose_provider(self, mid, agent, body, session=None):
        """Only the first tap can turn a pending task into a runnable command."""
        with self.db() as c:
            sql = ("UPDATE inbox SET agent=?, status='new', body=? "
                   "WHERE id=? AND status='choosing' AND created>?")
            args = (agent, body, mid, time.time() - 900)
            if session is not None:
                sql += " AND EXISTS (SELECT 1 FROM agents WHERE name=? AND session=? AND seen_at>?)"
                args += (agent, session, time.time() - ALIVE)
            return c.execute(sql, args).rowcount == 1

    def assign(self, mid, agent) -> bool:
        with self.db() as c:
            return c.execute("UPDATE inbox SET agent=?, status='new' WHERE id=? AND status='held'",
                             (agent, mid)).rowcount == 1

    def message(self, mid):
        with self.db() as c:
            row = c.execute("SELECT * FROM inbox WHERE id=?", (mid,)).fetchone()
        return dict(row) if row else None

    def unread(self, agent) -> int:
        with self.db() as c:
            return c.execute("SELECT COUNT(*) AS n FROM inbox WHERE agent=? AND status='new'",
                             (agent,)).fetchone()["n"]

    def take(self, agent) -> list[dict]:
        """Hand over unread messages. Each is given out once, even if two checks race."""
        with self.db() as c:
            rows = c.execute("UPDATE inbox SET status='read' WHERE agent=? AND status='new' RETURNING *",
                             (agent,)).fetchall()
        return sorted((dict(r) for r in rows), key=lambda r: r["created"])


class PostgresStore(Store):
    """The same store on PostgreSQL."""

    def __init__(self, url: str):
        self.url = url
        with self.db() as c:
            # Two cold starts can create the tables at once, so take turns.
            c.execute("SELECT pg_advisory_xact_lock(727225)")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    c.execute(statement)

    @contextmanager
    def db(self):
        import psycopg
        from psycopg.rows import dict_row
        # prepare_threshold=None: pooled connections (PgBouncer) can't keep prepared statements
        with psycopg.connect(self.url, connect_timeout=15, prepare_threshold=None, row_factory=dict_row) as c:
            yield _Placeholders(c)


class _Placeholders:
    """Lets PostgreSQL run the store's SQL, which uses SQLite's ? placeholders."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, args=()):
        return self.connection.execute(sql.replace("?", "%s"), args)


def open_store() -> Store:
    url = os.environ.get("DATABASE_URL")
    return PostgresStore(url) if url else Store()
