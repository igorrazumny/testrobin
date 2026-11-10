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

Both need the controller's credential in X-TestRobin-Control, compared in constant time with
CONTROL_SECRET (REQ-597 clause 2 as clarified 2026-11-10; surrounding whitespace is not part of it, as
with the origin secret). Without it, with a wrong one, or when no credential is configured, every
/_control/ path answers 404 as if it did not exist, and the log says once whether control is on. These
answers do not count as use. The wrapper sits inside the origin check (backend.asgi), so the
controller's requests also need the origin header. The mutating calls (admission, drain, handover,
end of work) come with the controller's activation, not here.
"""
import hmac
import logging
import os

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


def quiescence(counts, now=None):
    """The quiescence answer for the given work counts; work seen running counts as activity now."""
    busy = any(bool(v) for v in counts.values())
    if busy:
        activity.touch(now)
    idle = activity.idle_seconds(now)
    from backend import task_protection
    return {"quiescent": not busy and idle >= IDLE_SECONDS, "idle_seconds": int(idle),
            "last_activity_at": activity.last_activity(), "work": counts,
            "protection": task_protection.state()}   # REQ-594 step 3c


def mount(inner, credential=None, work_counts=None, ready=None):
    """Answer /_control/ paths for the controller; pass everything else to `inner` unchanged."""
    if credential is None:
        credential = os.environ.get(CREDENTIAL_ENV) or str()
    credential = credential.strip()
    expected = credential.encode() if valid_credential(credential) else None
    work_counts = work_counts or work
    ready = ready or known_record_present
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
        if not allowed(scope) or scope.get("method") not in ("GET", "HEAD"):
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        if path == PREFIX + "quiescence":
            answer = quiescence(work_counts())
            await JSONResponse(answer, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        if path == PREFIX + "ready":
            try:
                present = await run_in_threadpool(ready)
            except Exception as exc:  # noqa: BLE001 - any failure to read is "not ready"; only its type is logged
                logger.warning("Readiness check failed: %s", type(exc).__name__)
                present = False
            await JSONResponse({"ready": bool(present)}, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)

    return app
