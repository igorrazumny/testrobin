"""REQ-594 phase 2, step 3: the wake function, a read-only preview in dry run.

Plan: the wake plan, revision 3 (design section 7, revision 6). An AWS Lambda function
behind CloudFront's /_wake* route. Its URL's AuthType is AWS_IAM and only TestRobin's distribution reaches it, through
the distribution's origin access control, so Lambda refuses any request the distribution did not sign before this
code runs.

- Three paths and nothing else. POST /_wake answers 202 with {state, since, expected_seconds}; GET /_wake/status
  answers 200 with the same JSON; GET /_wake/page serves the waking page bundled with the function (for CloudFront's
  error responses from step 6). Every answer is Cache-Control: no-store. Any other path or method answers 404.
- Dry run is an explicit mode. WAKE_MODE=dry-run is the only value accepted in step 3; with any other value, or none,
  the function stops at start, which Lambda answers with its own 502, loud on purpose. In dry
  run the function never writes and never invokes anything, whatever the lifecycle item holds: POST /_wake answers
  the same preview as GET /_wake/status. Its role may only read the item and write its own log.
- The preview answers from the reconciler's latest dry-run record, the item's dry_run attribute, and counts it only
  when it is fresh and whole: its `at` a finite number at most 180 s old and at most 60 s ahead (clock skew; further
  ahead is unknown), and its observation read the item and ECS without error.
  - awake: a fresh record with exactly one attributable task (awake.identity true), a desired count of 1 and a
    successful public known-record read (awake.public_ready true);
  - asleep: a fresh record with a desired count of 0, no task and nothing pending;
  - everything else is "unknown". `since` is null, so the page counts from the visitor's own start; expected_seconds
    is 90, clause 4's target, except when awake (null).
- Failures. An item that cannot be read answers 500, never 502, 503 or 504 (the app's rule since P4). The DynamoDB
  read is bounded: two attempts in all (botocore's total_max_attempts; its max_attempts would count retries only), 1 s to connect and 2 s to read each, one backoff under 1 s between them, plus making the client:
  a budget of BUDGET_SECONDS under these bounds. Making the client, with its name resolution, is an allowance of 5 s
  (the first live run took 4.25 s in all at 128 MB, its read included: REPORT of 2026-11-10, Init Duration 50 ms),
  not a limit this code enforces, so the budget holds for the conditions
  tested, not for every cold start; make setup-wake prints its first run's REPORT line, and the live acceptance records
  it. A request that finds less than the budget and a margin left answers 500 at once.
  Everything else is caught at the top, so only a function that cannot start, or the wrong mode, meets Lambda's own
  502 (A3).
- One structured log line per request: the method, the path when it is one of the three, the state answered and the
  outcome. No header, no body and no address.
"""
import base64
import binascii
import hashlib
import importlib.util
import json
import math
import os
import time
from pathlib import Path

MODES = ("dry-run", "live")   # live: REQ-594 step 6 part 4 (c), the step 6 wake commands design
MODE_ENV, TABLE_ENV, OWNER_ENV = "WAKE_MODE", "LIFECYCLE_TABLE", "OWNER_FUNCTION"
KEY = {"pk": {"S": "app"}}
FRESH_SECONDS = 180      # a record older than this is unknown
SKEW_SECONDS = 60        # a record up to this far ahead still counts (clock skew); further ahead is unknown
EXPECTED_SECONDS = 90    # REQ-594 clause 4's target for a wake
CONNECT_SECONDS, READ_SECONDS, ATTEMPTS = 1, 2, 2   # the DynamoDB client's bounds: two attempts in all
BACKOFF_SECONDS = 1      # botocore's standard mode waits less than 1 s before its first retry
CLIENT_SECONDS = 5       # making the client and resolving the name, once per container: an allowance, not an enforced
                         # limit; the first live run took 4.25 s in all at 128 MB
