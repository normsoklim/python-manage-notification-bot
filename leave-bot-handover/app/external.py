"""Attendance corrections and permission requests: pull them from the attendance API, alert Telegram with
Approve / Reject buttons, and write the decision back.

This is the "correction and permission" side of the bot. It is deliberately separate from the leave flow
(app/intake.py, app/decisions.py): those keep their own table and outbox, while corrections and permissions are
read-only from the attendance system's point of view until a reviewer taps a button, at which point we PATCH the
existing request. Nothing is created on the attendance side.

Contract assumed (confirmed against qr-scan-attendance-v2):
  GET   /api/v1/attendance-corrections  -> [{ id, staffId, date, requestedCheckIn?, requestedLunchOut?,
                                              requestedAfternoonIn?, requestedCheckOut?, reason, status, ... }]
  PATCH /api/v1/attendance-corrections  { id, status, actorRole, actorName, managerComment? }
  GET   /api/v1/permissions             -> [{ id, staffId, days, fromDate, toDate, returnDate?, leaveType,
                                              reason, status, ... }]
  PATCH /api/v1/permissions             { id, status, actorRole, actorName, managerComment? }
  status is "pending" | "approved" | "rejected"; only "pending" items are alerted.
"""
import asyncio
import html
import logging
from collections import defaultdict
from contextlib import closing

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app import attendance_client, db, telegram_bot

log = logging.getLogger(__name__)
# send_alert can be reached from the poll loop and the resend loop at once; the "already sent?" check must be atomic.
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

# Which chat receives the alert and whose taps are honoured. First set wins.
CHAT_KEYS = ("REVIEW_CHAT_ID", "TEAM_CHAT_ID", "DEV_TELEGRAM_CHAT_ID")
# Every chat whose taps are honoured. The qr-scan app posts correction / permission
# alerts from its own dedicated bots into their own chats, so those chat ids must be
# allowed too or their Approve / Reject taps would be rejected as "Not authorised".
ALLOWED_CHAT_KEYS = CHAT_KEYS + ("TELEGRAM_CORRECTION_CHAT_ID", "TELEGRAM_PERMISSION_CHAT_ID")
KIND_PATH = {"correction": "/api/v1/attendance-corrections", "permission": "/api/v1/permissions"}
KIND_PREFIX = {"correction": "corr", "permission": "perm"}
# Topic (forum) id inside the review chat for each request kind. When set, the
# alert is delivered to that topic's thread instead of the chat's main thread.
KIND_TOPIC_KEY = {"correction": "TELEGRAM_CORRECTION_TOPIC_ID", "permission": "TELEGRAM_PERMISSION_TOPIC_ID"}
# The dedicated chat each kind's alerts are posted to (and whose taps are honoured).
KIND_CHAT_KEY = {"correction": "TELEGRAM_CORRECTION_CHAT_ID", "permission": "TELEGRAM_PERMISSION_CHAT_ID"}


def _db(settings):
    return closing(db.connect(settings["DATABASE_URL"]))


def _review_chat(settings) -> int | None:
    for key in CHAT_KEYS:
        value = settings.get(key)
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                log.warning("ignoring non-numeric %s=%r", key, value)
    return None


def _allowed_chats(settings) -> set[int]:
    """Every chat id whose button taps are honoured (the leave-bot's own review chat
    plus the qr-scan correction / permission chats). Empty set => allow from anywhere."""
    out: set[int] = set()
    for key in ALLOWED_CHAT_KEYS:
        value = settings.get(key)
        if value:
            try:
                out.add(int(value))
            except (TypeError, ValueError):
                log.warning("ignoring non-numeric %s=%r", key, value)
    return out


def _chat_for(settings, kind: str) -> int | None:
    """The dedicated chat for a kind's alerts (TELEGRAM_CORRECTION_CHAT_ID /
    TELEGRAM_PERMISSION_CHAT_ID), falling back to the generic review chat."""
    key = KIND_CHAT_KEY.get(kind)
    value = settings.get(key) if key else None
    if value:
        try:
            return int(value)
        except (TypeError, ValueError):
            log.warning("ignoring non-numeric %s=%r", key, value)
    return _review_chat(settings)


