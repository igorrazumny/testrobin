"""REQ-594 phase 2, step 3: the wake function, a read-only preview in dry run (deploy/aws/wake/wake.py).

Plan: the wake plan, revision 3. A stand-in DynamoDB client answers GetItem and fails the
test on any other call, so these tests prove that the preview writes and invokes nothing, whatever the item holds.
"""
import importlib.util
import json
import re
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "deploy" / "aws" / "wake" / "wake.py"
SETUP = ROOT / "deploy" / "aws" / "setup-wake.sh"
PAGE = ROOT / "deploy" / "aws" / "waking-page" / "index.html"
_REC = importlib.util.spec_from_file_location("reconciler", ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py")
rec = importlib.util.module_from_spec(_REC)
_REC.loader.exec_module(rec)
NOW = 1_731_250_000.0
TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:58"
ENV = {"WAKE_MODE": "dry-run", "LIFECYCLE_TABLE": "testrobin-lifecycle"}


def load(monkeypatch, env):
    for name in ("WAKE_MODE", "LIFECYCLE_TABLE", "OWNER_FUNCTION"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("wake", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def wake(monkeypatch):
    return load(monkeypatch, ENV)


class Dynamo:
    """GetItem only; any other call fails the test."""
    def __init__(self, item=None, fail=False):
        self.item, self.fail, self.calls = item, fail, []

    def get_item(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise ConnectionError("down")
        return {"Item": self.item} if self.item is not None else {}

    def __getattr__(self, name):
        raise AssertionError(f"the wake function called dynamodb.{name}")


def record(at=NOW, desired=1, tasks=1, pending=0, identity=True, public_ready=True, service_error=None, item="present"):
    """A dry-run record as the reconciler stores it (its typed() form)."""
    service = {"error": service_error} if service_error else {
        "desired": desired, "running": tasks, "pending": pending, "task_definition": TD, "deployments": 1}
    observed = {"item": item, "state": None, "service": service,
                "tasks": [{"arn": f"task/{i}", "revision": TD, "status": "RUNNING", "health": "HEALTHY",
                           "address": "172.31.5.6", "protected": False} for i in range(tasks)],
                "app": {"asked": bool(tasks), "error": None}}
    awake = None if service_error else {"identity": identity, "routing": None, "public_ready": public_ready,
                                        "proven": False, "why": "no origin name before the cutover"}
    return {"pk": {"S": "app"}, "dry_run": rec.typed({"at": at, "mode": "dry run", "would": "nothing", "why": "x",
                                                       "email_igor": False, "unknown_since": None, "alerted": False,
                                                       "awake": awake, "observed": observed})}


def event(method="GET", path="/_wake/status", **extra):
    return {"version": "2.0", "rawPath": path, "requestContext": {"http": {"method": method, "path": path}}, **extra}


def ask(wake, monkeypatch, item=None, method="GET", path="/_wake/status", fail=False, now=NOW):
    db = Dynamo(item, fail)
    monkeypatch.setattr(wake, "_client", db)
    monkeypatch.setattr(wake.time, "time", lambda: now)
    monkeypatch.setattr(wake, "PAGE", PAGE)
    response = wake.handler(event(method, path), None)
    return response, db


# --- the mode -------------------------------------------------------------------------------------------------

def test_the_mode_is_dry_run_or_the_function_stops(monkeypatch):
    assert load(monkeypatch, ENV).TABLE == "testrobin-lifecycle"
    for env in ({}, {"LIFECYCLE_TABLE": "t"}, {"WAKE_MODE": "live", "LIFECYCLE_TABLE": "t"},
                {"WAKE_MODE": "DRY-RUN", "LIFECYCLE_TABLE": "t"}, {"WAKE_MODE": "", "LIFECYCLE_TABLE": "t"},
                {"WAKE_MODE": "dry-run"}):
        with pytest.raises(RuntimeError):     # at start: Lambda answers its own 502, loud on purpose (A3)
            load(monkeypatch, env)


# --- dry run writes and invokes nothing -------------------------------------------------------------------------

@pytest.mark.parametrize("state", [None, "asleep", "waking", "awake", "going_to_sleep", "replacing", "failed"])
def test_in_dry_run_nothing_is_written_or_invoked_whatever_the_item_holds(wake, monkeypatch, state):
    item = record()
    if state is not None:
        item.update({"state": {"S": state}, "wake_pending": {"BOOL": True}, "hold_until": {"N": str(int(NOW) + 600)}})
    for method, path, status in (("POST", "/_wake", 202), ("GET", "/_wake/status", 200)):
        response, db = ask(wake, monkeypatch, item, method, path)
        assert response["statusCode"] == status
        assert db.calls == [{"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "ConsistentRead": True,
                             "ProjectionExpression": "dry_run"}]
    assert json.loads(response["body"])["state"] == "awake"   # the preview reads the record, never the state


def test_only_the_live_mode_writes_or_invokes_and_each_in_one_place(wake):
    """Dry run's path holds no call that writes or invokes (the stand-in proves it at run time too); the live mode writes in
    add_wake and invokes in nudge, nowhere else (the wake commands' contract, 3.3); nothing else is ever called."""
    import inspect
    for fn in (wake.handle, wake.preview, wake.plain, wake.body, wake.respond, wake.where):
        for call in (".update_item(", ".put_item(", ".delete_item(", ".transact_write_items(", ".batch_write_item(", ".invoke("):
            assert call not in inspect.getsource(fn), (fn.__name__, call)
    source = SOURCE.read_text()
    assert source.count(".update_item(") == 1 and ".update_item(" in inspect.getsource(wake.add_wake)
    assert source.count(".invoke(") == 1 and ".invoke(" in inspect.getsource(wake.nudge)
    for call in (".put_item(", ".delete_item(", ".transact_write_items(", ".batch_write_item(", 'client("ecs"', 'client("ssm"',
                 "urllib", "http.client", "socket"):
        assert call not in source, call
    assert source.count("boto3.client(") == 2 and 'boto3.client("dynamodb"' in source       # the read client; the one-attempt clients


# --- the preview ------------------------------------------------------------------------------------------------

def states(wake, monkeypatch, *items, now=NOW):
    return [json.loads(ask(wake, monkeypatch, item, now=now)[0]["body"])["state"] for item in items]


def test_awake_needs_one_attributable_task_a_desired_count_of_1_and_public_readiness(wake, monkeypatch):
    response, _ = ask(wake, monkeypatch, record())
    assert json.loads(response["body"]) == {"state": "awake", "since": None, "expected_seconds": None}
    assert states(wake, monkeypatch, record(public_ready=False), record(public_ready=None), record(identity=None),
                  record(identity=False), record(desired=0)) == ["unknown"] * 5


def test_asleep_needs_no_task_nothing_pending_and_a_desired_count_of_0(wake, monkeypatch):
    asleep = record(desired=0, tasks=0, identity=None, public_ready=None)
    response, _ = ask(wake, monkeypatch, asleep)
    assert json.loads(response["body"]) == {"state": "asleep", "since": None, "expected_seconds": 90}
    assert states(wake, monkeypatch, record(desired=0, tasks=0, pending=1, identity=None, public_ready=None),
                  record(desired=1, tasks=0, identity=None, public_ready=None),
                  record(tasks=2, identity=None, public_ready=None)) == ["unknown"] * 3   # starting, stopping, overlap


def test_the_record_counts_only_when_fresh_at_its_boundaries(wake, monkeypatch):
    """At most 180 s old and at most 60 s ahead: +60 and +61 s, and 179, 180 and 181 s."""
    for offset, state in ((-179, "awake"), (-180, "awake"), (-181, "unknown"), (60, "awake"), (61, "unknown")):
        assert states(wake, monkeypatch, record(at=NOW + offset)) == [state], offset


def test_a_record_without_a_readable_time_or_a_whole_observation_is_unknown(wake, monkeypatch):
    unreadable = []
    for raw in ({"S": "now"}, {"N": "1e400"}, {"N": "-1e400"}, {"N": "nan"}, {"BOOL": True}, {"NULL": True}):
        item = record()
        item["dry_run"]["M"]["at"] = raw
        unreadable.append(item)
    missing = record()
    del missing["dry_run"]["M"]["at"]
    odd = record()
    odd["dry_run"] = {"SS": ["a"]}
    assert states(wake, monkeypatch, *unreadable, missing, odd, {"pk": {"S": "app"}}, None,
                  record(service_error="TimeoutError"), record(item="ConnectionError")) == ["unknown"] * 12


def test_a_failed_read_of_ecs_or_the_item_is_unknown_and_says_why(wake, monkeypatch, capsys):
    """The check for a failed ECS read is held by its reason, not only its state."""
    for item in (record(service_error="TimeoutError"), record(item="ConnectionError")):
        response, _ = ask(wake, monkeypatch, item)
        assert json.loads(response["body"])["state"] == "unknown"
        assert json.loads(capsys.readouterr().out)["why"] == "the observation did not read the item and ECS"


def test_since_is_null_and_expected_seconds_90_unless_awake(wake, monkeypatch):
    for item in (record(public_ready=False), record(at=NOW - 999), None):
        assert json.loads(ask(wake, monkeypatch, item)[0]["body"]) == {"state": "unknown", "since": None,
                                                                       "expected_seconds": 90}


# --- the paths, the answers and the log ---------------------------------------------------------------------------

def test_three_paths_and_nothing_else(wake, monkeypatch):
    for method, path in (("GET", "/_wake"), ("POST", "/_wake/status"), ("GET", "/_wake/"), ("PUT", "/_wake"),
                         ("HEAD", "/_wake/status"), ("DELETE", "/_wake"), ("GET", "/_wakex"), ("GET", "/health"),
                         ("POST", "/_wake/page"), ("GET", "/_wake/status/")):
        response, db = ask(wake, monkeypatch, record(), method, path)
        assert response["statusCode"] == 404 and db.calls == [], (method, path)
    page, db = ask(wake, monkeypatch, record(), "GET", "/_wake/page")
    assert page["statusCode"] == 200 and page["body"] == PAGE.read_text(encoding="utf-8") and db.calls == []
    assert page["headers"]["Content-Type"] == "text/html; charset=utf-8"
    for odd in (None, "not an event", {"requestContext": "no mapping"}):   # nothing Lambda sends, still no crash
        assert wake.handler(odd, None)["statusCode"] == 404


def test_the_last_guard_answers_500_and_its_log_line_names_the_method_and_path(wake, monkeypatch, capsys):
    """One log line per request with the method and the path, also from the guard."""
    def broken(*args, **kwargs):
        raise KeyError("boom")
    monkeypatch.setattr(wake, "handle", broken)
    assert wake.handler(event("POST", "/_wake"), None)["statusCode"] == 500
    assert json.loads(capsys.readouterr().out) == {"wake": "dry-run", "method": "POST", "path": "/_wake",
                                                   "outcome": 500, "error": "KeyError"}
    assert wake.handler(event("GET", "/secret-path"), None)["statusCode"] == 500
    assert json.loads(capsys.readouterr().out)["path"] == "other"


def test_every_answer_is_no_store_and_never_502_503_or_504(wake, monkeypatch):
    seen = set()
    for method, path, fail in (("GET", "/_wake/status", False), ("POST", "/_wake", False), ("GET", "/_wake/page", False),
                               ("GET", "/nope", False), ("GET", "/_wake/status", True), ("POST", "/_wake", True)):
        response, _ = ask(wake, monkeypatch, record(), method, path, fail=fail)
        assert response["headers"]["Cache-Control"] == "no-store"
        seen.add(response["statusCode"])
    assert seen == {200, 202, 404, 500}


def test_an_unreadable_item_and_a_missing_page_answer_500(wake, monkeypatch, capsys):
    response, _ = ask(wake, monkeypatch, record(), fail=True)
    assert response["statusCode"] == 500 and json.loads(response["body"]) == {"error": "the wake state could not be read"}
    assert json.loads(capsys.readouterr().out)["error"] == "ConnectionError"
    monkeypatch.setattr(wake, "_client", Dynamo(record()))
    monkeypatch.setattr(wake, "PAGE", ROOT / "no-such-page.html")       # a bundle without its page
    assert wake.handler(event("GET", "/_wake/page"), None)["statusCode"] == 500


def test_one_log_line_per_request_without_headers_body_or_address(wake, monkeypatch, capsys):
    monkeypatch.setattr(wake, "_client", Dynamo(record()))
    monkeypatch.setattr(wake.time, "time", lambda: NOW)
    hidden = {"headers": {"authorization": "Bearer abc.def", "x-forwarded-for": "203.0.113.9"},
                   "body": "a-body-that-is-not-logged", "requestContext": {"http": {"method": "POST", "path": "/_wake",
                                                                                     "sourceIp": "203.0.113.9"}}}
    wake.handler({"rawPath": "/_wake", **hidden}, None)
    wake.handler(event("GET", "/x/../secret-path"), None)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert first == {"wake": "dry-run", "method": "POST", "path": "/_wake", "outcome": 202, "state": "awake",
                     "why": "one attributable task, and the public readiness read succeeded"}
    assert second == {"wake": "dry-run", "method": "GET", "path": "other", "outcome": 404}
    for bit in ("abc.def", "203.0.113.9", "a-body-that-is-not-logged", "secret-path"):
        assert bit not in "\n".join(lines)


def test_the_record_is_read_as_the_reconciler_wrote_it(wake):
    value = {"at": NOW, "f": 2.5, "b": False, "n": None, "l": [1, {"m": "x"}], "e": {}}
    assert wake.plain(rec.typed(value)) == rec.plain(rec.typed(value)) == value


def test_the_client_makes_two_attempts_in_all_with_short_timeouts(wake, monkeypatch):
    made = []
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name, config: made.append((name, config))
                                                                    or Dynamo(record())))
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **kw: kw))
    monkeypatch.setattr(wake, "_client", None)
    assert wake.handler(event(), None)["statusCode"] == 200
    assert made == [("dynamodb", {"connect_timeout": 1, "read_timeout": 2,
                                  "retries": {"total_max_attempts": 2, "mode": "standard"}})]
    assert "max_attempts" not in made[0][1]["retries"]   # botocore's max_attempts counts retries only


