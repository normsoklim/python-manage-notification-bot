"""Telegram side (python-telegram-bot, polling): alerts, Approve/Reject buttons, /start, /pending."""
import asyncio
import html
import logging
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, filters

from app import db, decisions
from seed.seed_data import DEMO_MANAGER_ID, LEAVE_LABELS

log = logging.getLogger(__name__)
_application: Application | None = None
# All running applications (the optional login/leave bot plus the correction / permission bots).
# Kept so stop() can shut every one of them down.
_applications: list[Application] = []
# The dedicated bot Application for each request kind ("correction" / "permission"), so
# external.send_alert can post through the right bot and on_tap can be routed correctly.
_apps_by_kind: dict[str, Application] = {}
# Edits to one message must happen in order: the tap handler's "Approving..." must land before the worker's
# final text. shortcut: locks are never freed; fine for a handful of requests a day.
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def _db(settings):
    return closing(db.connect(settings["DATABASE_URL"]))


def _bot():
    if _application is None:
        raise RuntimeError("Telegram bot not started")
    return _application.bot


def bot_for(kind: str):
    """The dedicated bot Application.bot for a request kind ("correction" / "permission"),
    or None when that bot is not configured / not started."""
    app = _apps_by_kind.get(kind)
    return app.bot if app is not None else None


def fmt_range(start_at: str, end_at: str) -> str:
    s, e = date.fromisoformat(start_at[:10]), date.fromisoformat(end_at[:10])
    days = (e - s).days + 1
    n = f"{days} day{'s' if days != 1 else ''}"
    if s == e:
        return f"{s.day} {s:%b %Y} · {n}"
    if s.year == e.year:
        return f"{s.day} {s:%b} → {e.day} {e:%b %Y} · {n}"
    return f"{s.day} {s:%b %Y} → {e.day} {e:%b %Y} · {n}"


STATUS_ICON = {"pending": "🟡", "approved": "🟢", "rejected": "🔴", "failed": "⚠️"}  # Telegram has no text color


def alert_text(req) -> str:
    """A clean, modern leave-request card (Telegram HTML). The header badge tracks the live status, so the
    same body is reused for the pending alert and the decided edit."""
    icon = STATUS_ICON.get(req["status"], "🟡")
    label = LEAVE_LABELS.get(req["leave_type"], req["leave_type"])
    lines = [f"{icon} <b>Leave Request</b>  <i>#{req['id']}</i>",
             "",
             f"👤 <b>{html.escape(req['full_name'])}</b>",
             f"🏷️ {html.escape(label)}",
             f"🗓️ <b>{html.escape(fmt_range(req['start_date'], req['end_date']))}</b>"]
    if req["reason"]:  # employee-controlled; Telegram rejects messages over 4096 characters
        reason = html.escape(req["reason"][:500]) + ("..." if len(req["reason"]) > 500 else "")
        lines.append(f"💬 <blockquote>{reason}</blockquote>")
    return "\n".join(lines)


def _keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Approve", callback_data=f"ok:{request_id}"),
                                  InlineKeyboardButton("Reject", callback_data=f"no:{request_id}")]])


async def send_request_alert(settings: dict, request_id: int) -> None:
    async with _locks[request_id]:  # the resend loop and /start can race; the check below must see the other's write
        with _db(settings) as conn:
            req = decisions.load_request(conn, request_id)
            if req is None or req["status"] != "pending" or req["telegram_msg_id"] is not None:
                return
            if req["manager_tg"] is None:
                await alert_dev(settings, f"Request #{request_id}: manager {req['manager_id']} has not sent /start to "
                                          f"the bot yet. The alert is sent when they do.")
                return
            msg = await _bot().send_message(chat_id=req["manager_tg"], text=alert_text(req),
                                            reply_markup=_keyboard(request_id), parse_mode="HTML")
            conn.execute("UPDATE leave_requests SET telegram_chat_id = ?, telegram_msg_id = ? WHERE id = ?",
                         (msg.chat_id, msg.message_id, request_id))
            conn.commit()
            await post_team(settings, f"New {alert_text(req)}")  # after the commit: sent once, never blocks the manager


async def post_team(settings: dict, text: str) -> None:
    """Plain notice in the team channel (admins, HR, the boss): no buttons, so only the manager's private chat decides.
    Optional: skipped when TEAM_CHAT_ID is unset. shortcut: a failed post is only logged, never retried."""
    chat = settings.get("TEAM_CHAT_ID")
    if not chat:
        return
    try:
        await _bot().send_message(chat_id=int(chat), text=text, parse_mode="HTML")
    except Exception:
        log.exception("could not post to the team channel")


def decision_notice(req, manager_name: str) -> str:
    when = datetime.fromisoformat(req["decided_at"]).astimezone(ZoneInfo("Asia/Phnom_Penh")).strftime("%H:%M")
    badge = "✅ Approved" if req["status"] == "approved" else "🔴 Rejected"
    return f"{alert_text(req)}\n\n{badge} by {html.escape(manager_name)} · {when}"


