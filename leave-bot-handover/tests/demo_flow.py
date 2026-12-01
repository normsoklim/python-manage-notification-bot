"""Prints the whole flow as a transcript: request handed over -> bot alert -> manager taps Approve -> attendance call.
Uses the attendance fake and a recording Telegram, so it needs no tokens and no network.
Run from the project root:  python -m tests.demo_flow
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app import telegram_bot
from tests import fake_attendance
from tests.helpers import MGR, new_world, rows, submit, worker


def tap(s, data, user):
    cq = SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(telegram_bot.on_tap(SimpleNamespace(callback_query=cq), SimpleNamespace(bot_data={"settings": s})))
    return cq


def show(title: str) -> None:
    print(f"\n=== {title}")


s, tg = new_world()

show("1. The attendance system hands a new leave request to the bot (intake.receive)")
req = {"source_id": "REQ-1001", "email": "sok.dara@test.local", "leave_type": "Annual",
       "start_date": "2026-12-01", "end_date": "2026-12-03", "reason": "family event"}
print(json.dumps(req))
print("new:", submit(s, email=req["email"], leave_type=req["leave_type"], start=req["start_date"],
                     end=req["end_date"], reason=req["reason"], source_id=req["source_id"]))

show("2. The bot validates and stores it, and messages the manager privately")
m = tg.sent[0]
print(f"to chat {m['chat_id']} (the manager):\n{m['text']}")
print("buttons:", [b.text for b in m["buttons"].inline_keyboard[0]])

show("3. Someone who is not the manager taps Approve: refused, nothing changes")
cq = tap(s, "ok:1", user=424242)
print("popup shown to them:", cq.answer.call_args.args[0])
print("request status:", rows(s)[0]["status"])

show("4. The manager taps Approve")
cq = tap(s, "ok:1", user=MGR)
print("message edited to:\n" + cq.edit_message_text.call_args.args[0])
print("request status:", rows(s)[0]["status"])

show("5. The outbox worker calls the attendance API (idempotent, retried on failure)")
print(f"jobs attempted: {worker(s)}")
for rec in fake_attendance.RECORDS.values():
    print(json.dumps({k: rec[k] for k in ("idempotency_key", "employee_id", "leave_type", "start_date", "end_date", "note")}))
print("final message to the manager:\n" + tg.edits[-1]["text"])

show("6. Running the worker again sends nothing new (no duplicate)")
print(f"jobs attempted: {worker(s)}, attendance records: {len(fake_attendance.RECORDS)}")
