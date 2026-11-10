"""ASGI entrypoint (REQ-589, REQ-063, REQ-064, REQ-596).

Thin wiring: wrap backend.main:app with the architecture-subdomain host router so
architecture.testrobin.ai serves the architecture page at its ROOT (clean URL, no
/architecture/ suffix). The page also stays reachable at /architecture on every host
via the normal dashboard static mount. Outside that, /mcp/<secret> is TestRobin's MCP
server (REQ-063), and /.well-known/agent-card.json with /a2a is its A2A agent
(REQ-064); with no secret or key configured, that way in does not exist. Both share one
Runner (backend.agent_runs), so one test runs at a time across MCP and A2A. Around the app itself, inside
all of these, the gate has TestRobin's task protected before an HTTP start (REQ-594 step 3c,
backend.task_protection; off unless TASK_PROTECTION is observe). Then the live demo
(REQ-598, backend.demo): /demo and /demo/enter exist, and a request with the demo user's login
may only read what the demo shows, prepare and start a pre-filled test headless within the caps,
and stop a run; everything else of the demo user is refused. Then /traces and /sessions need a
valid login on every host (REQ-596, backend.login_guard). Then the lifecycle controller's read-only
/_control/ paths, which need its own credential (REQ-594 step 3a, backend.control), and the record of a
person's use (backend.activity). Outermost, only a request that came through TestRobin's own
CloudFront distribution reaches any of it (REQ-594 clause 6, backend.origin_guard), except the load
balancer's health checks from inside the VPC. Every other request passes.

The routing logic + its tests live in backend.arch_subdomain, backend.mcp_server,
backend.a2a_server, backend.login_guard and backend.demo (main.py is at the 1500-line
file-size cap, and is not importable under test). The container entrypoint (Dockerfile CMD) is
backend.serve, which serves this `app` (REQ-594 phase 2). For testrobin.ai (and any non-architecture
host) every other request is a pure pass-through — identical to backend.main:app.
"""
from pathlib import Path

from backend import a2a_server, activity, control, demo, login_guard, mcp_server, origin_guard, task_protection
from backend.agent_runs import shared_runner
from backend.arch_subdomain import make_app
from backend.main import app as _app

_ARCH_INDEX = Path(__file__).resolve().parent.parent / "dashboard" / "architecture" / "index.html"

app = make_app(_app, _ARCH_INDEX)
app = task_protection.mount(app)   # REQ-594 step 3c: innermost, so inside the demo's guard
app = a2a_server.mount(app, shared_runner, version=_app.version)
app = mcp_server.mount(app, shared_runner)
app = demo.mount(app)
app = login_guard.mount(app)
app = control.mount(app)
app = activity.mount(app)
app = origin_guard.mount(app)