def final_text(req, recorded: bool) -> str:
    when = datetime.fromisoformat(req["decided_at"]).astimezone(ZoneInfo("Asia/Phnom_Penh")).strftime("%H:%M")
    if req["status"] != "approved":
        return f"🔴 <b>Rejected</b> by you · {when}"
    out = f"✅ <b>Approved</b> by you · {when}"
    out += "\n   Recorded in attendance." if recorded else "\n   Not recorded in attendance (no leave type for this request)."
    return out


async def _edit_original(req, text: str) -> None:
    if req["telegram_msg_id"] is not None:
        async with _locks[req["id"]]:
            await _bot().edit_message_text(chat_id=req["telegram_chat_id"], message_id=req["telegram_msg_id"],
                                           text=text, reply_markup=None, parse_mode="HTML")


async def notify_completed(settings: dict, request_id: int) -> None:
    """All outbox jobs for the request succeeded: replace the 'Approving...' text with the final one."""
    with _db(settings) as conn:
        req = decisions.load_request(conn, request_id)
        recorded = conn.execute("SELECT 1 FROM leave_outbox WHERE request_id = ? AND kind = 'attendance_create' "
                                "AND done_at IS NOT NULL AND last_error IS NULL", (request_id,)).fetchone() is not None
    try:
        await _edit_original(req, f"{alert_text(req)}\n\n{final_text(req, recorded)}")
    except Exception:
        log.exception("could not edit final Telegram message for request %s", request_id)


async def notify_failed(settings: dict, request_id: int, reason: str) -> None:
    with _db(settings) as conn:
        req = decisions.load_request(conn, request_id)
    try:
        await _edit_original(req, f"{alert_text(req)}\n\nFAILED: {reason}")
        if req["manager_tg"] is not None:
            await _bot().send_message(chat_id=req["manager_tg"], text=f"Leave request #{request_id} could not be "
                                      f"completed: {reason}\nThe developer has been notified.")
    except Exception:
        log.exception("could not notify manager about failed request %s", request_id)
    await alert_dev(settings, f"Request #{request_id} failed: {reason}")


async def alert_dev(settings: dict, text: str) -> None:
    log.warning("DEV ALERT: %s", text)
    chat = settings.get("DEV_TELEGRAM_CHAT_ID")
    if not chat or _application is None:  # no login bot / dev chat configured: log only
        return
    try:
        await _bot().send_message(chat_id=int(chat), text=f"[leave-bot] {text}")
    except Exception:
        log.exception("could not deliver dev alert")


async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s, uid = context.bot_data["settings"], update.effective_user.id
    with _db(s) as conn:
        emp = conn.execute("SELECT * FROM leave_employees WHERE telegram_user_id = ?", (uid,)).fetchone()
        # shortcut: prototype mapping by Telegram ID; replace with one-time codes or a directory lookup.
        if emp is None and uid == int(s["DEV_TELEGRAM_CHAT_ID"]):
            conn.execute("UPDATE leave_employees SET telegram_user_id = ? WHERE employee_id = ? "
                         "AND telegram_user_id IS NULL", (uid, DEMO_MANAGER_ID))  # never re-point an existing binding
            conn.commit()
            emp = conn.execute("SELECT * FROM leave_employees WHERE employee_id = ?", (DEMO_MANAGER_ID,)).fetchone()
        unsent = [] if emp is None else [r["id"] for r in conn.execute(
            "SELECT id FROM leave_requests WHERE manager_id = ? AND status = 'pending' AND telegram_msg_id IS NULL",
            (emp["employee_id"],))]
    if emp is None:
        await update.message.reply_text("Not registered.")
        return
    await update.message.reply_text(f"Hi {emp['full_name']}, you are registered. Use /pending to list open requests.")
    for rid in unsent:
        await send_request_alert(s, rid)


async def on_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s = context.bot_data["settings"]
    with _db(s) as conn:
        rows = conn.execute(
            "SELECT lr.id FROM leave_requests lr JOIN leave_employees m ON m.employee_id = lr.manager_id "
            "WHERE m.telegram_user_id = ? AND lr.status = 'pending' ORDER BY lr.id", (update.effective_user.id,)).fetchall()
        texts = []
        for r in rows:
            try:
                texts.append(alert_text(decisions.load_request(conn, r["id"])))
            except Exception:
                log.exception("could not format request %s for /pending", r["id"])  # one bad row must not hide the rest
    for text in texts or ["No open requests."]:  # one message each: a single reply could pass Telegram's size limit
        await update.message.reply_text(text, parse_mode="HTML")


