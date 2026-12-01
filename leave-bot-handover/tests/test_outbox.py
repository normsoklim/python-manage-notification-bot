"""Outbox worker checks against the in-process fake attendance.
Run: python -m tests.test_outbox (also pytest-compatible)."""
import asyncio
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient

from app import attendance_client, db, decisions, outbox, telegram_bot
from tests import fake_attendance
from seed.seed_data import seed

REAL_COMPLETED, REAL_FAILED = telegram_bot.notify_completed, telegram_bot.notify_failed
MGR = 111
KEY = "leave-bot-1"


def setup(approve=True, decide=True):
    s = {"DATABASE_URL": f"sqlite:///{tempfile.mkdtemp()}/t.db", "ATTENDANCE_BASE_URL": "http://att", "ATTENDANCE_API_TOKEN": "test-attendance-token",
         "DEV_TELEGRAM_CHAT_ID": "999"}
    fake_attendance.RECORDS.clear()
    fake_attendance.app.state.fail_next = 0
    fake_attendance.app.state.reject_next = None
    att = TestClient(fake_attendance.app)
    conn = db.connect(s["DATABASE_URL"])
    db.init_db(conn)
    seed(conn)
    conn.execute("UPDATE leave_employees SET telegram_user_id = ? WHERE employee_id = 'E001'", (MGR,))
    conn.execute(
        "INSERT INTO leave_requests (source_item_id, requester_email, employee_id, manager_id, leave_type,"
        " start_date, end_date, reason, status) VALUES ('1', 'sok.dara@test.local', 'E101', 'E001', 'Annual',"
        "'2026-12-01', '2026-12-03', 'family event', 'pending')")
    conn.commit()
    if decide:
        assert decisions.decide(conn, 1, MGR, approve) == "ok"
    attendance_client.make_client = lambda st: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake_attendance.app), base_url=st["ATTENDANCE_BASE_URL"],
        headers={"Authorization": f"Bearer {st['ATTENDANCE_API_TOKEN']}"})
    calls = {"done": [], "failed": []}

    async def done(st, rid): calls["done"].append(rid)
    async def failed(st, rid, reason): calls["failed"].append(reason)
    telegram_bot.notify_completed, telegram_bot.notify_failed = done, failed
    return s, conn, att, calls


def run(s):
    return asyncio.run(outbox.run_once(s))


def due_now(conn):
    conn.execute("UPDATE leave_outbox SET next_try_at = datetime('now', '-1 minute') WHERE done_at IS NULL")
    conn.commit()


def jobs(conn):
    return {r["kind"]: r for r in conn.execute("SELECT * FROM leave_outbox")}


def test_approve_records_attendance_once_and_edits_message():
    s, conn, att, calls = setup()
    assert run(s) == 1
    assert [r["idempotency_key"] for r in att.get("/admin/records").json()] == [KEY]
    assert all(j["done_at"] and j["last_error"] is None for j in jobs(conn).values())
    assert calls == {"done": [1], "failed": []}
    assert run(s) == 0  # nothing left to do
    assert conn.execute("SELECT status FROM leave_requests").fetchone()[0] == "approved"


def test_reject_records_no_attendance():
    s, conn, att, calls = setup(approve=False)
    assert run(s) == 0
    assert att.get("/admin/records").json() == []


def test_attendance_down_retries_then_succeeds_without_duplicate():
    s, conn, att, calls = setup()
    att.post("/admin/fail-next")
    run(s)
    j = jobs(conn)["attendance_create"]
    assert j["done_at"] is None and j["attempts"] == 1 and "500" in j["last_error"]
    assert calls["done"] == []
    assert run(s) == 0  # retry is not due for a minute
    due_now(conn)
    assert run(s) == 1
    assert len(att.get("/admin/records").json()) == 1 and calls["done"] == [1]
    assert jobs(conn)["attendance_create"]["last_error"] is None


