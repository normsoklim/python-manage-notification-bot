"""Vercel serverless entrypoint: health only (pure WSGI, zero dependencies).

Why WSGI and not FastAPI:
  Vercel's Python runtime calls the module-level `app` as a WSGI callable
  (sync: app(environ, start_response)). FastAPI is ASGI (async), so handing a
  bare FastAPI/ASGI object to Vercel raises on the first call and the platform
  reports "500 FUNCTION_INVOCATION_FAILED". A plain WSGI function avoids that
  mismatch entirely and needs no third-party packages, so the build can't fail
  on an import either.

The leave-bot's real work (Telegram polling, the outbox worker and the resend
loop in app/main.py) needs an ALWAYS-ON host — see render.yaml. Vercel runs
short-lived, stateless functions, so this entrypoint only answers /health and
never starts those background workers.

Deploy the always-on bot on Render (render.yaml) for real functionality.
"""

# Vercel's Python runtime imports this module and calls `app` as WSGI.
def app(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    if path not in ("/", "/health"):
        body = b'{"ok": false, "error": "not found"}'
        start_response("404 Not Found", [("Content-Type", "application/json")])
        return [body]

    body = (
        b'{"ok": true, "service": "leave-bot", "mode": "vercel-health-only", '
        b'"note": "Background workers (Telegram polling) run on Render, not Vercel."}'
    )
    start_response("200 OK", [("Content-Type", "application/json")])
    return [body]