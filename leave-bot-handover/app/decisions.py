"""Decision helpers: attendance outbox insert, manager check and atomic decide."""
import json
from datetime import datetime, timezone

from app import db
from seed.seed_data import LEAVE_TYPE_MAP


def enqueue_attendance(conn, req) -> bool:
    """Queue an attendance_create job for an approved request. Caller commits.
    Returns False (and queues nothing) if the leave type has no attendance code."""
    leave_type = LEAVE_TYPE_MAP.get(req["leave_type"])
    if leave_type is None:
        db.audit(conn, req["id"], "bot", "unmapped_leave_type", {"leave_type": req["leave_type"]})
        return False
    payload = {"employee_id": req["employee_id"], "leave_type": leave_type,
               "start_date": req["start_date"], "end_date": req["end_date"], "note": req["reason"] or ""}
    conn.execute("INSERT INTO leave_outbox (request_id, kind, payload) VALUES (?, 'attendance_create', ?)",
                 (req["id"], json.dumps(payload)))
    return True


def load_request(conn, request_id: int):
    """Request row plus employee name and the manager's Telegram user ID (None if unregistered)."""
    return conn.execute(
        "SELECT lr.*, e.full_name, m.telegram_user_id AS manager_tg FROM leave_requests lr "
        "LEFT JOIN leave_employees e ON e.employee_id = lr.employee_id "
        "LEFT JOIN leave_employees m ON m.employee_id = lr.manager_id WHERE lr.id = ?", (request_id,)).fetchone()


def decide(conn, request_id: int, telegram_user_id: int, approve: bool) -> str:
    """Manager tapped Approve/Reject. Returns 'ok', 'ok_unmapped' (approved but no attendance leave type),
    'already_decided', 'not_authorized' or 'not_found'. Status change and outbox rows share one transaction."""
    req = load_request(conn, request_id)
    if req is None:
        return "not_found"
    if req["manager_tg"] is None or req["manager_tg"] != telegram_user_id:
        db.audit(conn, request_id, f"telegram:{telegram_user_id}", "unauthorized_tap", {"approve": approve})
        conn.commit()
        return "not_authorized"
    status = "approved" if approve else "rejected"
    cur = conn.execute(
        "UPDATE leave_requests SET status = ?, decided_at = ? "
        "WHERE id = ? AND status = 'pending'", (status, datetime.now(timezone.utc).isoformat(), request_id))
    if cur.rowcount == 0:
        return "already_decided"
    db.audit(conn, request_id, f"telegram:{telegram_user_id}", "decided", {"status": status})
    queued = enqueue_attendance(conn, req) if approve else True
    conn.commit()
    return "ok" if queued else "ok_unmapped"
