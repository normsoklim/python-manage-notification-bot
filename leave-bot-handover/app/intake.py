"""Intake: a leave request from the attendance system enters here. It is validated and stored, then the
manager is alerted on Telegram.

shortcut: nothing calls receive() yet. How the attendance system hands a request over (a webhook, polling its
API, or its own bot calling this code) is question Q1 in HANDOVER.md. Wire that up to call receive().
"""
import asyncio
import logging
import sqlite3
from datetime import date, datetime
from typing import TypedDict
from zoneinfo import ZoneInfo

from app import db, telegram_bot, validation

log = logging.getLogger(__name__)
SITE_TZ = ZoneInfo("Asia/Phnom_Penh")  # shortcut: the company's time zone, used for "today" in the date checks


class IncomingRequest(TypedDict):
    source_id: str          # the request's id in the attendance system -> leave_requests.source_item_id
    email: str              # the employee's work email, matched against leave_employees.email
    leave_type: str         # e.g. "Annual"; must be a key of LEAVE_TYPE_MAP
    start_date: str | None  # YYYY-MM-DD
    end_date: str | None    # YYYY-MM-DD
    reason: str


async def receive(settings: dict, item: IncomingRequest, today: date | None = None) -> bool:
    """Store one request. Returns True if it was new. Never raises after the row is committed: if the Telegram
    alert fails, resend_unsent_alerts delivers it later."""
    today = today or datetime.now(SITE_TZ).date()
    item = {**item, "email": (item.get("email") or "").strip().lower()}
    conn = db.connect(settings["DATABASE_URL"])
    try:
        if conn.execute("SELECT 1 FROM leave_requests WHERE source_item_id = ?", (item["source_id"],)).fetchone():
            return False  # the same request handed over twice
        emp = validation.find_employee(conn, item["email"])
        error = validation.validate(conn, item, emp, today)
        try:
            cur = conn.execute(
                "INSERT INTO leave_requests (source_item_id, requester_email, employee_id, manager_id, leave_type, "
                "start_date, end_date, reason, status, validation_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item["source_id"], item["email"], emp["employee_id"] if emp else None,
                 emp["manager_id"] if emp else None, item["leave_type"], item["start_date"], item["end_date"],
                 item["reason"], "invalid" if error else "pending", error))
        except sqlite3.IntegrityError:
            conn.rollback()
            return False
        rid = cur.lastrowid
        db.audit(conn, rid, "attendance", "received", {"source_id": item["source_id"], "valid": error is None})
        conn.commit()
    finally:
        conn.close()
    try:
        if error:  # the employee is not told by the bot, so the dev alert is the only trace
            await telegram_bot.alert_dev(
                settings, f"Request {item['source_id']} from {item['email'] or '(no email)'} marked invalid: {error}")
        else:
            await telegram_bot.send_request_alert(settings, rid)
    except Exception:
        log.exception("alert for request %s failed; it is resent later", rid)
    return True


async def resend_unsent_alerts(settings: dict) -> None:
    """Pending requests whose manager alert never went out (Telegram failure), for registered managers only."""
    conn = db.connect(settings["DATABASE_URL"])
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT lr.id FROM leave_requests lr JOIN leave_employees m ON m.employee_id = lr.manager_id "
            "WHERE lr.status = 'pending' AND lr.telegram_msg_id IS NULL AND m.telegram_user_id IS NOT NULL "
            "AND lr.created_at < datetime('now', '-1 minute')")]
    finally:
        conn.close()
    for rid in ids:
        try:
            await telegram_bot.send_request_alert(settings, rid)
        except Exception:
            log.exception("resending alert for request %s failed", rid)


async def run_resend(settings: dict) -> None:
    while True:
        try:
            await resend_unsent_alerts(settings)
        except Exception:
            log.exception("resend pass failed")
        await asyncio.sleep(int(settings["RESEND_INTERVAL_SECONDS"]))
