"""Decision checks: manager-only decisions, double tap, handlers, alerts. No network: Telegram is faked.
Run: python -m tests.test_decisions (also pytest-compatible)."""
import asyncio
import json
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app import db, decisions, intake, telegram_bot
from seed.seed_data import seed

MGR, OTHER, DEV = 111, 222, 999


def setup(register_manager=True):
    s = {"DATABASE_URL": f"sqlite:///{tempfile.mkdtemp()}/t.db", "DEV_TELEGRAM_CHAT_ID": str(DEV)}
    conn = db.connect(s["DATABASE_URL"])
    db.init_db(conn)
    seed(conn)
    if register_manager:
        conn.execute("UPDATE leave_employees SET telegram_user_id = ? WHERE employee_id = 'E001'", (MGR,))
    conn.execute(
        "INSERT INTO leave_requests (source_item_id, requester_email, employee_id, manager_id, leave_type, start_date,"
        " end_date, reason, status) VALUES ('1','sok.dara@test.local','E101','E001','Annual','2026-12-01',"
        "'2026-12-03','family event','pending')")
    conn.commit()
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(chat_id=MGR, message_id=77)),
                          edit_message_text=AsyncMock())
    telegram_bot._application = SimpleNamespace(bot=bot)
    return s, conn, bot


def q(conn, sql):
    return conn.execute(sql).fetchall()


def test_only_assigned_manager_can_decide():
    s, conn, _ = setup()
    assert decisions.decide(conn, 1, OTHER, True) == "not_authorized"
    assert q(conn, "SELECT status FROM leave_requests")[0][0] == "pending"
    assert q(conn, "SELECT * FROM leave_outbox") == []
    assert q(conn, "SELECT action FROM leave_audit_log")[0][0] == "unauthorized_tap"


def test_unregistered_manager_cannot_be_impersonated():
    s, conn, _ = setup(register_manager=False)
    assert decisions.decide(conn, 1, MGR, True) == "not_authorized"


def test_approve_writes_outbox_rows_and_double_tap_is_one_decision():
    s, conn, _ = setup()
    assert decisions.decide(conn, 1, MGR, True) == "ok"
    assert decisions.decide(conn, 1, MGR, True) == "already_decided"
    assert decisions.decide(conn, 1, MGR, False) == "already_decided"  # late opposite tap
    row = q(conn, "SELECT status FROM leave_requests")[0]
    assert tuple(row) == ("approved",)
    jobs = {r["kind"]: json.loads(r["payload"]) for r in q(conn, "SELECT * FROM leave_outbox")}
    assert set(jobs) == {"attendance_create"}
    assert len(q(conn, "SELECT * FROM leave_outbox")) == 1


def test_reject_queues_no_attendance():
    s, conn, _ = setup()
    assert decisions.decide(conn, 1, MGR, False) == "ok"
    assert q(conn, "SELECT kind FROM leave_outbox") == []
    assert q(conn, "SELECT status FROM leave_requests")[0][0] == "rejected"


def test_alert_text_and_range_format():
    s, conn, _ = setup()
    assert telegram_bot.alert_text(decisions.load_request(conn, 1)) == (
        "🟡 <b>Leave Request</b>  <i>#1</i>\n\n"
        "👤 <b>Sok Dara</b>\n"
        "🏷️ Annual leave\n"
        "🗓️ <b>1 Dec → 3 Dec 2026 · 3 days</b>\n"
        "💬 <blockquote>family event</blockquote>")
    assert telegram_bot.fmt_range("2026-12-01", "2026-12-01") == "1 Dec 2026 · 1 day"
    assert telegram_bot.fmt_range("2026-12-30", "2027-01-02") == "30 Dec 2026 → 2 Jan 2027 · 4 days"


def test_send_alert_saves_message_ids_and_buttons_use_short_callback_data():
    s, conn, bot = setup()
    asyncio.run(telegram_bot.send_request_alert(s, 1))
    kw = bot.send_message.call_args.kwargs
    assert kw["chat_id"] == MGR and [b.callback_data for b in kw["reply_markup"].inline_keyboard[0]] == ["ok:1", "no:1"]
    assert tuple(q(conn, "SELECT telegram_chat_id, telegram_msg_id FROM leave_requests")[0]) == (MGR, 77)
    asyncio.run(telegram_bot.send_request_alert(s, 1))  # already sent: no second message
    assert bot.send_message.await_count == 1


def test_team_channel_gets_plain_notice_and_decision_but_never_buttons():
    TEAM = -100123
    s, conn, bot = setup()
    s["TEAM_CHAT_ID"] = str(TEAM)
    asyncio.run(telegram_bot.send_request_alert(s, 1))
    mgr_call, team_call = bot.send_message.call_args_list
    assert mgr_call.kwargs["chat_id"] == MGR and "reply_markup" in mgr_call.kwargs
    assert team_call.kwargs["chat_id"] == TEAM and "reply_markup" not in team_call.kwargs
    assert team_call.kwargs["text"].startswith("New ") and "family event" in team_call.kwargs["text"]
    _tap(s, "ok:1", OTHER)  # not the manager: nothing is posted to the team
    assert bot.send_message.await_count == 2
    _tap(s, "no:1", MGR)
    last = bot.send_message.call_args.kwargs
    assert last["chat_id"] == TEAM and "Rejected by Chan Vireak" in last["text"]


