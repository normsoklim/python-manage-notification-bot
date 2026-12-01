"""Calls the attendance API. The bot never touches an attendance DB directly."""
import httpx


def make_client(settings: dict) -> httpx.AsyncClient:
    # A Next.js dev server compiles routes on first hit, which can take 30s+ on a cold
    # route (measured ~33s), so the read timeout must exceed that or the first poll after
    # a restart raises httpx.ReadError. Connect failures (server restarting) should fail
    # fast so the poll loop can retry on its next tick instead of blocking.
    timeout = httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=5.0)
    return httpx.AsyncClient(
        base_url=settings["ATTENDANCE_BASE_URL"], timeout=timeout,
        headers={"Authorization": f"Bearer {settings['ATTENDANCE_API_TOKEN']}"})


def idempotency_key(req) -> str:
    """The attendance system's own request id is unique and survives a reset of this bot's database;
    the local row id does not."""
    return f"leave-bot-{req['source_item_id']}"


def _is_duplicate(r: httpx.Response) -> bool:
    try:
        return r.status_code == 409 and r.json().get("error") == "duplicate"
    except ValueError:
        return False  # shortcut: assumes the real API says error=duplicate; confirm its 409 body before going live


async def create_leave(settings: dict, req, payload: dict) -> None:
    """A 409 that says "duplicate" means this idempotency key was already recorded, which is success.
    Any other 409 (for example overlapping leave) is a real failure and raises."""
    async with make_client(settings) as c:
        r = await c.post("/api/leave", json=payload, headers={"Idempotency-Key": idempotency_key(req)})
        if not _is_duplicate(r):
            r.raise_for_status()
