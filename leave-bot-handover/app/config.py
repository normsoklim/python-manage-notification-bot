"""Loads .env + environment. Fails fast if a required variable is missing or still a placeholder."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Only the attendance API + DB are always required. The Telegram bots are optional so
# the leave-bot can run with just the dedicated correction / permission bots (no login bot).
REQUIRED = [
    "ATTENDANCE_BASE_URL", "ATTENDANCE_API_TOKEN", "DATABASE_URL",
]


def load_env() -> dict:
    """Real environment wins over .env. Inline ' # comments' are stripped."""
    env = {}
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #")[0].strip()
    return {**env, **os.environ}


def load_settings() -> dict:
    env = load_env()
    bad = [k for k in REQUIRED if not env.get(k) or env[k].startswith("replace-")]
    if bad:
        sys.exit(f"Config error: set these in .env (see .env.example): {', '.join(bad)}")
    env.setdefault("BOT_PORT", "8010")
    env.setdefault("RESEND_INTERVAL_SECONDS", "60")
    if not env["RESEND_INTERVAL_SECONDS"].isdigit():
        sys.exit("Config error: RESEND_INTERVAL_SECONDS must be a whole number")
    # Corrections / permissions poller (app/external.py). All optional.
    env.setdefault("ATTENDANCE_POLL_SECONDS", "30")
    env.setdefault("ATTENDANCE_ACTOR_ROLE", "boss")      # boss | hr | super_admin, required by the PATCH endpoints
    env.setdefault("ATTENDANCE_ACTOR_NAME", "Telegram Bot")
    if not env["ATTENDANCE_POLL_SECONDS"].isdigit():
        sys.exit("Config error: ATTENDANCE_POLL_SECONDS must be a whole number")
    # The qr-scan Next.js app posts the correction / permission alert itself (one
    # message). For the Approve / Reject buttons to work on a LOCAL setup (no public
    # webhook URL for the app), the leave-bot must POLL the bot token to receive the
    # taps — so keep EXTERNAL_REVIEW_ENABLED="1". To stop the leave-bot from ALSO
    # posting the alert (which would duplicate the app's message), keep
    # EXTERNAL_SEND_ALERTS="0": the bot then only answers taps, never sends.
    env.setdefault("EXTERNAL_REVIEW_ENABLED", "1")
    if env["EXTERNAL_REVIEW_ENABLED"] not in ("0", "1"):
        sys.exit("Config error: EXTERNAL_REVIEW_ENABLED must be 0 or 1")
    env.setdefault("EXTERNAL_SEND_ALERTS", "0")
    if env["EXTERNAL_SEND_ALERTS"] not in ("0", "1"):
        sys.exit("Config error: EXTERNAL_SEND_ALERTS must be 0 or 1")
    return env
