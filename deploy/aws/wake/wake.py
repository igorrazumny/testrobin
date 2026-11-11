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
import json
import math
import os
import time
from pathlib import Path

MODE = "dry-run"
MODE_ENV, TABLE_ENV = "WAKE_MODE", "LIFECYCLE_TABLE"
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
    """The table's name. WAKE_MODE must be dry-run in step 3, and the table must be named; otherwise the function
    stops, which Lambda answers with its own 502 (no silent default)."""
    env = os.environ if env is None else env
    if env.get(MODE_ENV) != MODE:
        raise RuntimeError(f"{MODE_ENV} must be {MODE} in step 3, not {env.get(MODE_ENV)!r} (REQ-594)")
    if not env.get(TABLE_ENV):
        raise RuntimeError(f"{TABLE_ENV} is not set (REQ-594)")
    return env[TABLE_ENV]


TABLE = settings()   # at start: a wrong mode stops the function before it serves anything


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


_client = None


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


def handler(event, context):
    """The Lambda entry: one answer and one log line; anything unexpected is a 500, never Lambda's own 502."""
    try:
        def read_item():
            return _dynamodb().get_item(TableName=TABLE, Key=KEY, ConsistentRead=True,
                                        ProjectionExpression="dry_run").get("Item") or {}
        left = context.get_remaining_time_in_millis() / 1000.0 if context is not None else None
        response, log = handle(event, read_item, time.time(), lambda: PAGE.read_text(encoding="utf-8"), left)
    except Exception as exc:  # noqa: BLE001 - the last guard: a failure of this code is a 500 too
        method, path = where(event)
        response = respond(500, {"error": "the wake function failed"})
        log = {"wake": MODE, "method": method, "path": path, "outcome": 500, "error": type(exc).__name__}
    print(json.dumps(log))
    return response
