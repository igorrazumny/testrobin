"""REQ-594 phase 2, step 3b: the lifecycle reconciler in dry run (deploy/aws/lifecycle/reconciler.py).

Stand-ins for DynamoDB, ECS, Route 53, SSM and the app answer the dry run's reads and fail the test on any
other call, so these tests prove the absence of side effects, not only the log lines (design section 6).
"""
import datetime
import importlib.util
import io
import json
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
       "zone": None, "origin_name": None}
IDLE = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}


class Strict:
    """A stand-in client: the reads it defines, and a failed test for any other call."""
    def __init__(self, name):
        self.name, self.calls = name, []

    def __getattr__(self, attr):
        raise AssertionError(f"the dry run called {self.name}.{attr}")


class Dynamo(Strict):
    def __init__(self, item=None, fail=False):
        super().__init__("dynamodb")
        self.item, self.fail, self.writes = item, fail, []

    def get_item(self, **kw):
        self.calls.append(kw)
        assert kw == {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "ConsistentRead": True}
        if self.fail:
            raise ConnectionError("down")
        return {"Item": self.item} if self.item else {}

    def update_item(self, **kw):
        self.writes.append(kw)
        self.item = {**(self.item or {"pk": {"S": "app"}}), "dry_run": kw["ExpressionAttributeValues"][":d"]}


def task(arn=TASK, td=TD, status="RUNNING", ip="172.31.5.6"):
    return {"taskArn": arn, "taskDefinitionArn": td, "lastStatus": status, "healthStatus": "HEALTHY",
            "attachments": [{"type": "ElasticNetworkInterface",
                             "details": [{"name": "privateIPv4Address", "value": ip}]}]}


class ECS(Strict):
    def __init__(self, desired=1, tasks=None, protected=(), fail=False, deployments=1):
        super().__init__("ecs")
        self.desired, self.tasks, self.protected, self.fail = desired, [task()] if tasks is None else tasks, protected, fail
        self.deployments = deployments

    def describe_services(self, **kw):
        if self.fail:
            raise TimeoutError
        return {"services": [{"status": "ACTIVE", "desiredCount": self.desired, "runningCount": len(self.tasks),
                              "pendingCount": 0, "taskDefinition": TD, "deployments": [{}] * self.deployments}]}

    def list_tasks(self, **kw):
        assert kw == {"cluster": "testrobin", "serviceName": "testrobin", "desiredStatus": "RUNNING"}
        return {"taskArns": [t["taskArn"] for t in self.tasks]}

    def describe_tasks(self, **kw):
        return {"tasks": self.tasks}

    def get_task_protection(self, **kw):
        until = datetime.datetime.fromtimestamp(NOW + 3600, tz=datetime.timezone.utc)
        return {"protectedTasks": [{"taskArn": a, "protectionEnabled": a in self.protected, "expirationDate": until}
                                   for a in kw["tasks"]]}


class Route53(Strict):
    def __init__(self, a=None):
        super().__init__("route53")
        self.records = [] if a is None else [{"Name": "origin.app.testrobin.ai.", "Type": "A", "TTL": 30,
                                              "ResourceRecords": [{"Value": a}]}]

    def list_resource_record_sets(self, **kw):
        return {"ResourceRecordSets": [r for r in self.records if r["Type"] == kw["StartRecordType"]][:1]}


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


def world(item=None, ecs=None, dns=None, ssm=None, app=None, cfg=None):
    clients = {"dynamodb": item if isinstance(item, Dynamo) else Dynamo(item), "ecs": ecs or ECS(),
               "route53": dns or Route53(), "ssm": ssm or SSM()}
    return clients, (app or App()), (cfg or CFG)


def once(clients, app, cfg, now=NOW, budget=20.0):
    return rec.run(clients, cfg, now=now, budget=budget, http=app)


# --- the dry run changes nothing but its own attribute ----------------------------------------------------

def test_awake_and_in_use_it_writes_only_its_own_attribute():
    clients, app, cfg = world()
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and record["why"].startswith("in use") and record["mode"] == "dry run"
    [write] = clients["dynamodb"].writes
    assert set(write) == {"TableName", "Key", "UpdateExpression", "ExpressionAttributeValues"}
    assert write["UpdateExpression"] == "SET dry_run = :d" and write["Key"] == {"pk": {"S": "app"}}
    assert [(r["method"], r["url"]) for r in app.requests] == [
        ("GET", "https://app.testrobin.ai/_control/quiescence"), ("GET", "https://app.testrobin.ai/_control/ready")]
    for r in app.requests:   # the credential without SSM's newline, a User-Agent, never cached, bounded
        assert r["headers"]["x-testrobin-control"] == TOKEN and r["headers"]["user-agent"] == rec.USER_AGENT
        assert r["headers"]["cache-control"] == "no-cache" and 0 < r["timeout"] <= rec.HTTP_TIMEOUT


def test_the_source_has_no_call_that_changes_anything():
    source = (ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py").read_text()
    for call in ("update_service", "stop_task", "run_task", "start_task", "update_task_protection",
                 "change_resource_record_sets", "put_item", "delete_item", "transact_write", "put_parameter"):
        assert call not in source
    assert source.count("UpdateExpression") == 1 and 'method="GET"' in source and "POST" not in source


def test_the_credential_never_reaches_the_record_or_the_log(monkeypatch, capsys):
    clients, app, _ = world()
    env = {"LIFECYCLE_TABLE": "testrobin-lifecycle", "ECS_CLUSTER": "testrobin", "ECS_SERVICE": "testrobin",
           "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL_SECRET"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name, config: clients[name]))
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **kw: kw))
    monkeypatch.setattr(rec.urllib.request, "urlopen", app)
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 30_000)
    assert rec.handler({}, context) == {"would": "nothing"}
    logged = capsys.readouterr().out
    assert json.loads(logged)["lifecycle"] == "dry run" and TOKEN not in logged and TOKEN[:12] not in logged
    assert TOKEN not in json.dumps(clients["dynamodb"].writes) and len(app.requests) == 2


