"""In-process stand-in for the attendance API, for the tests only (called through httpx's ASGI transport).

It encodes the contract the bot ASSUMES. Replace it with the real API's behaviour once that is known
(see HANDOVER.md, questions Q2 to Q5). POST /api/leave check order: auth (401) -> reject-next (422)
-> missing key (400) -> duplicate key (409, body {"error": "duplicate"}) -> create (201).
"""
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from tests.fake_common import install_fail_next

TOKEN = "test-attendance-token"
RECORDS: dict[str, dict] = {}  # idempotency key -> record
EVENTS: list[dict] = []        # every call that reached a decision, oldest first


def _event(key, outcome, status, detail) -> None:
    EVENTS.append({"at": datetime.now(timezone.utc).isoformat(), "key": key or "(none)", "outcome": outcome,
                   "status": status, "detail": detail})


app = FastAPI(title="fake-attendance")
install_fail_next(app, on_fail=lambda req: req.url.path == "/api/leave" and _event(
    req.headers.get("idempotency-key"), "error", 500, "forced by /admin/fail-next"))
app.state.reject_next = None  # reason string when armed


class Leave(BaseModel):
    employee_id: str
    leave_type: str
    start_date: str
    end_date: str
    note: str = ""


def _auth(authorization: str | None = Header(None)):
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bad or missing bearer token")


@app.post("/api/leave", dependencies=[Depends(_auth)])
def create_leave(body: Leave, idempotency_key: str | None = Header(None)):
    if (reason := app.state.reject_next) is not None:
        app.state.reject_next = None
        _event(idempotency_key, "rejected", 422, reason)
        return JSONResponse({"error": {"code": "rejected", "message": reason}}, status_code=422)
    if not idempotency_key:
        raise HTTPException(400, "Idempotency-Key header required")
    if idempotency_key in RECORDS:
        _event(idempotency_key, "duplicate", 409, f"already recorded as {RECORDS[idempotency_key]['id']}")
        return JSONResponse({"error": "duplicate", "id": RECORDS[idempotency_key]["id"]}, status_code=409)
    rec = {"id": f"att-{len(RECORDS) + 1}", "idempotency_key": idempotency_key,
           "at": datetime.now(timezone.utc).isoformat(), **body.model_dump()}
    RECORDS[idempotency_key] = rec
    _event(idempotency_key, "created", 201, rec["id"])
    return JSONResponse(rec, status_code=201)


@app.post("/admin/reject-next")
def reject_next(reason: str = "overlaps existing leave"):
    app.state.reject_next = reason
    return {"reject_next": reason}


@app.get("/admin/records")
def records():
    return list(RECORDS.values())


# --- Corrections and permissions (app/external.py) ---------------------------------------------------------------------------
# These mirror the read shape the bot expects and record every PATCH so tests can assert the decision was written back.
CORRECTIONS: dict[str, dict] = {}
PERMISSIONS: dict[str, dict] = {}
PATCHES: list[dict] = []  # {kind, id, status, actorRole, actorName}


@app.get("/api/v1/attendance-corrections", dependencies=[Depends(_auth)])
def list_corrections():
    return list(CORRECTIONS.values())


@app.patch("/api/v1/attendance-corrections", dependencies=[Depends(_auth)])
async def patch_correction(body: dict):
    item = CORRECTIONS.get(body.get("id"))
    if item is None:
        raise HTTPException(404, "Correction not found.")
    item["status"] = body.get("status")
    PATCHES.append({"kind": "correction", **body})
    return {"corrections": list(CORRECTIONS.values())}


@app.get("/api/v1/permissions", dependencies=[Depends(_auth)])
def list_permissions():
    return list(PERMISSIONS.values())


@app.patch("/api/v1/permissions", dependencies=[Depends(_auth)])
async def patch_permission(body: dict):
    item = PERMISSIONS.get(body.get("id"))
    if item is None:
        raise HTTPException(404, "Permission request not found.")
    item["status"] = body.get("status")
    PATCHES.append({"kind": "permission", **body})
    return {"snapshot": list(PERMISSIONS.values())}
