"""REQ-594 phase 2, step 3c: TestRobin has the ECS agent protect its own task while it has work.

Plan: the step 3c plan, revision 3 (design section 1, revision 6). The live proof
(TC-REQ-594-28) showed that a protected task outlives a scale-in to 0 and a deployment until its protection expires.

- The setting: off in production. The deploy does not set TASK_PROTECTION, so nothing is called and there is no
  gate. Turning protection on is its own later step, with a deploy protocol that keeps one serving task and an
  explicit switch (plan section 6). TASK_PROTECTION=observe needs ECS_AGENT_URI and ECS_CONTAINER_METADATA_URI_V4,
  which ECS sets inside a task; observe without either, or any other value, stops the process at start (no
  silent default).
- Wanted: protection, while work is counted (the counts of /_control/quiescence: the admission slot held, a run
  task unfinished, TestRobin's browser reserved) or an admission is in progress (from the gate until the start
  has answered; every start path registers its work before it answers).
- The calls: one at a time, shared by every waiter; after each, what is believed is compared with what is wanted,
  and one more call is made when they differ, so a clear never lands after a newer enable from this process. An
  enable counts only when the answer is {"protection": {...}} with ProtectionEnabled true, an ExpirationDate at
  least CONFIRM_AHEAD ahead and this task's own TaskArn. Only a failure that proves the request never left (no
  connection, no route, no name) means it was not done. Everything after sending without a definite answer is
  unclear, since the call may have applied or may still land: no answer within CALL_TIMEOUT, a reset, an empty or
  truncated reply, a malformed body, the agent's own timeout calling ECS, an error code not known to refuse, and an
  enable that shows the protection on but with too close an expiry. A waiter never
  cancels a call; its answer is recorded when it arrives.
- Observe mode, while the reconciler is in dry run: a start whose protection is not confirmed within its bound goes
  on, logged and counted; nothing is refused and nothing closes. A start waits for at most one call; after a call
  that was not confirmed, starts trigger the retry and go on without waiting until a call is confirmed again, so a
  silent agent costs one start its bound, not every start. Enforce mode and the
  retirement after an unclear clear come with step 6, requirement first.
- The calls run on one dedicated worker thread, never asyncio's shared pool, where a compile that timed out may
  still be running. A failure of the work notification is contained and logged, so it never
  keeps a slot, a run task or the browser held.
- The minute check: while protection is wanted it reads the state, and enables again when it reads off or near the
  end; while nothing is wanted and the protection may still be on, it clears again. It aims to find and restore a
  protection lost to a late clear within about a minute while the agent answers; that is a retry target, not a
  bound. An unclear clear stays in the report (unclear_clear_at), since it may still land later. A failed call is
  tried again by the minute check after 1, 2, 4 and 8 minutes, then every 8; a new start tries at once.
- Clocks: monotonic for holds, renewal and bounds; wall time only to judge an expiry. The log names each call, its
  outcome, the answer's type and the time it took, never the answer's body.
"""
import asyncio
import concurrent.futures
import contextlib
import datetime
import errno
import http.client
import json
import logging
import math
import os
import re
import socket
import time
import urllib.error
import urllib.request

logger = logging.getLogger("testrobin")

SETTING, AGENT_ENV, METADATA_ENV = "TASK_PROTECTION", "ECS_AGENT_URI", "ECS_CONTAINER_METADATA_URI_V4"
STATE_PATH = "/task-protection/v1/state"
GRANT_MINUTES = 60
GRANT = GRANT_MINUTES * 60      # seconds a confirmed enable protects the task
RENEW_LEFT = 30 * 60            # renewed when less than this is left: every 30 minutes
FAST_LEFT = 10 * 60             # with at least this left and no clear in flight, the gate returns at once
CONFIRM_AHEAD = 50 * 60         # an enable counts only with an expiry at least this far ahead
CALL_TIMEOUT = 10.0             # seconds for one call to the agent
GATE_WAIT = 10.0                # seconds an HTTP start waits for its protection, at most
RETRIES = (60, 120, 240, 480)   # seconds before the minute check tries a failed call again, then the last one
CHECK_EVERY = 60                # seconds between minute checks
ROUNDS = 3                      # calls one convergence makes at most
REFUSING_CODES = {   # error codes that say the call was not done; any other code is unclear
    "AccessDeniedException", "ClientException", "InvalidParameterException", "ResourceNotFoundException",
    "ThrottlingException", "UnsupportedFeatureException", "ValidationException"}