BUDGET_SECONDS = CLIENT_SECONDS + ATTEMPTS * (CONNECT_SECONDS + READ_SECONDS) + BACKOFF_SECONDS   # 12 s under these bounds
MARGIN_SECONDS = 1       # left for the answer; the function's timeout (setup-wake.sh) is at least the budget plus this
PAGE = Path(__file__).with_name("index.html")   # deploy/aws/waking-page/index.html, bundled by setup-wake.sh
PATHS = {("POST", "/_wake"), ("GET", "/_wake/status"), ("GET", "/_wake/page")}
NO_STORE = "no-store"


def settings(env=None):
    """(mode, table, owner function). WAKE_MODE must be dry-run or live, the table must be named, and live also names the
    owner's function; otherwise the function stops, which Lambda answers with its own 502 (no silent default)."""
    env = os.environ if env is None else env
    if env.get(MODE_ENV) not in MODES:
        raise RuntimeError(f"{MODE_ENV} must be one of {', '.join(MODES)}, not {env.get(MODE_ENV)!r} (REQ-594)")
    if not env.get(TABLE_ENV):
        raise RuntimeError(f"{TABLE_ENV} is not set (REQ-594)")
    if env[MODE_ENV] == "live" and not env.get(OWNER_ENV):
        raise RuntimeError(f"{OWNER_ENV} is not set, and the live mode nudges the owner's function (REQ-594)")
    return env[MODE_ENV], env[TABLE_ENV], env.get(OWNER_ENV)


MODE, TABLE, OWNER = settings()   # at start: a wrong mode stops the function before it serves anything


def plain(value):
    """A DynamoDB attribute value as plain Python; the same reading as the reconciler's plain(), which writes the
    record (deploy/aws/lifecycle/reconciler.py)."""
    (kind, raw), = value.items()
    if kind in ("S", "BOOL"):
        return raw
    if kind == "N":
        return float(raw) if any(c in raw for c in ".eE") else int(raw)
    if kind == "NULL":
        return None
    if kind == "M":
        return {k: plain(v) for k, v in raw.items()}
    if kind == "L":
        return [plain(v) for v in raw]
    raise ValueError(f"unexpected DynamoDB type {kind}")


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def preview(item, now):
    """(state, why) from the lifecycle item as GetItem returns it: "awake", "asleep" or "unknown"."""
    if "dry_run" not in item:
        return "unknown", "no dry-run record"
    try:
        record = plain(item["dry_run"])
    except (ValueError, TypeError, AttributeError):
        return "unknown", "an unreadable dry-run record"
    if not isinstance(record, dict) or not _number(record.get("at")):
        return "unknown", "the record has no readable time"
    age = now - record["at"]
    if age > FRESH_SECONDS:
        return "unknown", f"the record is {int(age)} s old"
    if age < -SKEW_SECONDS:
        return "unknown", f"the record is {int(-age)} s ahead"
    observed = record.get("observed") if isinstance(record.get("observed"), dict) else {}
    service = observed.get("service") if isinstance(observed.get("service"), dict) else None
    if service is None or "error" in service or observed.get("item") not in ("present", "absent"):
        return "unknown", "the observation did not read the item and ECS"
    awake = record.get("awake") if isinstance(record.get("awake"), dict) else {}
    if awake.get("identity") is True and awake.get("public_ready") is True and service.get("desired") == 1:
        return "awake", "one attributable task, and the public readiness read succeeded"
    if service.get("desired") == 0 and observed.get("tasks") == [] and service.get("pending") == 0:
        return "asleep", "no task, nothing pending, desired count 0"
    return "unknown", "neither awake nor asleep in the latest record"


def body(state):
    return {"state": state, "since": None, "expected_seconds": None if state == "awake" else EXPECTED_SECONDS}


def respond(status, content, content_type="application/json"):
    text = content if isinstance(content, str) else json.dumps(content)
    return {"statusCode": status, "headers": {"Content-Type": content_type, "Cache-Control": NO_STORE},
            "body": text, "isBase64Encoded": False}


