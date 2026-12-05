"""REQ-594 step 6 part 4 (b), b2.4: the bootstrap deploy's claim (deploy/aws/deploy_claim.py; the adapter's contract,
section 9, v .17 to .19). Part 1: the claim's form, its acquisition, its record, the run's own cancel, and --settle's
recovery by what the claim says. Part 2 (test_req594_deploy_claim_send.py): the sent mark, the one request, the outcome,
the settled-target proof, and the interleavings.

Each write's exact request is checked with botocore's Stubber on a real DynamoDB client. The races are played on Table,
a stand-in for the item that evaluates exactly the expressions the helper and activation send, as DynamoDB does, and that
can lose a write's answer after applying it, drop a write unapplied, or hold one back to apply later.
"""
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import botocore.session
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("deploy_claim_under_test", ROOT / "deploy" / "aws" / "deploy_claim.py")
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)

ACCOUNT = "123456789012"
DEFN = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/testrobin:99"
DIGEST = "sha256:" + "a" * 64
IMAGE = f"{ACCOUNT}.dkr.ecr.us-east-2.amazonaws.com/testrobin@{DIGEST}"
TARGET = {"definition": DEFN, "image": IMAGE}
TASK = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/" + "b" * 32
ID, OTHER = "c" * 32, "d" * 32
ATTEMPT, ANOTHER = "a1" * 16, "b2" * 16          # the attempts of two invocations of the send
AT = "2026-12-05T02:00:00Z"
KEY = {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "ConsistentRead": True}


def claim(phase="claimed", outcome=None, id_=ID, target=None, attempt=None):
    """A claim of its form by its phase: a sent one carries ATTEMPT unless another attempt is named."""
    return {"at": AT, "attempt": attempt or (ATTEMPT if phase == "sent" else None), "id": id_, "outcome": outcome, "phase": phase,
            "target": target if target is not None or phase == "claimed" else TARGET}


def text(c):
    return json.dumps(c, sort_keys=True)


NO_KEYS = {"aws_access_key_id": "none", "aws_secret_access_key": "none"}      # placeholders: the Stubber answers, nothing is sent


def client(name):
    return botocore.session.get_session().create_client(name, region_name="us-east-2", **NO_KEYS)


# --- the stand-ins ----------------------------------------------------------------------------------------------------

class Unanswered(ReadTimeoutError):
    def __init__(self):
        super().__init__(endpoint_url="https://dynamodb.us-east-2.amazonaws.com")


def refused(code, operation="UpdateItem"):
    return ClientError({"Error": {"Code": code, "Message": "no"}}, operation)


class Table:
    """The item app as DynamoDB keeps it, for get_item and update_item with exactly the expressions sent: conditions of
    attribute_exists, attribute_not_exists and equality joined by AND; SET and REMOVE. faults, per update in order: None,
    "lost" (applied, its answer lost), "dropped" (not applied, not answered), "held" (not answered; applied when
    land() is called, its condition judged then). before and before_read: a function run once before the next update is
    judged, or before the next read is answered."""

    def __init__(self, item=None, faults=(), reads=()):
        self.item = copy.deepcopy(item) if item is not None else {"pk": {"S": "app"}}
        self.faults, self.reads, self.held, self.calls, self.before, self.before_read = list(faults), list(reads), [], [], None, None

    def get_item(self, **asked):
        assert asked == KEY, asked
        if self.before_read:
            run, self.before_read = self.before_read, None
            run()
        if self.reads and self.reads.pop(0) == "fails":
            raise refused("InternalServerError", "GetItem")
        return {"Item": copy.deepcopy(self.item)} if self.item is not None else {}

    def update_item(self, **asked):
        self.calls.append(copy.deepcopy(asked))
        if self.before:
            run, self.before = self.before, None
            run()
        fault = self.faults.pop(0) if self.faults else None
        if fault == "dropped":
            raise Unanswered()
        if fault == "held":
            self.held.append(asked)
            raise Unanswered()
        applied = self.apply(asked)
        if fault == "lost":
            raise Unanswered()
        if not applied:
            raise refused("ConditionalCheckFailedException")
        return {}

    def apply(self, asked):
        names, values = asked["ExpressionAttributeNames"], asked["ExpressionAttributeValues"]
        expression, condition = asked["UpdateExpression"], asked["ConditionExpression"]
        used = expression + " " + condition
        assert all(re.search(re.escape(n) + r"\b", used) for n in list(names) + list(values)), asked      # DynamoDB refuses an unused name or value
        item = self.item or {}
        for term in condition.split(" AND "):
            found = re.fullmatch(r"attribute_(not_)?exists\((#\w+)\)", term)
            if found:
                if (names[found.group(2)] in item) == bool(found.group(1)):
                    return False
                continue
            left, right = re.fullmatch(r"(#\w+) = (:\w+)", term).groups()
            if item.get(names[left]) != values[right]:
                return False
        if expression.startswith("REMOVE "):
            for name in expression[len("REMOVE "):].split(", "):
                item.pop(names[name], None)
        else:
            assert expression.startswith("SET "), expression
            for part in expression[len("SET "):].split(", "):
                name, value = part.split(" = ")
                item[names[name]] = values[value]
        self.item = item
        return True

    def land(self):
        """The held writes arrive now: each applies or loses its condition as the item is at this moment."""
        done = [self.apply(asked) for asked in self.held]
        self.held = []
        return done

    def claim(self):
        raw = (self.item or {}).get("deploy_claim")
        return json.loads(raw["S"]) if raw else None


