"""Shared test world: temp DB, the attendance fake wired in-process, and a recording Telegram."""
import asyncio
import tempfile
from datetime import date
from types import SimpleNamespace

import httpx

from app import attendance_client, db, intake, outbox, telegram_bot
from tests import fake_attendance
from seed.seed_data import seed

MGR, DEV = 111, 999
TODAY = date(2026, 11, 20)
_next_id = [0]


class FakeTelegram:
    """Records what the user would see: every message sent and every edit, in order."""
    def __init__(self):
        self.sent, self.edits, self._next = [], [], 100
        self.bot = SimpleNamespace(send_message=self.send_message, edit_message_text=self.edit_message_text)

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, message_thread_id=None):
        self._next += 1
        self.sent.append({"chat_id": chat_id, "text": text, "buttons": reply_markup,
                          "message_thread_id": message_thread_id, "id": self._next})
        return SimpleNamespace(chat_id=chat_id, message_id=self._next)

    async def edit_message_text(self, text, chat_id=None, message_id=None, reply_markup=None, parse_mode=None):
        self.edits.append({"id": message_id, "text": text, "buttons": reply_markup})


def new_world(register_manager=True) -> tuple[dict, FakeTelegram]:
    s = {"DATABASE_URL": f"sqlite:///{tempfile.mkdtemp()}/t.db", "ATTENDANCE_BASE_URL": "http://att",
         "ATTENDANCE_API_TOKEN": "test-attendance-token", "DEV_TELEGRAM_CHAT_ID": str(DEV),
         "RESEND_INTERVAL_SECONDS": "60"}
    conn = db.connect(s["DATABASE_URL"])
    db.init_db(conn)
    seed(conn)
    if register_manager:
        conn.execute("UPDATE leave_employees SET telegram_user_id = ? WHERE employee_id = 'E001'", (MGR,))
        conn.commit()
    conn.close()
    _next_id[0] = 0
    fake_attendance.RECORDS.clear()
    fake_attendance.EVENTS.clear()
    fake_attendance.CORRECTIONS.clear()
    fake_attendance.PERMISSIONS.clear()
    fake_attendance.PATCHES.clear()
    fake_attendance.app.state.fail_next = 0
    fake_attendance.app.state.reject_next = None
    s.setdefault("ATTENDANCE_ACTOR_ROLE", "boss")
    s.setdefault("ATTENDANCE_ACTOR_NAME", "Test Reviewer")
    attendance_client.make_client = lambda st: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake_attendance.app), base_url=st["ATTENDANCE_BASE_URL"],
        headers={"Authorization": f"Bearer {st['ATTENDANCE_API_TOKEN']}"})
    tg = FakeTelegram()
    telegram_bot._application = SimpleNamespace(bot=tg.bot)
    # The dedicated per-kind bots the external alert sender uses (old flow).
    telegram_bot._apps_by_kind = {"correction": SimpleNamespace(bot=tg.bot),
                                  "permission": SimpleNamespace(bot=tg.bot)}
    return s, tg


def submit(s, email="sok.dara@test.local", leave_type="Annual", start="2026-12-01", end="2026-12-03",
           reason="family event", source_id=None, today=TODAY) -> bool:
    """The attendance system hands over one request. Returns True if it was new."""
    if source_id is None:
        _next_id[0] += 1
        source_id = f"REQ-{_next_id[0]}"
    return asyncio.run(intake.receive(s, {"source_id": source_id, "email": email, "leave_type": leave_type,
                                          "start_date": start, "end_date": end, "reason": reason}, today))


def worker(s) -> int:
    return asyncio.run(outbox.run_once(s))


def due_now(s) -> None:
    conn = db.connect(s["DATABASE_URL"])
    conn.execute("UPDATE leave_outbox SET next_try_at = datetime('now', '-1 minute') WHERE done_at IS NULL")
    conn.commit()
    conn.close()


def rows(s, sql="SELECT * FROM leave_requests") -> list:
    conn = db.connect(s["DATABASE_URL"])
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()
