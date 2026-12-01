"""Whole flow in one process: request row -> Telegram handlers -> outbox worker -> fake attendance.
Only Telegram's network is faked (a recording bot); everything else is the real code.
Run: python -m pytest tests/test_end_to_end.py (or python -m tests.test_end_to_end)."""
import asyncio
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient

from app import attendance_client, db, outbox, telegram_bot
from tests import fake_attendance
from seed.seed_data import seed
from tests.helpers import FakeTelegram

MANAGER_TG = 555000111  # made-up Telegram user id


class World:
    def __init__(self):
        self.settings = {"DATABASE_URL": f"sqlite:///{tempfile.mkdtemp()}/e2e.db", "ATTENDANCE_BASE_URL": "http://att",
                         "ATTENDANCE_API_TOKEN": "test-attendance-token", "DEV_TELEGRAM_CHAT_ID": str(MANAGER_TG)}
        conn = db.connect(self.settings["DATABASE_URL"])
        db.init_db(conn)
        seed(conn)
        conn.close()
        fake_attendance.RECORDS.clear()
        fake_attendance.app.state.fail_next = 0
        fake_attendance.app.state.reject_next = None
        attendance_client.make_client = lambda s: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fake_attendance.app), base_url=s["ATTENDANCE_BASE_URL"],
            headers={"Authorization": f"Bearer {s['ATTENDANCE_API_TOKEN']}"})
        self.tg = FakeTelegram()
        telegram_bot._application = SimpleNamespace(bot=self.tg.bot)
        self.att = TestClient(fake_attendance.app)

    # --- actions a person would perform
    def manager_sends_start(self):
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=MANAGER_TG), message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(telegram_bot.on_start(upd, SimpleNamespace(bot_data={"settings": self.settings})))
        return upd.message.reply_text.call_args.args[0]

    def employee_requests(self):
        """Stand-in for intake (tested in test_intake.py): insert the pending row, then send the manager alert."""
        conn = db.connect(self.settings["DATABASE_URL"])
        conn.execute(
            "INSERT INTO leave_requests (id, source_item_id, requester_email, employee_id, manager_id, leave_type,"
            " start_date, end_date, reason, status) VALUES (1, '1', 'sok.dara@test.local', 'E101', 'E001', 'Annual',"
            "'2026-12-01', '2026-12-03', 'family event', 'pending')")
        conn.commit()
        conn.close()
        asyncio.run(telegram_bot.send_request_alert(self.settings, 1))

    def tap(self, data, user=MANAGER_TG):
        cq = SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(),
                             edit_message_text=AsyncMock())
        asyncio.run(telegram_bot.on_tap(SimpleNamespace(callback_query=cq),
                                        SimpleNamespace(bot_data={"settings": self.settings})))
        return cq

    def worker(self):
        return asyncio.run(outbox.run_once(self.settings))

    # --- what we look at afterwards
    def row(self):
        conn = db.connect(self.settings["DATABASE_URL"])
        try:
            return conn.execute("SELECT * FROM leave_requests").fetchone()
        finally:
            conn.close()

    def attendance(self):
        return self.att.get("/admin/records").json()


def test_approve_flow_start_to_finish():
    w = World()
    assert "registered" in w.manager_sends_start()
    w.employee_requests()
    [alert] = w.tg.sent
    assert alert["chat_id"] == MANAGER_TG and "Sok Dara" in alert["text"] and "Annual leave" in alert["text"]
    assert [b.callback_data for b in alert["buttons"].inline_keyboard[0]] == ["ok:1", "no:1"]

    tap = w.tap("ok:1")
    assert tap.edit_message_text.call_args.args[0].endswith("Approving...")
    assert w.row()["status"] == "approved" and w.attendance() == []  # not pushed yet
    assert w.worker() == 1
    assert [r["idempotency_key"] for r in w.attendance()] == ["leave-bot-1"]
    [final] = w.tg.edits
    assert final["id"] == alert["id"] and final["buttons"] is None
    assert "Approved</b> by you · " in final["text"] and final["text"].endswith("Recorded in attendance.")

    # second tap; second worker pass: nothing changes.
    assert w.tap("ok:1").answer.call_args.args == ("Already decided",)
    assert w.worker() == 0 and len(w.attendance()) == 1 and len(w.tg.sent) == 1 and len(w.tg.edits) == 1


def test_reject_flow_records_nothing_in_attendance():
    w = World()
    w.manager_sends_start()
    w.employee_requests()
    tap = w.tap("no:1")
    w.worker()
    assert tap.edit_message_text.call_args.args[0].split("\n\n")[-1].startswith("🔴 <b>Rejected</b> by you")  # not stuck on "Rejecting..."
    assert w.attendance() == [] and w.row()["status"] == "rejected"


def test_someone_else_cannot_decide_and_nothing_is_pushed():
    w = World()
    w.manager_sends_start()
    w.employee_requests()
    assert w.tap("ok:1", user=424242).answer.call_args.args == ("Not authorized",)
    assert w.row()["status"] == "pending" and w.worker() == 0
    assert w.attendance() == [] and w.tg.edits == []


def test_bot_restart_between_tap_and_worker_loses_nothing():
    w = World()
    w.manager_sends_start()
    w.employee_requests()
    w.tap("ok:1")
    # "Restart": the process forgets everything in memory; only the database and the outside services remain.
    telegram_bot._locks.clear()
    w.settings = dict(w.settings)
    assert w.worker() == 1
    assert len(w.attendance()) == 1
    assert w.worker() == 0
    assert w.tg.edits[-1]["text"].endswith("Recorded in attendance.")


def test_attendance_outage_then_recovery_end_to_end():
    w = World()
    w.manager_sends_start()
    w.employee_requests()
    w.tap("ok:1")
    w.att.post("/admin/fail-next")
    w.worker()
    assert w.attendance() == [] and w.tg.edits == []  # still "Approving..."
    conn = db.connect(w.settings["DATABASE_URL"])
    conn.execute("UPDATE leave_outbox SET next_try_at = datetime('now', '-1 minute') WHERE done_at IS NULL")
    conn.commit()
    conn.close()
    assert w.worker() == 1
    assert len(w.attendance()) == 1 and w.tg.edits[-1]["text"].endswith("Recorded in attendance.")


def test_attendance_rejection_end_to_end_tells_manager_and_dev():
    w = World()
    w.manager_sends_start()
    w.employee_requests()
    w.tap("ok:1")
    w.att.post("/admin/reject-next", params={"reason": "leave balance exceeded"})
    w.worker()
    assert w.row()["status"] == "failed" and w.attendance() == [] and w.worker() == 0
    assert "FAILED: Attendance record failed: HTTP 422: leave balance exceeded" in w.tg.edits[-1]["text"]
    texts = [m["text"] for m in w.tg.sent[1:]]
    assert any("could not be completed" in t for t in texts) and any(t.startswith("[leave-bot]") for t in texts)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            telegram_bot._locks.clear()
            print("ok", name)
