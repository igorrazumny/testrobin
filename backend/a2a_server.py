"""REQ-064: TestRobin as an A2A (Agent2Agent) agent, so other AI agents hand it a test.

The agent card at /.well-known/agent-card.json is public: what TestRobin does, where
tasks go (/a2a, JSON-RPC, A2A protocol 1.0) and that a bearer key is required. A task's
message holds the test in plain English. TestRobin answers with the task at once,
working or rejected with the reason; it then follows its run and ends the task as
completed (its result is the same text MCP's get_test_result gives), failed (TestRobin
could not run the test) or canceled. Built on the official A2A SDK. It shares
backend.agent_runs' Runner with the MCP server, so one test runs at a time across both.

Every request is answered as the configured user's organization, resolved again for
each request, and a task belongs to the organization that created it: reading,
cancelling or continuing it as another organization gets "not found".
SendMessage always answers with the task at once, whatever the client asks for.
"""
import asyncio
import hmac
import logging
import os
import re
import time

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill,
                       HTTPAuthSecurityScheme, SecurityRequirement, SecurityScheme, StringList,
                       Task, TaskState, TaskStatus)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from backend.agent_runs import APP_URL, MAX_STEPS, Refused, Runner

logger = logging.getLogger("testrobin")

KEY_ENV, USER_ENV = "TESTROBIN_A2A_KEY", "TESTROBIN_MCP_USER_EMAIL"
MIN_KEY_LEN = 32
RPC_PATH = "/a2a"
POLL_S = 2.0  # how often a task looks at its run

SKILL_DOC = (
    "Runs a UI test written in plain English in TestRobin's own browser in the cloud, then "
    f"reports each step's result and a PDF evidence report. Send the test as the message text: "
    f"one action or check per line, at most {MAX_STEPS} lines, starting by opening the page "
    "(\"Open https://...\"). Name what a person sees on the page (button and link labels, field "
    "names, visible text), never selectors, coordinates or positions. Public web pages only; the "
    "browser carries nobody's login session. One test runs at a time."
)
EXAMPLE = ("Open https://shop.example.com/login\nType 'anna@example.com' into the 'Email' field\n"
           "Type 'not-a-real-password' into the 'Password' field\nClick 'Sign in'\n"
           "Check that the page says 'Welcome, Anna'")


def agent_card(version):
    """TestRobin's public A2A agent card. It names no key."""
    return AgentCard(
        name="TestRobin",
        description=("An AI test robot: it runs UI tests written in plain English in its own cloud "
                     "browser, finds what each step names on the screen by sight, acts, and checks "
                     "the outcome."),
        supported_interfaces=[AgentInterface(url=APP_URL + RPC_PATH, protocol_binding="JSONRPC",
                                             protocol_version=PROTOCOL_VERSION_1_0)],
        version=version,
        documentation_url="https://testrobin.ai/architecture/",
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        security_schemes={"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(
            scheme="Bearer", description="TestRobin's A2A key, from its operator"))},
        security_requirements=[SecurityRequirement(schemes={"bearer": StringList()})],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id="run-ui-test", name="Run a UI test", description=SKILL_DOC,
                           tags=["testing", "ui", "browser", "evidence"], examples=[EXAMPLE])],
    )


class OrgUser(User):
    """The caller as the A2A SDK sees it: the configured user's organization. The SDK's
    task store files every task under user_name, so a task stays with its organization.
    `since` is when the request arrived (time.monotonic()), before that lookup: a start's
    30 seconds count from there (REQ-064 clause 2 as amended 2026-11-05)."""

    def __init__(self, org_id, since=None):
        self.org_id = org_id
        self.since = since

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return f"org:{self.org_id}"


class OrgContext(DefaultServerCallContextBuilder):
    """Resolves the configured user's organization for every request (the key was checked before)."""

    def __init__(self, runner: Runner):
        self.runner = runner

    def build_user(self, request):
        since = time.monotonic()  # the SDK calls this synchronously, so the lookup counts against a start
        org_id, _ = self.runner.user()
        return OrgUser(org_id, since)


class AnswerAtOnce(DefaultRequestHandler):
    """SendMessage answers with the task at once, whatever the client asks for (REQ-064 clause 2)."""

    async def on_message_send(self, params, context):
        params.configuration.return_immediately = True
        return await super().on_message_send(params, context)


