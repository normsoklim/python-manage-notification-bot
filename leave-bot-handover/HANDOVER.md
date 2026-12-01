# Handover

## 1. What this is

The Telegram approval part of leave requests: Approve and Reject buttons for the manager, the check that only the
manager can decide, an optional notice in the team channel, a retried and duplicate-safe call to the attendance
system, and an audit log. Requests are meant to come **from the attendance system's own leave tab**.

## 2. What you receive, and what you don't

You receive the source code, 43 tests, a demo script, and these documents.

You do **not** receive a running bot. A Telegram bot is its token, and none is included: run this code with a new
token from BotFather, or with your existing attendance bot's token (see Q8). There is also no database, no real
data, and no linked Telegram accounts.

## 3. What to do next

1. **Read and run it (about 30 minutes).** Follow `README.md`: install, run the tests, run `python -m tests.demo_flow`.
   This shows exactly what the bot does without any accounts.
2. **Decide where it lives (Q8).** Either run it as its own service with its own bot token, or move the Telegram
   approval code into your existing attendance bot. Do not run two programs on the same token.
3. **Connect intake (Q1).** Make the attendance system hand each new leave request to `intake.receive()` in
   `app/intake.py`: from a webhook, by polling your API for pending requests, or by your bot calling it directly.
   The fields it needs are in `IncomingRequest` in the same file.
4. **Connect the decision (Q2 to Q5).** Today an approval calls an *assumed* `POST /api/leave` that creates a leave
   record, and a rejection sends nothing. Since the request already lives in your system, change
   `app/attendance_client.py` (and `enqueue_attendance` in `app/decisions.py`) so that **both** approve and reject
   update the existing request. Update `tests/fake_attendance.py` to your real API first, then the code, then the tests.
5. **Replace the fake roster (Q6, Q7).** Load employees and who approves whom from your system instead of
   `seed/seed_data.py`. If your requests already carry the employee ID, the email matching can go.
6. **Link approvers properly (Q9).** Replace the `/start` shortcut so every approver can link their Telegram account.
   Each approver then sends `/start` to the bot once.
7. **Avoid double alerts (Q8).** If your bot already sends an alert for new requests, keep one message, not two.
8. **Configure and host (Q10, Q11).** Fill in `.env`, add the bot to the team channel, choose hosting, and back up the database.
9. **Trial on test data**, then go live.

## 4. Known gaps

1. **Intake is not connected.** Nothing calls `intake.receive()` yet.
2. **The decision call is a guess.** Approval creates a leave record through an assumed API, and rejection writes
   nothing to the attendance system (step 4).
3. **Only one approver can link Telegram.** `/start` binds only the account whose ID equals `DEV_TELEGRAM_CHAT_ID`,
   and only to employee `E001` (`app/telegram_bot.py`, `on_start`). Anyone else gets "Not registered."
4. **The employee roster is fake** (`seed/seed_data.py`, loaded only if `SEED_SAMPLE_DATA=1`).
5. **Validation may duplicate yours.** The overlap check only sees this bot's own database. If your system already
   validates requests, most of `app/validation.py` can go.
6. **No deployment files** and no monitoring beyond logs and the dev chat.

## 5. Shortcuts in the code

`grep -rn "shortcut:" app` lists them.

| Where | Shortcut | Upgrade when |
|---|---|---|
| `app/intake.py:4` | Nothing calls `receive()` (gap 1) | First |
| `app/telegram_bot.py:149` | Prototype mapping by Telegram ID in `on_start` (gap 3) | Before more than one approver exists |
| `app/attendance_client.py:21` | HTTP 409 counts as success only if the body says `{"error": "duplicate"}` | Once your API's repeat-call response is known (Q4) |
| `app/intake.py:17` | Time zone hard-coded to `Asia/Phnom_Penh` | If the company's zone differs |
| `app/db.py:8`, `app/models.py:2` | SQLite only | When hosting for real (Q11) |
| `app/telegram_bot.py:80` | A failed team channel post is logged, never retried | If channel notices must be reliable |
| `app/telegram_bot.py:18` | Per-request locks are never freed | Only at very high volume |
| `app/validation.py` | Date window of 30 days back and 365 ahead is a placeholder | After asking HR (Q12) |
| `seed/seed_data.py` | Leave types and their codes are guesses | After Q6 |

## 6. Open questions

**Attendance system**
- **Q1. Intake.** How should the bot learn about a new request: a webhook when one is created, an API listing
  pending requests, or your bot calling this code? What fields does a request have, and what is its unique ID?
  (The bot uses that ID to avoid storing a request twice, and in its idempotency key.)
- **Q2. Writing the decision.** Which endpoint marks a request approved or rejected, and with which fields (who
  decided, when, a note)?
- **Q3. Authentication.** How does the bot call your API (token type, who issues it, expiry)?
- **Q4. Repeated calls.** If the bot sends the same decision twice (after a lost response), what happens? Does the
  API accept an `Idempotency-Key` header, and what does it return for a repeat? The bot assumes HTTP 409 with
  `{"error": "duplicate"}`.
- **Q5. Errors.** Which errors mean "try later" and which mean "never will work"? The bot retries 5xx, 401, 403, 408,
  429 and network errors after 1, 5, 15 and 60 minutes, and fails at once on other 4xx.
- **Q6. IDs and codes.** Does a request carry the employee's attendance ID? What are the real leave types?
- **Q7. Roster.** Where do employees and their approvers come from, and how is that kept current?

**Telegram**
- **Q8. Which bot.** New token, or your existing attendance bot? Two programs must not poll one token: both lose
  messages. If your bot already alerts on new requests, which message should carry the buttons?
- **Q9. Approvers.** Who may approve whom, and how should their Telegram accounts be linked: directory lookup or
  one-time codes? A bot cannot message someone who has never sent it `/start`.
- **Q10. Team channel.** What is its chat ID (`TEAM_CHAT_ID`, negative, often `-100...`), and may leave reasons be
  posted there?

**Operations**
- **Q11. Hosting.** Where does it run, where does the database live, who backs it up, and who reads the dev-chat alerts?
- **Q12. HR rules.** How far back and ahead may a request start? Does your system already check overlaps?

## 7. Behaviour the tests protect

- Only the approver linked to a request can decide it. Everyone else sees "Not authorized" and the tap is logged.
- A decision is final: tapping again says "Already decided".
- The same request handed over twice is stored and alerted once.
- An approval reaches the attendance API exactly once, even after crashes or retries.
- A failed attendance call is retried, then marked failed and reported to the manager and the dev chat.
- A manager who has not sent `/start` gets the alert as soon as they do. An alert that failed to send is resent.
- Invalid requests (unknown email, bad dates, overlap) go to the dev chat, never to the manager.
- With `TEAM_CHAT_ID` set, the channel gets a notice and the result, never buttons.
