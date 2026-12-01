"""Outbox worker: pushes decisions to attendance (and later the list) with retries. Safe to restart at any point:
attendance is idempotent by Idempotency-Key."""
import asyncio
import json
import logging

import httpx

from app import attendance_client, db, decisions, telegram_bot

log = logging.getLogger(__name__)
RETRY_MINUTES = [1, 5, 15, 60]  # wait after failed attempt 1..4; attempt 5 failing is final
KIND_LABEL = {"attendance_create": "Attendance record"}


def _is_permanent(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return 400 <= code < 500 and code not in (401, 403, 408, 429)  # 401/403 = token/config problem: retry, don't fail the leave
    return False


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            msg = exc.response.json()["error"]["message"]
        except Exception:
            msg = exc.response.text[:200]
        return f"HTTP {exc.response.status_code}: {msg}"
    return str(exc) or type(exc).__name__


async def _execute(settings, job, req) -> None:
    payload = json.loads(job["payload"])
    if job["kind"] == "attendance_create":
        await attendance_client.create_leave(settings, req, payload)
        return
    raise ValueError(f"unknown job kind {job['kind']!r}")


async def _on_error(settings, conn, job, req, exc) -> None:
    attempts, err = job["attempts"] + 1, _describe(exc)
    if not _is_permanent(exc) and attempts <= len(RETRY_MINUTES):
        conn.execute("UPDATE leave_outbox SET attempts = ?, last_error = ?, next_try_at = datetime('now', ?) "
                     "WHERE id = ?", (attempts, err, f"+{RETRY_MINUTES[attempts - 1]} minutes", job["id"]))
        db.audit(conn, req["id"], "outbox", "job_retry", {"job": job["id"], "attempt": attempts, "error": err})
        conn.commit()
        return
    # Final failure: a finished job with last_error set means "failed".
    conn.execute("UPDATE leave_outbox SET attempts = ?, last_error = ?, done_at = datetime('now') WHERE id = ?",
                 (attempts, err, job["id"]))
    conn.execute("UPDATE leave_requests SET status = 'failed' WHERE id = ?", (req["id"],))
    db.audit(conn, req["id"], "outbox", "job_failed", {"job": job["id"], "kind": job["kind"], "error": err,
                                                       "previous_status": req["status"]})
    conn.commit()
    await telegram_bot.notify_failed(settings, req["id"], f"{KIND_LABEL.get(job['kind'], job['kind'])} failed: {err}")


async def _process(settings, conn, job) -> bool:
    """Returns False if the job was skipped instead of attempted."""
    req = decisions.load_request(conn, job["request_id"])
    try:
        await _execute(settings, job, req)
    except Exception as exc:
        await _on_error(settings, conn, job, req, exc)
        return True
    conn.execute("UPDATE leave_outbox SET attempts = attempts + 1, last_error = NULL, done_at = datetime('now') "
                 "WHERE id = ?", (job["id"],))
    db.audit(conn, req["id"], "outbox", "job_done", {"job": job["id"], "kind": job["kind"]})
    conn.commit()
    unfinished = conn.execute("SELECT COUNT(*) FROM leave_outbox WHERE request_id = ? "
                              "AND (done_at IS NULL OR last_error IS NOT NULL)", (req["id"],)).fetchone()[0]
    if unfinished == 0:
        await telegram_bot.notify_completed(settings, req["id"])
    return True


async def run_once(settings: dict) -> int:
    """Run every job that is due. Returns how many were attempted (skipped or cancelled ones do not count)."""
    conn = db.connect(settings["DATABASE_URL"])
    try:
        jobs = conn.execute("SELECT * FROM leave_outbox WHERE done_at IS NULL AND next_try_at <= datetime('now') "
                            "ORDER BY id LIMIT 20").fetchall()
        return sum([await _process(settings, conn, job) for job in jobs])
    finally:
        conn.close()


async def run_outbox(settings: dict, interval: int = 5) -> None:
    while True:
        try:
            await run_once(settings)
        except Exception:
            log.exception("outbox pass failed")
        await asyncio.sleep(interval)
