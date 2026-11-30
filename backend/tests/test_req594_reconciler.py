"""REQ-594 phase 2, step 3b: the lifecycle reconciler in dry run (deploy/aws/lifecycle/reconciler.py).

Stand-ins for DynamoDB, ECS, SSM and the app answer the dry run's reads and fail the test on any other call,
so these tests prove the absence of side effects, not only the log lines (design section 6). They also hold
it to a failed, partial or self-contradicting read decides nothing, a
deployment's overlap gates every task-based decision and the proof of awake, and no origin name is
compared with a task's private address; and: a pending count without a pending task,
or one task of another revision than the service's, decides nothing either.
"""
import datetime
import importlib.util
import io
import json
import re
import sys
import types
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("reconciler", ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py")
rec = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rec)

TOKEN = "c0ffee" * 6                      # a made-up controller credential
NOW = 1_731_250_000.0
TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:56"
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/abc"
CFG = {"table": "testrobin-lifecycle", "cluster": "testrobin", "service": "testrobin",
       "app_url": "https://app.testrobin.ai", "credential_param": "/testrobin/CONTROL_SECRET",
       "origin_zone": "Z0123456789EXAMPLE001", "origin_name": "origin.app.testrobin.ai."}
ORIGIN = "origin.app.testrobin.ai."
PARKED = '"v=1 rev=0 owner=setup-0123456789abcdef mode=parked target=none"'


def rrset(kind, value, ttl=60, name=ORIGIN, **more):
    return {"Name": name, "Type": kind, "TTL": ttl, "ResourceRecords": [{"Value": value}], **more}


NEXT_NAMES = [rrset("CNAME", "d1.cloudfront.net", 500, "architecture.testrobin.ai."), rrset("CNAME", "d2.cloudfront.net", 500, "www.testrobin.ai.")]
IDLE = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}


class Strict:
    """A stand-in client: the reads it defines, and a failed test for any other call."""
    def __init__(self, name):
        self.name, self.calls = name, []

    def __getattr__(self, attr):
        raise AssertionError(f"the dry run called {self.name}.{attr}")


class Dynamo(Strict):
    """The lifecycle item and the operators' dry-run item (operator plan, section 10); any other key fails the test."""
    def __init__(self, item=None, fail=False, intents=None, intents_fail=False):
        super().__init__("dynamodb")
        self.item, self.fail, self.writes = item, fail, []
        self.intents, self.intents_fail, self.reads = intents, intents_fail, []
        self.before_write = None

    def get_item(self, **kw):
        key = kw.get("Key")
        assert kw == {"TableName": "testrobin-lifecycle", "Key": key, "ConsistentRead": True}
        assert key in ({"pk": {"S": "app"}}, {"pk": {"S": "intent#dry-run"}}), key
        self.reads.append(key["pk"]["S"])
        if key["pk"]["S"] == "intent#dry-run":
            if self.intents_fail:
                raise ConnectionError("down")
            return {"Item": self.intents} if self.intents else {}
        if self.fail:
            raise ConnectionError("down")
        return {"Item": self.item} if self.item else {}

    def update_item(self, **kw):
        """The dry run's one write, applied as DynamoDB would: only while its condition on dry_run_version holds."""
        self.writes.append(kw)
        if self.before_write:                     # another run that stores first
            race, self.before_write = self.before_write, None
            race()
        held = (self.item or {}).get("dry_run_version")
        values, condition = kw["ExpressionAttributeValues"], kw["ConditionExpression"]
        if condition == "attribute_not_exists(#v)" and held is not None or \
                condition == "#v = :read" and held != values[":read"]:
            raise ConditionalCheckFailedException("The conditional request failed")
        assert condition in ("attribute_not_exists(#v)", "#v = :read"), condition
        self.item = {**(self.item or {"pk": {"S": "app"}}), "dry_run": values[":d"], "dry_run_version": values[":next"]}


class ConditionalCheckFailedException(Exception):
    """As boto3 names DynamoDB's refusal of a write whose condition does not hold."""


def task(arn=TASK, td=TD, status="RUNNING", ip="172.31.5.6"):
    return {"taskArn": arn, "taskDefinitionArn": td, "lastStatus": status, "healthStatus": "HEALTHY",
            "attachments": [{"type": "ElasticNetworkInterface",
                             "details": [{"name": "privateIPv4Address", "value": ip}]}]}


