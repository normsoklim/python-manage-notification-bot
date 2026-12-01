# Leave approval bot (Telegram approve / reject)

Adds **Approve** and **Reject** buttons in Telegram to leave requests that already exist in the attendance system.
The manager decides in a private chat with the bot; an optional team channel (admins, HR, the boss) sees a plain
notice and the result. **Status: working prototype, not yet connected to the attendance system.**
Start with `HANDOVER.md`, section 3 ("What to do next").

## The flow

```
attendance system: employee creates a leave request
      |
      v   NOT CONNECTED YET: something must call intake.receive()  (HANDOVER.md Q1)
 bot validates and stores the request in its own DB                   (app/intake.py, app/validation.py)
      |
      v
 manager's private Telegram chat: request + [Approve] [Reject]        (app/telegram_bot.py)
      |   optional: plain notice and decision line in the team channel (TEAM_CHAT_ID)
      v   only the manager's Telegram account can decide               (app/decisions.py)
 outbox job -> attendance API, with an idempotency key, retried on failure   (app/outbox.py, app/attendance_client.py)
```

A runnable transcript of this flow is in `DEMO.md` (`python -m tests.demo_flow`).

## Attendance corrections & permissions

Besides leave requests, the bot now also pulls **attendance corrections** and **permission requests** from the
attendance API and alerts Telegram with **Approve** / **Reject** buttons. A tap PATCHes the existing request back
(`app/external.py`). It polls `GET /api/v1/attendance-corrections` and `GET /api/v1/permissions` every
`ATTENDANCE_POLL_SECONDS` (default 30) and only alerts items whose `status` is `pending`. Configure the target chat
with `REVIEW_CHAT_ID` (falls back to `TEAM_CHAT_ID`, then `DEV_TELEGRAM_CHAT_ID`) and the reviewer identity with
`ATTENDANCE_ACTOR_ROLE` / `ATTENDANCE_ACTOR_NAME`.

## Layout

| Path | What it does |
|---|---|
| `app/main.py` | Entry point: database, Telegram polling, alert resend loop, outbox worker, corrections/permissions poller, plus `/health` |
| `app/intake.py` | `receive()`: the single entry point for a new leave request; resends alerts that failed to send |
| `app/validation.py` | Checks a leave request before asking the manager (employee known, dates sane, no overlap) |
| `app/telegram_bot.py`, `app/decisions.py` | Leave alerts, Approve/Reject buttons, `/start`, `/pending`, authorization, team channel posts |
| `app/external.py` | Pulls attendance corrections & permissions, alerts Telegram, writes the decision back on a tap |
| `app/outbox.py`, `app/attendance_client.py` | Sends the leave approval to the attendance API with retries and an idempotency key |
| `app/db.py`, `app/models.py` | SQLite tables (requests, employees, outbox, external requests, audit log) |
| `seed/seed_data.py` | Leave type codes and labels, plus four **fake** sample employees |
| `tests/` | 51 tests and a demo script |

## Run

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # fill in every replace-me value
.venv/bin/python -m app.main
```

Startup fails with a clear message if a required setting is missing. It starts and answers Telegram, but receives
no requests until intake is connected (`HANDOVER.md` Q1).

## Tests

```
.venv/bin/python -m pytest -q          # 43 tests, no tokens or network needed
.venv/bin/python -m tests.demo_flow    # prints the whole flow
```

- `tests/fake_attendance.py` stands in for the attendance API. It encodes an **assumed** contract (`HANDOVER.md`
  Q2 to Q5), not the real one. When the real behaviour is known, change the fake first, watch the tests fail, then
  fix the code.
- Telegram is replaced by a recording object (`FakeTelegram` in `tests/helpers.py`).

The tests show behaviour to keep: only the manager can decide, a decision is final, a request is never sent twice,
a failed attendance call is retried and finally reported, and a restart at any point loses nothing.