def _topic_thread(settings, kind: str) -> int | None:
    """Topic (forum) id for a request kind, or None to use the chat's main thread."""
    key = KIND_TOPIC_KEY.get(kind)
    value = settings.get(key) if key else None
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        log.warning("ignoring non-numeric %s=%r", key, value)
        return None


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            msg = exc.response.json().get("message") or exc.response.text[:200]
        except ValueError:
            msg = exc.response.text[:200]
        return f"HTTP {exc.response.status_code}: {msg}"
    return str(exc) or type(exc).__name__


# --- rendering -------------------------------------------------------------------------------------------------------------------------------
# Every card is Telegram HTML (parse_mode="HTML"): a bold title with a muted request id, one field per line,
# and the reason in a blockquote. User-supplied values are escaped so a stray '<' can't break the markup.

def _reason_block(reason: str) -> str:
    body = html.escape(reason[:500]) + ("..." if len(reason) > 500 else "")
    return f"💬 <blockquote>{body}</blockquote>"


def _correction_text(item: dict) -> str:
    staff = item.get("staffName") or item.get("staffId") or "unknown"
    lines = [f"🟡 <b>Attendance Correction</b>  <i>#{str(item['id'])[:8]}</i>",
             "",
             f"👤 <b>{html.escape(str(staff))}</b>",
             f"📅 <b>{html.escape(str(item.get('date', '')))}</b>"]
    for label, key in (("🕘 Check-in", "requestedCheckIn"), ("🍽️ Lunch out", "requestedLunchOut"),
                       ("🕘 Afternoon in", "requestedAfternoonIn"), ("🕕 Check-out", "requestedCheckOut")):
        if item.get(key):
            lines.append(f"{label}  <code>{html.escape(str(item[key]))}</code>")
    if item.get("reason"):
        lines.append(_reason_block(item["reason"]))
    return "\n".join(lines)


def _permission_text(item: dict) -> str:
    days = item.get("days")
    span = item.get("fromDate", "")
    if item.get("toDate") and item["toDate"] != item.get("fromDate"):
        span = f"{span} → {item['toDate']}"
    staff = item.get("staffName") or item.get("staffId") or "unknown"
    lines = [f"🟡 <b>Permission Request</b>  <i>#{str(item['id'])[:8]}</i>",
             "",
             f"👤 <b>{html.escape(str(staff))}</b>",
             f"🏷️ {html.escape(str(item.get('leaveType', '?')))} · {days} day{'s' if days not in (1, 1.0) else ''}",
             f"🗓️ <b>{html.escape(str(span))}</b>"]
    if item.get("returnDate"):
        lines.append(f"🔁 Return {html.escape(str(item['returnDate']))}")
    if item.get("reason"):
        lines.append(_reason_block(item["reason"]))
    return "\n".join(lines)


def _render(kind: str, item: dict) -> str:
    return _correction_text(item) if kind == "correction" else _permission_text(item)


def _keyboard(kind: str, source_id: str) -> InlineKeyboardMarkup:
    prefix = KIND_PREFIX[kind]
    return InlineKeyboardMarkup([[InlineKeyboardButton("Approve", callback_data=f"{prefix}:ok:{source_id}"),
                                  InlineKeyboardButton("Reject", callback_data=f"{prefix}:no:{source_id}")]])


# --- ingest + alert --------------------------------------------------------------------------------------------------------------------------

