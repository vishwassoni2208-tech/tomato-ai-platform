import json
import os
import sqlite3
import time
import uuid
import queue
import threading
from contextlib import contextmanager

from .config import DB_PATH


def connect():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


@contextmanager
def transaction():
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db():
    conn = connect()
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS teams (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, rpm INTEGER NOT NULL DEFAULT 60,
        budget_inr REAL NOT NULL DEFAULT 1000, token_budget INTEGER NOT NULL DEFAULT 1000000,
        blocked_topics TEXT NOT NULL DEFAULT '[]', policy TEXT NOT NULL DEFAULT 'cheapest',
        spend_inr REAL NOT NULL DEFAULT 0, tokens INTEGER NOT NULL DEFAULT 0,
        reserved_inr REAL NOT NULL DEFAULT 0, reserved_tokens INTEGER NOT NULL DEFAULT 0, usage_period TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
      );
      CREATE TABLE IF NOT EXISTS api_keys (
        key_hash TEXT PRIMARY KEY, team_id TEXT NOT NULL, label TEXT NOT NULL,
        created_at REAL NOT NULL, FOREIGN KEY(team_id) REFERENCES teams(id)
      );
      CREATE TABLE IF NOT EXISTS requests (
        key_hash TEXT NOT NULL, created_at REAL NOT NULL
      );
      CREATE INDEX IF NOT EXISTS request_window ON requests(key_hash, created_at);
      CREATE TABLE IF NOT EXISTS traces (
        id TEXT PRIMARY KEY, team_id TEXT NOT NULL, created_at REAL NOT NULL,
        route TEXT, provider TEXT, model TEXT, input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0, cost_inr REAL DEFAULT 0, latency_ms REAL DEFAULT 0,
        cache_hit INTEGER DEFAULT 0, fallback INTEGER DEFAULT 0,
        status TEXT NOT NULL, error TEXT
      );
      CREATE INDEX IF NOT EXISTS traces_team_time ON traces(team_id, created_at);
      CREATE TABLE IF NOT EXISTS cache (
        id TEXT PRIMARY KEY, team_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
        vector TEXT NOT NULL, query TEXT NOT NULL DEFAULT '', response TEXT NOT NULL, model TEXT NOT NULL,
        expires_at REAL NOT NULL, created_at REAL NOT NULL
      );
      CREATE INDEX IF NOT EXISTS cache_team_expiry ON cache(team_id, expires_at);
      CREATE TABLE IF NOT EXISTS queue (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
        created_at REAL NOT NULL, claimed_at REAL, attempts INTEGER NOT NULL DEFAULT 0
      );
      CREATE TABLE IF NOT EXISTS prompts (
        name TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
        PRIMARY KEY(name, version)
      );
      CREATE TABLE IF NOT EXISTS datasets (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, cases TEXT NOT NULL, created_at REAL NOT NULL
      );
      CREATE TABLE IF NOT EXISTS eval_runs (
        id TEXT PRIMARY KEY, status TEXT NOT NULL, result TEXT NOT NULL,
        created_at REAL NOT NULL, completed_at REAL
      );
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(teams)").fetchall()}
    if "usage_period" not in columns:
        conn.execute("ALTER TABLE teams ADD COLUMN usage_period TEXT NOT NULL DEFAULT ''")
    if "reserved_inr" not in columns:
        conn.execute("ALTER TABLE teams ADD COLUMN reserved_inr REAL NOT NULL DEFAULT 0")
    if "reserved_tokens" not in columns:
        conn.execute("ALTER TABLE teams ADD COLUMN reserved_tokens INTEGER NOT NULL DEFAULT 0")
    cache_columns = {row[1] for row in conn.execute("PRAGMA table_info(cache)").fetchall()}
    if "query" not in cache_columns:
        conn.execute("ALTER TABLE cache ADD COLUMN query TEXT NOT NULL DEFAULT ''")
    conn.execute("INSERT OR IGNORE INTO prompts(name,version,body,active,created_at) VALUES(?,?,?,?,?)",
                 ("refund-resolution", 1, "You are Tomato support. Resolve refund questions using order details. Be concise and never invent order facts.", 1, time.time()))
    conn.execute("INSERT OR IGNORE INTO prompts(name,version,body,active,created_at) VALUES(?,?,?,?,?)",
                 ("refund-resolution", 2, "You are Tomato support. Use the order details and stated refund policy. Explain the next step clearly, and never invent order facts.", 0, time.time()))
    conn.close()


_queue = queue.SimpleQueue()
_queue_writer_started = False
_queue_start_lock = threading.Lock()


def _queue_writer():
    while True:
        kind, payload = _queue.get()
        try:
            with transaction() as conn:
                conn.execute("INSERT INTO queue(id,kind,payload,created_at) VALUES(?,?,?,?)",
                             (str(uuid.uuid4()), kind, json.dumps(payload), time.time()))
        except Exception as exc:
            print("async queue write failed:", type(exc).__name__)


def enqueue(kind, payload):
    global _queue_writer_started
    with _queue_start_lock:
        if not _queue_writer_started:
            threading.Thread(target=_queue_writer, name="tomato-queue-writer", daemon=True).start()
            _queue_writer_started = True
    _queue.put((kind, payload))


def create_team(name, rpm=60, budget_inr=1000, blocked_topics=None, policy="cheapest", token_budget=1000000):
    import hashlib
    import secrets
    team_id = str(uuid.uuid4())
    raw_key = "tomato_" + secrets.token_urlsafe(30)
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    with transaction() as conn:
        conn.execute("INSERT INTO teams(id,name,rpm,budget_inr,token_budget,blocked_topics,policy,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (team_id, name, max(1, int(rpm)), max(0, float(budget_inr)), max(0, int(token_budget)),
                      json.dumps(blocked_topics or []), policy if policy in {"cheapest", "fastest", "best-quality"} else "cheapest", time.time()))
        conn.execute("INSERT INTO api_keys(key_hash,team_id,label,created_at) VALUES(?,?,?,?)",
                     (key_hash, team_id, "default", time.time()))
    return team_id, raw_key


def get_team_by_key(raw_key):
    import hashlib
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    conn = connect()
    row = conn.execute("SELECT t.*, a.key_hash FROM api_keys a JOIN teams t ON t.id=a.team_id WHERE a.key_hash=?", (key_hash,)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_teams():
    conn = connect()
    rows = conn.execute("SELECT id,name,rpm,budget_inr,token_budget,blocked_topics,policy,spend_inr,tokens,created_at FROM teams ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]