SERVICE = {"serviceName": "testrobin", "status": "ACTIVE", "desiredCount": 1, "runningCount": 1, "pendingCount": 0, "taskDefinition": DEFN,
           "deployments": [{"status": "PRIMARY", "taskDefinition": DEFN, "rolloutState": "COMPLETED"}]}
RUNNING = {"taskArn": TASK, "lastStatus": "RUNNING", "taskDefinitionArn": DEFN, "capacityProviderName": "FARGATE", "containers": [{"imageDigest": DIGEST}]}


def definition(arn=DEFN, **over):
    one = dict({"name": "testrobin", "image": IMAGE, "environment": [{"name": "ADMISSION_AT_START", "value": "closed"}], "secrets": []}, **over)
    return {"taskDefinition": {"taskDefinitionArn": arn, "containerDefinitions": [one]}}


class Ecs:
    """ECS for one service: its answers in turn (the last repeats), the update's fault, and every update sent."""

    def __init__(self, services=None, tasks=None, listed=None, update=None, described=None):
        self.services = list(services or [{"services": [SERVICE], "failures": []}])
        self.tasks = list(tasks or [{"tasks": [RUNNING], "failures": []}])
        self.listed = list(listed or [{"taskArns": [TASK]}])
        self.described, self.update, self.updates = described or definition(), update, []

    @staticmethod
    def next(answers):
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)

    def describe_services(self, cluster, services):
        assert (cluster, services) == ("testrobin", ["testrobin"])
        return self.next(self.services)

    def list_tasks(self, cluster, serviceName, desiredStatus):
        assert (cluster, serviceName, desiredStatus) == ("testrobin", "testrobin", "RUNNING")
        return self.next(self.listed)

    def describe_tasks(self, cluster, tasks):
        assert cluster == "testrobin"
        return self.next(self.tasks)

    def describe_task_definition(self, taskDefinition):
        if isinstance(self.described, Exception):
            raise self.described
        return copy.deepcopy(self.described)

    def update_service(self, **asked):
        self.updates.append(asked)
        if isinstance(self.update, Exception):
            raise self.update
        return {"service": {"serviceName": "testrobin", "taskDefinition": asked["taskDefinition"]}}


class Gate:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers or [None]), []

    def why(self, task):
        self.asked.append(task)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def held(table_claim, confirmed=True, tmp=None):
    path = tmp / "claim.json"
    dc.keep(path, text(table_claim), confirmed)
    return path


def with_claim(c, **more):
    return dict({"pk": {"S": "app"}, "deploy_claim": {"S": text(c)}}, **more)


OWNER = {"owner": {"S": json.dumps({"epoch": "e" * 32})}, "owner_version": {"N": "1"},
         "origin_journal": {"S": json.dumps({"active": {"epoch": "e" * 32}})}, "origin_version": {"N": "3"}}


# --- the claim's form -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("c", [claim(), claim("recorded"), claim("sent"), claim("sent", attempt=ANOTHER), claim("sent", {"said": "accepted"}),
                               claim("sent", {"said": "refused", "code": "InvalidParameterException"})])
