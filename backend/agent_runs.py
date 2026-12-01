"""REQ-063 / REQ-064: what TestRobin's MCP server and A2A agent share.

One Runner per user serves both ways in, so one test runs at a time across MCP and
A2A together. It starts a test the way the dashboard does (compile the plain-English
steps, then a headless run) and reads a run back as short text. The engine is reached
through an injected Backend, so this module never imports backend.main (which is not
importable under test); main_backend() wires the real one, lazily, for backend/asgi.py.
"""
import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable

from backend.orchestrator import run_status_is_terminal
from backend import execution_slots, task_protection

APP_URL = "https://app.testrobin.ai"
MAX_STEPS = 30
# REQ-063 clause 3, REQ-064 clause 2 (amended 2026-11-05): the answer comes within 30 s of the request,
# so the whole start (user lookups, preparing the steps, the handoff) has START_BUDGET_S, leaving room
# for the transport; preparing the steps has at most COMPILE_TIMEOUT_S of it.
START_BUDGET_S = 28
COMPILE_TIMEOUT_S = 25
HANDOFF_S = 2           # the handoff to the browser takes milliseconds; with less than this left, refuse
GATE_MARGIN_S = 1       # REQ-594 step 3c: the protection's gate stops this long before the handoff's limit
STOP_WAIT_S = 180       # how long a cancel waits for a starting run to appear, then gives up
BUSY = ("Refused: a test is already running in TestRobin's browser, and one runs at a time. "
        "Ask for its result, and start this one when it has finished.")
TOO_SLOW = ("Refused: TestRobin could not start the test within 30 seconds, so it does not run it. "
            "Try again in a minute.")


class Refused(Exception):
    """A test TestRobin will not start; the message says why, in plain words."""


@dataclass
class Backend:
    """What the runner needs from the app; main_backend() provides the real one."""
    user: Callable[[], tuple]                           # -> (org id, "Bearer <token>") of the agents' user
    compile: Callable[[str, str, str], list]            # (text, title, authorization) -> steps; blocks
    start: Callable[..., Awaitable]                     # (steps, title, text, authorization, source) -> run id
    runs: dict                                          # run id -> ExecutionRun (orchestrator.active_runs)
    evidence: dict                                      # run id -> EvidenceRecord (evidence.active_evidence)
    reserved: Callable[[], bool]                        # a headless start, from any way in, holds the browser


@dataclass
class View:
    """A run as an agent sees it."""
    status: str     # pending, running, completed, aborted or failed, as TestRobin reports it
    text: str       # the short text an agent gets back
    finished: bool
    ran: bool       # False when TestRobin could not run the test (no browser, or the run crashed)
    steps: int = 0  # the test's steps
    passed: int = 0  # of them, the ones that passed


def lines(text):
    """The steps as the dashboard's compiler reads them: one per non-empty line."""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def one_line(text):
    return " ".join(str(text or "").split())


def _value(status):
    return getattr(status, "value", status)


def describe(run):
    """A run as short text: status, one line per step that has run, warnings, report."""
    head = f"Test {run.run_id} ({one_line(run.title)}): {_value(run.status)}"
    if run.status_message and _value(run.status) != "completed":
        head += f". {one_line(run.status_message)}"
    out = [head]
    for r in list(run.results):
        sent, data = r.action_sent or {}, r.result_data or {}
        orig = run.steps[r.step_number - 1] if 0 < r.step_number <= len(run.steps or []) else {}
        text = sent.get("user_text") or orig.get("user_text") or orig.get("description") or ""
        note = one_line(data.get("step_summary") or r.error or "")
        out.append(f"{r.step_number}. {_value(r.status)}: {one_line(text)}" + (f" ({note})" if note else ""))
    for w in getattr(run, "warnings", None) or []:
        out.append("Warning: " + one_line(w.get("text") if isinstance(w, dict) else w))
    if run_status_is_terminal(run.status):
        out.append(f"PDF evidence report: {APP_URL}/reports/{run.run_id}")
    return "\n".join(out)