async def ingest(settings: dict, kind: str, item: dict) -> bool:
    """Store one pending correction/permission and alert the review chat. Returns True if it was new.
    Non-pending items (already decided in the attendance system) are ignored."""
    if (item.get("status") or "").lower() != "pending" or not item.get("id"):
        return False
    conn = db.connect(settings["DATABASE_URL"])
    try:
        if conn.execute("SELECT 1 FROM external_requests WHERE kind = ? AND source_id = ?",
                        (kind, item["id"])).fetchone():
            return False  # already stored (the same item seen on the next poll)
        cur = conn.execute(
            "INSERT INTO external_requests (kind, source_id, staff_id, alert_text, status) VALUES (?, ?, ?, ?, 'pending')",
            (kind, item["id"], item.get("staffId"), _render(kind, item)))
        rid = cur.lastrowid
        db.audit(conn, None, "attendance", "external_received", {"kind": kind, "source_id": item["id"]})
        conn.commit()
    finally:
        conn.close()
    # The qr-scan app posts the alert itself; only send from here when explicitly
    # enabled, otherwise the reviewer would get the same request twice. The row is
    # still stored above so a tap can be matched / de-duplicated.
    if settings.get("EXTERNAL_SEND_ALERTS") == "1":
        try:
            await send_alert(settings, rid)
        except Exception:
            log.exception("alert for %s %s failed; it is resent later", kind, item["id"])
    return True


async def send_alert(settings: dict, rid: int) -> None:
    async with _locks[rid]:
        with _db(settings) as conn:
            req = conn.execute("SELECT * FROM external_requests WHERE id = ?", (rid,)).fetchone()
            if req is None or req["status"] != "pending" or req["telegram_msg_id"] is not None:
                return
            kind = req["kind"]
            chat = _chat_for(settings, kind)
            bot = telegram_bot.bot_for(kind)  # the dedicated bot for this kind (old flow)
            if chat is None or bot is None:
                return  # this kind's bot/chat is not configured; the resend loop retries later
            msg = await bot.send_message(chat_id=chat, text=req["alert_text"],
                                         reply_markup=_keyboard(kind, req["source_id"]),
                                         parse_mode="HTML",
                                         message_thread_id=_topic_thread(settings, kind))
            conn.execute("UPDATE external_requests SET telegram_chat_id = ?, telegram_msg_id = ? WHERE id = ?",
                         (msg.chat_id, msg.message_id, rid))
            conn.commit()


async def resend_unsent_alerts(settings: dict) -> None:
    """Pending items whose alert never went out (Telegram failure or no chat yet)."""
    if settings.get("EXTERNAL_SEND_ALERTS") != "1":
        return  # this deployment does not send alerts (the qr-scan app does)
    if not _allowed_chats(settings):
        return
    with _db(settings) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM external_requests WHERE status = 'pending' AND telegram_msg_id IS NULL "
            "AND created_at < datetime('now', '-1 minute')")]
    for rid in ids:
        try:
            await send_alert(settings, rid)
        except Exception:
            log.exception("resending external alert %s failed", rid)


# --- decision (button tap) -------------------------------------------------------------------------------------------------------------------

async def _decide(settings: dict, kind: str, source_id: str, approve: bool) -> tuple[bool, str | None]:
    body = {"id": source_id, "status": "approved" if approve else "rejected",
            "actorRole": settings.get("ATTENDANCE_ACTOR_ROLE", "boss"),
            "actorName": settings.get("ATTENDANCE_ACTOR_NAME", "Telegram Bot")}
    try:
        async with attendance_client.make_client(settings) as c:
            r = await c.patch(KIND_PATH[kind], json=body)
            r.raise_for_status()
        return True, None
    except Exception as exc:  # noqa: BLE001 - any failure is reported to the reviewer and the dev chat
        return False, _describe(exc)