def test_a_claim_of_its_form_by_phase_reads_back_exactly(c):
    assert dc.claim_of({"deploy_claim": {"S": text(c)}}) == (c, text(c)) and dc.claim_of({"pk": {"S": "app"}}) == (None, None)


@pytest.mark.parametrize("raw, said", [
    ({"N": "1"}, "not a text"), ({"S": "{"}, "not JSON"), ({"S": "[]"}, "not a mapping"),
    ({"S": text(dict(claim(), extra=1))}, "not a mapping"), ({"S": text(dict(claim(), id="C" * 32))}, "32 hex"),
    ({"S": text(dict(claim(), id=5))}, "32 hex"), ({"S": text(dict(claim(), at="2026-12-05 02:00:00"))}, "UTC time"),
    ({"S": text(dict(claim(), at="2026-13-05T02:00:00Z"))}, "UTC time"), ({"S": text(dict(claim(), phase="done"))}, "phase"),
    ({"S": text(dict(claim(), target=TARGET))}, "carries a target"), ({"S": text(claim("recorded", {"said": "accepted"}))}, "carries an outcome"),
    ({"S": text(claim("recorded", target={"definition": DEFN}))}, "definition and an image"),
    ({"S": text(claim("recorded", target=dict(TARGET, image="testrobin:arm64-test")))}, "image by digest"),
    ({"S": text(claim("recorded", target=dict(TARGET, definition="testrobin:99")))}, "task definition's ARN"),
    ({"S": text(claim("sent", {"said": "refused"}))}, "neither accepted nor refused"), ({"S": text(claim("sent", {"said": "unknown"}))}, "neither"),
    ({"S": text(claim("sent", {"said": "refused", "code": ""}))}, "neither"), ({"S": json.dumps(claim(), sort_keys=True, separators=(",", ":"))}, "one text"),
    ({"S": '{"at": "%s", "attempt": null, "id": "%s", "id": "%s", "outcome": null, "phase": "claimed", "target": null}' % (AT, OTHER, ID)}, "one text"),
    ({"S": json.dumps(dict(reversed(list(claim().items()))))}, "one text"),
    ({"S": text({key: value for key, value in claim().items() if key != "attempt"})}, "not a mapping"),       # the form before v .19
    ({"S": text(dict(claim(), attempt=ATTEMPT))}, "a claimed claim carries an attempt"),
    ({"S": text(dict(claim("recorded"), attempt=ATTEMPT))}, "a recorded claim carries an attempt"),
    ({"S": text(dict(claim("sent"), attempt=None))}, "its attempt is not 32 hex"), ({"S": text(dict(claim("sent"), attempt="A1" * 16))}, "attempt is not"),
    ({"S": text(dict(claim("sent"), attempt=7))}, "attempt is not"),
])
def test_a_malformed_claim_is_unreadable_never_absence(raw, said):
    with pytest.raises(dc.Unreadable, match=said):
        dc.claim_of({"deploy_claim": raw})


def test_a_claim_in_words_names_its_phase_id_time_target_and_answer():
    assert dc.line(claim()) == f"claimed, id {ID}, acquired {AT}"
    assert dc.line(claim("sent")).endswith("no terminal answer recorded") and f"target {DEFN} with {IMAGE}" in dc.line(claim("recorded"))
    assert f"acquired {AT}, attempt {ATTEMPT}, target" in dc.line(claim("sent")) and "attempt" not in dc.line(claim("recorded"))
    assert dc.line(claim("sent", {"said": "refused", "code": "AccessDeniedException"})).endswith("answered refused (AccessDeniedException)")


# --- acquire ---------------------------------------------------------------------------------------------------------

def acquire(table, tmp, ecs=None):
    return dc.acquire({"dynamodb": table, "ecs": ecs or Ecs()}, tmp / "claim.json", now=lambda: 1796436000.0, new_id=lambda: ID)


