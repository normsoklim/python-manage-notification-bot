"""Validation of a list row before the manager is asked."""
import sqlite3
from datetime import date, timedelta

from seed.seed_data import LEAVE_TYPE_MAP

PAST_DAYS, AHEAD_DAYS = 30, 365  # adjust after asking HR (HANDOVER.md H1)
MSG_UNKNOWN_EMAIL = "We could not match your email to an employee record. HR has been notified."
MSG_NO_MANAGER = "No manager is assigned to you. HR has been notified."
MSG_BAD_TYPE = "Unknown leave type. Choose Annual, Sick, Personal or Unpaid."
MSG_MISSING_DATES = "Start date and end date are required."
MSG_END_BEFORE_START = "The end date is before the start date."
MSG_TOO_OLD = "The start date is more than 30 days in the past."
MSG_TOO_FAR = "The start date is more than 365 days ahead."
MSG_OVERLAP = "You already have leave on these dates"


def find_employee(conn, email: str) -> sqlite3.Row | None:
    """`email` is already normalized (stripped, lowercase) by intake.receive."""
    return conn.execute("SELECT * FROM leave_employees WHERE email = ?", (email,)).fetchone()


def validate(conn, item: dict, emp: sqlite3.Row | None, today: date) -> str | None:
    """First failing message in a fixed order, or None."""
    if emp is None:
        return MSG_UNKNOWN_EMAIL
    if emp["manager_id"] is None:
        return MSG_NO_MANAGER
    if item["leave_type"] not in LEAVE_TYPE_MAP:
        return MSG_BAD_TYPE
    if not item["start_date"] or not item["end_date"]:  # to_date returns None for blank or unparseable values
        return MSG_MISSING_DATES
    start, end = date.fromisoformat(item["start_date"]), date.fromisoformat(item["end_date"])
    if end < start:
        return MSG_END_BEFORE_START
    if start < today - timedelta(days=PAST_DAYS):
        return MSG_TOO_OLD
    if start > today + timedelta(days=AHEAD_DAYS):
        return MSG_TOO_FAR
    if conn.execute("SELECT 1 FROM leave_requests WHERE employee_id = ? AND status IN ('pending', 'approved') "
                    "AND start_date <= ? AND end_date >= ?", (emp["employee_id"], item["end_date"], item["start_date"])).fetchone():
        return MSG_OVERLAP
    return None