def where(event):
    """(method, path): the path only when it is one of the three, else "other"; an event that is not a mapping is
    ("", "other"). Never raises, so the last guard's log line names them too."""
    try:
        http = (event.get("requestContext") or {}).get("http") or {}
        method, path = str(http.get("method") or "").upper(), str(event.get("rawPath") or "")
    except AttributeError:
        return "", "other"
    return method, path if (method, path) in PATHS else "other"


def handle(event, read_item, now, page, time_left=None):
    """(response, log): the answer to one function-URL request. read_item() returns the item; page() the bundled
    waking page; time_left is what remains of the invocation, in seconds, when known."""
    method, path = where(event)
    log = {"wake": MODE, "method": method, "path": path}
    if path == "other":
        return respond(404, {"error": "not found"}), dict(log, outcome=404)
    if path == "/_wake/page":
        return respond(200, page(), "text/html; charset=utf-8"), dict(log, outcome=200)
    if time_left is not None and time_left < BUDGET_SECONDS + MARGIN_SECONDS:   # the read could outlast the invocation
        return respond(500, {"error": "the wake state could not be read"}), dict(log, outcome=500, error="no time left")
    try:
        state, why = preview(read_item(), now)
    except Exception as exc:  # noqa: BLE001 - an unreadable item is the function's own failure: 500, never 502
        return respond(500, {"error": "the wake state could not be read"}), dict(log, outcome=500, error=type(exc).__name__)
    status = 202 if method == "POST" else 200
    return respond(status, body(state)), dict(log, outcome=status, state=state, why=why)


# --- live (REQ-594 step 6 part 4 (c); the wake commands' contract v .4, sections 2 and 3) ------------------------------

INTENT = {"pk": {"S": "intent#live"}}
BODY = b'{"wake":"page"}'                # the page's own body: a POST counts only with exactly these bytes (3.1)
BODY_LIMIT = 64                          # bytes of a body that are looked at
BODY_HASH = hashlib.sha256(BODY).hexdigest()
READ_ALLOWANCE = ATTEMPTS * (CONNECT_SECONDS + READ_SECONDS) + BACKOFF_SECONDS   # one read with its two attempts: 7 s
ONCE_ALLOWANCE = CONNECT_SECONDS + READ_SECONDS                                  # the ADD, or the nudge: one attempt each, 3 s
LIVE_BUDGET_SECONDS = CLIENT_SECONDS + 2 * READ_ALLOWANCE + 2 * ONCE_ALLOWANCE      # 25 s; allowances, not bounds on a call (P1)
WAKING = ("starting", "publishing", "proving", "opening", "closing", "reopening", "parking", "waiting", "stopping")
NUDGE = json.dumps({"nudge": "testrobin-wake"}).encode()      # an event without a receipt: the owner's ordinary step
REFUSED = ("AccessDenied", "UnrecognizedClient", "ValidationException", "ResourceNotFoundException", "InvalidSignature")
_PURE = []


class Unreadable(Exception):
    """An item, or a value on it, is not of its form (3.2): never taken for absent or for 0."""


class NoTime(Exception):
    """Too little of the invocation is left for the call that comes next (3.5): it is not begun."""