class RunExecutor(AgentExecutor):
    """Turns an A2A task into a TestRobin run and follows it to the end."""

    def __init__(self, runner: Runner):
        self.runner = runner
        self.runs = {}  # task id -> run id

    @staticmethod
    def _task(context, updater, state, text):
        return Task(id=context.task_id, context_id=context.context_id,
                    status=TaskStatus(state=state, message=updater.new_agent_message([new_text_part(text)])),
                    history=[context.message] if context.message else [])

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        try:
            since = getattr(context.call_context.user, "since", None) if context.call_context else None
            run_id, count = await self.runner.start(context.get_user_input(), "", "a2a", since=since)
        except Refused as refused:
            await event_queue.enqueue_event(self._task(context, updater, TaskState.TASK_STATE_REJECTED, str(refused)))
            return
        except Exception as exc:  # noqa: BLE001 - TestRobin could not prepare or start the test
            await event_queue.enqueue_event(self._task(
                context, updater, TaskState.TASK_STATE_FAILED, f"TestRobin could not start the test: {exc}"))
            return
        self.runs[context.task_id] = run_id
        await event_queue.enqueue_event(self._task(
            context, updater, TaskState.TASK_STATE_WORKING, f"Started TestRobin test {run_id} ({count} steps)."))
        org_id = context.call_context.user.org_id  # the organization the task was filed under
        said = None
        while True:
            view = self.runner.view(run_id, org_id)
            if view is None or view.finished:
                break
            head = view.text.splitlines()[0]
            if head != said:
                await updater.update_status(TaskState.TASK_STATE_WORKING,
                                            message=updater.new_agent_message([new_text_part(head)]))
                said = head
            await asyncio.sleep(POLL_S)
        if view is None:
            await updater.failed(message=updater.new_agent_message([new_text_part(
                f"TestRobin lost test {run_id}.")]))
            return
        await updater.add_artifact([new_text_part(view.text)], name="TestRobin test result",
                                   metadata={"testrobin_run_id": run_id, "testrobin_status": view.status,
                                             "steps_total": view.steps, "steps_passed": view.passed})
        head = updater.new_agent_message([new_text_part(view.text.splitlines()[0])])
        await (updater.complete(message=head) if view.ran else updater.failed(message=head))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        run_id = self.runs.get(context.task_id)
        if run_id:
            await self.runner.cancel(run_id)
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel(message=updater.new_agent_message([new_text_part(
            "Canceled: TestRobin stops the test after the step in progress.")]))


def mount(inner, runner_factory, key=None, email=None, version="1"):
    """Serve the agent card and the A2A endpoint; every other request goes to `inner` unchanged.

    With no key there is no card and no A2A address. A bad key or a missing user turns
    A2A off, loudly. /a2a needs `Authorization: Bearer <key>`; anything else gets 401.
    """
    key = os.environ.get(KEY_ENV, "") if key is None else key
    email = os.environ.get(USER_ENV, "") if email is None else email
    if not key:
        return inner
    if len(key) < MIN_KEY_LEN or not re.fullmatch(r"[A-Za-z0-9_-]+", key) or not email:
        logger.error("REQ-064: A2A is OFF: TESTROBIN_A2A_KEY must be at least %d URL-safe characters "
                     "and TESTROBIN_MCP_USER_EMAIL must name a TestRobin user", MIN_KEY_LEN)
        return inner
    card, runner = agent_card(version), runner_factory(email)
    handler = AnswerAtOnce(agent_executor=RunExecutor(runner), task_store=InMemoryTaskStore(), agent_card=card)
    a2a = Starlette(routes=create_agent_card_routes(card)
                    + create_jsonrpc_routes(handler, RPC_PATH, context_builder=OrgContext(runner)))
    expected = key.encode()

    def authorized(scope):
        scheme, _, token = dict(scope.get("headers") or []).get(b"authorization", b"").partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(token.strip(), expected)

    async def app(scope, receive, send):
        if scope["type"] == "http":
            p = scope.get("path", "")
            if p == AGENT_CARD_WELL_KNOWN_PATH:
                await a2a(scope, receive, send)
                return
            if p == RPC_PATH or p.startswith(RPC_PATH + "/"):
                if not authorized(scope):
                    await JSONResponse({"error": "A valid TestRobin A2A key is required."}, status_code=401,
                                       headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                    return
                # The SDK never sees the key: at debug level it logs every request's headers.
                headers = [(k, v) for k, v in scope.get("headers") or [] if k.lower() != b"authorization"]
                await a2a(dict(scope, headers=headers), receive, send)
                return
        await inner(scope, receive, send)

    logger.info("REQ-064: A2A is on at %s, card at %s", RPC_PATH, AGENT_CARD_WELL_KNOWN_PATH)
    return app