def test_acquire_reads_the_item_and_the_service_then_writes_the_claim_once_on_its_conditions(tmp_path, capsys):
    ddb = client("dynamodb")
    stub = Stubber(ddb)
    stub.add_response("get_item", {"Item": {"pk": {"S": "app"}}}, KEY)
    stub.add_response("update_item", {}, {
        "TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "SET #c = :c",
        "ConditionExpression": "attribute_exists(#k) AND attribute_not_exists(#o) AND attribute_not_exists(#ov) AND attribute_not_exists(#c)",
        "ExpressionAttributeNames": {"#k": "pk", "#c": "deploy_claim", "#o": "owner", "#ov": "owner_version"},
        "ExpressionAttributeValues": {":c": {"S": text(claim())}}, "ReturnValues": "NONE"})
    stub.activate()
    assert acquire(ddb, tmp_path) == 0
    stub.assert_no_pending_responses()
    assert dc.held(tmp_path / "claim.json") == (claim(), text(claim()), True)
    assert "claimed the item: claimed, id " + ID in capsys.readouterr().out


@pytest.mark.parametrize("item, said", [
    (None, "does not exist"), (dict({"pk": {"S": "app"}}, **OWNER), "ownership is active"),
    ({"pk": {"S": "app"}, "owner": OWNER["owner"]}, "does not read as one inactive item"),
    ({"pk": {"S": "app"}, "origin_journal": {"S": json.dumps({"active": {"epoch": "e" * 32}})}, "origin_version": {"N": "3"}}, "inactive item"),
    (with_claim(claim("sent", id_=OTHER)), re.escape("a deploy claim holds the item (sent, id " + OTHER)),
    ({"pk": {"S": "app"}, "deploy_claim": {"S": "{"}}, "not JSON"),
])
def test_acquire_refuses_an_owner_a_partial_activation_a_missing_item_or_any_claim_before_any_write(tmp_path, item, said):
    table = Table(item) if item is not None else Table()
    if item is None:
        table.item = None
    with pytest.raises(dc.Stop, match=said) as stop:
        acquire(table, tmp_path)
    assert stop.value.code == 1 and table.calls == [] and not (tmp_path / "claim.json").exists()


def test_acquire_refuses_an_unreadable_item(tmp_path):
    with pytest.raises(dc.Stop, match=r"could not be read \(InternalServerError\)") as stop:
        acquire(Table(reads=["fails"]), tmp_path)
    assert stop.value.code == 1


@pytest.mark.parametrize("answer", [refused("ClusterNotFoundException", "DescribeServices"), {"services": [], "failures": []},
                                    {"services": [], "failures": [{"arn": "x", "reason": "MISSING"}]},
                                    {"services": [dict(SERVICE, status="DRAINING")], "failures": []}, {"services": [SERVICE, SERVICE], "failures": []}])
def test_acquire_refuses_a_service_that_is_missing_or_cannot_be_read_and_never_creates_one(tmp_path, answer):
    table = Table()
    with pytest.raises(dc.Stop, match="the service") as stop:
        acquire(table, tmp_path, Ecs(services=[answer]))
    assert stop.value.code == 1 and table.calls == []


def test_an_acquisition_whose_answer_is_lost_reads_its_own_claim_and_goes_on(tmp_path):
    table = Table(faults=["lost"])
    assert acquire(table, tmp_path) == 0 and table.claim()["id"] == ID and dc.held(tmp_path / "claim.json")[2] is True


def test_an_acquisition_not_answered_and_not_there_is_pending_and_kept_unconfirmed(tmp_path):
    table = Table(faults=["held"])
    with pytest.raises(dc.Stop, match="NOT KNOWN") as stop:
        acquire(table, tmp_path)
    assert stop.value.code == 2 and dc.held(tmp_path / "claim.json")[2] is False
    assert dc.cancel({"dynamodb": table}, tmp_path / "claim.json") == 2      # not confirmed and not there: not said to be released
    assert table.land() == [True] and dc.cancel({"dynamodb": table}, tmp_path / "claim.json") == 0 and table.claim() is None


def test_an_acquisition_that_loses_its_condition_names_what_holds_the_item(tmp_path):
    table = Table()
    table.before = lambda: setattr(table, "item", with_claim(claim(id_=OTHER)))
    with pytest.raises(dc.Stop, match="a deploy claim holds the item") as stop:
        acquire(table, tmp_path)
    assert stop.value.code == 1 and table.claim()["id"] == OTHER


# --- acquisition and activation exclude each other ---------------------------------------------------------------------

from backend.tests import test_req594_owner_activate as act      # noqa: E402


