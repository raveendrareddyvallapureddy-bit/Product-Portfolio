"""SQLite storage. One file on the service's disk; WAL so reads don't wait for writes."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'Instruction',
  regulator TEXT NOT NULL DEFAULT 'RBI',
  rbi_ref TEXT,
  dept_ref TEXT,
  issued_on TEXT,
  effective_from TEXT,
  source_url TEXT,
  source_kind TEXT NOT NULL,
  content_sha TEXT NOT NULL UNIQUE,
  text TEXT NOT NULL,
  note TEXT,
  added_by INTEGER,
  added_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','hidden'))
);
CREATE TABLE IF NOT EXISTS paragraphs(
  id INTEGER PRIMARY KEY,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  label TEXT,
  heading TEXT,
  start INTEGER NOT NULL,
  end INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS paragraphs_doc ON paragraphs(document_id, seq);
CREATE VIRTUAL TABLE IF NOT EXISTS para_fts USING fts5(body, title, tokenize='porter unicode61');

CREATE TABLE IF NOT EXISTS links(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('repeals','amends','effective_from','provision_from')),
  from_doc INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  to_doc INTEGER REFERENCES documents(id) ON DELETE SET NULL,
  to_ref TEXT,
  para_label TEXT,
  on_date TEXT,
  evidence_start INTEGER,
  evidence_end INTEGER,
  confidence REAL,
  source TEXT NOT NULL CHECK(source IN ('rule','model','analyst')),
  status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected')),
  note TEXT,
  created_at TEXT NOT NULL,
  reviewed_by INTEGER,
  reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS links_to ON links(to_doc, kind, status);
CREATE INDEX IF NOT EXISTS links_from ON links(from_doc, kind, status);

CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  org TEXT,
  role TEXT NOT NULL CHECK(role IN ('viewer','analyst','admin')),
  pw_hash TEXT,
  status TEXT NOT NULL DEFAULT 'invited' CHECK(status IN ('invited','active','disabled')),
  session_version INTEGER NOT NULL DEFAULT 1,
  daily_limit INTEGER,
  created_at TEXT NOT NULL,
  last_login TEXT
);
CREATE TABLE IF NOT EXISTS access_requests(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT NOT NULL,
  org TEXT,
  role_title TEXT,
  reason TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','declined')),
  created_at TEXT NOT NULL,
  decided_by INTEGER,
  decided_at TEXT
);
CREATE TABLE IF NOT EXISTS invites(
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at TEXT NOT NULL,
  used_at TEXT
);
CREATE TABLE IF NOT EXISTS usage(
  user_id INTEGER NOT NULL,
  day TEXT NOT NULL,
  asks INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(user_id, day)
);
CREATE TABLE IF NOT EXISTS asks(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL,
  at TEXT NOT NULL,
  on_date TEXT NOT NULL,
  question TEXT NOT NULL,
  outcome TEXT NOT NULL,
  sentences INTEGER NOT NULL DEFAULT 0,
  dropped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  user_id INTEGER,
  action TEXT NOT NULL,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS ingest_runs(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  user_id INTEGER,
  source TEXT NOT NULL,
  outcome TEXT NOT NULL,
  message TEXT,
  document_id INTEGER
);
-- ---------- compliance modules ----------
CREATE TABLE IF NOT EXISTS profile(
  id INTEGER PRIMARY KEY CHECK(id = 1),
  entity TEXT NOT NULL DEFAULT 'NBFC',
  products TEXT NOT NULL DEFAULT '',
  watch TEXT NOT NULL DEFAULT '',
  updated_at TEXT,
  updated_by INTEGER
);
CREATE TABLE IF NOT EXISTS feed_items(
  id INTEGER PRIMARY KEY,
  feed TEXT NOT NULL,
  link TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  published TEXT,
  summary TEXT,
  severity TEXT NOT NULL CHECK(severity IN ('critical','high','medium','low')),
  why TEXT,
  relevant INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','added','dismissed')),
  document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
  leader_summary TEXT,
  fetched_at TEXT NOT NULL,
  acted_by INTEGER,
  acted_at TEXT
);
CREATE INDEX IF NOT EXISTS feed_items_pub ON feed_items(published DESC);
CREATE TABLE IF NOT EXISTS feed_runs(
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  feed TEXT NOT NULL,
  outcome TEXT NOT NULL,
  message TEXT,
  new_items INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS obligations(
  id INTEGER PRIMARY KEY,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  paragraph_id INTEGER REFERENCES paragraphs(id) ON DELETE SET NULL,
  label TEXT,
  text TEXT NOT NULL,
  kind TEXT NOT NULL,
  applies TEXT NOT NULL DEFAULT 'yes' CHECK(applies IN ('yes','no','unsure')),
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','in_progress','compliant','not_applicable')),
  owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  due_on TEXT,
  evidence TEXT,
  note TEXT,
  recheck TEXT,
  reviewed_at TEXT,
  reviewed_by INTEGER,
  created_at TEXT NOT NULL,
  UNIQUE(document_id, paragraph_id)
);
CREATE INDEX IF NOT EXISTS obligations_doc ON obligations(document_id, status);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('briefing','gap','obligation','manual')),
  source_id INTEGER,
  owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  due_on TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','done')),
  note TEXT,
  created_by INTEGER,
  created_at TEXT NOT NULL,
  done_at TEXT
);
CREATE TABLE IF NOT EXISTS gap_runs(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  doc_ids TEXT NOT NULL,
  policy_text TEXT NOT NULL,
  counts TEXT,
  checked_by_model INTEGER NOT NULL DEFAULT 0,
  created_by INTEGER,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gap_items(
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES gap_runs(id) ON DELETE CASCADE,
  obligation_id INTEGER REFERENCES obligations(id) ON DELETE SET NULL,
  document_id INTEGER,
  label TEXT,
  doc_title TEXT,
  obligation TEXT NOT NULL,
  match TEXT NOT NULL CHECK(match IN ('strong','weak','none')),
  score REAL,
  policy_start INTEGER,
  policy_end INTEGER,
  verdict TEXT,
  verdict_quote TEXT
);
CREATE TABLE IF NOT EXISTS chat(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL,
  at TEXT NOT NULL,
  mode TEXT NOT NULL,
  on_date TEXT NOT NULL,
  question TEXT NOT NULL,
  result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  doc_ids TEXT NOT NULL,
  body TEXT NOT NULL,
  created_by INTEGER,
  created_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=15, check_same_thread=False, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def init(path: Path) -> None:
    con = connect(path)
    con.executescript(SCHEMA)
    # Older databases: the audit log gains a hash chain (see auditlog.py).
    cols = {r["name"] for r in con.execute("PRAGMA table_info(audit)")}
    for col in ("prev_hash", "hash"):
        if col not in cols:
            con.execute(f"ALTER TABLE audit ADD COLUMN {col} TEXT")
    con.close()


def audit(con: sqlite3.Connection, user_id: int | None, action: str, detail: str = "") -> None:
    con.execute("INSERT INTO audit(at, user_id, action, detail) VALUES (?,?,?,?)", (now(), user_id, action, detail[:2000]))
