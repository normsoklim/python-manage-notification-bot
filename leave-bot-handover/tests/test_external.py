"""Corrections and permissions pulled from the attendance API: poll -> Telegram alert with buttons -> tap -> PATCH back.
Run: python -m pytest tests/test_external.py (or python -m tests.test_external)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app import db, external
from tests import fake_attendance
from tests.helpers import DEV, new_world

CORR_ID = "11111111-2222-3333-4444-555555555555"
PERM_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _correction(status="pending", **over):
    item = {"id": CORR_ID, "staffId": "E101", "staffName": "Jane Doe", "date": "2026-11-20",
            "requestedCheckIn": "08:00", "requestedCheckOut": "18:00", "reason": "forgot to scan", "status": status}
    item.update(over)
    return item


def _permission(status="pending", **over):
    item = {"id": PERM_ID, "staffId": "E102", "staffName": "John Smith", "days": 2, "fromDate": "2026-12-01",
            "toDate": "2026-12-02", "leaveType": "annual", "reason": "family trip", "status": status}
    item.update(over)
    return item


def _poll(s):
    return asyncio.run(external.poll_once(s))


def _tap(s, data, chat=DEV, user=DEV):
    cq = SimpleNamespace(data=data, from_user=SimpleNamespace(id=user),
                         message=SimpleNamespace(chat=SimpleNamespace(id=chat), text="original alert"),
                         answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(external.on_tap(SimpleNamespace(callback_query=cq),
                                SimpleNamespace(bot_data={"settings": s})))
    return cq


def _rows(s, sql="SELECT * FROM external_requests"):
    conn = db.connect(s["DATABASE_URL"])
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_poll_alerts_new_correction_with_buttons():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    assert _poll(s) == 1
    [alert] = tg.sent
    assert alert["chat_id"] == DEV and "Attendance Correction" in alert["text"] and "08:00" in alert["text"]
    assert "Jane Doe" in alert["text"] and "E101" not in alert["text"]
    assert [b.callback_data for b in alert["buttons"].inline_keyboard[0]] == [f"corr:ok:{CORR_ID}", f"corr:no:{CORR_ID}"]
    assert _rows(s)[0]["status"] == "pending"


def test_poll_alerts_new_permission():
    s, tg = new_world()
    fake_attendance.PERMISSIONS[PERM_ID] = _permission()
    assert _poll(s) == 1
    [alert] = tg.sent
    assert "Permission Request" in alert["text"] and "annual" in alert["text"]
    assert "John Smith" in alert["text"] and "E102" not in alert["text"]
    assert [b.callback_data for b in alert["buttons"].inline_keyboard[0]] == [f"perm:ok:{PERM_ID}", f"perm:no:{PERM_ID}"]


def test_poll_ignores_non_pending_and_duplicates():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction(status="approved")
    assert _poll(s) == 0 and tg.sent == []  # already decided in the attendance system
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    assert _poll(s) == 1
    assert _poll(s) == 0  # same item on the next poll is not stored or alerted twice
    assert len(tg.sent) == 1 and len(_rows(s)) == 1


def test_approve_writes_decision_back_and_edits_message():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    _poll(s)
    tap = _tap(s, f"corr:ok:{CORR_ID}")
    assert tap.edit_message_text.call_args_list[0].args[0].endswith("Approving...")
    assert fake_attendance.CORRECTIONS[CORR_ID]["status"] == "approved"
    assert fake_attendance.PATCHES[-1] == {"kind": "correction", "id": CORR_ID, "status": "approved",
                                           "actorRole": "boss", "actorName": "Test Reviewer"}
    assert _rows(s)[0]["status"] == "approved"
    final = tap.edit_message_text.call_args_list[-1]
    assert final.args[0].endswith("by you.") and "✅" in final.args[0] and final.kwargs.get("reply_markup") is None


def test_reject_permission_writes_rejected():
    s, tg = new_world()
    fake_attendance.PERMISSIONS[PERM_ID] = _permission()
    _poll(s)
    tap = _tap(s, f"perm:no:{PERM_ID}")
    assert fake_attendance.PERMISSIONS[PERM_ID]["status"] == "rejected"
    assert _rows(s)[0]["status"] == "rejected"
    final = tap.edit_message_text.call_args_list[-1]
    assert final.args[0].endswith("by you.") and "🔴" in final.args[0]


def test_second_tap_is_rejected():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    _poll(s)
    _tap(s, f"corr:ok:{CORR_ID}")
    patches = len(fake_attendance.PATCHES)
    tap = _tap(s, f"corr:no:{CORR_ID}")
    assert tap.answer.call_args.args == ("Already decided",)
    assert len(fake_attendance.PATCHES) == patches  # no second write


def test_tap_from_wrong_chat_is_not_authorised():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    _poll(s)
    tap = _tap(s, f"corr:ok:{CORR_ID}", chat=424242)
    assert tap.answer.call_args.args == ("Not authorised",)
    assert fake_attendance.PATCHES == [] and _rows(s)[0]["status"] == "pending"


def test_failed_patch_marks_failed_and_alerts_dev():
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    _poll(s)
    fake_attendance.app.state.fail_next = 1  # next non-admin call (the PATCH) returns 500
    tap = _tap(s, f"corr:ok:{CORR_ID}")
    assert _rows(s)[0]["status"] == "failed"
    assert "FAILED:" in tap.edit_message_text.call_args_list[-1].args[0]
    assert any(m["text"].startswith("[leave-bot]") for m in tg.sent)


def test_qr_scan_approve_verb_is_honoured():
    """The qr-scan app uses corr:approve / perm:reject (not ok / no); those taps must decide too."""
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    _poll(s)
    tap = _tap(s, f"corr:approve:{CORR_ID}")
    assert fake_attendance.CORRECTIONS[CORR_ID]["status"] == "approved"
    assert _rows(s)[0]["status"] == "approved"
    assert "✅" in tap.edit_message_text.call_args_list[-1].args[0]


def test_tap_before_poll_stores_and_decides():
    """A tap on the qr-scan alert can arrive before the poller stored the row; still decide it."""
    s, tg = new_world()
    fake_attendance.CORRECTIONS[CORR_ID] = _correction()
    tap = _tap(s, f"corr:approve:{CORR_ID}")  # no _poll first
    assert fake_attendance.CORRECTIONS[CORR_ID]["status"] == "approved"
    [row] = _rows(s)
    assert row["status"] == "approved" and row["source_id"] == CORR_ID
    assert "✅" in tap.edit_message_text.call_args_list[-1].args[0]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)