def test_an_acquisition_landing_first_makes_activations_write_lose_its_condition_also_after_its_second_reading(tmp_path):
    table = Table(act.item())
    assert acquire(table, tmp_path) == 0                               # the claim lands after activation's R2 read no claim
    state = act.cli.owner_state(act.EPOCH, act.BOUND, 2000.0)
    assert act.cli.written(table, act.BOUND, act.EPOCH, state, 2000.0) == "conflict" and "owner" not in table.item
    del table.item["deploy_claim"]
    assert act.cli.written(table, act.BOUND, act.EPOCH, state, 2000.0) == "ok"      # without the claim the same write applies


def test_an_activation_landing_first_makes_the_acquisition_lose_its_condition(tmp_path):
    table = Table(act.item())
    state = act.cli.owner_state(act.EPOCH, act.BOUND, 2000.0)
    table.before = lambda: act.cli.written(table, act.BOUND, act.EPOCH, state, 2000.0)      # activation's one write lands first
    with pytest.raises(dc.Stop, match="ownership is active") as stop:
        acquire(table, tmp_path)
    assert stop.value.code == 1 and table.claim() is None and "owner" in table.item


# --- record ----------------------------------------------------------------------------------------------------------

def record(table, tmp, ecs=None, image=IMAGE, defn=DEFN):
    return dc.record({"dynamodb": table, "ecs": ecs or Ecs()}, held(claim(), tmp=tmp), defn, image, now=lambda: 1796436060.0)


DEPLOY = text({"at": "2026-12-05T02:01:00Z", "definition": DEFN, "image": IMAGE})


def test_record_reads_the_definition_back_then_writes_the_record_with_the_claim_and_reads_both_back(tmp_path, capsys):
    ddb = client("dynamodb")
    stub = Stubber(ddb)
    stub.add_response("update_item", {}, {
        "TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "SET #d = :d, #c = :c",
        "ConditionExpression": "#c = :held AND attribute_not_exists(#o) AND attribute_not_exists(#ov)",
        "ExpressionAttributeNames": {"#c": "deploy_claim", "#d": "deploy", "#o": "owner", "#ov": "owner_version"},
        "ExpressionAttributeValues": {":d": {"S": DEPLOY}, ":c": {"S": text(claim("recorded"))}, ":held": {"S": text(claim())}}, "ReturnValues": "NONE"})
    stub.add_response("get_item", {"Item": with_claim(claim("recorded"), deploy={"S": DEPLOY})}, KEY)
    stub.activate()
    assert record(ddb, tmp_path) == 0
    stub.assert_no_pending_responses()
    assert dc.held(tmp_path / "claim.json")[0] == claim("recorded") and "recorded the target" in capsys.readouterr().out


HIDDEN_START = {"secrets": [{"name": "ADMISSION_AT_START", "valueFrom": "x"}]}      # the start state hidden among the injected values


@pytest.mark.parametrize("described, said", [
    (definition(arn=DEFN.replace(":99", ":98")), "did not read as the one asked"),
    ({"taskDefinition": {"taskDefinitionArn": DEFN, "containerDefinitions": [definition()["taskDefinition"]["containerDefinitions"][0]] * 2}}, "2 containers"),
    (definition(entryPoint=["sh"]), "an entry point of its own"), (definition(command=["run"]), "a command of its own"),
    (definition(image=IMAGE.replace("a" * 64, "f" * 64)), "not this deploy's image"), (definition(environment=[]), "ADMISSION_AT_START=closed"),
    (definition(environment=[{"name": "ADMISSION_AT_START", "value": "open"}]), "ADMISSION_AT_START=closed"),
    (definition(**HIDDEN_START), "ADMISSION_AT_START=closed"),
    (definition(restartPolicy={"enabled": True}), "may restart"), (refused("ClientException", "DescribeTaskDefinition"), r"could not be read back \(ClientException\)"),
])
def test_record_refuses_a_registered_definition_that_is_not_this_deploys_and_writes_nothing(tmp_path, described, said):
    table = Table(with_claim(claim()))
    with pytest.raises(dc.Stop, match=said) as stop:
        record(table, tmp_path, Ecs(described=described))
    assert stop.value.code == 1 and table.calls == [] and table.claim() == claim()


