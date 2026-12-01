"""Vercel serverless entrypoint: health only.

The leave-bot's real work (Telegram polling, the outbox worker and the resend
loop in app/main.py) needs an ALWAYS-ON host — see render.yaml. Vercel runs
short-lived, stateless functions, so starting those background workers there
crashes the invocation with "500 FUNCTION_INVOCATION_FAILED".

This module therefore does NOT import app.main (which would connect to SQLite,
require the attendance env vars, and launch infinite polling loops). It exposes
a tiny ASGI app that only answers /health, so the Vercel URL returns 200.

Deploy the always-on bot on Render (render.yaml) for real functionality.
"""
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="leave-bot (vercel health)", docs_url=None, redoc_url=None)


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True, "mode": "vercel-health-only"})


@app.get("/")
def root() -> JSONResponse:
    # The health check and the browser both land here; keep it a 200, never a 500.
    return JSONResponse(
        {
            "ok": True,
            "service": "leave-bot",
            "mode": "vercel-health-only",
            "note": "Background workers (Telegram polling) run on Render, not Vercel.",
            "health": "/health",
        }
    )