"""REQ-594 clauses 5 and 12 (phase 2, step 3a): the app's read-only answers to the lifecycle controller.

Design: the step 3 design, sections 5 and 6 (dry run). Two paths, for the
controller only:
- GET /_control/quiescence answers whether the app is idle: no work, and two hours since the last
  activity (backend.activity, which records every start and end of work where it happens). It gives
  the activity time, the idle seconds and the work it counts: the admission slot held, TestRobin's
  browser reserved, run tasks not yet finished. Asking changes nothing, except that work seen running
  also counts as activity at that moment.
- GET /_control/ready reads a known record from the database, an organization (every working installation
  has one: the demo's, which every start seeds, or its users'; not the demo's alone, which a start may refuse
  to seed), and answers 200 with {"ready": true} and no content, or 200 with
  {"ready": false}: never 503, which CloudFront would replace by its waking page (REQ-594 clause 6 as
  clarified 2026-11-10; the reconciler reads both forms).
  The answer also names the process that made the read: "task" (its ARN) and "start" (its start id), both
  null outside ECS and while the task's name is not established (step 6 part 4 (b); the owner takes "ready"
  only with the identity it bound). Readers that look only at "ready" are unaffected.

Both need the controller's credential in X-TestRobin-Control, compared in constant time with
CONTROL_SECRET (REQ-597 clause 2 as clarified 2026-11-10; surrounding whitespace is not part of it, as
with the origin secret). Without it, with a wrong one, or when no credential is configured, every
/_control/ path answers 404 as if it did not exist, and the log says once whether control is on. These
answers do not count as use. The wrapper sits inside the origin check (backend.asgi), so the
controller's requests also need the origin header.

REQ-594 clause 11, step 6 part 4 (a) (the step 6 plan): one mutating call, POST /_control/admission, closes or opens the gate for NEW work
(backend.execution_slots). Body, at most 1024 bytes of JSON: {"admission": "closed"|"open", "task": this task's ARN,
"start": this process's start id, "seq": a non-negative integer}.
- It acts only on the process it names: task AND start id must be this process's own (a container restarted inside
  the same task is another process, with its gate as it started). Outside ECS, or while the task's name is not
  established, nothing is applied (409).
- seq orders the commands of the one controller: a higher one is applied; the same one with the same state is
  acknowledged again with a FRESH count of work (a lost answer is asked again with the same seq, never a new one);
  a lower one, or the same one with the other state, changes nothing (409, with what is in force).
- Everything is parsed and checked first. Then, with no await in between: identity and seq are checked again, the
  gate is set and the same work counts as quiescence's are read. So no start can slip between a close and its count.
- Closing releases no hold, cancels no task and is not activity. The answer, and GET /_control/quiescence, carry
  task, start, the gate, its seq, a start configuration error if any, the work and "busy". The controller may stop
  the task only on closed and not busy from the same process.
Drain, handover and end of work come later, not here.
"""
import hmac
import logging
import os

import json

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from backend import activity

logger = logging.getLogger("testrobin")

PREFIX = "/_control/"
HEADER = b"x-testrobin-control"
CREDENTIAL_ENV = "CONTROL_SECRET"
IDLE_SECONDS = 2 * 60 * 60   # REQ-594 clause 5


def valid_credential(value):
    """At least 32 lowercase hex characters, like the origin secret."""
    return len(value) >= 32 and all(c in "0123456789abcdef" for c in value)


def work():
    """What the app counts as work right now."""
    from backend import execution_slots
    from backend.headless_driver import RESERVED
    return {"admission_held": execution_slots.held(), "browser_reserved": bool(RESERVED),
            "run_tasks": execution_slots.task_count()}


def known_record_present():
    """True when an organization can be read from the database (see the module's docstring)."""
    from backend.db import get_db
    from backend.db.models import Organization
    db = next(get_db())
    try:
        return db.query(Organization.id).first() is not None
    finally:
        db.close()


BODY_LIMIT = 1024


def own_identity():
    """(task ARN, start id) of this process once its task's name is established, else None: outside ECS, and while
    the name is not read yet, there is no task to name and nothing may be applied."""
    from backend import run_sweep
    return run_sweep.established()


def gate_view(counts, identity):
    """What the controller reads of the gate: who answers, the gate, and the work counted NOW."""
    from backend import execution_slots
    task, start = identity or (None, None)
    return {**execution_slots.gate(), "task": task, "start": start, "work": counts, "busy": any(bool(v) for v in counts.values())}