@pytest.mark.parametrize("image, defn, said", [("testrobin:arm64-test", DEFN, "image by digest"), (IMAGE, "testrobin:99", "task definition's ARN")])
def test_record_refuses_a_target_not_of_its_form(tmp_path, image, defn, said):
    with pytest.raises(dc.Stop, match=said):
        record(Table(with_claim(claim())), tmp_path, image=image, defn=defn)


def test_a_record_whose_answer_is_lost_is_established_by_its_read_back(tmp_path):
    table = Table(with_claim(claim()), faults=["lost"])
    assert record(table, tmp_path) == 0 and table.claim() == claim("recorded") and table.item["deploy"]["S"] == DEPLOY


def test_a_record_not_answered_while_the_claim_reads_claimed_is_pending_and_the_cancel_fences_it(tmp_path):
    table = Table(with_claim(claim()), faults=["held"])
    with pytest.raises(dc.Stop, match="may still apply") as stop:
        record(table, tmp_path)
    assert stop.value.code == 2
    assert dc.cancel({"dynamodb": table}, tmp_path / "claim.json") == 0 and table.claim() is None      # the run's cancel
    assert table.land() == [False] and "deploy" not in table.item                                       # the record arrives and cannot apply


def test_a_record_whose_claim_was_cancelled_meanwhile_is_refused(tmp_path):
    table = Table(with_claim(claim()))
    table.before = lambda: setattr(table, "item", {"pk": {"S": "app"}})          # --settle cancelled the claimed claim
    with pytest.raises(dc.Stop, match="does not show this run's recorded claim") as stop:
        record(table, tmp_path)
    assert stop.value.code == 1 and "deploy" not in table.item


def test_a_record_whose_read_back_shows_another_deploy_record_is_refused(tmp_path):
    """Its read-back must show both: this run's recorded claim AND the exact deploy's record it wrote."""
    table = Table(with_claim(claim()))
    other = text({"at": "2026-12-05T02:01:00Z", "definition": DEFN, "image": IMAGE.replace("a" * 64, "f" * 64)})
    table.before_read = lambda: table.item.__setitem__("deploy", {"S": other})
    with pytest.raises(dc.Stop, match="does not show this run's recorded claim with its record") as stop:
        record(table, tmp_path)
    assert stop.value.code == 1 and table.claim() == claim("recorded")


# --- the run's own cancel ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("phase", ["claimed", "recorded"])
def test_the_runs_cancel_releases_its_claim_by_its_exact_text(tmp_path, phase, capsys):
    table = Table(with_claim(claim(phase)))
    assert dc.cancel({"dynamodb": table}, held(claim(), tmp=tmp_path)) == 0 and table.claim() is None
    assert table.calls[0]["ConditionExpression"] == "#c = :held" and table.calls[0]["ExpressionAttributeValues"] == {":held": {"S": text(claim(phase))}}
    assert "cancelled: no deployment was sent" in capsys.readouterr().out


@pytest.mark.parametrize("item, confirmed, code", [
    (with_claim(claim("sent")), True, 2), (with_claim(claim(id_=OTHER)), True, 0), ({"pk": {"S": "app"}}, True, 0),
    ({"pk": {"S": "app"}}, False, 2), (with_claim(claim(id_=OTHER)), False, 2)])
def test_the_runs_cancel_never_removes_a_sent_claim_or_another_runs(tmp_path, item, confirmed, code):
    table = Table(item)
    assert dc.cancel({"dynamodb": table}, held(claim(), confirmed, tmp_path)) == code
    assert table.calls == [] and table.item == item


def test_the_runs_cancel_without_a_kept_claim_and_on_an_unreadable_item(tmp_path):
    assert dc.cancel({"dynamodb": Table()}, tmp_path / "none.json") == 0
    assert dc.cancel({"dynamodb": Table(with_claim(claim()), reads=["fails"])}, held(claim(), tmp=tmp_path)) == 2


def test_the_runs_cancel_that_loses_its_condition_to_its_own_sent_mark_removes_nothing(tmp_path):
    table = Table(with_claim(claim("recorded")))
    table.before = lambda: setattr(table, "item", with_claim(claim("sent")))
    assert dc.cancel({"dynamodb": table}, held(claim("recorded"), tmp=tmp_path)) == 2 and table.claim() == claim("sent")