class ECS(Strict):
    """The service and its tasks; the keyword arguments simulate partial and failed ECS responses."""
    def __init__(self, desired=1, tasks=None, protected=(), fail=False, deployments=1, running=None,
                 describe_failures=(), protection_failures=(), unprotected_missing=False, more=False,
                 pending=0, selected=TD):
        super().__init__("ecs")
        self.desired, self.tasks, self.protected, self.fail = desired, [task()] if tasks is None else tasks, protected, fail
        self.deployments, self.running, self.more = deployments, running, more
        self.describe_failures, self.protection_failures = describe_failures, protection_failures
        self.unprotected_missing = unprotected_missing
        self.pending, self.selected = pending, selected   # the service's pending count and its revision

    def describe_services(self, **kw):
        if self.fail:
            raise TimeoutError
        counted = sum(1 for t in self.tasks if t["lastStatus"] == "RUNNING") if self.running is None else self.running
        return {"services": [{"status": "ACTIVE", "desiredCount": self.desired, "runningCount": counted,
                              "pendingCount": self.pending, "taskDefinition": self.selected,
                              "deployments": [{}] * self.deployments}]}

    def list_tasks(self, **kw):
        assert kw == {"cluster": "testrobin", "serviceName": "testrobin", "desiredStatus": "RUNNING"}
        return {"taskArns": [t["taskArn"] for t in self.tasks], **({"nextToken": "more"} if self.more else {})}

    def describe_tasks(self, **kw):
        failed = [{"arn": a, "reason": "MISSING"} for a in self.describe_failures]
        return {"tasks": [t for t in self.tasks if t["taskArn"] not in self.describe_failures], "failures": failed}

    def get_task_protection(self, **kw):
        until = datetime.datetime.fromtimestamp(NOW + 3600, tz=datetime.timezone.utc)
        listed = [a for a in kw["tasks"] if a not in self.protection_failures
                  and not (self.unprotected_missing and a not in self.protected)]
        return {"protectedTasks": [{"taskArn": a, "protectionEnabled": a in self.protected, "expirationDate": until}
                                   for a in listed],
                "failures": [{"arn": a, "reason": "MISSING"} for a in self.protection_failures]}


class SSM(Strict):
    def __init__(self, value=TOKEN + "\n"):
        super().__init__("ssm")
        self.value = value

    def get_parameter(self, **kw):
        self.calls.append(kw)
        assert kw == {"Name": "/testrobin/CONTROL_SECRET", "WithDecryption": True}
        return {"Parameter": {"Value": self.value}}


class Response:
    def __init__(self, status, body):
        self.status, self._body = status, json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class App:
    """The app's two control paths, as CloudFront would pass them on."""
    def __init__(self, quiescent=False, idle=60, work=None, ready=True, status=200, down=False):
        self.requests, self.down = [], down
        self.answers = {"quiescence": (status, {"quiescent": quiescent, "idle_seconds": idle,
                                                 "last_activity_at": NOW - idle, "work": work or IDLE}),
                        "ready": (200, {"ready": True}) if ready else (503, {"ready": False})}

    def __call__(self, request, timeout):
        self.requests.append({"url": request.full_url, "method": request.get_method(), "timeout": timeout,
                              "headers": {k.lower(): v for k, v in request.header_items()}})
        if self.down:
            raise TimeoutError("timed out")
        status, body = self.answers[request.full_url.rsplit("/", 1)[-1]]
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(json.dumps(body).encode()))
        return Response(status, body)


def operator(kind, seq=1, at=NOW - 30, force=False, until=None, hold_until=None, item_seq=None):
    """The operators' dry-run item as the commands write it (operator plan, sections 1 and 3): the last intent, the
    item's sequence, and a hold's end in force."""
    op = {"kind": kind, "seq": seq, "at": at, "by": "arn:aws:iam::123456789012:user/operator", "id": "c0ffee01"}
    if kind == "sleep":
        op["force"] = force
    if kind == "hold":
        op["until"] = at + 3600 if until is None else until
        hold_until = op["until"] if hold_until is None else hold_until
    item = {"pk": {"S": "intent#dry-run"}, "seq": rec.typed(item_seq or seq), "op": rec.typed(op)}
    if hold_until is not None:
        item["hold_until"] = rec.typed(hold_until)
    return item


class Route53(Strict):
    """The zone's listing as Route 53 gives it: the name's record sets, then the next names in the zone's order
    (read live, read-only, on 2026-11-30). The default is the setup's record, alone. Any other call fails the test."""
    def __init__(self, sets=None, fail=None, answer=None):
        super().__init__("route53")
        self.sets, self.fail, self.answer = [rrset("TXT", PARKED)] if sets is None else sets, fail, answer

    def list_resource_record_sets(self, **kw):
        assert kw == {"HostedZoneId": "Z0123456789EXAMPLE001", "StartRecordName": ORIGIN, "MaxItems": "100"}, kw
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        if self.answer is not None:
            return self.answer
        rest = self.sets + NEXT_NAMES
        return {"ResourceRecordSets": rest[:100], "IsTruncated": len(rest) > 100, "MaxItems": "100"}


def world(item=None, ecs=None, ssm=None, app=None, intents=None, origin=None):
    db = item if isinstance(item, Dynamo) else Dynamo(item, intents=intents)
    clients = {"dynamodb": db, "ecs": ecs or ECS(), "ssm": ssm or SSM(), "route53": origin or Route53()}
    return clients, (app or App()), CFG


def once(clients, app, cfg, now=NOW, budget=20.0):
    return rec.run(clients, cfg, now=now, budget=budget, http=app)


# --- the dry run changes nothing but its own attribute ----------------------------------------------------