BEFORE_SENDING = {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EADDRNOTAVAIL}


def mode(env=None):
    """'off' or 'observe'. Any other value, or observe without the agent's and the metadata addresses, stops the
    process: no silent default."""
    env = os.environ if env is None else env
    value = (env.get(SETTING) or "").strip().lower()
    if value in ("", "off"):
        return "off"
    if value != "observe":
        raise SystemExit(f"{SETTING} must be off or observe, not {value!r} (REQ-594 step 3c).")
    missing = [name for name in (AGENT_ENV, METADATA_ENV) if not (env.get(name) or "").strip()]
    if missing:
        raise SystemExit(f"{SETTING}=observe needs {' and '.join(missing)}, which ECS sets inside a task (REQ-594).")
    return "observe"


def expiry(value):
    """ExpirationDate as epoch seconds, read from epoch seconds or milliseconds or from ISO 8601 with a zone; None
    when it is absent or unreadable, has no zone, or is not finite."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000.0 if abs(value) > 1e11 else float(value)   # milliseconds, as some SDKs send
        return seconds if math.isfinite(seconds) else None
    if isinstance(value, str) and value:
        try:
            moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment.timestamp() if moment.tzinfo is not None else None
    return None


def read_answer(raw):
    """("protection", enabled, until, arn) | ("failure", reason) | ("error", code) | ("malformed",)."""
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else None
    except (ValueError, UnicodeDecodeError):
        return ("malformed",)
    if not isinstance(doc, dict):
        return ("malformed",)
    p = doc.get("protection")
    if isinstance(p, dict):
        enabled, arn = p.get("ProtectionEnabled"), p.get("TaskArn")
        return ("protection", enabled if isinstance(enabled, bool) else None, expiry(p.get("ExpirationDate")),
                arn if isinstance(arn, str) else None)
    if isinstance(doc.get("failure"), dict):
        return ("failure", str(doc["failure"].get("Reason") or "unknown"))
    if isinstance(doc.get("error"), dict):
        return ("error", str(doc["error"].get("Code") or "unknown"))
    return ("malformed",)


class _NoAnswer(Exception):
    """The request may have reached the agent, and no definite answer came."""


class _NoConnection(Exception):
    """The request provably never left: no connection, no route, no name."""


def _before_sending(reason):
    """True only for a failure that proves the request never left."""
    if isinstance(reason, socket.gaierror):
        return True
    return isinstance(reason, OSError) and getattr(reason, "errno", None) in BEFORE_SENDING


class Agent:
    """The ECS agent's task-protection endpoint inside the task, and this task's own ARN from the metadata endpoint.

    set() answers ("confirmed", detail, until), ("refused", why, None) when the agent answered that it did not do it,
    or ("unclear", why, None) when it may have. get() answers ("on", detail, until), ("off", detail, None) or
    ("unknown", why, None)."""

    def __init__(self, base, metadata, opener=None, wall=time.time, timeout=CALL_TIMEOUT):
        self.url = base.rstrip("/") + STATE_PATH
        self.metadata = metadata.rstrip("/") + "/task"
        self.opener = opener or urllib.request.build_opener().open
        self.wall, self.timeout = wall, timeout
        self._arn = None

    def task_arn(self):
        """This task's ARN, read once from the task metadata endpoint; None while it cannot be read."""
        if self._arn is None:
            try:
                with self.opener(urllib.request.Request(self.metadata), timeout=self.timeout) as resp:
                    arn = json.loads(resp.read().decode("utf-8")).get("TaskARN")
            except Exception:  # noqa: BLE001 - unreadable: an answer cannot be attributed, so nothing is confirmed
                return None
            self._arn = arn if isinstance(arn, str) and arn.startswith("arn:") else None
        return self._arn

    def _exchange(self, method, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with self.opener(request, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:   # an answer with another status: its body decides
            try:
                return exc.read()
            except Exception:  # noqa: BLE001 - the answer's body was lost: its outcome is unknown
                raise _NoAnswer("an unreadable answer") from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            name = type(reason).__name__ if isinstance(reason, BaseException) else "URLError"
            if _before_sending(reason):
                raise _NoConnection(name) from None
            raise _NoAnswer(name) from None   # a timeout, or a failure while sending: it may have applied
        except (OSError, http.client.HTTPException) as exc:   # after sending: a reset, an empty or truncated reply
            raise _NoAnswer(type(exc).__name__) from None

    def set(self, enable):
        body = {"ProtectionEnabled": enable, **({"ExpiresInMinutes": GRANT_MINUTES} if enable else {})}
        try:
            answer = read_answer(self._exchange("PUT", body))
        except _NoAnswer as exc:
            return "unclear", f"no answer ({exc})", None
        except _NoConnection as exc:   # the request never reached the agent, so nothing can land later
            return "refused", f"no connection ({exc})", None
        return self._judge(answer, enable)

    def get(self):
        try:
            answer = read_answer(self._exchange("GET"))
        except (_NoAnswer, _NoConnection) as exc:
            return "unknown", type(exc).__name__, None
        if answer[0] != "protection":
            return "unknown", answer[0], None
        _, enabled, until, arn = answer
        if arn is None or arn != self.task_arn():
            return "unknown", "not this task's answer", None
        if enabled is True and until is not None:
            return ("on", "", until) if until > self.wall() else ("off", "expired", None)
        if enabled is False:
            return "off", "", None
        return "unknown", "no readable expiry", None

    def _judge(self, answer, enable):
        kind = answer[0]
        if kind == "protection":
            _, enabled, until, arn = answer
            mine = self.task_arn()
            if arn is None or mine is None or arn != mine:   # it did something, but not provably to this task
                return "unclear", ("this task's ARN could not be read" if mine is None else "not this task's ARN"), None
            if enabled is None:
                return "unclear", "the answer does not say whether the protection is on", None
            if enable:
                if enabled and until is not None and until - self.wall() >= CONFIRM_AHEAD:
                    return "confirmed", "", until
                if enabled:   # on, so it applied, but not for long enough: maybe on, never confirmed
                    return "unclear", "on, but its expiry is too close or unreadable", None
                return "refused", "the answer shows the protection off", None
            if not enabled:
                return "confirmed", "", None
            return "refused", "the answer shows the protection still on", None
        if kind == "error":
            return ("refused" if answer[1] in REFUSING_CODES else "unclear"), f"error {answer[1]}", None
        if kind == "failure":
            return "refused", f"failure {answer[1]}", None
        return "unclear", "a malformed answer", None


class Manager:
    """What is wanted, what is believed, and every call to the agent, one at a time."""

    def __init__(self, agent, work, clock=time.monotonic, wall=time.time):
        self.agent, self.work, self.clock, self.wall = agent, work, clock, wall
        self.valid_until = None     # clock() until which a confirmed answer has the task protected
        self.maybe_on = False       # an unclear call may have left the protection on
        self.pending = 0            # admissions in progress
        self.clearing = False       # a clear is in flight
        self.failing = False        # the last enable was not confirmed: starts do not wait until one is
        self.retry_at = None        # clock() before which the minute check does not try a failed call again
        self.retries = 0
        self.unconfirmed_starts = 0
        self.unclear_clears = 0
        self.unclear_clear_at = None  # wall time of the last unclear clear, kept: it may still land later
        self.last = None            # the last call: {"call", "outcome", "at"} (wall time)
        self._call = None           # the convergence in flight, shared by every waiter
        self._loop = None           # the minute check
        self._executor = None       # the one worker thread for the calls

    def wanted(self):
        return self.pending > 0 or any(bool(v) for v in self.work().values())

    def left(self):
        return max(0.0, self.valid_until - self.clock()) if self.valid_until is not None else 0.0

    def state(self):
        """For /_control/quiescence."""
        left = self.left()
        return {"mode": "observe", "protected": left > 0, "left_seconds": int(left), "maybe_on": self.maybe_on,
                "admissions": self.pending, "last": self.last, "unconfirmed_starts": self.unconfirmed_starts,
                "unclear_clears": self.unclear_clears, "unclear_clear_at": self.unclear_clear_at}

    @contextlib.contextmanager
    def admission(self):
        """An admission in progress: protection is wanted from the gate until the start has answered."""
        self.pending += 1
        try:
            yield
        finally:
            self.pending -= 1
            self.changed()

    async def gate(self, bound):
        """True once the task is protected with at least FAST_LEFT left; at once when that already stands and no
        clear is in flight. Otherwise it waits for the shared convergence, once and at most `bound` seconds, and never
        cancels it. After an enable that was not confirmed, it only triggers the retry and does not wait, until a call
        is confirmed again. Observe mode: a start that is not confirmed goes on, logged and counted, never refused."""
        self._start_loop()
        if self.left() >= FAST_LEFT and not self.clearing:
            return True
        began = self.clock()
        if self.failing or bound <= 0:
            self.converge()   # the retry, or the call this start needs, goes out; this start does not wait for it
        else:
            try:
                await asyncio.wait_for(asyncio.shield(self.converge()), timeout=bound)
            except asyncio.TimeoutError:
                pass
            except Exception as exc:  # noqa: BLE001 - observe mode: a failed call never stops a start
                logger.warning("Task protection: the call failed (%s) (REQ-594)", type(exc).__name__)
        if self.left() >= FAST_LEFT and not self.clearing:
            return True
        self.unconfirmed_starts += 1
        logger.warning("Task protection: a start goes on unconfirmed after %.1f s, observe mode (last call: %s) "
                       "(REQ-594)", self.clock() - began, self.last)
        return False

    def converge(self):
        """The convergence in flight, shared by every waiter; started when none is."""
        if self._call is None or self._call.done():
            self._call = asyncio.get_running_loop().create_task(self._converge())
        return self._call

    async def _converge(self):
        for _ in range(ROUNDS):
            if self.wanted():
                if self.left() >= RENEW_LEFT or not await self._enable():
                    return
            elif self.valid_until is not None or self.maybe_on:
                if not await self._clear():
                    return
            else:
                return

    async def _ask(self, fn, *args):
        """A call to the agent on the one dedicated worker thread."""
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="task-protection")
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def _enable(self):
        started = self.clock()
        outcome, detail, until = await self._ask(self.agent.set, True)
        self._record("enable", outcome, detail, started)
        if outcome == "confirmed":
            self.valid_until = self.clock() + min(GRANT, until - self.wall())
            self.maybe_on, self.failing, self.retry_at, self.retries = False, False, None, 0
            return True
        self.maybe_on = self.maybe_on or outcome == "unclear"
        self.failing = True
        self._backoff()
        return False

    async def _clear(self):
        self.clearing = True
        started = self.clock()
        try:
            outcome, detail, _ = await self._ask(self.agent.set, False)
        finally:
            self.clearing = False
        self._record("clear", outcome, detail, started)
        if outcome == "confirmed":
            self.valid_until, self.maybe_on, self.retry_at, self.retries = None, False, None, 0
            return True
        if outcome == "unclear":   # it may still land later: believed off, maybe on
            self.valid_until, self.maybe_on = None, True
            self.unclear_clears += 1
            self.unclear_clear_at = round(self.wall(), 3)
        self._backoff()
        return False

    def _backoff(self):
        self.retry_at = self.clock() + RETRIES[min(self.retries, len(RETRIES) - 1)]
        self.retries += 1

    def _record(self, call, outcome, detail, started):
        self.last = {"call": call, "outcome": outcome, "at": round(self.wall(), 3)}
        log = logger.info if outcome == "confirmed" else logger.warning
        log("Task protection: %s %s%s in %.1f s (REQ-594)", call, outcome, f" ({detail})" if detail else "",
            self.clock() - started)

    async def check(self):
        """The minute check: while protection is wanted, read the state and enable again on off or near the end;
        otherwise converge when what is believed differs from what is wanted, after the retry wait."""
        if self._call is not None and not self._call.done():
            return
        due = self.retry_at is None or self.clock() >= self.retry_at
        if self.wanted():
            if self.left() < RENEW_LEFT:
                if due:
                    await self.converge()
                return
            believed = self.valid_until
            state, detail, until = await self._ask(self.agent.get)
            if self.valid_until != believed or (self._call is not None and not self._call.done()):
                return   # a call changed what is believed while the state was read: the read is stale
            if state == "on":
                self.valid_until = self.clock() + min(GRANT, until - self.wall())
            elif state == "off":
                self.valid_until = None
                logger.warning("Task protection: read off while work is held; enabling again (REQ-594)")
            else:
                logger.warning("Task protection: the state could not be read (%s) (REQ-594)", detail)
                return
            if self.left() < RENEW_LEFT:
                await self.converge()   # off, or near the end: at once, whatever the retry wait
        elif (self.valid_until is not None or self.maybe_on) and due:
            await self.converge()

    def changed(self):
        """Where work starts or ends: converge soon when what is believed differs from what is wanted."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._start_loop()
        if self.wanted():
            if self.left() < RENEW_LEFT:
                self.converge()
        elif self.valid_until is not None or self.maybe_on:
            self.converge()

    def _start_loop(self):
        if self._loop is None or self._loop.done():
            self._loop = asyncio.get_running_loop().create_task(self._every())

    async def _every(self):
        while True:
            await asyncio.sleep(CHECK_EVERY)
            try:
                await self.check()
            except Exception as exc:  # noqa: BLE001 - the minute check never stops; the next one tries again
                logger.warning("Task protection: the minute check failed (%s) (REQ-594)", type(exc).__name__)


_mode = None
_manager = None


def manager():
    """The process's manager, or None when protection is off. The setting is read once."""
    global _mode, _manager
    if _mode is None:
        _mode = mode()
        if _mode == "observe":
            from backend import control
            _manager = Manager(Agent(os.environ[AGENT_ENV], os.environ[METADATA_ENV]), control.work)
            logger.info("Task protection on, observe mode: the task is protected while it has work, and a start "
                        "that is not confirmed goes on (REQ-594 step 3c)")
        else:
            logger.info("Task protection off: %s is not observe (REQ-594)", SETTING)
    return _manager


async def gate(bound=GATE_WAIT):
    """The gate for a start: True when its task is protected. Off: at once, True."""
    m = manager()
    return True if m is None else await m.gate(bound)


def changed():
    """Where work starts or ends (backend.execution_slots, backend.headless_driver): converge when needed. Any error
    here is contained and logged: the notification sits after a slot is taken, in a run task's done callback and in
    the browser's reservation, where an exception would keep them held."""
    if _manager is not None:
        try:
            _manager.changed()
        except Exception as exc:  # noqa: BLE001 - a notification never wedges a slot, a run task or the browser
            logger.warning("Task protection: the work notification failed (%s) (REQ-594)", type(exc).__name__)


def state():
    """The protection's state for /_control/quiescence."""
    return _manager.state() if _manager is not None else {"mode": "off"}


START_PATHS = ("/runs/start", "/runs/start-batch", "/runs/parallel")   # the dashboard's starts (backend/main.py)
FOLDER_START = re.compile(r"/folders/[^/]+/run")                     # a folder run (backend/routes/folders.py)


def mount(inner):
    """The gate in front of the four HTTP starts, inside the demo's guard (backend/asgi.py), so a start the demo
    refuses never reaches it, and before each route's own checks, so nothing awaits between a route's busy check
    and its spawn (REQ-606). Only a request with a valid login passes the gate; any other goes on to its route,
    which refuses it, without a call. The admission lasts until the route has answered, by which time the route has
    registered its work (a run task spawned, or the folder's slot taken) or refused. The agents' starts are gated in
    backend/agent_runs.py; a folder's children and the agents' handoff call start_run directly and meet no gate.
    Off: `inner` unchanged."""
    m = manager()   # reads the setting now, so a wrong one stops the process at start
    if m is None:
        return inner
    from backend.activity import has_login

    async def app(scope, receive, send):
        path = scope.get("path") or ""
        if (scope.get("type") == "http" and scope.get("method") == "POST"
                and (path in START_PATHS or FOLDER_START.fullmatch(path)) and has_login(scope)):
            with m.admission():
                await m.gate(GATE_WAIT)
                await inner(scope, receive, send)
            return
        await inner(scope, receive, send)

    return app