# --- --settle's recovery by what the claim says --------------------------------------------------------------------------

def recover(table, ecs=None, gate=None):
    clock = [0.0]
    return dc.recover({"dynamodb": table, "ecs": ecs or Ecs()}, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s), gate=gate or Gate())


@pytest.mark.parametrize("phase", ["claimed", "recorded"])
def test_settle_cancels_a_claim_under_which_nothing_was_sent(phase, capsys):
    table = Table(with_claim(claim(phase)))
    assert recover(table) == 0 and table.claim() is None and "cancelled: no deployment was sent" in capsys.readouterr().out


def test_settle_releases_a_recorded_refusal_by_its_exact_text_and_ends_1():
    table = Table(with_claim(claim("sent", {"said": "refused", "code": "InvalidParameterException"})))
    with pytest.raises(dc.Stop, match="refused by ECS") as stop:
        recover(table)
    assert stop.value.code == 1 and table.claim() is None


@pytest.mark.parametrize("outcome", [None, {"said": "accepted"}])
def test_settle_releases_a_sent_claim_only_on_the_settled_target_proof(outcome):
    table = Table(with_claim(claim("sent", outcome)))
    assert recover(table) == 0 and table.claim() is None
    table = Table(with_claim(claim("sent", outcome)))
    with pytest.raises(dc.Stop, match="PENDING: the deployment is not settled within 15 minutes") as stop:
        recover(table, gate=Gate("the app's gate: its admission is not closed"))
    assert stop.value.code == 2 and table.claim() == claim("sent", outcome) and table.calls == []


def test_settle_with_no_claim_an_owner_beside_a_claim_or_a_malformed_claim(capsys):
    assert recover(Table()) == 0 and "nothing to settle" in capsys.readouterr().out
    for item, said in ((with_claim(claim(), **OWNER), "owner beside the claim"), ({"pk": {"S": "app"}, "deploy_claim": {"S": "x"}}, "not JSON")):
        with pytest.raises(dc.Stop, match=said) as stop:
            recover(Table(item))
        assert stop.value.code == 1


def test_settle_whose_cancel_loses_its_condition_to_the_runs_sent_mark_is_pending():
    table = Table(with_claim(claim("recorded")))
    table.before = lambda: setattr(table, "item", with_claim(claim("sent")))
    with pytest.raises(dc.Stop, match="changed while it was released") as stop:
        recover(table)
    assert stop.value.code == 2 and table.claim() == claim("sent")


# --- the command ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [[], ["acquire"], ["record", "s", "d"], ["send", "s"], ["recover", "x"], ["other", "s"]])
def test_other_arguments_say_the_usage(argv, capsys):
    assert dc.main(argv, given={}) == 1 and "usage:" in capsys.readouterr().out


def test_the_command_ends_with_the_stops_code_and_words(tmp_path, capsys):
    assert dc.main(["acquire", str(tmp_path / "s.json")], given={"dynamodb": Table(with_claim(claim(id_=OTHER))), "ecs": Ecs()}) == 1
    assert "deploy claim: REFUSED, nothing was changed: a deploy claim holds the item" in capsys.readouterr().out
    assert dc.main(["cancel", str(tmp_path / "none.json")], given={"dynamodb": Table(), "ecs": Ecs()}) == 0


def no_clients():
    raise RuntimeError("no credentials")


def test_a_cancel_with_no_kept_claim_is_resolved_before_any_client_is_made(tmp_path, monkeypatch, capsys):
    """STATE is kept before the acquisition is sent: without it no claim of this run can exist (v .19)."""
    monkeypatch.setattr(dc, "clients_of", no_clients)
    assert dc.main(["cancel", str(tmp_path / "none.json")]) == 0 and "nothing to cancel" in capsys.readouterr().out


@pytest.mark.parametrize("what, code", [("acquire", 1), ("record", 1), ("recover", 1), ("cancel", 2), ("send", 2)])
def test_without_clients_a_cancel_or_a_send_is_never_said_resolved(tmp_path, monkeypatch, what, code, capsys):
    """No client: acquire and record changed nothing (the script cancels after them); a cancel or a send cannot release the
    claim this run holds, so it is PENDING (2), never 1."""
    monkeypatch.setattr(dc, "clients_of", no_clients)
    path = str(held(claim("recorded"), tmp=tmp_path))
    argv = {"acquire": [path], "record": [path, DEFN, IMAGE], "recover": [], "cancel": [path], "send": [path, "subnet-0a", "sg-0b"]}[what]
    assert dc.main([what] + argv) == code and "AWS's clients could not be made (RuntimeError)" in capsys.readouterr().out