def test_the_budget_fits_the_functions_timeout_and_too_little_time_answers_500_without_reading(wake, monkeypatch,
                                                                                                 capsys):
    """The read's bound is explicit, fits the function's timeout from setup-wake.sh,
    and a request that finds less than the budget and its margin left answers 500 without reading."""
    timeout = int(re.search(r"^TIMEOUT=(\d+)", SETUP.read_text(), re.M).group(1))
    assert wake.BUDGET_SECONDS == 5 + 2 * (1 + 2) + 1 and wake.BUDGET_SECONDS + wake.MARGIN_SECONDS <= timeout
    db = Dynamo(record())
    monkeypatch.setattr(wake, "_client", db)
    monkeypatch.setattr(wake, "PAGE", PAGE)
    edge = (wake.BUDGET_SECONDS + wake.MARGIN_SECONDS) * 1000   # 13 s
    for ms, status in ((edge - 1, 500), (edge, 200)):
        context = types.SimpleNamespace(get_remaining_time_in_millis=lambda ms=ms: ms)
        assert wake.handler(event(), context)["statusCode"] == status, ms
    assert len(db.calls) == 1                                    # the refused request read nothing
    assert json.loads(capsys.readouterr().out.splitlines()[0])["error"] == "no time left"
    short = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 100)
    assert wake.handler(event("GET", "/_wake/page"), short)["statusCode"] == 200   # the page needs no read


