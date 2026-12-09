"""The fleet's memory: one SQLite file, data/fleet.db.

clients    everyone who has written in, with their stage in the tracker
messages   every message in and out, per client and channel
cards      drafts waiting for a human (the approval cards posted to Telegram)
invoices   the invoice book
rules      lessons the owner has told the fleet to keep
prospects  brands the prospector found or was handed
kv         small bits of state (poll offsets, due replies, switches)

Rows come back as plain dicts; JSON columns (payload, items, meta, value) are decoded.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT DEFAULT '', company TEXT DEFAULT '', handle TEXT DEFAULT '',
  email TEXT DEFAULT '', ig_id TEXT DEFAULT '', stage TEXT DEFAULT 'enquiry',
  notes TEXT DEFAULT '', billing_name TEXT DEFAULT '', billing_address TEXT DEFAULT '',
  owner_active INTEGER DEFAULT 0, bot_replies INTEGER DEFAULT 0,
  created REAL, updated REAL);
CREATE INDEX IF NOT EXISTS clients_ig ON clients(ig_id);
CREATE INDEX IF NOT EXISTS clients_email ON clients(email);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, client_id INTEGER, channel TEXT,
  direction TEXT, text TEXT, meta TEXT DEFAULT '{}', ts REAL);
CREATE INDEX IF NOT EXISTS messages_client ON messages(client_id, ts);
CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, client_id INTEGER, channel TEXT,
  title TEXT, body TEXT, payload TEXT DEFAULT '{}', warnings TEXT DEFAULT '[]',
  status TEXT DEFAULT 'open', tg_message_id INTEGER, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS invoices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT UNIQUE, client_id INTEGER,
  items TEXT, subtotal REAL, tax REAL, total REAL, kind TEXT DEFAULT 'invoice',
  status TEXT DEFAULT 'draft', issued TEXT, due TEXT, path TEXT DEFAULT '', notes TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, source TEXT DEFAULT '', created REAL);
CREATE TABLE IF NOT EXISTS prospects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT DEFAULT '', handle TEXT DEFAULT '',
  website TEXT DEFAULT '', sector TEXT DEFAULT '', source TEXT DEFAULT '', note TEXT DEFAULT '',
  status TEXT DEFAULT 'queued', draft TEXT DEFAULT '{}', card_id INTEGER, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""
_JSON_COLUMNS = ("payload", "warnings", "items", "meta", "draft")
_local = threading.local()
_write = threading.RLock()
_ready: set = set()


def db() -> sqlite3.Connection:
    """One connection per thread and per data folder."""
    path = str(config.data("fleet.db"))
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", "") != path:
        if conn is not None:                      # the data folder changed (tests, the demo)
            conn.close()
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        with _write:                              # set up each database once per process, never concurrently
            if path not in _ready:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(_SCHEMA)
                _ready.add(path)
        _local.conn, _local.path = conn, path
    return conn


def _row(row) -> dict:
    if row is None:
        return {}
    out = dict(row)
    for key in _JSON_COLUMNS:
        if key in out and isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key] or "null")
            except ValueError:
                pass
    return out


def _all(sql: str, args=()) -> list:
    return [_row(r) for r in db().execute(sql, args).fetchall()]


def _one(sql: str, args=()) -> dict:
    return _row(db().execute(sql, args).fetchone())


def _run(sql: str, args=()) -> int:
    with _write:
        cur = db().execute(sql, args)
        db().commit()
        return cur.lastrowid


def _update(table: str, row_id: int, fields: dict, stamp: bool = True) -> None:
    if not fields:
        return
    fields = {k: (json.dumps(v, ensure_ascii=False) if k in _JSON_COLUMNS else v) for k, v in fields.items()}
    if stamp:
        fields["updated"] = time.time()
    sets = ", ".join(f"{k} = ?" for k in fields)
    _run(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))


# ------------------------------------------------------------------ clients

def client_upsert(*, ig_id: str = "", email: str = "", handle: str = "", name: str = "",
                  company: str = "") -> dict:
    """Find the client by Instagram id or email, else create them. New details are filled in."""
    email, handle = email.strip().lower(), handle.strip().lstrip("@")
    found = {}
    if ig_id:
        found = _one("SELECT * FROM clients WHERE ig_id = ?", (ig_id,))
    if not found and email:
        found = _one("SELECT * FROM clients WHERE email = ?", (email,))
    if not found and handle:
        found = _one("SELECT * FROM clients WHERE handle = ? COLLATE NOCASE", (handle,))
    now = time.time()
    if not found:
        new_id = _run("INSERT INTO clients (name, company, handle, email, ig_id, created, updated) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?)", (name, company, handle, email, ig_id, now, now))
        return client(new_id)
    fill = {k: v for k, v in (("ig_id", ig_id), ("email", email), ("handle", handle),
                              ("name", name), ("company", company)) if v and not found.get(k)}
    if fill:
        _update("clients", found["id"], fill)
    return client(found["id"])


def client(client_id) -> dict:
    return _one("SELECT * FROM clients WHERE id = ?", (client_id,))


def client_find(text: str) -> dict:
    """A client by id, @handle, email, or part of their name or company."""
    text = str(text or "").strip()
    if not text:
        return {}
    if text.isdigit():
        return client(int(text))
    needle = text.lstrip("@")
    for sql in ("SELECT * FROM clients WHERE handle = ? COLLATE NOCASE",
                "SELECT * FROM clients WHERE email = ? COLLATE NOCASE"):
        found = _one(sql, (needle,))
        if found:
            return found
    like = f"%{needle}%"
    return _one("SELECT * FROM clients WHERE name LIKE ? OR company LIKE ? OR handle LIKE ? "
                "ORDER BY updated DESC", (like, like, like))


def clients(stage: str = "") -> list:
    if stage:
        return _all("SELECT * FROM clients WHERE stage = ? ORDER BY updated DESC", (stage,))
    return _all("SELECT * FROM clients ORDER BY updated DESC")


def client_update(client_id: int, **fields) -> dict:
    _update("clients", client_id, fields)
    return client(client_id)


def client_label(c: dict) -> str:
    """How a client is named on a card: name, then @handle, then email."""
    return c.get("name") or (f"@{c['handle']}" if c.get("handle") else "") or c.get("email") or f"client {c.get('id')}"


# ------------------------------------------------------------------ messages

def message_add(client_id: int, channel: str, direction: str, text: str, meta: dict = None) -> int:
    """direction: "in" (from the client), "out" (the fleet's), "owner" (typed by a human)."""
    return _run("INSERT INTO messages (client_id, channel, direction, text, meta, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (client_id, channel, direction, text, json.dumps(meta or {}, ensure_ascii=False), time.time()))


def messages(client_id: int, channel: str = "", limit: int = 40) -> list:
    """The latest messages with a client, oldest first."""
    if channel:
        rows = _all("SELECT * FROM messages WHERE client_id = ? AND channel = ? ORDER BY id DESC LIMIT ?",
                    (client_id, channel, limit))
    else:
        rows = _all("SELECT * FROM messages WHERE client_id = ? ORDER BY id DESC LIMIT ?", (client_id, limit))
    return rows[::-1]


def transcript(client_id: int, channel: str = "", limit: int = 40) -> str:
    """The conversation as text for a prompt: one line per message, who said it first."""
    who = {"in": "CLIENT", "out": "US", "owner": "US"}
    return "\n".join(f"{who.get(m['direction'], m['direction'])} ({m['channel']}): {m['text']}"
                     for m in messages(client_id, channel, limit))


# ------------------------------------------------------------------ cards

def card_add(kind: str, client_id, channel: str, title: str, body: str, payload: dict = None) -> dict:
    now = time.time()
    card_id = _run("INSERT INTO cards (kind, client_id, channel, title, body, payload, created, updated) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (kind, client_id, channel, title, body, json.dumps(payload or {}, ensure_ascii=False), now, now))
    return card(card_id)


def card(card_id) -> dict:
    return _one("SELECT * FROM cards WHERE id = ?", (card_id,))


def card_by_message(tg_message_id) -> dict:
    return _one("SELECT * FROM cards WHERE tg_message_id = ? ORDER BY id DESC", (tg_message_id,))


def cards(status: str = "open", client_id=None) -> list:
    if client_id:
        return _all("SELECT * FROM cards WHERE status = ? AND client_id = ? ORDER BY id", (status, client_id))
    return _all("SELECT * FROM cards WHERE status = ? ORDER BY id", (status,))


def card_update(card_id: int, **fields) -> dict:
    _update("cards", card_id, fields)
    return card(card_id)


# ------------------------------------------------------------------ invoices

def invoice_add(number: str, client_id: int, items: list, subtotal: float, tax: float, total: float,
                *, kind: str, issued: str, due: str, path: str, notes: str) -> dict:
    row_id = _run("INSERT INTO invoices (number, client_id, items, subtotal, tax, total, kind, issued, due, path, notes) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (number, client_id, json.dumps(items, ensure_ascii=False), subtotal, tax, total, kind,
                   issued, due, path, notes))
    return _one("SELECT * FROM invoices WHERE id = ?", (row_id,))


def invoice(number: str) -> dict:
    return _one("SELECT * FROM invoices WHERE number = ? COLLATE NOCASE", (str(number).strip(),))


def invoices(client_id=None) -> list:
    if client_id:
        return _all("SELECT * FROM invoices WHERE client_id = ? ORDER BY id", (client_id,))
    return _all("SELECT * FROM invoices ORDER BY id")


def invoice_update(invoice_id: int, **fields) -> None:
    _update("invoices", invoice_id, fields, stamp=False)


def invoice_count() -> int:
    return db().execute("SELECT COUNT(*) FROM invoices").fetchone()[0]


# ------------------------------------------------------------------ rules

def rule_add(text: str, source: str = "") -> int:
    return _run("INSERT INTO rules (text, source, created) VALUES (?, ?, ?)", (text.strip(), source, time.time()))


def rules() -> list:
    return _all("SELECT * FROM rules ORDER BY id")


def rules_text() -> str:
    """The kept lessons as a block for prompts ('' when there are none)."""
    kept = rules()
    if not kept:
        return ""
    return "<rules_from_the_owner>\n" + "\n".join(f"- {r['text']}" for r in kept) + "\n</rules_from_the_owner>"


# ------------------------------------------------------------------ prospects

def prospect_add(*, name: str = "", handle: str = "", website: str = "", sector: str = "",
                 source: str = "", note: str = "", status: str = "queued") -> dict:
    now = time.time()
    row_id = _run("INSERT INTO prospects (name, handle, website, sector, source, note, status, created, updated) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (name, handle.lstrip("@").lower(), website, sector, source, note, status, now, now))
    return prospect(row_id)


def prospect(prospect_id) -> dict:
    return _one("SELECT * FROM prospects WHERE id = ?", (prospect_id,))


def prospects(status: str = "") -> list:
    if status:
        return _all("SELECT * FROM prospects WHERE status = ? ORDER BY id", (status,))
    return _all("SELECT * FROM prospects ORDER BY id")


def prospect_update(prospect_id: int, **fields) -> dict:
    _update("prospects", prospect_id, fields)
    return prospect(prospect_id)


# ------------------------------------------------------------------ key/value

def kv_get(key: str, default=None):
    row = db().execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except ValueError:
        return default


def kv_set(key: str, value) -> None:
    _run("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
         (key, json.dumps(value, ensure_ascii=False)))
