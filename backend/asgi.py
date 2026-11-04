"""ASGI entrypoint (REQ-589, REQ-063).

Thin wiring: wrap backend.main:app with the architecture-subdomain host router so
architecture.testrobin.ai serves the architecture page at its ROOT (clean URL, no
/architecture/ suffix). The page also stays reachable at /architecture on every host
via the normal dashboard static mount. Outside that, /mcp/<secret> is TestRobin's MCP
server (REQ-063); with no secret configured there is no MCP address.

The routing logic + its tests live in backend.arch_subdomain and backend.mcp_server
(main.py is at the 1500-line file-size cap, and is not importable under test). The
container entrypoint (Dockerfile CMD) points uvicorn at `backend.asgi:app`. For
testrobin.ai (and any non-architecture host) every other request is a pure
pass-through — identical to backend.main:app.
"""
from pathlib import Path

from backend import mcp_server
from backend.arch_subdomain import make_app
from backend.main import app as _app

_ARCH_INDEX = Path(__file__).resolve().parent.parent / "dashboard" / "architecture" / "index.html"

app = mcp_server.mount(make_app(_app, _ARCH_INDEX), mcp_server.main_backend)