def test_awake_and_in_use_it_writes_only_its_own_attribute():
    clients, app, cfg = world()
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and record["why"].startswith("in use") and record["mode"] == "dry run"
    [write] = clients["dynamodb"].writes
    assert set(write) == {"TableName", "Key", "UpdateExpression", "ConditionExpression", "ExpressionAttributeNames",
                          "ExpressionAttributeValues"}
    assert write["UpdateExpression"] == "SET #d = :d, #v = :next" and write["Key"] == {"pk": {"S": "app"}}
    assert write["ExpressionAttributeNames"] == {"#d": "dry_run", "#v": "dry_run_version"}
    assert write["ConditionExpression"] == "attribute_not_exists(#v)" and write["ExpressionAttributeValues"][":next"] == {"N": "1"}
    assert record["stored"] is True and "stored" not in rec.plain(write["ExpressionAttributeValues"][":d"])
    assert [(r["method"], r["url"]) for r in app.requests] == [
        ("GET", "https://app.testrobin.ai/_control/quiescence"), ("GET", "https://app.testrobin.ai/_control/ready")]
    for r in app.requests:   # the credential without SSM's newline, a User-Agent, never cached, bounded
        assert r["headers"]["x-testrobin-control"] == TOKEN and r["headers"]["user-agent"] == rec.USER_AGENT
        assert r["headers"]["cache-control"] == "no-cache" and 0 < r["timeout"] <= rec.HTTP_TIMEOUT


def test_the_source_has_no_call_that_changes_anything():
    source = (ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py").read_text()
    for call in ("update_service", "stop_task", "run_task", "start_task", "update_task_protection",
                 "change_resource_record_sets", "put_item", "delete_item", "transact_write", "put_parameter"):
        assert not re.search(rf"\b{call}" + (r"\b" if call == "run_task" else ""), source), call   # run_tasks is a count
    assert source.count("UpdateExpression") == 1 and 'method="GET"' in source and "POST" not in source


def test_the_credential_never_reaches_the_record_or_the_log(monkeypatch, capsys):
    clients, app, _ = world()
    env = {"LIFECYCLE_TABLE": "testrobin-lifecycle", "ECS_CLUSTER": "testrobin", "ECS_SERVICE": "testrobin",
           "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL_SECRET",
           "ORIGIN_ZONE_ID": "Z0123456789EXAMPLE001", "ORIGIN_NAME": ORIGIN}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name, config: clients[name]))
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **kw: kw))
    monkeypatch.setattr(rec, "OPENER", types.SimpleNamespace(open=app))
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 30_000)
    assert rec.handler({}, context) == {"would": "nothing"}
    logged = capsys.readouterr().out
    assert json.loads(logged)["lifecycle"] == "dry run" and json.loads(logged)["stored"] is True
    assert TOKEN not in logged and TOKEN[:12] not in logged
    assert TOKEN not in json.dumps(clients["dynamodb"].writes) and len(app.requests) == 2


# --- what it would do --------------------------------------------------------------------------------------

def test_quiescent_with_no_hold_it_would_sleep():
    clients, app, cfg = world(app=App(quiescent=True, idle=7300))
    assert once(clients, app, cfg)["would"] == "sleep"


