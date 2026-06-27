"""ASGI entrypoint (REQ-589).

Wraps backend.main:app so the architecture page is served at the ROOT of the
`architecture.*` subdomain (architecture.testrobin.ai -> the page, no /architecture/
suffix). The page also stays reachable at /architecture on every host via the normal
dashboard static mount.

Why a wrapper and not a main.py middleware: backend/main.py is at the 1500-line
file-size cap, so this host-routing lives in its own small module. The container
entrypoint (Dockerfile CMD) points uvicorn at `backend.asgi:app`.

For any host that is not `architecture.*`, or any path other than "/", this is a
pure pass-through to the real app (negligible overhead).
"""
from pathlib import Path

from starlette.responses import FileResponse

from backend.main import app as _app

_ARCH_INDEX = Path(__file__).resolve().parent.parent / "dashboard" / "architecture" / "index.html"


async def app(scope, receive, send):
    if scope.get("type") == "http":
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1").split(":")[0].lower()
        if host.startswith("architecture.") and scope.get("path") == "/" and _ARCH_INDEX.is_file():
            await FileResponse(str(_ARCH_INDEX))(scope, receive, send)
            return
    await _app(scope, receive, send)
