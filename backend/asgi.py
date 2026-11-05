"""ASGI entrypoint (REQ-589, REQ-063, REQ-064, REQ-596).

Thin wiring: wrap backend.main:app with the architecture-subdomain host router so
architecture.testrobin.ai serves the architecture page at its ROOT (clean URL, no
/architecture/ suffix). The page also stays reachable at /architecture on every host
via the normal dashboard static mount. Outside that, /mcp/<secret> is TestRobin's MCP
server (REQ-063), and /.well-known/agent-card.json with /a2a is its A2A agent
(REQ-064); with no secret or key configured, that way in does not exist. Both share one
Runner (backend.agent_runs), so one test runs at a time across MCP and A2A. Outermost,
/traces and /sessions need a valid login on every host (REQ-596, backend.login_guard).

The routing logic + its tests live in backend.arch_subdomain, backend.mcp_server,
backend.a2a_server and backend.login_guard (main.py is at the 1500-line file-size cap,
and is not importable under test). The container entrypoint (Dockerfile CMD) points uvicorn at
`backend.asgi:app`. For testrobin.ai (and any non-architecture host) every other
request is a pure pass-through — identical to backend.main:app.
"""
from pathlib import Path

from backend import a2a_server, login_guard, mcp_server
from backend.agent_runs import shared_runner
from backend.arch_subdomain import make_app
from backend.main import app as _app

_ARCH_INDEX = Path(__file__).resolve().parent.parent / "dashboard" / "architecture" / "index.html"

app = make_app(_app, _ARCH_INDEX)
app = a2a_server.mount(app, shared_runner, version=_app.version)
app = mcp_server.mount(app, shared_runner)
app = login_guard.mount(app)