def test_attendance_rejection_is_not_retried_and_alerts():
    s, conn, att, calls = setup()
    att.post("/admin/reject-next", params={"reason": "overlaps existing leave"})
    run(s)
    j = jobs(conn)["attendance_create"]
    assert j["done_at"] and j["attempts"] == 1 and "overlaps existing leave" in j["last_error"]
    assert conn.execute("SELECT status FROM leave_requests").fetchone()[0] == "failed"
    assert len(calls["failed"]) == 1 and "overlaps existing leave" in calls["failed"][0]
    assert run(s) == 0 and calls["done"] == [] and att.get("/admin/records").json() == []


def test_retry_schedule_then_final_failure_after_five_attempts():
    s, conn, att, calls = setup()
    att.post("/admin/fail-next", params={"count": 99})
    waits = []
    for _ in range(4):
        due_now(conn)
        run(s)
        waits.append(round(conn.execute(
            "SELECT (julianday(next_try_at) - julianday('now')) * 1440 FROM leave_outbox WHERE kind = 'attendance_create'"
        ).fetchone()[0]))
    assert waits == [1, 5, 15, 60] and calls["failed"] == []
    due_now(conn)
    run(s)
    j = jobs(conn)["attendance_create"]
    assert j["attempts"] == 5 and j["done_at"] and j["last_error"]
    assert conn.execute("SELECT status FROM leave_requests").fetchone()[0] == "failed"
    assert len(calls["failed"]) == 1 and run(s) == 0
    actions = [r[0] for r in conn.execute("SELECT action FROM leave_audit_log")]
    assert actions.count("job_retry") == 4 and actions.count("job_failed") == 1


def test_restart_after_call_succeeded_but_job_not_marked_is_not_duplicated():
    s, conn, att, calls = setup()
    # Simulate a crash after the external call but before the worker saved 'done'.
    att.post("/api/leave", headers={"Authorization": "Bearer test-attendance-token", "Idempotency-Key": KEY},
             json={"employee_id": "E101", "leave_type": "ANNUAL", "start_date": "2026-12-01", "end_date": "2026-12-03"})
    run(s)  # the "restarted" worker
    assert len(att.get("/admin/records").json()) == 1 and calls == {"done": [1], "failed": []}
    assert all(j["done_at"] and j["last_error"] is None for j in jobs(conn).values())


def test_key_uses_source_request_id_so_a_reused_row_id_is_not_a_duplicate():
    s, conn, att, calls = setup()
    conn.execute("UPDATE leave_requests SET source_item_id = 'REQ-77'")
    conn.commit()
    # A record from an earlier database that happened to be row 1.
    att.post("/api/leave", headers={"Authorization": "Bearer test-attendance-token", "Idempotency-Key": KEY},
             json={"employee_id": "E101", "leave_type": "ANNUAL", "start_date": "2026-11-24", "end_date": "2026-11-25"})
    run(s)
    keys = [r["idempotency_key"] for r in att.get("/admin/records").json()]
    assert keys == [KEY, "leave-bot-REQ-77"] and calls == {"done": [1], "failed": []}


def test_409_that_is_not_a_duplicate_fails_the_request():
    s, conn, att, calls = setup()

    async def conflict(self, *a, **k):
        return httpx.Response(409, json={"error": {"code": "overlap", "message": "overlaps existing leave"}},
                              request=httpx.Request("POST", "http://att/api/leave"))
    real_post, httpx.AsyncClient.post = httpx.AsyncClient.post, conflict
    try:
        run(s)
    finally:
        httpx.AsyncClient.post = real_post
    assert conn.execute("SELECT status FROM leave_requests").fetchone()[0] == "failed"
    assert len(calls["failed"]) == 1 and "overlaps existing leave" in calls["failed"][0]