async def on_tap(update, context) -> None:
    """Handle an Approve / Reject tap for a correction or permission.

    Works for BOTH the leave-bot's own alerts (callback data ``corr:ok`` / ``perm:no``)
    and the qr-scan app's alerts (``corr:approve`` / ``perm:reject``): the leave-bot
    polls the correction / permission bot tokens too, so a tap on any of those messages
    arrives here. ``q.edit_message_text`` edits the exact message that was tapped using
    the bot that received it, so no stored message id / token lookup is needed.
    """
    q, s = update.callback_query, context.bot_data["settings"]
    prefix, action, source_id = q.data.split(":", 2)
    kind = "correction" if prefix == "corr" else "permission"
    approve = action in ("ok", "approve")

    allowed = _allowed_chats(s)
    if allowed and getattr(q, "message", None) is not None and q.message.chat.id not in allowed:
        await q.answer("Not authorised", show_alert=True)
        return

    with _db(s) as conn:
        req = conn.execute("SELECT * FROM external_requests WHERE kind = ? AND source_id = ?",
                           (kind, source_id)).fetchone()
        if req is not None and req["status"] != "pending":
            await q.answer("Already decided", show_alert=True)
            return
        new_status = "approved" if approve else "rejected"
        if req is not None:
            conn.execute("UPDATE external_requests SET status = ?, decided_at = datetime('now') WHERE id = ?",
                         (new_status, req["id"]))
            alert_text = req["alert_text"]
        else:
            # The qr-scan bot alerted before this poller stored the row (the poll runs on
            # an interval). Track the decision now so a second tap is "Already decided".
            alert_text = (q.message.text if getattr(q, "message", None) else "") or ""
            conn.execute(
                "INSERT INTO external_requests (kind, source_id, alert_text, status, decided_at) "
                "VALUES (?, ?, ?, ?, datetime('now'))", (kind, source_id, alert_text, new_status))
            req = conn.execute("SELECT * FROM external_requests WHERE kind = ? AND source_id = ?",
                               (kind, source_id)).fetchone()
        db.audit(conn, req["id"], f"telegram:{q.from_user.id}", "external_decided",
                 {"kind": kind, "source_id": source_id, "status": new_status})
        conn.commit()

    await q.answer()
    await q.edit_message_text(f"{alert_text}\n\n⏳ {'Approving' if approve else 'Rejecting'}...", parse_mode="HTML")

    ok, err = await _decide(s, kind, source_id, approve)
    if ok:
        badge = "✅ <b>Approved</b>" if approve else "🔴 <b>Rejected</b>"
        await q.edit_message_text(f"{alert_text}\n\n{badge} by you.", reply_markup=None, parse_mode="HTML")
        return
    with _db(s) as conn:
        conn.execute("UPDATE external_requests SET status = 'failed', last_error = ? WHERE kind = ? AND source_id = ?",
                     (err, kind, source_id))
        db.audit(conn, req["id"], "attendance", "external_failed", {"error": err})
        conn.commit()
    await q.edit_message_text(f"{alert_text}\n\nFAILED: {err}", reply_markup=None, parse_mode="HTML")
    await telegram_bot.alert_dev(s, f"{kind} {source_id} failed: {err}")


# --- poll loop -------------------------------------------------------------------------------------------------------------------------------

async def poll_once(settings: dict) -> int:
    """One pass: pull corrections and permissions, ingest any new pending ones. Returns how many were new."""
    async with attendance_client.make_client(settings) as c:
        corr_resp = await c.get(KIND_PATH["correction"])
        corr_resp.raise_for_status()
        perm_resp = await c.get(KIND_PATH["permission"])
        perm_resp.raise_for_status()
        corrections = corr_resp.json() or []
        permissions = perm_resp.json() or []
    new = 0
    for item in corrections:
        new += await ingest(settings, "correction", item)
    for item in permissions:
        new += await ingest(settings, "permission", item)
    return new


async def run_poller(settings: dict, interval: int | None = None) -> None:
    interval = interval or int(settings.get("ATTENDANCE_POLL_SECONDS", "30"))
    while True:
        try:
            await poll_once(settings)
        except httpx.HTTPError as exc:
            # The attendance server being down or slow (dev restart, route compilation) is
            # expected and self-heals on the next tick, so keep it to one concise line
            # instead of a full traceback that would spam the log every interval.
            log.warning("external poll failed (%s: %s); retrying in %ss",
                        type(exc).__name__, _describe(exc), interval)
        except Exception:
            log.exception("external poll failed")
        await asyncio.sleep(interval)


async def run_resend(settings: dict) -> None:
    while True:
        try:
            await resend_unsent_alerts(settings)
        except Exception:
            log.exception("external resend pass failed")
        await asyncio.sleep(int(settings.get("RESEND_INTERVAL_SECONDS", "60")))