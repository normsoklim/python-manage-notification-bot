"""Table definitions (plain DDL). Kept Postgres-friendly: JSON stored as TEXT, ISO timestamps as TEXT.
shortcut: SQLite AUTOINCREMENT syntax; change to SERIAL/IDENTITY when moving to Postgres."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS leave_employees (
  employee_id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,              -- stored lowercase
  full_name TEXT NOT NULL,
  manager_id TEXT REFERENCES leave_employees(employee_id),
  telegram_user_id INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS leave_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_item_id TEXT NOT NULL UNIQUE,     -- the request's id in the attendance system
  requester_email TEXT NOT NULL,
  employee_id TEXT REFERENCES leave_employees(employee_id),
  manager_id TEXT REFERENCES leave_employees(employee_id),
  leave_type TEXT,
  start_date TEXT, end_date TEXT,          -- YYYY-MM-DD
  reason TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','invalid','failed')),
  validation_error TEXT,
  decided_at TEXT,
  telegram_chat_id INTEGER, telegram_msg_id INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS leave_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id INTEGER NOT NULL REFERENCES leave_requests(id),
  kind TEXT NOT NULL CHECK (kind IN ('attendance_create','list_status_update')),
  payload TEXT,
  depends_on INTEGER REFERENCES leave_outbox(id),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  done_at TEXT, last_error TEXT
);
CREATE TABLE IF NOT EXISTS leave_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id INTEGER, actor TEXT, action TEXT NOT NULL, detail TEXT,
  at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Corrections and permission requests pulled from the attendance API (app/external.py).
-- One row per source item; the rendered Telegram alert is cached so it can be resent/edited verbatim.
CREATE TABLE IF NOT EXISTS external_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('correction','permission')),
  source_id TEXT NOT NULL,                 -- the request's id in the attendance system (UUID)
  staff_id TEXT,
  alert_text TEXT NOT NULL,                -- the exact text sent to Telegram
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','failed')),
  telegram_chat_id INTEGER, telegram_msg_id INTEGER,
  last_error TEXT,
  decided_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (kind, source_id)
);
"""

