import json
import sqlite3

from app.models import SCHEMA


def connect(database_url: str) -> sqlite3.Connection:
    # shortcut: sqlite only; swap for a Postgres driver when hosting for real.
    path = database_url.removeprefix("sqlite:///")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def audit(conn: sqlite3.Connection, request_id: int | None, actor: str, action: str, detail=None) -> None:
    """Append to leave_audit_log. Caller commits."""
    conn.execute(
        "INSERT INTO leave_audit_log (request_id, actor, action, detail) VALUES (?, ?, ?, ?)",
        (request_id, actor, action, json.dumps(detail) if detail is not None else None))
