"""REQ-063: TestRobin as an MCP server, so AI agents such as Claude run TestRobin tests.

Two tools over MCP's Streamable HTTP transport, answered statelessly as JSON:
  run_test(steps, title)    compiles the plain-English steps and starts a headless run
  get_test_result(test_id)  the run's status and each step's result, as short text

`mount()` serves them at /mcp/<TESTROBIN_MCP_SECRET> and passes every other request to
the app unchanged. They act as the one TestRobin user the operator names in
TESTROBIN_MCP_USER_EMAIL. The engine is reached through an injected `Backend`, so this
module never imports backend.main (which is not importable under test); `main_backend()`
wires the real one, lazily, for backend/asgi.py.
"""
import asyncio
import hmac
import logging
import os
import re
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

from backend.orchestrator import run_status_is_terminal

logger = logging.getLogger("testrobin")

APP_URL = "https://app.testrobin.ai"
SECRET_ENV, USER_ENV = "TESTROBIN_MCP_SECRET", "TESTROBIN_MCP_USER_EMAIL"
MAX_STEPS = 30
COMPILE_TIMEOUT_S = 25  # so a start answers within 30 s (REQ-063 clause 3)
MIN_SECRET_LEN = 32
NOT_FOUND = "Not found: TestRobin has no test with that id for you."

INSTRUCTIONS = (
    "TestRobin is an AI test robot. It runs UI tests written in plain English in its own "
    "browser in the cloud: it reads each step, finds what the step names on the screen by "
    "sight, acts, and checks the outcome. Start a test with run_test, then call "
    "get_test_result with its id until the test has finished."
)

RUN_TEST_DOC = """Run a UI test in TestRobin's own browser in the cloud.

TestRobin reads each step in plain English, finds what it names on the screen by sight, does it, and checks that it worked. It needs no code, selectors or coordinates.

How to write `steps`:
- Plain English, one action or check per line, at most 30 lines.
- Start by opening the page: "Open https://...".
- Name what a person sees on the page: button and link labels, field names, visible text. Never CSS selectors, XPaths, coordinates or positions such as "the third button".
- After an action that changes the page, say what should be visible: "Check that the page says '...'".
- Prefer clicking visible buttons and links, and typing into labelled fields.

Example:
Open https://shop.example.com/login
Type 'anna@example.com' into the 'Email' field
Type 'not-a-real-password' into the 'Password' field
Click 'Sign in'
Check that the page says 'Welcome, Anna'

Limits: TestRobin's browser reaches public web pages only. It cannot open localhost or private networks, and it carries nobody's login session, so a page behind a login is reached only through steps that log in. One test runs at a time.

`title` is an optional name for the test in TestRobin's run history.

Returns at once with the test's id. The test then takes about a minute or more: call get_test_result with that id until its status is completed, aborted or failed."""

GET_RESULT_DOC = """The status and step results of a test started with run_test.

Returns short text: the status (pending while TestRobin's browser starts, then running, completed, aborted or failed); for each step that has run, its text, whether it passed, and TestRobin's one-line observation or error; any warnings, such as a page that needed a login; and, once the test has finished, the address of its PDF evidence report with the screenshots. Call it again while the status is pending or running."""


@dataclass
class Backend:
    """What the tools need from the app; main_backend() provides the real one."""
    user: Callable[[], tuple]                           # -> (org id, "Bearer <token>") of the MCP user
    compile: Callable[[str, str, str], list]            # (text, title, authorization) -> steps; blocks
    start: Callable[[list, str, str, str], Awaitable]   # (steps, title, text, authorization) -> run id
    runs: dict                                          # run id -> ExecutionRun (orchestrator.active_runs)
    evidence: dict                                      # run id -> EvidenceRecord (evidence.active_evidence)


def _lines(text):
    """The steps as the dashboard's compiler reads them: one per non-empty line."""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _one_line(text):
    return " ".join(str(text or "").split())


def _value(status):
    return getattr(status, "value", status)


