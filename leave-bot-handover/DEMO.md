# Demo: one leave request, start to finish

Run it yourself (no tokens, no network):

```
.venv/bin/python -m tests.demo_flow
```

This is what it prints. Telegram is a recording object and the attendance API is the fake in `tests/`.

## 1. The attendance system hands a request to the bot

```json
{"source_id": "REQ-1001", "email": "sok.dara@test.local", "leave_type": "Annual",
 "start_date": "2026-12-01", "end_date": "2026-12-03", "reason": "family event"}
```

In the real setup this call is not connected yet (`HANDOVER.md` Q1).

## 2. The bot messages the manager privately

```
🟡 Leave request #1
Sok Dara, Annual leave
1 Dec to 3 Dec 2026 (3 days)
Reason: family event
[Approve] [Reject]
```

## 3. Someone who is not the manager taps Approve

They see a "Not authorized" popup. The request stays `pending`, and the attempt is logged.

## 4. The manager taps Approve

The message gains `Approving...` and the buttons disappear. The request becomes `approved`.

## 5. The bot calls the attendance API

One call with the idempotency key `leave-bot-REQ-1001`:

```json
{"idempotency_key": "leave-bot-REQ-1001", "employee_id": "E101", "leave_type": "ANNUAL",
 "start_date": "2026-12-01", "end_date": "2026-12-03", "note": "family event"}
```

The manager's message ends with `Approved by you at 14:19. Recorded in attendance.`

## 6. Running the worker again

Nothing is sent again, so there is no duplicate.