def command(body):
    """The admission command of a request body, or None when it is not exactly one."""
    try:
        asked = json.loads(body)
    except ValueError:
        return None
    if not isinstance(asked, dict) or set(asked) != {"admission", "task", "start", "seq"}:
        return None
    seq = asked["seq"]
    if asked["admission"] not in ("closed", "open") or not isinstance(asked["task"], str) or not isinstance(asked["start"], str):
        return None
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        return None
    return asked


def apply(asked, identity, work_counts):
    """The synchronous step: (status, answer). Nothing here awaits."""
    from backend import execution_slots
    if identity is None or (asked["task"], asked["start"]) != tuple(identity):
        return 409, {"detail": "not this process", **gate_view(work_counts(), identity)}
    now = execution_slots.gate()
    if now["seq"] is not None and (asked["seq"] < now["seq"] or (asked["seq"] == now["seq"] and asked["admission"] != now["admission"])):
        return 409, {"detail": "stale", **gate_view(work_counts(), identity)}
    if now["seq"] is None or asked["seq"] > now["seq"]:
        execution_slots.set_gate(asked["admission"] == "closed", asked["seq"])
    return 200, gate_view(work_counts(), identity)


async def read_body(receive, limit=BODY_LIMIT):
    """The request's body, or None when it is longer than the limit or the client went away."""
    data = b""
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            return None
        data += message.get("body") or b""
        if len(data) > limit:
            return None
        if not message.get("more_body"):
            return data


def quiescence(counts, now=None, identity=None):
    """The quiescence answer for the given work counts; work seen running counts as activity now."""
    busy = any(bool(v) for v in counts.values())
    if busy:
        activity.touch(now)
    idle = activity.idle_seconds(now)
    from backend import task_protection
    return {"quiescent": not busy and idle >= IDLE_SECONDS, "idle_seconds": int(idle),
            "last_activity_at": activity.last_activity(), "work": counts,
            "protection": task_protection.state(),   # REQ-594 step 3c
            "gate": gate_view(counts, (identity or own_identity)())}   # REQ-594 step 6 part 4 (a)


def mount(inner, credential=None, work_counts=None, ready=None, identity=None):
    """Answer /_control/ paths for the controller; pass everything else to `inner` unchanged."""
    if credential is None:
        credential = os.environ.get(CREDENTIAL_ENV) or str()
    credential = credential.strip()
    expected = credential.encode() if valid_credential(credential) else None
    work_counts = work_counts or work
    ready = ready or known_record_present
    identity = identity or own_identity
    if expected is not None:
        logger.info("Control on: the lifecycle controller's paths answer with its credential (REQ-594)")
    elif credential:
        logger.error("Control OFF: CONTROL_SECRET is malformed, so the controller's paths do not exist (REQ-594)")
    else:
        logger.info("Control off: no CONTROL_SECRET, so the controller's paths do not exist (REQ-594)")

    def allowed(scope):
        values = [v for name, v in scope.get("headers") or [] if name.lower() == HEADER]
        return expected is not None and len(values) == 1 and hmac.compare_digest(values[0], expected)

    async def app(scope, receive, send):
        path = scope.get("path") or ""
        if scope.get("type") != "http" or not path.startswith(PREFIX):
            await inner(scope, receive, send)
            return
        if allowed(scope) and scope.get("method") == "POST" and path == PREFIX + "admission":
            body = await read_body(receive)
            asked = command(body) if body is not None else None
            if asked is None:
                await JSONResponse({"detail": "not an admission command"}, status_code=400, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
            from backend import run_sweep
            await run_sweep.refusal()                     # a bounded try at this task's name, before the step below
            status, answer = apply(asked, identity(), work_counts)      # no await between its check, the gate and the count
            await JSONResponse(answer, status_code=status, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        if not allowed(scope) or scope.get("method") not in ("GET", "HEAD"):
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        if path == PREFIX + "quiescence":
            answer = quiescence(work_counts(), identity=identity)
            await JSONResponse(answer, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        if path == PREFIX + "ready":
            try:
                present = await run_in_threadpool(ready)
            except Exception as exc:  # noqa: BLE001 - any failure to read is "not ready"; only its type is logged
                logger.warning("Readiness check failed: %s", type(exc).__name__)
                present = False
            # REQ-594 step 6 part 4 (b), the owner's contract I6: the SAME answer that carries the database read names the
            # process that made it (task and start id, null while no name is established), so that "ready" cannot be
            # taken from one process and the gate opened on another. The identity is read after the database read.
            task, start = identity() or (None, None)
            await JSONResponse({"ready": bool(present), "task": task, "start": start}, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)

    return app