def _describe(run):
    """A run as short text: status, one line per step that has run, warnings, report."""
    done = run_status_is_terminal(run.status)
    head = f"Test {run.run_id} ({_one_line(run.title)}): {_value(run.status)}"
    if run.status_message and _value(run.status) != "completed":
        head += f". {_one_line(run.status_message)}"
    lines = [head]
    for r in list(run.results):
        sent, data = r.action_sent or {}, r.result_data or {}
        orig = run.steps[r.step_number - 1] if 0 < r.step_number <= len(run.steps or []) else {}
        text = sent.get("user_text") or orig.get("user_text") or orig.get("description") or ""
        note = _one_line(data.get("step_summary") or r.error or "")
        lines.append(f"{r.step_number}. {_value(r.status)}: {_one_line(text)}" + (f" ({note})" if note else ""))
    for w in getattr(run, "warnings", None) or []:
        lines.append("Warning: " + _one_line(w.get("text") if isinstance(w, dict) else w))
    if done:
        lines.append(f"PDF evidence report: {APP_URL}/reports/{run.run_id}")
    return "\n".join(lines)


def build(backend: Backend) -> FastMCP:
    """The MCP server with TestRobin's two tools (REQ-063)."""
    server = FastMCP(
        "TestRobin", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
        # The address itself is the access (REQ-063 clause 2); this is a remote server,
        # not one on localhost that a web page could reach by DNS rebinding.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    started: dict = {}      # run id -> org id, for the tests started here
    lock = asyncio.Lock()   # one start at a time, so two calls can't both pass busy()

    def busy():
        for run in list(backend.runs.values()):
            if getattr(run, "headless", False) and not run_status_is_terminal(run.status):
                return True
        for run_id in list(started):  # started here, browser still starting: not in runs yet
            record = backend.evidence.get(run_id)
            if run_id not in backend.runs and record is not None and record.finished_at is None:
                return True
        return False

    @server.tool(description=RUN_TEST_DOC)
    async def run_test(steps: str, title: str = "") -> str:
        lines = _lines(steps)
        if not lines:
            raise ToolError("Refused: no steps. Send at least one step, one per line.")
        if len(lines) > MAX_STEPS:
            raise ToolError(f"Refused: {len(lines)} steps; a test has at most {MAX_STEPS}. "
                            "Split it into smaller tests.")
        async with lock:
            if busy():
                raise ToolError("Refused: a test is already running in TestRobin's browser, and one "
                                "runs at a time. Ask for its result, and start this one when it has finished.")
            org_id, authorization = backend.user()
            text, name = "\n".join(lines), _one_line(title) or f"MCP test ({len(lines)} steps)"
            try:
                compiled = await asyncio.wait_for(
                    asyncio.to_thread(backend.compile, text, name, authorization), COMPILE_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise ToolError(f"Refused: preparing the steps took longer than {COMPILE_TIMEOUT_S} s. "
                                "Try again, or with fewer steps.") from None
            run_id = await backend.start(compiled, name, text, authorization)
            started[run_id] = org_id
        return (f"Started test {run_id} ({len(lines)} steps) in TestRobin's browser. It takes about a "
                f"minute or more: call get_test_result with test_id {run_id} until its status is "
                "completed, aborted or failed.")

    @server.tool(description=GET_RESULT_DOC, annotations=ToolAnnotations(readOnlyHint=True))
    async def get_test_result(test_id: str) -> str:
        org_id, _ = backend.user()
        run = backend.runs.get(test_id)
        if run is not None and getattr(run, "org_id", None) == org_id:
            return _describe(run)
        if run is None and started.get(test_id) == org_id:
            record = backend.evidence.get(test_id)
            if record is not None and record.finished_at is None:
                return f"Test {test_id}: pending. TestRobin's browser is starting; ask again in a few seconds."
            return f"Test {test_id}: aborted before its first step: TestRobin's browser did not start."
        raise ToolError(NOT_FOUND)

    return server


class _RedactSecret(logging.Filter):
    """Keeps the secret out of the access log, which records every request's path."""

    def __init__(self, secret):
        super().__init__()
        self._secret = secret

    def filter(self, record):
        hide = lambda v: v.replace(self._secret, "<secret>") if isinstance(v, str) else v  # noqa: E731
        record.msg = hide(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(hide(a) for a in record.args)
        return True


def mount(inner, backend_factory, secret=None, email=None):
    """Serve the MCP server at /mcp/<secret>; every other request goes to `inner` unchanged.

    With no secret there is no MCP address at all. A bad secret or a missing user turns
    MCP off, loudly. A wrong or missing secret under /mcp gets "not found".
    """
    secret = os.environ.get(SECRET_ENV, "") if secret is None else secret
    email = os.environ.get(USER_ENV, "") if email is None else email
    if not secret:
        return inner
    if len(secret) < MIN_SECRET_LEN or not re.fullmatch(r"[A-Za-z0-9_-]+", secret) or not email:
        logger.error("REQ-063: MCP is OFF: TESTROBIN_MCP_SECRET must be at least %d URL-safe "
                     "characters and TESTROBIN_MCP_USER_EMAIL must name a TestRobin user", MIN_SECRET_LEN)
        return inner
    logging.getLogger("uvicorn.access").addFilter(_RedactSecret(secret))
    server = build(backend_factory(email))
    server.streamable_http_app()  # creates the session manager the requests go through
    manager, path = server.session_manager, f"/mcp/{secret}".encode()

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            async with manager.run():  # the manager's task group lives as long as the app
                await inner(scope, receive, send)
            return
        if scope["type"] == "http":
            p = scope.get("path", "")
            if hmac.compare_digest(p.encode(), path):
                await manager.handle_request(scope, receive, send)
                return
            if p == "/mcp" or p.startswith("/mcp/"):
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
                return
        await inner(scope, receive, send)

    logger.info("REQ-063: MCP is on at /mcp/<secret>")
    return app


def _reason(out):
    if isinstance(out, dict):
        return _one_line(out.get("error") or out)
    body = getattr(out, "body", None)  # a JSONResponse
    return _one_line(body.decode("utf-8", "replace") if isinstance(body, bytes) else out)


def main_backend(email):  # pragma: no cover - wires backend.main, which tests can't import
    """The real Backend: backend.main's own handlers, called the way the dashboard calls them."""
    from backend import main as m
    from backend.auth_local import create_access_token, get_current_user
    from backend.db import get_db, use_db
    from backend.db.queries import get_user_by_email

    def user():
        token = "Bearer dev"  # without a database every route uses the dev user
        if use_db():
            db = next(get_db())
            try:
                u = get_user_by_email(db, email)
            finally:
                db.close()
            if u is None or not u.is_active:
                raise ToolError("TestRobin's MCP user is not set up; ask TestRobin's operator.")
            token = "Bearer " + create_access_token(u.id, u.org_id, u.email, u.role)
        return get_current_user(token).org_id, token  # the user every route resolves from it

    def compile_steps(text, title, authorization):
        out = m.compile_text(m.CompileTextRequest(text=text, title=title), authorization=authorization)
        if isinstance(out, dict) and out.get("steps"):
            return out["steps"]
        raise ToolError(f"TestRobin could not prepare the steps: {_reason(out)}")

    async def start(steps, title, text, authorization):
        out = await m.start_run(m.StartRunRequest(
            session_id=f"mcp-{uuid.uuid4().hex[:12]}", steps=steps, title=title,
            source_file="mcp", script_text=text, headless=True), authorization=authorization)
        if isinstance(out, dict) and out.get("run_id"):
            return out["run_id"]
        raise ToolError(f"TestRobin did not start the test: {_reason(out)}")

    return Backend(user=user, compile=compile_steps, start=start,
                   runs=m.active_runs, evidence=m.active_evidence)