def test_an_error_the_helper_does_not_expect_ends_pending_never_refused(capsys):
    """recover meets a sent claim with no ECS client: whatever it may have done is not denied (2)."""
    assert dc.main(["recover"], given={"dynamodb": Table(with_claim(claim("sent")))}) == 2
    assert "PENDING: the recover ended on an unexpected error (KeyError)" in capsys.readouterr().out


def test_a_state_file_that_cannot_be_kept_is_unkept_never_a_bare_os_error(tmp_path):
    with pytest.raises(dc.Unkept, match="FileNotFoundError"):
        dc.keep(tmp_path / "no-such-folder" / "claim.json", text(claim()), False)


def unkept_when_confirmed(monkeypatch):
    real = dc.keep

    def keep(path, text_, confirmed):
        if confirmed:
            raise dc.Unkept("OSError")
        return real(path, text_, confirmed)
    monkeypatch.setattr(dc, "keep", keep)


@pytest.mark.parametrize("step", ["acquire", "record"])
def test_only_the_state_files_own_failure_is_said_as_the_files_and_the_scripts_cancel_resolves_the_claim(tmp_path, monkeypatch, capsys, step):
    """keep() failing after a confirmed acquisition or record: 1 with the file's words; the claim is on the
    item, and the script's cancel, which follows, releases it."""
    table = Table() if step == "acquire" else Table(with_claim(claim()))
    path = tmp_path / "claim.json"
    if step == "record":
        dc.keep(path, text(claim()), True)
    unkept_when_confirmed(monkeypatch)
    argv = [step, str(path)] + ([DEFN, IMAGE] if step == "record" else [])
    assert dc.main(argv, given={"dynamodb": table, "ecs": Ecs()}) == 1
    assert "REFUSED: this run's claim could not be kept in its file (OSError); nothing is sent" in capsys.readouterr().out
    assert table.claim()["phase"] == ("claimed" if step == "acquire" else "recorded")
    assert dc.cancel({"dynamodb": table}, path) == 0 and table.claim() is None


@pytest.mark.parametrize("argv, code", [(["cancel", "/nonexistent/claim.json"], 0), ([], 1),
                                        (["send", "/nonexistent/claim.json", "subnet-0a", "sg-0b"], 2)])
@pytest.mark.parametrize("broken", ["stdout", "stderr", "both"])
def test_the_helper_as_a_process_keeps_its_own_exit_code_when_its_output_is_broken(argv, code, broken):
    """A stream's reader is gone: the words go to the other stream, or nowhere, and the interpreter's final flush of
    either stream cannot replace the call's code with 120. The send ends PENDING
    before any AWS call: its STATE does not read."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run([sys.executable, "-I", str(ROOT / "deploy" / "aws" / "deploy_claim.py"), *argv],
                              stdout=write_end if broken in ("stdout", "both") else subprocess.PIPE,
                              stderr=write_end if broken in ("stderr", "both") else subprocess.PIPE, text=True, timeout=60)
    finally:
        os.close(write_end)
    assert done.returncode == code, (broken, done.returncode, done.stdout, done.stderr)
    shown = {"stdout": done.stderr, "stderr": done.stdout, "both": "deploy claim: "}[broken]
    assert "deploy claim: " in shown, (broken, done.stdout, done.stderr)


def test_an_acquisition_whose_claim_cannot_be_kept_first_writes_nothing(tmp_path):
    """STATE is kept before the acquisition is sent: when it cannot be, nothing is sent and the item is unchanged."""
    table = Table()
    with pytest.raises(dc.Stop, match=r"REFUSED, nothing was changed: this run's claim could not be kept in .* \(FileNotFoundError\)") as stop:
        dc.acquire({"dynamodb": table, "ecs": Ecs()}, tmp_path / "no-such-folder" / "claim.json", now=lambda: 1796436000.0, new_id=lambda: ID)
    assert stop.value.code == 1 and table.calls == [] and table.claim() is None