async def on_tap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, s = update.callback_query, context.bot_data["settings"]
    action, _, rid = q.data.partition(":")
    approve = action == "ok"
    async with _locks[int(rid)]:  # held until "Approving..." is sent, so the worker's final edit cannot jump ahead
        with _db(s) as conn:
            result = decisions.decide(conn, int(rid), q.from_user.id, approve)
            req = decisions.load_request(conn, int(rid)) if result.startswith("ok") else None
            mgr = conn.execute("SELECT full_name FROM leave_employees WHERE employee_id = ?",
                               (req["manager_id"],)).fetchone() if req else None
        if result in ("not_authorized", "not_found"):
            await q.answer("Not authorized", show_alert=True)
        elif result == "already_decided":
            await q.answer("Already decided", show_alert=True)
        else:
            await q.answer()
            # A reject or an unmapped approve queues no outbox job, so nothing would replace "Approving..." later.
            body = final_text(req, False) if not approve or result == "ok_unmapped" else "⏳ Approving..."
            await q.edit_message_text(f"{alert_text(req)}\n\n{body}", reply_markup=None, parse_mode="HTML")
            await post_team(s, decision_notice(req, mgr["full_name"]))
    if result == "ok_unmapped":
        await alert_dev(s, f"Request #{rid} approved but leave type {req['leave_type']!r} has no attendance code.")


# Approve / Reject taps for attendance corrections (corr:) and permission requests (perm:).
# Accept the leave-bot's own verbs (ok / no) AND the qr-scan app's verbs (approve / reject),
# so a tap on either bot's alert is honoured. The source id may be a UUID (corrections) or a
# CUID (permissions, base36), so accept any non-colon token.
_EXTERNAL_PATTERN = r"^(corr|perm):(ok|no|approve|reject):[^:]+$"


async def _start_app(token: str, settings: dict, register_commands: bool) -> Application:
    """Build, wire and start one polling Application, removing any webhook first so this
    poller is the single update consumer for the token (a token cannot webhook AND poll)."""
    from app import external  # local import: external imports this module, so importing it here avoids a cycle
    app = Application.builder().token(token).build()
    app.bot_data["settings"] = settings
    if register_commands:
        app.add_handler(CommandHandler("start", on_start, filters.ChatType.PRIVATE))  # never answer in a group
        app.add_handler(CommandHandler("pending", on_pending, filters.ChatType.PRIVATE))
        app.add_handler(CallbackQueryHandler(on_tap, pattern=r"^(ok|no):\d+$"))
    app.add_handler(CallbackQueryHandler(external.on_tap, pattern=_EXTERNAL_PATTERN))
    await app.initialize()  # calls getMe: fails fast on a bad token
    try:
        await app.bot.delete_webhook()
    except Exception:
        log.exception("could not delete the Telegram webhook for a bot; polling may conflict with another consumer")
    await app.start()
    await app.updater.start_polling()
    return app


async def start(settings: dict) -> None:
    global _application
    from app import external  # local import: external imports this module, so importing it here avoids a cycle
    _applications.clear()
    _apps_by_kind.clear()
    started: list[str] = []

    # The login / leave bot is OPTIONAL. It is only needed for the leave-request flow
    # (/start, /pending, manager approvals). Without TELEGRAM_BOT_TOKEN it is skipped and the
    # leave-bot runs purely as the correction / permission reviewer.
    login_token = settings.get("TELEGRAM_BOT_TOKEN")
    if login_token:
        main = await _start_app(login_token, settings, register_commands=True)
        _applications.append(main)
        _application = main
        started.append("login")

    # The dedicated correction / permission bots (legacy reviewer). These are only
    # started when EXTERNAL_REVIEW_ENABLED="1". The qr-scan Next.js app now owns
    # correction / permission alerts and polls these tokens via its own webhook, so
    # starting them here would (a) post every request a SECOND time and (b) fight the
    # app for the token (a token cannot both poll and receive a webhook).
    if settings.get("EXTERNAL_REVIEW_ENABLED") == "1":
        for kind, token_key in (("correction", "TELEGRAM_CORRECTION_BOT_TOKEN"),
                                ("permission", "TELEGRAM_PERMISSION_BOT_TOKEN")):
            token = settings.get(token_key)
            if not token:
                log.warning("%s is not set; %s alerts and taps will be disabled", token_key, kind)
                continue
            try:
                app = await _start_app(token, settings, register_commands=False)
                _applications.append(app)
                _apps_by_kind[kind] = app
                started.append(kind)
            except Exception:
                log.exception("could not start the %s bot; its alerts and taps will be disabled", kind)
    else:
        log.info("external correction/permission review disabled; the qr-scan app owns those alerts")

    if not _applications:
        # No login bot and external review disabled: run as an API-only process
        # (health server, no Telegram consumer). This is valid for the new setup
        # where the Next.js app handles all Telegram traffic.
        log.warning("No Telegram bot started (no login bot, external review disabled); "
                    "running API-only.")
        return
    if _application is None:
        _application = _applications[0]
    log.info("leave-bot is polling these Telegram bots: %s", ", ".join(started))


async def stop() -> None:
    global _application
    for app in list(_applications):
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            log.exception("error shutting down a Telegram application")
    _applications.clear()
    _apps_by_kind.clear()
    _application = None