def test_final_text():
    base = {"decided_at": "2026-11-19T06:25:00+00:00"}
    f = telegram_bot.final_text
    assert f({**base, "status": "approved"}, True) == "✅ <b>Approved</b> by you · 13:25\n   Recorded in attendance."
    assert f({**base, "status": "rejected"}, False) == "🔴 <b>Rejected</b> by you · 13:25"
    assert f({**base, "status": "approved"}, False) == \
        "✅ <b>Approved</b> by you · 13:25\n   Not recorded in attendance (no leave type for this request)."


def test_real_notify_functions_edit_and_alert():
    s, conn, *_ = setup()  # setup() swapped in recorders; use the real functions captured at import time
    conn.execute("UPDATE leave_requests SET telegram_chat_id = ?, telegram_msg_id = 7", (MGR,))
    conn.execute("UPDATE leave_outbox SET done_at = datetime('now') WHERE kind = 'attendance_create'")
    conn.commit()
    bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
    telegram_bot._application = SimpleNamespace(bot=bot)
    asyncio.run(REAL_COMPLETED(s, 1))
    kw = bot.edit_message_text.call_args.kwargs
    assert kw["message_id"] == 7 and kw["reply_markup"] is None
    assert kw["text"].startswith("🟢 <b>Leave Request</b>") and "Approved</b> by you · " in kw["text"]
    assert kw["text"].endswith("Recorded in attendance.")
    asyncio.run(REAL_FAILED(s, 1, "Attendance record failed: HTTP 422: overlap"))
    assert "FAILED: Attendance record failed" in bot.edit_message_text.call_args.kwargs["text"]
    assert [c.kwargs["chat_id"] for c in bot.send_message.call_args_list] == [MGR, 999]  # manager, then dev


def test_final_message_is_never_overwritten_by_a_slow_approving_edit():
    """Regression: worker finished while the tap handler was still sending 'Approving...'."""
    s, conn, att, calls = setup(decide=False)
    conn.execute("UPDATE leave_requests SET telegram_chat_id = ?, telegram_msg_id = 7", (MGR,))
    conn.commit()
    edits = []

    async def record_edit(**kw): edits.append(kw["text"])
    telegram_bot._application = SimpleNamespace(bot=SimpleNamespace(edit_message_text=record_edit, send_message=AsyncMock()))
    telegram_bot.notify_completed = REAL_COMPLETED

    async def slow_answer(*a, **k): await asyncio.sleep(0.3)  # Telegram round trip
    async def tap_edit(text, reply_markup=None, parse_mode=None): edits.append(text)
    cq = SimpleNamespace(data="ok:1", from_user=SimpleNamespace(id=MGR), answer=slow_answer, edit_message_text=tap_edit)

    async def worker_soon():
        await asyncio.sleep(0.1)  # runs while the handler is still waiting on Telegram
        await outbox.run_once(s)

    async def main():
        await asyncio.gather(telegram_bot.on_tap(SimpleNamespace(callback_query=cq),
                                                 SimpleNamespace(bot_data={"settings": s})), worker_soon())
    asyncio.run(main())
    assert len(edits) == 2 and edits[0].endswith("⏳ Approving...")
    assert "✅ <b>Approved</b> by you · " in edits[1] and "Recorded in attendance." in edits[1]


def test_unmapped_reason_final_message_does_not_claim_attendance():
    s, conn, att, calls = setup(decide=False)
    conn.execute("UPDATE leave_requests SET leave_type = 'Holiday', telegram_chat_id = ?, telegram_msg_id = 7",
                 (MGR,))
    conn.commit()
    assert decisions.decide(conn, 1, MGR, True) == "ok_unmapped"
    bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
    telegram_bot._application = SimpleNamespace(bot=bot)
    assert run(s) == 0  # nothing queued for an unmapped type; no job triggers the final edit
    assert att.get("/admin/records").json() == []
    asyncio.run(REAL_COMPLETED(s, 1))  # call the completion directly: no job triggers it
    text = bot.edit_message_text.call_args.kwargs["text"]
    assert "Not recorded in attendance" in text and "Recorded in attendance." not in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