def lifecycle():
    """(owner_store, owner, origin_mover): the owner's own pure modules, bundled beside this file by setup-wake.sh --live
    (in this repository they are deploy/aws/lifecycle/). An active owner is decided by the store's own reading (2)."""
    if not _PURE:
        here = Path(__file__).resolve().parent
        folder = here if (here / "owner_store.py").exists() else here.parent / "lifecycle"
        for name in ("owner_store", "owner", "origin_mover"):
            spec = importlib.util.spec_from_file_location(f"{name}_of_wake", folder / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _PURE.append(module)
    return tuple(_PURE)


def code_of(failed):
    """The service's error code of a client error, else the exception's kind: only for the log and the refusal table."""
    error = getattr(failed, "response", None)
    return str(((error or {}).get("Error") or {}).get("Code") or type(failed).__name__) if isinstance(error, dict) else type(failed).__name__


def counted(event):
    """Whether a POST carries exactly the page's body and that body's hash (3.1). Byte equality; a body that does not
    decode is no body; nothing here is a secret or an authentication. The text is bounded BEFORE it is decoded or encoded:
    a body longer than 64 bytes can never be the page's, so a longer text is not looked at."""
    try:
        raw = event.get("body")
        if not isinstance(raw, str):
            return False
        if event.get("isBase64Encoded") is True:
            if len(raw) > 4 * -(-BODY_LIMIT // 3):          # the base64 text of 64 bytes is at most 88 characters
                return False
            data = base64.b64decode(raw, validate=True)
        else:
            if len(raw) > BODY_LIMIT:                         # each character is at least one byte
                return False
            data = raw.encode("utf-8")
        headers = {str(name).lower(): value for name, value in (event.get("headers") or {}).items()}
    except (ValueError, TypeError, AttributeError, binascii.Error):
        return False
    return len(data[:BODY_LIMIT + 1]) <= BODY_LIMIT and data == BODY and headers.get("x-amz-content-sha256") == BODY_HASH


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class Held:
    """The DynamoDB client, keeping the item its last GetItem answered: the owner's state and the reconciler's record are
    read from ONE answer of the item app. `admit()` is asked immediately before the call (3.5)."""

    def __init__(self, ddb, admit=lambda: None):
        self.ddb, self.admit, self.item, self.failed = ddb, admit, None, None

    def get_item(self, **asked):
        self.item = None
        self.admit()                      # NoTime: the read is not begun
        try:
            answer = self.ddb.get_item(**asked)
        except Exception as failed:  # noqa: BLE001 - kept for the caller: a failed read is no reading
            self.failed = failed
            raise
        self.item = answer.get("Item") if isinstance(answer, dict) else None
        return answer


def observe(ddb, admit=lambda: None):
    """(owner state, app item, pending, served), the two strongly consistent reads, app first; Unreadable when no owner is
    active or a value is not of its form (3.2, row 1); the client's own failure is raised as it was (500). `admit()` is
    asked immediately before EACH read and raises NoTime when too little time is left for it (3.5)."""
    store, owner, mover = lifecycle()
    held = Held(ddb, admit)
    try:
        (_, state), _ = store.Step(held, TABLE, None, owner, mover).read()
    except NoTime:
        raise
    except store.Problem as problem:
        if held.failed is not None:
            raise held.failed from None
        if isinstance(problem.__context__, NoTime):  # the store turned the refused read into its own problem
            raise problem.__context__ from None
        raise Unreadable(str(problem)) from None
    if state is None:
        raise Unreadable("no owner is active")
    if not isinstance(state, dict) or state.get("phase") not in owner.PHASES:
        raise Unreadable("the owner's phase is not one it knows")
    if "wake" in state:                   # only an ABSENT wake takes the default; a present one is read as it is
        wake = state["wake"]
        if not (isinstance(wake, dict) and all(key in wake and whole(wake[key]) for key in ("pending", "served"))):
            raise Unreadable("the owner's wake is not a mapping of whole numbers")
    else:
        wake = {"pending": 0, "served": 0}
    admit()
    found = ddb.get_item(TableName=TABLE, Key=INTENT, ConsistentRead=True, ProjectionExpression="wake_pending").get("Item") or {}
    raw = found.get("wake_pending")
    if raw is None:
        pending = 0
    elif isinstance(raw, dict) and set(raw) == {"N"} and isinstance(raw["N"], str) and raw["N"].isdigit():
        pending = int(raw["N"])
    else:
        raise Unreadable("intent#live's wake_pending is not a whole number")
    return state, held.item or {}, pending, wake["served"]


def identity(values):
    """The values as one identity only when each is a non-empty text; None otherwise: equal absences are no
    identity."""
    values = tuple(values)
    return values if all(isinstance(v, str) and v for v in values) else None


def recorded_task(item):
    """(arn, revision) of the reconciler's record's ONE observed task, each a non-empty text, or None. The record's
    address is the task's PRIVATE one and the owner's the PUBLIC one the origin name publishes: never compared (v .5)."""
    try:
        tasks = plain(item["dry_run"])["observed"]["tasks"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not isinstance(tasks, list) or len(tasks) != 1 or not isinstance(tasks[0], dict):
        return None
    return identity(tasks[0].get(key) for key in ("arn", "revision"))


def live_state(state, item, pending, served, wrote, now):
    """(state, why) by the ordered table's rows 2 to 7 (3.4); row 1 is the caller's (Unreadable)."""
    phase = state["phase"]
    if phase in ("unresolved", "halted"):
        return "unknown", f"the owner is {phase}"
    if pending > served or wrote:
        return "waking", "this request's wake was written, or may have been" if wrote else f"a wake is pending (asked {pending}, served {served})"
    if phase in WAKING:
        return "waking", f"the owner is {phase}"
    if phase == "asleep":
        return "asleep", "the owner is asleep and no wake is pending"
    if phase == "awake":
        shown, why = preview(item, now)
        if shown != "awake":
            return "unknown", f"the owner is awake, without a fresh positive record ({why})"
        bound, seen = identity(state.get(key) for key in ("task", "definition")), recorded_task(item)
        if bound is None or seen is None:
            return "unknown", "the owner is awake, and its bound task or the record's one task is not a whole identity"
        if seen != bound:
            return "unknown", "the owner is awake, and the record's task is not the owner's bound task"
        return "awake", "the owner is awake, and a fresh record proves its own task ready"
    return "unknown", f"the owner's phase {phase}"


def add_wake(client):
    """ONE ADD of 1 to intent#live's wake_pending, sent once: "ok" | "refused" | "unknown" (it may have applied)."""
    try:
        client.update_item(TableName=TABLE, Key=INTENT, UpdateExpression="ADD #w :one", ExpressionAttributeNames={"#w": "wake_pending"},
                           ExpressionAttributeValues={":one": {"N": "1"}}, ReturnValues="NONE")
    except Exception as failed:  # noqa: BLE001 - only an authorization or validation error says "not applied"
        return "refused" if code_of(failed).startswith(REFUSED) else "unknown"
    return "ok"


def nudge(client):
    """ONE asynchronous invocation of the owner's function, sent once; its failure changes nothing (the intent stays)."""
    try:
        client.invoke(FunctionName=OWNER, InvocationType="Event", Payload=NUDGE)
    except Exception as failed:  # noqa: BLE001 - best effort: the owner's scheduled run takes the intent
        return f"failed ({code_of(failed)})"
    return "sent"


def handle_live(event, reader, writer, invoker, now, page, time_left=None):
    """(response, log) of one request in live mode (3). reader() makes the read client, writer() and invoker() the one-attempt ones;
    time_left() is what remains of the invocation, in seconds, or None."""
    method, path = where(event)
    log = {"wake": "live", "method": method, "path": path}
    if path == "other":
        return respond(404, {"error": "not found"}), dict(log, outcome=404)
    if path == "/_wake/page":
        return respond(200, page(), "text/html; charset=utf-8"), dict(log, outcome=200)
    post = method == "POST"
    count = post and counted(event)

    def left(allowance):
        return time_left is None or time_left() >= allowance + MARGIN_SECONDS

    def answer(status, state, why, asked=None, **more):
        content = dict(body(state), **({"asked": asked} if post else {}))
        return respond(status, content), dict(log, outcome=status, state=state, why=why, **({"asked": asked} if post else {}), **more)

    def admit():                                         # asked immediately before each read, after its client exists
        if not left(READ_ALLOWANCE):
            raise NoTime("too little time left for a read")
    try:
        state, item, pending, served = observe(reader(), admit)
    except Unreadable as bad:
        return answer(202 if post else 200, "unknown", str(bad), False if post else None)
    except NoTime:
        return respond(500, {"error": "the wake state could not be read"}), dict(log, outcome=500, error="no time left")
    except Exception as failed:  # noqa: BLE001 - the client's failure: nothing was read, nothing is written
        return respond(500, {"error": "the wake state could not be read"}), dict(log, outcome=500, error=code_of(failed))
    if not count:
        return answer(202 if post else 200, *live_state(state, item, pending, served, False, now), False if post else None)
    if pending > served:                                 # asked and not yet served: coalesced, nothing written (3.3)
        return answer(202, *live_state(state, item, pending, served, False, now), True)
    try:
        client = writer()                                # the client first, then the time it leaves
    except Exception as failed:  # noqa: BLE001 - no client: nothing is written
        return respond(500, {"error": "the wake could not be recorded", "asked": False}), dict(log, outcome=500, asked=False, add=f"no client ({code_of(failed)})")
    if not left(ONCE_ALLOWANCE):
        return answer(202, *live_state(state, item, pending, served, False, now), False, add="no time left")
    added = add_wake(client)
    if added == "refused":
        return respond(500, {"error": "the wake could not be recorded", "asked": False}), dict(log, outcome=500, asked=False, add="refused")
    try:
        client = invoker()
    except Exception as failed:  # noqa: BLE001 - best effort: the intent stays for the owner's scheduled run
        client, sent = None, f"failed (no client: {code_of(failed)})"
    if client is not None:
        sent = nudge(client) if left(ONCE_ALLOWANCE) else "skipped: no time left"
    return answer(202, *live_state(state, item, pending, served, True, now), True if added == "ok" else "unknown", add=added, nudge=sent)


_client = None
_once = {}


def _dynamodb():
    """One client per container: two attempts in all, each bounded (A3)."""
    global _client
    if _client is None:
        import boto3                       # provided by the Lambda runtime
        from botocore.config import Config
        _client = boto3.client("dynamodb", config=Config(
            connect_timeout=CONNECT_SECONDS, read_timeout=READ_SECONDS,
            retries={"total_max_attempts": ATTEMPTS, "mode": "standard"}))
    return _client


def _one_attempt(name):
    """A client of ONE attempt (live): the ADD on DynamoDB, or the nudge on Lambda; made once per container (C3)."""
    if name not in _once:
        import boto3                       # provided by the Lambda runtime
        from botocore.config import Config
        _once[name] = boto3.client(name, config=Config(connect_timeout=CONNECT_SECONDS, read_timeout=READ_SECONDS,
                                                       retries={"total_max_attempts": 1, "mode": "standard"}))
    return _once[name]


def handler(event, context):
    """The Lambda entry: one answer and one log line; anything unexpected is a 500, never Lambda's own 502."""
    try:
        def read_item():
            return _dynamodb().get_item(TableName=TABLE, Key=KEY, ConsistentRead=True,
                                        ProjectionExpression="dry_run").get("Item") or {}
        page = lambda: PAGE.read_text(encoding="utf-8")   # noqa: E731
        if MODE == "live":
            left = (lambda: context.get_remaining_time_in_millis() / 1000.0) if context is not None else None
            response, log = handle_live(event, _dynamodb, lambda: _one_attempt("dynamodb"), lambda: _one_attempt("lambda"), time.time(), page, left)
        else:
            left = context.get_remaining_time_in_millis() / 1000.0 if context is not None else None
            response, log = handle(event, read_item, time.time(), page, left)
    except Exception as exc:  # noqa: BLE001 - the last guard: a failure of this code is a 500 too
        method, path = where(event)
        response = respond(500, {"error": "the wake function failed"})
        log = {"wake": MODE, "method": method, "path": path, "outcome": 500, "error": type(exc).__name__}
    print(json.dumps(log))
    return response