class Runner:
    """Starts, reads and stops the tests that AI agents hand TestRobin, one at a time."""

    def __init__(self, backend: Backend):
        self.backend = backend
        self.started = {}          # run id -> (org id, number of steps), for tests started through MCP or A2A
        self._lock = asyncio.Lock()  # one start at a time, so two calls can't both pass busy()
        self._stoppers = set()

    def user(self):
        return self.backend.user()

    def busy(self):
        """True while TestRobin's browser is taken: a headless start holds it, from any way in
        (the dashboard's too, while its browser starts), or a headless run is still going."""
        if execution_slots.blocked() or self.backend.reserved():
            return True
        return any(getattr(run, "headless", False) and not run_status_is_terminal(run.status)
                   for run in list(self.backend.runs.values()))

    async def start(self, steps, title, source, since=None):
        try:
            with execution_slots.reservation():
                return await self._start(steps, title, source, since)
        except execution_slots.Closed as exc:      # REQ-594 clause 11: say why, not "a test is running"
            raise Refused("Refused: " + execution_slots.SLEEPING) from exc
        except execution_slots.Busy as exc:
            raise Refused(BUSY) from exc

    async def _start(self, steps, title, source, since=None):
        """Start a test from `source` ("mcp" or "a2a"); returns (run id, number of steps) or raises Refused.

        The whole start, from `since` (time.monotonic() when the request arrived; now by default) to
        the answer, keeps within START_BUDGET_S. The lookups and the preparation run in threads, so a
        slow one cannot hold up the answer; when the time is up it is left to finish and its result
        is dropped, so nothing starts from it later. Only a hanging database in a synchronous step
        (A2A's caller lookup, the handoff) can delay an answer, an accepted edge case (2026-11-05)."""
        deadline = (time.monotonic() if since is None else since) + START_BUDGET_S
        todo = lines(steps)
        if not todo:
            raise Refused("Refused: no steps. Send at least one step, one per line.")
        if len(todo) > MAX_STEPS:
            raise Refused(f"Refused: {len(todo)} steps; a test has at most {MAX_STEPS}. "
                          "Split it into smaller tests.")
        if self._lock.locked():  # another start is being prepared: refuse now, so no call waits
            raise Refused(BUSY)
        async with self._lock:
            if self.busy():
                raise Refused(BUSY)
            try:
                org_id, authorization = await asyncio.wait_for(
                    asyncio.to_thread(self.backend.user), max(0.0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                raise Refused(TOO_SLOW) from None
            text, name = "\n".join(todo), one_line(title) or f"{source.upper()} test ({len(todo)} steps)"
            compile_by = time.monotonic() + COMPILE_TIMEOUT_S
            try:
                compiled = await asyncio.wait_for(
                    asyncio.to_thread(self.backend.compile, text, name, authorization),
                    max(0.0, min(compile_by, deadline) - time.monotonic()))
            except asyncio.TimeoutError:
                if compile_by > deadline:
                    raise Refused(TOO_SLOW) from None
                raise Refused(f"Refused: preparing the steps took longer than {COMPILE_TIMEOUT_S} s. "
                              "Try again, or with fewer steps.") from None
            # REQ-594 step 3c: the task's protection, begun when the slot was taken, so it overlapped the
            # preparation. The gate stops GATE_MARGIN_S before the handoff's limit, so only the preparation's own
            # time can make a start too slow; observe mode never refuses.
            await task_protection.gate(max(0.0, deadline - time.monotonic() - HANDOFF_S - GATE_MARGIN_S))
            # The dashboard may have started a headless test while the steps were prepared.
            # From here to start_run creating its driver nothing awaits, so no other start slips in.
            if self.busy():
                raise Refused(BUSY)
            if deadline - time.monotonic() < HANDOFF_S:
                raise Refused(TOO_SLOW)
            # The handoff takes milliseconds. If TestRobin's own database hangs during it, the answer
            # comes late but the test runs: a start is never refused and then run (2026-11-05).
            run_id = await self.backend.start(compiled, name, text, authorization, source)
            self.started[run_id] = (org_id, len(compiled))
        return run_id, len(todo)

    def view(self, run_id, org_id):
        """The run as short text, or None when that user has no such test."""
        run = self.backend.runs.get(run_id)
        if run is not None:
            if getattr(run, "org_id", None) != org_id:
                return None
            status = _value(run.status)
            passed = sum(1 for r in list(run.results) if _value(r.status) == "passed")
            return View(status, describe(run), run_status_is_terminal(run.status), status != "failed",
                        len(run.steps or []), passed)
        owner, steps = self.started.get(run_id, (None, 0))
        if owner != org_id:
            return None
        record = self.backend.evidence.get(run_id)
        if record is not None and record.finished_at is None:
            return View("pending", f"Test {run_id}: pending. TestRobin's browser is starting; "
                                   "ask again in a few seconds.", False, True, steps)
        return View("aborted", f"Test {run_id}: aborted before its first step: "
                               "TestRobin's browser did not start.", True, False, steps)

    async def cancel(self, run_id):
        """Stop a test as the dashboard's Stop does; a test still starting stops once it runs."""
        run = self.backend.runs.get(run_id)
        if run is not None:
            run.abort_requested = True
            return
        task = asyncio.get_running_loop().create_task(self._stop_when_running(run_id))
        self._stoppers.add(task)
        task.add_done_callback(self._stoppers.discard)

    async def _stop_when_running(self, run_id):
        for _ in range(STOP_WAIT_S):
            run = self.backend.runs.get(run_id)
            if run is not None:
                run.abort_requested = True
                return
            record = self.backend.evidence.get(run_id)
            if record is None or record.finished_at is not None:
                return
            await asyncio.sleep(1)


_RUNNERS = {}


def shared_runner(email):  # pragma: no cover - wires backend.main, which tests can't import
    """One Runner per user for the whole app: MCP and A2A share it, and so one-at-a-time."""
    if email not in _RUNNERS:
        _RUNNERS[email] = Runner(main_backend(email))
    return _RUNNERS[email]


def _reason(out):
    if isinstance(out, dict):
        return one_line(out.get("error") or out)
    body = getattr(out, "body", None)  # a JSONResponse
    return one_line(body.decode("utf-8", "replace") if isinstance(body, bytes) else out)


def main_backend(email):  # pragma: no cover - wires backend.main, which tests can't import
    """The real Backend: backend.main's own handlers, called the way the dashboard calls them."""
    from backend import headless_driver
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
                raise RuntimeError("TestRobin's agent user is not set up; ask TestRobin's operator.")
            token = "Bearer " + create_access_token(u.id, u.org_id, u.email, u.role)
        return get_current_user(token).org_id, token  # the user every route resolves from it

    def compile_steps(text, title, authorization):
        out = m.compile_text(m.CompileTextRequest(text=text, title=title), authorization=authorization)
        if isinstance(out, dict) and out.get("steps"):
            return out["steps"]
        raise RuntimeError(f"TestRobin could not prepare the steps: {_reason(out)}")

    async def start(steps, title, text, authorization, source):
        out = await m.start_run(m.StartRunRequest(
            session_id=f"agent-{uuid.uuid4().hex[:12]}", steps=steps, title=title,
            source_file=source, script_text=text,
            headless=True), authorization=authorization)
        if isinstance(out, dict) and out.get("run_id"):
            return out["run_id"]
        raise RuntimeError(f"TestRobin did not start the test: {_reason(out)}")

    return Backend(user=user, compile=compile_steps, start=start,
                   runs=m.active_runs, evidence=m.active_evidence,
                   reserved=lambda: bool(headless_driver.RESERVED))
