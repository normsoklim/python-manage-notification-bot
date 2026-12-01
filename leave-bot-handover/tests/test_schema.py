"""Schema, seed and config checks. Run: python -m pytest tests/test_schema.py"""
import tempfile

import pytest

from app import config, db
from seed.seed_data import seed

EXPECTED = {
    "leave_employees": {"employee_id", "email", "full_name", "manager_id", "telegram_user_id"},
    "leave_requests": {"id", "source_item_id", "requester_email", "employee_id", "manager_id",
                       "leave_type", "start_date", "end_date", "reason", "status", "validation_error", "decided_at",
                       "telegram_chat_id", "telegram_msg_id", "created_at"},
    "leave_outbox": {"id", "request_id", "kind", "payload", "depends_on", "attempts", "next_try_at", "done_at",
                     "last_error"},
    "leave_audit_log": {"id", "request_id", "actor", "action", "detail", "at"},
}


def _conn():
    conn = db.connect(f"sqlite:///{tempfile.mkdtemp()}/t.db")
    db.init_db(conn)
    return conn


def test_schema_matches_expected_tables():
    conn = _conn()
    for table, columns in EXPECTED.items():
        assert {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")} == columns, table


def test_seed_four_people_lowercase_emails_one_manager():
    conn = _conn()
    seed(conn)
    seed(conn)  # idempotent
    rows = conn.execute("SELECT * FROM leave_employees").fetchall()
    assert len(rows) == 4
    assert all(r["email"] == r["email"].lower() for r in rows)
    assert len([r for r in rows if r["manager_id"] is None]) == 1


FULL_ENV = {
    "TELEGRAM_BOT_TOKEN": "t", "DEV_TELEGRAM_CHAT_ID": "1", "ATTENDANCE_BASE_URL": "http://a",
    "ATTENDANCE_API_TOKEN": "x",
    "DATABASE_URL": "sqlite:///./x.db",
}


def test_config_requires_attendance_token_and_defaults_port_and_interval(monkeypatch):
    monkeypatch.setattr(config, "load_env", lambda: dict(FULL_ENV))
    s = config.load_settings()
    assert s["BOT_PORT"] == "8010" and s["RESEND_INTERVAL_SECONDS"] == "60"
    without = {k: v for k, v in FULL_ENV.items() if k != "ATTENDANCE_API_TOKEN"}
    monkeypatch.setattr(config, "load_env", lambda: dict(without))
    with pytest.raises(SystemExit):
        config.load_settings()