# --- what it would do --------------------------------------------------------------------------------------

def test_quiescent_with_no_hold_it_would_sleep():
    clients, app, cfg = world(app=App(quiescent=True, idle=7300))
    assert once(clients, app, cfg)["would"] == "sleep"


def test_a_hold_keeps_the_app_awake():
    clients, app, cfg = world(item={"pk": {"S": "app"}, "hold_until": {"N": str(int(NOW) + 3600)}},
                              app=App(quiescent=True, idle=9000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "hold" in record["why"]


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


def test_a_timeout_and_a_malformed_answer_are_unknown_too():
    clients, app, cfg = world(app=App(down=True))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "unknown is not idle" in record["why"] and record["unknown_since"] == NOW
    clients, app, cfg = world(app=App())
    app.answers["quiescence"] = (200, {"quiescent": "yes"})
    assert "unknown is not idle" in once(clients, app, cfg)["why"]


def test_asleep_it_asks_the_app_nothing_and_wakes_only_for_a_pending_wake():
    for item, would in ((None, "nothing"), ({"pk": {"S": "app"}, "wake_pending": {"BOOL": True}}, "wake"),
                        ({"pk": {"S": "app"}, "hold_until": {"N": str(int(NOW) + 60)}}, "wake")):
        clients, app, cfg = world(item=item, ecs=ECS(desired=0, tasks=[]))
        assert once(clients, app, cfg)["would"] == would
        assert app.requests == [] and clients["ssm"].calls == []   # readiness never asked of a stopped app


def test_the_repair_rule_restores_a_desired_count_of_zero_while_work_is_protected():
    clients, app, cfg = world(ecs=ECS(desired=0, protected=(TASK,)))
    assert once(clients, app, cfg)["would"] == "repair_desired_count"
    busy = dict(IDLE, run_tasks=1)
    clients, app, cfg = world(ecs=ECS(desired=0), app=App(work=busy))
    assert once(clients, app, cfg)["would"] == "repair_desired_count"
    clients, app, cfg = world(ecs=ECS(desired=0), app=App(quiescent=True, idle=8000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "stopping" in record["why"]


def test_two_tasks_or_a_failed_read_decide_nothing():
    two = [task(), task(arn=TASK + "2", ip="172.31.5.7")]
    clients, app, cfg = world(ecs=ECS(tasks=two), app=App(quiescent=True, idle=9000))
    assert once(clients, app, cfg)["would"] == "nothing"
    rollout = [task(td=TD[:-2] + "55"), task(arn=TASK + "2", status="PENDING")]   # the old one runs, the new one starts
    clients, app, cfg = world(ecs=ECS(tasks=rollout, deployments=2), app=App(quiescent=True, idle=9000))
    assert "a deployment is in progress" in once(clients, app, cfg)["why"]
    clients, app, cfg = world(ecs=ECS(fail=True))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "ECS could not be read (TimeoutError)" in record["why"]
    assert record["awake"] is None and app.requests == []
    clients, app, cfg = world(item=Dynamo(fail=True), app=App(quiescent=True, idle=9000))
    assert "could not be read (ConnectionError)" in once(clients, app, cfg)["why"]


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

def test_awake_is_proven_only_by_identity_routing_and_the_public_record():
    cfg = dict(CFG, zone="Z1", origin_name="origin.app.testrobin.ai")
    clients, app, _ = world(dns=Route53(a="172.31.5.6"))
    assert once(clients, app, cfg)["awake"] == {"identity": True, "routing": True, "ready": True, "proven": True}
    clients, app, _ = world(dns=Route53(a="172.31.9.9"))
    assert once(clients, app, cfg)["awake"]["proven"] is False
    clients, app, _ = world(ecs=ECS(tasks=[task(td=TD[:-2] + "55")]))
    assert once(clients, app, CFG)["awake"] == {"identity": False, "routing": None, "ready": True, "proven": False}
    clients, app, _ = world(app=App(ready=False))
    assert once(clients, app, CFG)["awake"]["ready"] is False


def test_the_settings_are_required_and_the_app_address_is_https():
    env = {"LIFECYCLE_TABLE": "t", "ECS_CLUSTER": "c", "ECS_SERVICE": "s", "APP_URL": "https://app.testrobin.ai/",
           "CONTROL_CREDENTIAL_PARAM": "/p"}
    assert rec.config(env)["app_url"] == "https://app.testrobin.ai" and rec.config(env)["origin_name"] is None
    for broken in ({k: v for k, v in env.items() if k != "ECS_SERVICE"}, dict(env, APP_URL="http://app.testrobin.ai"),
                   dict(env, ORIGIN_ZONE_ID="Z1")):
        with pytest.raises(RuntimeError):
            rec.config(broken)


def test_the_record_round_trips_through_dynamodb_types():
    value = {"a": 1, "b": 2.5, "c": "x", "d": True, "e": None, "f": [1, {"g": False}], "h": {}}
    assert rec.plain(rec.typed(value)) == value
