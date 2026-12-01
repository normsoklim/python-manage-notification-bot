"""Intake: a request handed over by the attendance system is validated, stored once, and alerted once.
Run: python -m pytest tests/test_intake.py"""
from app import db, intake, telegram_bot, validation
from tests.helpers import DEV, MGR, new_world, rows, submit

REAL_SEND = telegram_bot.send_request_alert  # captured at import, before any test patches it


def test_new_request_one_pending_row_one_alert():
    s, tg = new_world()
    assert submit(s, source_id="REQ-9") is True
    [row] = rows(s)
    assert (row["status"], row["employee_id"], row["manager_id"], row["leave_type"], row["start_date"],
            row["end_date"], row["reason"]) == ("pending", "E101", "E001", "Annual", "2026-12-01", "2026-12-03",
                                                "family event")
    assert row["source_item_id"] == "REQ-9"
    assert len(tg.sent) == 1 and tg.sent[0]["chat_id"] == MGR
    assert [b.callback_data for b in tg.sent[0]["buttons"].inline_keyboard[0]] == ["ok:1", "no:1"]


def test_same_request_handed_over_twice_is_stored_and_alerted_once():
    s, tg = new_world()
    assert submit(s, source_id="REQ-1") is True
    assert submit(s, source_id="REQ-1") is False
    assert len(rows(s)) == 1 and len(tg.sent) == 1


def test_unknown_email_is_invalid_and_dev_alerted():
    s, tg = new_world()
    submit(s, email="nobody@test.local")
    [row] = rows(s)
    assert row["status"] == "invalid" and row["validation_error"] == validation.MSG_UNKNOWN_EMAIL
    assert row["employee_id"] is None
    assert [m["chat_id"] for m in tg.sent] == [DEV]
    assert tg.sent[0]["text"].startswith("[leave-bot]")


def test_bad_requests_are_invalid_and_never_reach_the_manager():
    cases = [({"leave_type": "Holiday"}, validation.MSG_BAD_TYPE),
             ({"start": None, "end": None}, validation.MSG_MISSING_DATES),
             ({"start": "2026-12-10", "end": "2026-12-05"}, validation.MSG_END_BEFORE_START),
             ({"start": "2020-01-01", "end": "2020-01-02"}, validation.MSG_TOO_OLD),
             ({"start": "2030-01-01", "end": "2030-01-02"}, validation.MSG_TOO_FAR)]
    for kwargs, msg in cases:
        s, tg = new_world()
        submit(s, **kwargs)
        [row] = rows(s)
        assert (row["status"], row["validation_error"]) == ("invalid", msg)
        assert [m["chat_id"] for m in tg.sent] == [DEV]  # dev only, no manager alert


def test_overlapping_request_is_invalid():
    s, tg = new_world()
    submit(s)
    submit(s, start="2026-12-03", end="2026-12-04")
    assert [(r["status"], r["validation_error"]) for r in rows(s)] == [("pending", None),
                                                                       ("invalid", validation.MSG_OVERLAP)]


def test_email_case_and_whitespace_still_match():
    s, tg = new_world()
    submit(s, email="  SOK.Dara@test.local ")
    [row] = rows(s)
    assert row["status"] == "pending" and row["employee_id"] == "E101"


def test_telegram_down_at_intake_does_not_raise_and_alert_is_resent_once():
    import asyncio
    s, tg = new_world()

    async def boom(settings, request_id):
        raise RuntimeError("telegram is down")

    telegram_bot.send_request_alert = boom
    assert submit(s) is True  # the row is committed even though the alert failed
    [row] = rows(s)
    assert row["telegram_msg_id"] is None
    telegram_bot.send_request_alert = REAL_SEND
    conn = db.connect(s["DATABASE_URL"])
    conn.execute("UPDATE leave_requests SET created_at = datetime('now', '-5 minutes')")
    conn.commit()
    conn.close()
    asyncio.run(intake.resend_unsent_alerts(s))
    asyncio.run(intake.resend_unsent_alerts(s))
    assert [m["chat_id"] for m in tg.sent] == [MGR]
    assert len(rows(s)) == 1
