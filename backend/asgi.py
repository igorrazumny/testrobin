"""ASGI entrypoint (REQ-589).

Thin wiring: wrap backend.main:app with the architecture-subdomain host router so
architecture.testrobin.ai serves the architecture page at its ROOT (clean URL, no
/architecture/ suffix). The page also stays reachable at /architecture on every host
via the normal dashboard static mount.

The routing logic + its tests live in backend.arch_subdomain (main.py is at the
1500-line file-size cap, and is not importable under test). The container entrypoint
(Dockerfile CMD) points uvicorn at `backend.asgi:app`. For testrobin.ai (and any
non-architecture host) this is a pure pass-through — identical to backend.main:app.
"""
from pathlib import Path

from backend.arch_subdomain import make_app
from backend.main import app as _app

_ARCH_INDEX = Path(__file__).resolve().parent.parent / "dashboard" / "architecture" / "index.html"

app = make_app(_app, _ARCH_INDEX)