def test_no_team_channel_configured_posts_nothing_extra():
    s, conn, bot = setup()
    asyncio.run(telegram_bot.send_request_alert(s, 1))
    _tap(s, "no:1", MGR)
    assert [c.kwargs["chat_id"] for c in bot.send_message.call_args_list] == [MGR]


def test_alert_for_unregistered_manager_goes_to_dev_then_resends_after_start():
    s, conn, bot = setup(register_manager=False)
    asyncio.run(telegram_bot.send_request_alert(s, 1))
    assert bot.send_message.call_args.kwargs["chat_id"] == DEV
    ctx = SimpleNamespace(bot_data={"settings": s})
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=int(DEV)), message=SimpleNamespace(reply_text=AsyncMock()))
    s["DEV_TELEGRAM_CHAT_ID"] = str(MGR)  # the demo user is the manager
    upd.effective_user.id = MGR
    asyncio.run(telegram_bot.on_start(upd, ctx))
    assert "registered" in upd.message.reply_text.call_args.args[0]
    assert bot.send_message.call_args.kwargs["chat_id"] == MGR  # pending alert delivered on /start
    assert q(conn, "SELECT telegram_msg_id FROM leave_requests")[0][0] == 77


def test_start_unknown_user_not_registered():
    s, conn, _ = setup()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=OTHER), message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(telegram_bot.on_start(upd, SimpleNamespace(bot_data={"settings": s})))
    upd.message.reply_text.assert_awaited_with("Not registered.")


def _tap(s, data, uid):
    cq = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), answer=AsyncMock(), edit_message_text=AsyncMock())
    asyncio.run(telegram_bot.on_tap(SimpleNamespace(callback_query=cq), SimpleNamespace(bot_data={"settings": s})))
    return cq


def test_tap_handler_paths():
    s, conn, _ = setup()
    bad = _tap(s, "ok:1", OTHER)
    bad.answer.assert_awaited_with("Not authorized", show_alert=True)
    bad.edit_message_text.assert_not_awaited()
    good = _tap(s, "ok:1", MGR)
    assert good.edit_message_text.call_args.args[0].endswith("Approving...")
    assert good.edit_message_text.call_args.kwargs["reply_markup"] is None
    again = _tap(s, "ok:1", MGR)
    again.answer.assert_awaited_with("Already decided", show_alert=True)
    assert len(q(conn, "SELECT * FROM leave_outbox")) == 1


def test_pending_lists_only_managers_open_requests():
    s, conn, _ = setup()
    def run(uid):
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid), message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(telegram_bot.on_pending(upd, SimpleNamespace(bot_data={"settings": s})))
        return upd.message.reply_text.call_args.args[0]
    assert "Leave Request" in run(MGR) and run(OTHER) == "No open requests."
    decisions.decide(conn, 1, MGR, True)
    assert run(MGR) == "No open requests."


def test_resend_loop_resends_unsent_alert_for_registered_manager():
    s, conn, bot = setup()
    asyncio.run(intake.resend_unsent_alerts(s))
    assert bot.send_message.await_count == 0  # too new: first alert may still be in flight
    conn.execute("UPDATE leave_requests SET created_at = datetime('now', '-5 minutes')")
    conn.commit()
    asyncio.run(intake.resend_unsent_alerts(s))
    asyncio.run(intake.resend_unsent_alerts(s))
    assert bot.send_message.await_count == 1


def test_huge_note_is_truncated_so_telegram_accepts_the_alert():
    s, conn, bot = setup()
    conn.execute("UPDATE leave_requests SET reason = ?", ("x" * 6000,))
    conn.commit()
    text = telegram_bot.alert_text(decisions.load_request(conn, 1))
    assert len(text) < 700 and "..." in text
    asyncio.run(telegram_bot.send_request_alert(s, 1))
    assert bot.send_message.await_count == 1


def test_pending_sends_one_message_per_request():
    s, conn, _ = setup()
    conn.execute(
        "INSERT INTO leave_requests (source_item_id, requester_email, employee_id, manager_id, leave_type, start_date,"
        " end_date, reason, status) VALUES ('2','lim.sreyneang@test.local','E102','E001','Sick','2026-12-08',"
        "'2026-12-08','','pending')")
    conn.commit()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=MGR), message=SimpleNamespace(reply_text=AsyncMock()))
    asyncio.run(telegram_bot.on_pending(upd, SimpleNamespace(bot_data={"settings": s})))
    assert upd.message.reply_text.await_count == 2


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