def test_a_hold_keeps_the_app_awake():
    clients, app, cfg = world(intents=operator("hold", until=NOW + 3600), app=App(quiescent=True, idle=9000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "hold" in record["why"]


def test_the_lifecycle_items_old_hold_and_pending_wake_are_not_read_any_more():
    """The design's revision 7: the hold and a pending wake live in the intent items only, so no version reads two
    sources."""
    old = {"pk": {"S": "app"}, "hold_until": {"N": str(int(NOW) + 3600)}, "wake_pending": {"BOOL": True}}
    clients, app, cfg = world(item=old, ecs=ECS(desired=0, tasks=[]))
    assert once(clients, app, cfg)["would"] == "nothing"
    clients, app, cfg = world(item=old, app=App(quiescent=True, idle=9000))
    assert once(clients, app, cfg)["would"] == "sleep"
    source = (ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py").read_text()
    assert "wake_pending" not in source and 'item.get("hold_until")' not in source


def test_unknown_is_never_idle_and_igor_is_emailed_once_per_incident():
    db = Dynamo()
    silent = App(status=404)                       # control off, or a path that does not answer
    steps = [(0, silent, False), (29 * 60, silent, False), (30 * 60, silent, True), (31 * 60, silent, False),
             (32 * 60, App(), False), (33 * 60, silent, False), (63 * 60, silent, True)]
    for offset, app, email in steps:
        clients, _, cfg = world(item=db, app=app)
        record = once(clients, app, cfg, now=NOW + offset)
        assert record["email_igor"] is email, offset
        assert record["would"] == "nothing", offset
    assert record["unknown_since"] == NOW + 33 * 60 and record["alerted"] is True


def test_an_answer_without_its_counts_is_an_incident_too():
    """A 200 answer whose counts are missing or malformed is unknown for the decision,
    so it is unknown for the incident as well, and the administrator is emailed 30 minutes in."""
    db = Dynamo()
    bad = App(quiescent=True, idle=9000)
    bad.answers["quiescence"] = (200, dict(bad.answers["quiescence"][1], work={"run_tasks": "0"}))
    for offset, email in ((0, False), (30 * 60, True)):
        clients, _, cfg = world(item=db, app=bad)
        record = once(clients, bad, cfg, now=NOW + offset)
        assert record["email_igor"] is email and record["would"] == "nothing", offset
    assert record["unknown_since"] == NOW


def test_an_unread_item_keeps_its_stored_record_and_the_incident_clock():
    db = Dynamo()
    clients, app, cfg = world(item=db, app=App(status=404))
    once(clients, app, cfg)                          # the incident starts at NOW
    db.fail = True
    record = once(clients, app, cfg, now=NOW + 600)
    assert record["stored"] is False and "could not be read (ConnectionError)" in record["why"]
    assert len(db.writes) == 1                       # nothing overwrote the incident's start
    db.fail = False
    assert once(clients, app, cfg, now=NOW + 1800)["email_igor"] is True


def test_a_timeout_and_a_malformed_answer_are_unknown_too():
    clients, app, cfg = world(app=App(down=True))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "unknown is not idle" in record["why"] and record["unknown_since"] == NOW
    clients, app, cfg = world(app=App())
    app.answers["quiescence"] = (200, {"quiescent": "yes"})
    assert "unknown is not idle" in once(clients, app, cfg)["why"]


def test_asleep_it_asks_the_app_nothing_and_wakes_only_for_a_pending_wake():
    for intents, would in ((None, "nothing"), (operator("wake"), "wake"), (operator("hold", until=NOW + 60), "wake")):
        clients, app, cfg = world(intents=intents, ecs=ECS(desired=0, tasks=[]))
        assert once(clients, app, cfg)["would"] == would
        assert app.requests == [] and clients["ssm"].calls == []   # readiness never asked of a stopped app


def test_asleep_needs_no_task_at_all_and_nothing_pending():
    """A pending count, or a task listed that is not running yet, is not asleep, so no wake."""
    wake = operator("wake")
    for ecs in (ECS(desired=0, tasks=[], pending=1), ECS(desired=0, tasks=[task(status="PENDING")])):
        clients, app, cfg = world(intents=wake, ecs=ecs)
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and "starting or stopping" in record["why"], record["why"]
        assert app.requests == []


def test_the_repair_rule_restores_a_desired_count_of_zero_while_work_is_protected():
    clients, app, cfg = world(ecs=ECS(desired=0, protected=(TASK,)))
    assert once(clients, app, cfg)["would"] == "repair_desired_count"
    busy = dict(IDLE, run_tasks=1)
    clients, app, cfg = world(ecs=ECS(desired=0), app=App(work=busy))
    assert once(clients, app, cfg)["would"] == "repair_desired_count"
    clients, app, cfg = world(ecs=ECS(desired=0), app=App(quiescent=True, idle=8000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "stopping" in record["why"]


def test_a_deployment_overlap_gates_every_task_based_decision():
    two = [task(), task(arn=TASK + "2", ip="172.31.5.7")]
    for ecs in (ECS(tasks=two), ECS(tasks=two, desired=0, protected=(TASK,)),     # not even the repair
                ECS(tasks=[task(td=TD[:-2] + "55"), task(arn=TASK + "2", status="PENDING")], deployments=2),
                ECS(deployments=2)):
        clients, app, cfg = world(ecs=ecs, app=App(quiescent=True, idle=9000))
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and "a deployment or an overlap" in record["why"]
        assert_unattributable(record)


def assert_unattributable(record):
    awake = record["awake"]
    assert {k: awake[k] for k in ("identity", "routing", "public_ready", "proven")} == {
        "identity": None, "routing": None, "public_ready": None, "proven": False}
    assert awake["why"].startswith("not one running task of the service's revision with nothing pending (")
    assert awake["why"].endswith("so nothing is attributable")


def test_a_pending_task_or_another_revision_decides_nothing():
    """The production run() with ECS
    answers that disagree with themselves gives no sleep, no repair and no attributed readiness."""
    other = TD[:-2] + "55"
    cases = [(ECS(pending=1), "1 pending"),                                       # a pending count, no pending task
             (ECS(selected=TD, tasks=[task(td=other)]), "not one task of the service's revision"),
             (ECS(desired=2), "desired 2"),                                       # more tasks wanted than one
             (ECS(desired=0, protected=(TASK,), tasks=[task(td=other)]), "not one task of the service's revision"),
             (ECS(desired=0, protected=(TASK,), pending=1), "1 pending")]         # not even the repair
    for ecs, detail in cases:
        clients, app, cfg = world(ecs=ecs, app=App(quiescent=True, idle=9000))
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and "ECS's answers disagree" in record["why"], record["why"]
        assert detail in record["why"], record["why"]
        assert_unattributable(record)


def test_failed_partial_or_contradicting_reads_decide_nothing():
    wake = operator("wake")
    cases = [ECS(fail=True),                                                  # the call itself fails
             ECS(protection_failures=(TASK,)),                                # MISSING protection is not "unprotected"
             ECS(unprotected_missing=True),                                   # a task without any protection entry
             ECS(desired=0, describe_failures=(TASK,)),                       # only a failure, service says 1 runs
             ECS(more=True),                                                  # more than one page of tasks
             ECS(tasks=[task(arn=f"{TASK}{i}") for i in range(11)]),          # more than one protection read covers
             ECS(running=2)]                                                  # the counts disagree
    for ecs in cases:
        clients, app, cfg = world(intents=wake, ecs=ecs, app=App(quiescent=True, idle=9000))
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and "ECS could not be read" in record["why"], record["why"]
        assert record["awake"] is None and app.requests == []


def test_a_redirect_is_no_answer_and_never_carries_the_credential():
    """The first redirects to the second."""
    import http.server
    import threading
    seen = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"quiescent": true}')

        def log_message(self, *args):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            pass

    origin = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
    for server in (target, origin):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        answer = rec.ask(rec.OPENER.open, f"http://127.0.0.1:{origin.server_port}/_control/quiescence", TOKEN, 5)
    finally:
        for server in (target, origin):
            server.shutdown()
            server.server_close()
    assert answer == (302, None) and seen == []


def test_an_item_attribute_of_an_unexpected_type_is_a_failed_read():
    clients, app, cfg = world(item={"pk": {"S": "app"}, "tags": {"SS": ["a", "b"]}})
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "could not be read (ValueError)" in record["why"] and record["stored"] is False


def test_a_bad_credential_means_no_question():
    for value in ("not-hex\n", "abc123"):
        clients, app, cfg = world(ssm=SSM(value))
        record = once(clients, app, cfg)
        assert app.requests == [] and record["would"] == "nothing" and "credential" in record["why"]


def test_no_time_left_means_no_question():
    clients, app, cfg = world()
    record = once(clients, app, cfg, budget=0.0)
    assert app.requests == [] and record["would"] == "nothing"


# --- the proof of awake (clause 12) and the settings ------------------------------------------------------

def test_awake_is_not_proven_before_the_cutover_whatever_the_origin_name_reads():
    clients, app, cfg = world()
    assert once(clients, app, cfg)["awake"] == {
        "identity": True, "routing": None, "public_ready": True, "proven": False,
        "why": "the origin name reads parked at routing revision 0, target none; CloudFront does not use it before the "
               "cutover (step 6), so the routing cannot be proven yet"}
    live = [rrset("TXT", f'"v=1 rev=9 owner={"ab" * 16} mode=live target=203.0.113.7"'), rrset("A", "203.0.113.7")]
    clients, app, cfg = world(origin=Route53(live))      # consistent and live in the listing: still no proof of routing
    awake = once(clients, app, cfg)["awake"]
    assert awake["routing"] is None and awake["proven"] is False and "reads live at routing revision 9" in awake["why"]
    clients, app, cfg = world(ecs=ECS(tasks=[task(td=TD[:-2] + "55")]))   # another revision: not attributable (R1)
    assert once(clients, app, cfg)["awake"]["identity"] is None
    clients, app, cfg = world(app=App(ready=False))
    assert once(clients, app, cfg)["awake"]["public_ready"] is False
    clients, app, cfg = world()
    app.answers["ready"] = (200, {"ready": False})    # the not-ready answer once the app sends no 503
    assert once(clients, app, cfg)["awake"]["public_ready"] is False
    app.answers["ready"] = (200, {"ready": "yes"})
    assert once(clients, app, cfg)["awake"]["public_ready"] is None


def test_the_settings_are_required_and_the_app_address_is_https():
    env = {"LIFECYCLE_TABLE": "t", "ECS_CLUSTER": "c", "ECS_SERVICE": "s", "APP_URL": "https://app.testrobin.ai/",
           "CONTROL_CREDENTIAL_PARAM": "/p", "ORIGIN_ZONE_ID": "Z0123456789EXAMPLE001", "ORIGIN_NAME": ORIGIN}
    assert rec.config(env)["app_url"] == "https://app.testrobin.ai"
    for broken in ({k: v for k, v in env.items() if k != "ECS_SERVICE"}, dict(env, APP_URL="http://app.testrobin.ai"),
                   {k: v for k, v in env.items() if k != "ORIGIN_ZONE_ID"}, {k: v for k, v in env.items() if k != "ORIGIN_NAME"},
                   dict(env, ORIGIN_ZONE_ID="/hostedzone/Z0123456789EXAMPLE001"), dict(env, ORIGIN_NAME="origin.app.testrobin.ai"),
                   dict(env, ORIGIN_NAME="Origin.app.testrobin.ai.")):
        with pytest.raises(RuntimeError):
            rec.config(broken)


def test_the_record_round_trips_through_dynamodb_types():
    value = {"a": 1, "b": 2.5, "c": "x", "d": True, "e": None, "f": [1, {"g": False}], "h": {}}
    assert rec.plain(rec.typed(value)) == value


def test_the_record_keeps_the_apps_protection_block_only_as_a_mapping():
    """The record keeps the app's own view of its task
    protection under app.protection, next to ECS's reading of it, only when quiescence carries a mapping. Any other
    value, no such key, or no answer keeps None, and the stored record reads back equal to the one returned."""
    block = {"mode": "observe", "protected": True, "left_seconds": 2999, "maybe_on": False, "admissions": 1,
             "last": {"call": "enable", "outcome": "confirmed", "at": NOW - 61.25}, "unconfirmed_starts": 0,
             "unclear_clears": 1, "unclear_clear_at": NOW - 600.5}
    absent = object()
    cases = [({"mode": "off"}, {"mode": "off"}), (block, block), ({}, {}), (absent, None), (None, None),
             ("off", None), (["mode", "off"], None), (True, None), (0, None)]
    for given, kept in cases:
        app = App()
        status, body = app.answers["quiescence"]
        app.answers["quiescence"] = (status, body if given is absent else {**body, "protection": given})
        clients, _, cfg = world(ecs=ECS(protected=(TASK,)), app=app)
        record = once(clients, app, cfg)
        assert record["observed"]["app"]["protection"] == kept, given
        assert record["observed"]["tasks"][0]["protected"] is True, given   # ECS's own reading, beside it
        stored = rec.plain(clients["dynamodb"].writes[-1]["ExpressionAttributeValues"][":d"])
        assert stored == {k: v for k, v in record.items() if k != "stored"}, given
    clients, app, cfg = world(app=App(status=404))                       # the control path does not answer
    assert once(clients, app, cfg)["observed"]["app"]["protection"] is None


# --- the origin name's routing record (the origin name plan, section 4) --------------------

LEASE = "ab" * 16


def test_the_setups_record_reads_parked_at_revision_0_and_changes_no_decision():
    clients, app, cfg = world(app=App(quiescent=True, idle=7300))
    record = once(clients, app, cfg)
    assert record["would"] == "sleep"
    assert record["observed"]["origin"] == {"read": "present", "types": ["TXT"], "a": [], "consistent": True, "why": None, "revision": 0,
                                            "owner": "setup-0123456789abcdef", "mode": "parked", "target": "none"}
    assert len(clients["route53"].calls) == 1
    stored = rec.plain(clients["dynamodb"].writes[-1]["ExpressionAttributeValues"][":d"])
    assert stored["observed"]["origin"] == record["observed"]["origin"]


ORIGIN_UNKNOWN = {
    "nothing at the name": (Route53([]), "nothing is at the origin name"),
    "a failed read": (Route53(fail=TimeoutError()), "the origin name could not be read (TimeoutError)"),
    "a denied read": (Route53(fail=PermissionError("AccessDenied")), "could not be read (PermissionError)"),
    "an address beside a record that names none": (Route53([rrset("A", "203.0.113.7"), rrset("TXT", PARKED)]),
                                                   "contradicts itself (the record names no address and the name holds A)"),
    "an address that is not the record's": (Route53([rrset("A", "203.0.113.8"), rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=live target=203.0.113.7"')]),
                                            "does not hold exactly that plain A record"),
    "a live record without its address": (Route53([rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=live target=203.0.113.7"')]),
                                          "does not hold exactly that plain A record"),
    "an address alone": (Route53([rrset("A", "203.0.113.7")]), "no single plain TXT record in the routing record's form"),
    "the first plan's form": (Route53([rrset("TXT", '"v=1 rev=0 owner=setup target=parked"')]), "no single plain TXT record"),
    "another TTL": (Route53([rrset("TXT", PARKED, ttl=300)]), "no single plain TXT record"),
    "a weighted record": (Route53([rrset("TXT", PARKED, SetIdentifier="a", Weight=1)]), "no single plain TXT record"),
    "two values": (Route53([{**rrset("TXT", PARKED), "ResourceRecords": [{"Value": PARKED}, {"Value": '"x"'}]}]), "no single plain TXT record"),
    "another type beside it": (Route53([rrset("AAAA", "2001:db8::7"), rrset("TXT", PARKED)]), "the name holds AAAA"),
    "an alias for the address": (Route53([{"Name": ORIGIN, "Type": "A", "AliasTarget": {"DNSName": "d1.cloudfront.net."}},
                                          rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=live target=203.0.113.7"')]), "does not hold exactly that plain A record"),
    "no statement of wholeness": (Route53(answer={"ResourceRecordSets": [rrset("TXT", PARKED)]}), "Unknown: the listing did not read"),
    "sets out of order": (Route53(answer={"ResourceRecordSets": [NEXT_NAMES[0], rrset("TXT", PARKED)], "IsTruncated": False}), "out of order"),
    "more than one answer gives": (Route53(answer={"ResourceRecordSets": [rrset("TXT", PARKED)] * 100, "IsTruncated": True}), "more record sets than one answer gives"),
    "no list": (Route53(answer={"ResourceRecordSets": None, "IsTruncated": False}), "Unknown: the listing did not read"),
}


@pytest.mark.parametrize("what", sorted(ORIGIN_UNKNOWN))
def test_an_origin_name_that_is_absent_unreadable_or_contradicts_itself_decides_nothing(what):
    """Design section 6 and the plan's section 4: the run decides nothing,
    says the actual reason, resolves no operator intent, and still records everything else it read."""
    origin, why = ORIGIN_UNKNOWN[what]
    clients, app, cfg = world(app=App(quiescent=True, idle=7300), intents=operator("sleep", force=True), origin=origin)
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and why in record["why"] and record["why"].endswith(", so nothing is decided"), record["why"]
    assert record["pending"] is None and record["resolved"] == [] and record["marks"] == {"op_handled": 0}
    assert record["observed"]["app"]["quiescent"] is True and record["observed"]["service"]["desired"] == 1
    assert record["awake"]["proven"] is False and why in record["awake"]["why"]
    assert record["stored"] is True and len(clients["dynamodb"].writes) == 1


def test_a_consistent_live_pair_and_a_parked_address_read_as_consistent():
    for sets, mode, target in (([rrset("A", "203.0.113.7"), rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=live target=203.0.113.7"')], "live", "203.0.113.7"),
                               ([rrset("A", "203.0.113.9"), rrset("TXT", f'"v=1 rev=4 owner={LEASE} mode=parked target=203.0.113.9"')], "parked", "203.0.113.9")):
        clients, app, cfg = world(app=App(quiescent=True, idle=7300), origin=Route53(sets))
        record = once(clients, app, cfg)
        seen = record["observed"]["origin"]
        assert record["would"] == "sleep" and seen["consistent"] is True and (seen["mode"], seen["target"]) == (mode, target)
        assert seen["types"] == ["A", "TXT"] and seen["owner"] == LEASE
        assert seen["a"] == [{"values": [target], "ttl": 60, "also": []}]


def test_the_address_records_are_kept_as_they_were_read_also_when_they_contradict():
    """The record must show which address and TTL caused a refusal."""
    txt = rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=live target=203.0.113.7"')
    cases = [([rrset("A", "203.0.113.99", ttl=61), txt], [{"values": ["203.0.113.99"], "ttl": 61, "also": []}]),
             ([rrset("A", "203.0.113.7", ttl=300), txt], [{"values": ["203.0.113.7"], "ttl": 300, "also": []}]),
             ([{**rrset("A", "203.0.113.7"), "ResourceRecords": [{"Value": "203.0.113.7"}, {"Value": "203.0.113.8"}]}, txt],
              [{"values": ["203.0.113.7", "203.0.113.8"], "ttl": 60, "also": []}]),
             ([{"Name": ORIGIN, "Type": "A", "AliasTarget": {"DNSName": "d1.cloudfront.net."}}, txt], [{"values": [], "ttl": None, "also": ["AliasTarget"]}]),
             ([rrset("A", "203.0.113.7", SetIdentifier="a", Weight=1), rrset("A", "203.0.113.8", SetIdentifier="b", Weight=1), txt],
              [{"values": ["203.0.113.7"], "ttl": 60, "also": ["SetIdentifier", "Weight"]}, {"values": ["203.0.113.8"], "ttl": 60, "also": ["SetIdentifier", "Weight"]}]),
             ([rrset("A", "203.0.113.5")], [{"values": ["203.0.113.5"], "ttl": 60, "also": []}])]      # no routing record at all
    for sets, kept in cases:
        clients, app, cfg = world(origin=Route53(sets))
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and record["observed"]["origin"]["consistent"] is False
        assert record["observed"]["origin"]["a"] == kept
        stored = rec.plain(clients["dynamodb"].writes[-1]["ExpressionAttributeValues"][":d"])
        assert stored["observed"]["origin"]["a"] == kept, "it is in the stored record, not only in the returned one"


def test_the_origin_names_read_never_begins_without_its_whole_allowance_before_the_deadline(monkeypatch):
    """The time the deadline keeps for writing the record is not spent on this read."""
    for budget in (0, 4.9):
        clients, app, cfg = world(app=App(quiescent=True, idle=7300))
        record = once(clients, app, cfg, budget=budget)
        assert clients["route53"].calls == [] and record["would"] == "nothing"
        assert "no time left in this run for the origin name's read" in record["why"] and record["stored"] is True
    clients, app, cfg = world(app=App(quiescent=True, idle=7300))
    assert once(clients, app, cfg, budget=5.5)["would"] == "sleep" and len(clients["route53"].calls) == 1
    clock = {"now": 100.0}
    monkeypatch.setattr(rec.time, "monotonic", lambda: clock["now"])
    late = Route53()
    answer = late.list_resource_record_sets

    def slow(**kw):
        clock["now"] += 30.0                                    # the answer arrives after the deadline
        return answer(**kw)
    late.list_resource_record_sets = slow
    assert rec.read_origin(late, CFG, 110.0) == {"error": "Unknown: the origin name's read answered after the run's deadline"}


def test_an_answer_that_keeps_arriving_gives_control_back_at_the_allowance(monkeypatch):
    """The SDK's limits bound a connect and each wait for bytes, not the request; an
    answer delivered in small pieces held the run past its recording reserve. The run waits on its own clock."""
    import threading
    release, started = threading.Event(), threading.Event()
    slow = Route53()
    answer = slow.list_resource_record_sets

    def dripping(**kw):
        started.set()
        release.wait(30)                                        # as a body that never stops arriving
        return answer(**kw)
    slow.list_resource_record_sets = dripping
    monkeypatch.setattr(rec, "ORIGIN_CONNECT_SECONDS", 0.1)
    monkeypatch.setattr(rec, "ORIGIN_READ_SECONDS", 0.1)
    clients, app, cfg = world(app=App(quiescent=True, idle=7300), intents=operator("sleep", force=True), origin=slow)
    began = rec.time.monotonic()
    try:
        record = once(clients, app, cfg, budget=20.0)
        took = rec.time.monotonic() - began
    finally:
        release.set()
    assert started.is_set() and 0.2 <= took < 2.0, took
    assert record["would"] == "nothing" and "the origin name's read did not answer within 0.2 s" in record["why"]
    assert record["stored"] is True and record["pending"] is None and record["resolved"] == []
    assert record["observed"]["origin"] == {"error": "Unknown: the origin name's read did not answer within 0.2 s"}


def test_the_real_sdk_against_a_dripping_answer_returns_at_the_allowance(monkeypatch):
    """The same with the real SDK and the handler's own client settings, against a responder on this machine that sends
    a valid Route 53 answer in small pieces, each well inside the read limit (no other machine is asked)."""
    boto3 = pytest.importorskip("boto3")
    from botocore.config import Config
    import socket
    import threading
    body = (b'<?xml version="1.0"?><ListResourceRecordSetsResponse xmlns="https://route53.amazonaws.com/doc/2013-04-01/">'
            b"<ResourceRecordSets></ResourceRecordSets><IsTruncated>false</IsTruncated><MaxItems>100</MaxItems>"
            b"</ListResourceRecordSetsResponse>")
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    stop = threading.Event()

    def serve():
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/xml\r\nContent-Length: %d\r\n\r\n" % len(body))
        for i in range(0, len(body), 8):                        # 8 bytes every 0.4 s: about 12 s in all
            if stop.wait(0.4):
                break
            try:
                conn.sendall(body[i:i + 8])
            except OSError:
                break
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):      # made-up values: the responder checks nothing
        monkeypatch.setenv(name, "test")
    client = boto3.client("route53", endpoint_url=f"http://127.0.0.1:{server.getsockname()[1]}", region_name="us-east-1",
                          config=Config(connect_timeout=rec.ORIGIN_CONNECT_SECONDS, read_timeout=rec.ORIGIN_READ_SECONDS,
                                        retries={"total_max_attempts": 1}))
    began = rec.time.monotonic()
    try:
        seen = rec.read_origin(client, CFG, began + 20)
        took = rec.time.monotonic() - began
    finally:
        stop.set()
        server.close()
    assert seen == {"error": "Unknown: the origin name's read did not answer within 5 s"}
    assert 4.9 <= took < 6.5, took


def test_a_failure_of_the_read_in_its_thread_is_the_failure_the_record_names():
    assert rec.read_origin(Route53(fail=TimeoutError()), CFG, rec.time.monotonic() + 20) == {"error": "TimeoutError"}
    with pytest.raises(KeyError):
        rec._answer_within(1, lambda: {}["x"])
    assert rec._answer_within(1, lambda: 7) == 7


def test_the_route53_client_is_one_attempt_within_the_reads_allowance(monkeypatch):
    built = {}
    clients, app, _ = world()

    def client(name, config):
        built[name] = config
        return clients[name]
    for k, v in {"LIFECYCLE_TABLE": "testrobin-lifecycle", "ECS_CLUSTER": "testrobin", "ECS_SERVICE": "testrobin",
                 "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL_SECRET",
                 "ORIGIN_ZONE_ID": "Z0123456789EXAMPLE001", "ORIGIN_NAME": ORIGIN}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **kw: kw))
    monkeypatch.setattr(rec, "OPENER", types.SimpleNamespace(open=app))
    rec.handler({}, types.SimpleNamespace(get_remaining_time_in_millis=lambda: 30_000))
    assert built["route53"] == {"connect_timeout": 2, "read_timeout": 3, "retries": {"total_max_attempts": 1}}
    assert built["route53"]["connect_timeout"] + built["route53"]["read_timeout"] == rec.ORIGIN_CONNECT_SECONDS + rec.ORIGIN_READ_SECONDS


def test_the_next_names_of_the_zone_are_not_read_as_the_origin_name():
    assert rec.read_origin(Route53([]), CFG, rec.time.monotonic() + 20) == {"read": "absent"}
    full = Route53(answer={"ResourceRecordSets": [rrset("TXT", PARKED)] + NEXT_NAMES * 49 + [NEXT_NAMES[0]], "IsTruncated": True})
    assert rec.read_origin(full, CFG, rec.time.monotonic() + 20)["consistent"] is True, "a full answer that went past the name is whole for the name"


def test_the_reconciler_and_the_setup_step_hold_the_same_form_and_the_dry_run_never_changes_dns():
    spec = importlib.util.spec_from_file_location("setup_origin_name", ROOT / "deploy" / "aws" / "setup_origin_name.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    assert rec.ORIGIN_FORM.pattern == setup.FORM.pattern and rec.ORIGIN_TTL == setup.TTL
    assert CFG["origin_name"] == setup.NAME and rec.ORIGIN_FORM.fullmatch(setup.new_value())
    source = (ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py").read_text()
    assert "change_resource_record_sets" not in source and source.count("list_resource_record_sets(") == 1

