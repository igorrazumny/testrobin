"""REQ-596: TestRobin's trace export and session list need a login.

GET /traces, /traces/<run id> and /sessions answered anyone (found 2026-10-13). This
wrapper sits in front of backend.main, which is over the 1500-line cap, and lets a
request to those paths through only with a valid TestRobin login, checked exactly as
the protected routes check it (backend.auth_local.get_current_user). Otherwise it gets
the app's usual answer for a missing or bad login: the 401 and body FastAPI gives for
that check's HTTPException. Every other request, and every non-HTTP event (lifespan,
websocket), passes through unchanged. Without a database the check lets everyone in,
as it does for every route (local development).
"""
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

PREFIXES = ("/traces", "/sessions")


def guarded(path):
    """True for /traces and /sessions themselves and for anything below them."""
    return any(path == p or path.startswith(p + "/") for p in PREFIXES)


def _authorization(scope):
    """The first Authorization header as the routes see it (Starlette decodes latin-1)."""
    for name, value in scope.get("headers") or []:
        if name.lower() == b"authorization":
            return value.decode("latin-1")
    return None


def mount(inner, check=None):
    """Require a login for the guarded paths; `check` is get_current_user unless a test injects one."""
    if check is None:
        from backend.auth_local import get_current_user as check

    async def app(scope, receive, send):
        if scope["type"] == "http" and guarded(scope.get("path", "")):
            try:
                await run_in_threadpool(check, _authorization(scope))  # it may read the user from the database
            except HTTPException as refused:
                await JSONResponse({"detail": refused.detail}, status_code=refused.status_code,
                                   headers=refused.headers)(scope, receive, send)
                return
        await inner(scope, receive, send)

    return app
