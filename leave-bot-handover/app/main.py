"""Entry point: python -m app.main. Config + DB + seed + FastAPI + Telegram polling + alert resend loop + outbox worker."""
import asyncio
import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from app import db, external, telegram_bot
from app.config import load_settings
from app.outbox import run_outbox
from app.intake import run_resend
from seed.seed_data import seed

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the bot token in the URL
SETTINGS = load_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # On Vercel (serverless) there is no writable filesystem and no always-on
    # process: SQLite can't open its file and the Telegram pollers would run
    # forever, so the invocation crashes with FUNCTION_INVOCATION_FAILED.
    # Detect Vercel (it sets VERCEL=1) and serve /health only. On Render / a
    # real always-on host VERCEL is unset, so the full bot runs as before.
    if os.environ.get("VERCEL"):
        logging.info("Running on Vercel (serverless): health-only; SQLite and Telegram pollers disabled.")
        yield
        return
    conn = db.connect(SETTINGS["DATABASE_URL"])
    db.init_db(conn)
    if SETTINGS.get("SEED_SAMPLE_DATA") == "1":  # fake roster for local trials only; real roster: HANDOVER.md R1
        seed(conn)
    conn.close()
    await telegram_bot.start(SETTINGS)
    tasks = []
    # The correction / permission reviewer is the qr-scan Next.js app's job now: it
    # posts the alert the moment a request is created and handles Approve / Reject
    # via its webhook. Running the leave-bot's own poller here would post the SAME
    # request a second time, so it only runs when explicitly re-enabled.
    if SETTINGS.get("EXTERNAL_REVIEW_ENABLED") == "1":
        tasks.append(asyncio.create_task(external.run_poller(SETTINGS)))
        tasks.append(asyncio.create_task(external.run_resend(SETTINGS)))
    # The leave-request flow needs the login bot; only run it when that bot is configured.
    if SETTINGS.get("TELEGRAM_BOT_TOKEN"):
        tasks.append(asyncio.create_task(run_resend(SETTINGS)))
        tasks.append(asyncio.create_task(run_outbox(SETTINGS)))
    if not tasks:
        logging.info("leave-bot has no enabled background workers (external review disabled, no login bot).")
    yield
    for t in tasks:
        t.cancel()
    await telegram_bot.stop()


app = FastAPI(title="leave-bot", lifespan=lifespan)
app.state.settings = SETTINGS


@app.get("/health")
def health():
    return {"ok": True}


if __name__ == "__main__":
    # Bind 0.0.0.0 so hosting platforms (Render, Railway, etc.) can reach the
    # /health endpoint. Render sets $PORT; fall back to BOT_PORT locally.
    port = int(os.environ.get("PORT", SETTINGS.get("BOT_PORT", "8010")))
    uvicorn.run(app, host="0.0.0.0", port=port)
