"""REQ-063: TestRobin as an MCP server, so AI agents such as Claude run TestRobin tests.

Two tools over MCP's Streamable HTTP transport, answered statelessly as JSON:
  run_test(steps, title)    compiles the plain-English steps and starts a headless run
  get_test_result(test_id)  the run's status and each step's result, as short text

`mount()` serves them at /mcp/<TESTROBIN_MCP_SECRET> and passes every other request to
the app unchanged. They act as the one TestRobin user the operator names in
TESTROBIN_MCP_USER_EMAIL. Starting and reading tests is backend.agent_runs' Runner,
which the A2A agent (REQ-064) shares, so one test runs at a time across both.
"""
import hmac
import logging
import os
import re

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

from backend.agent_runs import Refused, Runner

logger = logging.getLogger("testrobin")

SECRET_ENV, USER_ENV = "TESTROBIN_MCP_SECRET", "TESTROBIN_MCP_USER_EMAIL"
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


def build(runner: Runner) -> FastMCP:
    """The MCP server with TestRobin's two tools (REQ-063)."""
    server = FastMCP(
        "TestRobin", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
        # The address itself is the access (REQ-063 clause 2); this is a remote server,
        # not one on localhost that a web page could reach by DNS rebinding.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @server.tool(description=RUN_TEST_DOC)
    async def run_test(steps: str, title: str = "") -> str:
        try:
            run_id, count = await runner.start(steps, title, "mcp")
        except Refused as refused:
            raise ToolError(str(refused)) from None
        return (f"Started test {run_id} ({count} steps) in TestRobin's browser. It takes about a "
                f"minute or more: call get_test_result with test_id {run_id} until its status is "
                "completed, aborted or failed.")

    @server.tool(description=GET_RESULT_DOC, annotations=ToolAnnotations(readOnlyHint=True))
    async def get_test_result(test_id: str) -> str:
        org_id, _ = runner.user()
        view = runner.view(test_id, org_id)
        if view is None:
            raise ToolError(NOT_FOUND)
        return view.text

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


def mount(inner, runner_factory, secret=None, email=None):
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
    server = build(runner_factory(email))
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

