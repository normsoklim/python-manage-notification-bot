"""Failure injection shared by the test fakes."""
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


def install_fail_next(app: FastAPI, on_fail=None) -> None:
    """Add POST /admin/fail-next?count=N: the next N non-admin calls return 500."""
    app.state.fail_next = 0

    @app.middleware("http")
    async def _fail_if_armed(request: Request, call_next):
        if app.state.fail_next > 0 and not request.url.path.startswith("/admin"):
            app.state.fail_next -= 1
            if on_fail:
                on_fail(request)
            return JSONResponse(
                {"error": {"code": "InternalServerError", "message": "forced by /admin/fail-next"}},
                status_code=500,
            )
        return await call_next(request)

    @app.post("/admin/fail-next")
    def fail_next(count: int = 1):
        app.state.fail_next = count
        return {"fail_next": count}