def test_the_real_client_tries_twice_in_all_against_a_server_that_never_answers(wake, monkeypatch, capsys, tmp_path):
    """Hold the meaning, not the setting's text. The client _dynamodb() makes,
    pointed at a local server that accepts and never answers, tries twice and gives up within the budget, and the
    function answers 500. It needs boto3, the library of the Lambda runtime (not the AWS CLI's own botocore, which
    documents max_attempts otherwise); the app does not depend on it, so the test is skipped without it."""
    pytest.importorskip("boto3", minversion="1.28")   # AWS_ENDPOINT_URL_DYNAMODB is honoured from 1.28 on
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held = []

    def accept():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            held.append(conn)   # kept open, never answered
    threading.Thread(target=accept, daemon=True).start()
    for name in ("AWS_PROFILE", "AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (("AWS_ACCESS_KEY_ID", "test"), ("AWS_SECRET_ACCESS_KEY", "test"),
                        ("AWS_DEFAULT_REGION", "us-east-2"), ("AWS_EC2_METADATA_DISABLED", "true"),
                        ("AWS_CONFIG_FILE", str(tmp_path / "none")), ("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none")),
                        ("AWS_ENDPOINT_URL_DYNAMODB", f"http://127.0.0.1:{server.getsockname()[1]}")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(wake, "_client", None)
    timeout = int(re.search(r"^TIMEOUT=(\d+)", SETUP.read_text(), re.M).group(1))   # the function's own, 15 s
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: timeout * 1000)
    started = time.monotonic()
    response = wake.handler(event(), context)
    took = time.monotonic() - started
    server.close()
    assert response["statusCode"] == 500 and len(held) == wake.ATTEMPTS == 2, len(held)
    assert took < wake.BUDGET_SECONDS, took
    assert json.loads(capsys.readouterr().out)["error"] == "ReadTimeoutError"
