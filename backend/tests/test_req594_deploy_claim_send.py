"""REQ-594 step 6 part 4 (b), b2.4, part 2 of the claim's suite (deploy/aws/deploy_claim.py; the adapter's contract, section
9, v .17 to .19): the sent mark of this attempt confirmed before the ONE UpdateService, the request's terminal answer in the claim, the
settled-target proof within its budget and the release, and the interleavings: a release before and after a delayed or
unanswered sent mark (the run never calls ECS when the release won), a concurrent outcome write and release, a foreign
claim never removed; a replay of the send with the same STATE; the budget checked where each read is begun.
The stand-ins are part 1's."""
import contextlib
import copy
import io
import json
import types

import pytest
from botocore.stub import Stubber

from backend.tests.test_req594_deploy_claim import (  # noqa: F401
    ANOTHER, ATTEMPT, DEFN, DIGEST, IMAGE, KEY, OTHER, RUNNING, SERVICE, TARGET, TASK, Ecs, Gate, Table, Unanswered, claim, client, dc, held, refused,
    text, with_claim)

NETS, GROUP = "subnet-0a1b2c,subnet-0d4e5f", "sg-0123abcd"


def send(table, tmp, ecs=None, phase="recorded", gate=None, attempt=ATTEMPT, path=None):
    clock = [0.0]
    return dc.send({"dynamodb": table, "ecs": ecs or Ecs()}, path or held(claim(phase), tmp=tmp), NETS, GROUP, clock=lambda: clock[0],
                   sleep=lambda s: clock.__setitem__(0, clock[0] + s), gate=gate or Gate(), new_attempt=lambda: attempt)


class Mixed(Ecs):
    """The reads of part 1's ECS, and UpdateService through a real client under Stubber."""

    def __init__(self, real):
        super().__init__()
        self.real = real

    def update_service(self, **asked):
        self.updates.append(asked)
        return self.real.update_service(**asked)


def settle(table, claim_, ecs=None, gate=None, seconds=None):
    clock = [0.0]

    def sleep(s):
        clock[0] += s
    return dc.settle({"dynamodb": table, "ecs": ecs or Ecs()}, claim_, clock=lambda: clock[0], sleep=sleep, gate=gate or Gate())


UPDATE = {"cluster": "testrobin", "service": "testrobin", "taskDefinition": DEFN,
          "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-0a1b2c", "subnet-0d4e5f"], "securityGroups": ["sg-0123abcd"], "assignPublicIp": "ENABLED"}},
          "capacityProviderStrategy": [{"capacityProvider": "FARGATE", "weight": 1}], "forceNewDeployment": True}


# --- the sent mark, the one request, its answer ----------------------------------------------------------------------

def test_the_sent_mark_is_written_on_the_exact_recorded_text_before_the_one_update_and_the_answer_and_the_release_follow(tmp_path):
    ddb, ecs = client("dynamodb"), client("ecs")
    stub, ecs_stub = Stubber(ddb), Stubber(ecs)
    names = {"#c": "deploy_claim"}
    stub.add_response("update_item", {}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "SET #c = :c",
                                          "ConditionExpression": "#c = :held", "ExpressionAttributeNames": names, "ReturnValues": "NONE",
                                          "ExpressionAttributeValues": {":c": {"S": text(claim("sent"))}, ":held": {"S": text(claim("recorded"))}}})
    ecs_stub.add_response("update_service", {"service": {"serviceName": "testrobin"}}, UPDATE)
    stub.add_response("update_item", {}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "SET #c = :c",
                                          "ConditionExpression": "#c = :held", "ExpressionAttributeNames": names, "ReturnValues": "NONE",
                                          "ExpressionAttributeValues": {":c": {"S": text(claim("sent", {"said": "accepted"}))}, ":held": {"S": text(claim("sent"))}}})
    stub.add_response("get_item", {"Item": with_claim(claim("sent", {"said": "accepted"}))}, KEY)
    stub.add_response("update_item", {}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "REMOVE #c",
                                          "ConditionExpression": "#c = :held", "ExpressionAttributeNames": names, "ReturnValues": "NONE",
                                          "ExpressionAttributeValues": {":held": {"S": text(claim("sent", {"said": "accepted"}))}}})
    stub.activate()
    ecs_stub.activate()
    assert dc.send({"dynamodb": ddb, "ecs": Mixed(ecs)}, held(claim("recorded"), tmp=tmp_path), NETS, GROUP, gate=Gate(), new_attempt=lambda: ATTEMPT) == 0
    stub.assert_no_pending_responses()
    ecs_stub.assert_no_pending_responses()
    assert dc.held(tmp_path / "claim.json")[0] == claim("recorded")      # from the sent mark on nothing depends on the file


def test_the_release_after_the_proof_is_conditional_on_the_exact_text_it_read(tmp_path):
    ddb = client("dynamodb")
    stub = Stubber(ddb)
    stub.add_response("get_item", {"Item": with_claim(claim("sent", {"said": "accepted"}))}, KEY)
    stub.add_response("update_item", {}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "REMOVE #c",
                                          "ConditionExpression": "#c = :held", "ExpressionAttributeNames": {"#c": "deploy_claim"}, "ReturnValues": "NONE",
                                          "ExpressionAttributeValues": {":held": {"S": text(claim("sent", {"said": "accepted"}))}}})
    stub.activate()
    assert settle(ddb, claim("sent", {"said": "accepted"})) == 0
    stub.assert_no_pending_responses()


def test_an_accepted_deployment_settles_and_releases_its_claim(tmp_path):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    assert send(table, tmp_path, ecs) == 0 and ecs.updates == [UPDATE] and table.claim() is None


@pytest.mark.parametrize("code", ["AccessDeniedException", "ClusterNotFoundException", "ServiceNotFoundException", "ServiceNotActiveException",
                                  "InvalidParameterException"])
def test_ecss_own_refusal_is_written_into_the_claim_which_is_released_by_that_text(tmp_path, code):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs(update=refused(code, "UpdateService"))
    with pytest.raises(dc.Stop, match=f"REFUSED by ECS \\({code}\\)") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and len(ecs.updates) == 1 and table.claim() is None
    assert table.calls[-1]["ExpressionAttributeValues"] == {":held": {"S": text(claim("sent", {"said": "refused", "code": code}))}}


@pytest.mark.parametrize("failure", [Unanswered(), refused("ThrottlingException", "UpdateService"), refused("ServerException", "UpdateService"),
                                     refused("ClientException", "UpdateService")])
def test_an_answer_that_proves_nothing_is_no_outcome_and_the_proof_decides_without_a_second_request(tmp_path, failure, capsys):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs(update=failure)
    assert send(table, tmp_path, ecs) == 0 and len(ecs.updates) == 1 and table.claim() is None
    assert "its answer is NOT KNOWN" in capsys.readouterr().out and table.calls[-1]["UpdateExpression"] == "REMOVE #c"
    assert [c["UpdateExpression"] for c in table.calls] == ["SET #c = :c", "REMOVE #c"]       # no outcome written for an answer that proves nothing


def test_a_refusal_whose_record_is_not_answered_and_not_there_leaves_the_claim_sent_and_pending(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=[None, "dropped"]), Ecs(update=refused("AccessDeniedException", "UpdateService"))
    with pytest.raises(dc.Stop, match="does not read as recorded") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 2 and table.claim() == claim("sent") and len(ecs.updates) == 1


def test_a_refusal_whose_record_arrives_late_is_released_by_settle(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=[None, "held"]), Ecs(update=refused("AccessDeniedException", "UpdateService"))
    with pytest.raises(dc.Stop) as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 2 and table.land() == [True]
    with pytest.raises(dc.Stop, match="refused by ECS") as stop:
        dc.recover({"dynamodb": table, "ecs": ecs}, gate=Gate())
    assert stop.value.code == 1 and table.claim() is None and len(ecs.updates) == 1


@pytest.mark.parametrize("nets, group", [("subnet-a,", GROUP), ("subnet-x", GROUP), (NETS, "sg-task"), (NETS, "sg-1 sg-2")])
def test_subnets_and_a_group_not_of_their_form_send_nothing_and_the_claim_is_cancelled(tmp_path, nets, group, capsys):
    """A stop of the send before its mark is a stop before the request: the run's own cancel (v .19)."""
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    with pytest.raises(dc.Stop, match="this run's claim is cancelled") as stop:
        dc.send({"dynamodb": table, "ecs": ecs}, held(claim("recorded"), tmp=tmp_path), nets, group)
    assert stop.value.code == 1 and table.claim() is None and ecs.updates == [] and [c["UpdateExpression"] for c in table.calls] == ["REMOVE #c"]
    assert "not of their form" in capsys.readouterr().out


def test_a_stop_before_the_mark_whose_cancel_is_not_resolved_is_pending(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), reads=["fails"]), Ecs()
    with pytest.raises(dc.Stop, match="PENDING, nothing was sent: this run's claim is not known to be released") as stop:
        dc.send({"dynamodb": table, "ecs": ecs}, held(claim("recorded"), tmp=tmp_path), NETS, "sg-task")
    assert stop.value.code == 2 and table.claim() == claim("recorded") and ecs.updates == []


def test_a_send_whose_state_does_not_read_is_pending_and_changes_nothing(tmp_path):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    (tmp_path / "claim.json").write_text("{")
    with pytest.raises(dc.Stop, match="PENDING, this run's claim does not read") as stop:
        dc.send({"dynamodb": table, "ecs": ecs}, tmp_path / "claim.json", NETS, GROUP)
    assert stop.value.code == 2 and table.calls == [] and ecs.updates == []


# --- interleavings of the sent mark and a release ---------------------------------------------------------------------

def test_a_sent_mark_not_applied_and_not_answered_is_fenced_by_the_runs_release_and_ecs_is_never_called(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["dropped"]), Ecs()
    with pytest.raises(dc.Stop, match="the mark can never apply") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and table.claim() is None


def test_a_delayed_sent_mark_after_the_runs_fence_cannot_apply_and_ecs_is_never_called(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["held"]), Ecs()
    with pytest.raises(dc.Stop, match="the mark can never apply") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and table.land() == [False] and table.claim() is None and ecs.updates == []


def test_a_delayed_sent_mark_that_lands_before_the_fence_is_confirmed_and_sends_once(tmp_path, capsys):
    table, ecs = Table(with_claim(claim("recorded")), faults=["held"]), Ecs()
    real = table.update_item

    def fence_after_landing(**asked):
        if asked["UpdateExpression"] == "REMOVE #c":
            table.land()                               # the delayed mark arrives first: the fence loses its condition
        return real(**asked)
    table.update_item = fence_after_landing
    assert send(table, tmp_path, ecs) == 0 and len(ecs.updates) == 1 and table.claim() is None
    assert "landed before its fence" in capsys.readouterr().out


def test_settles_cancel_before_the_runs_read_back_of_a_delayed_sent_mark_wins_and_the_run_never_calls_ecs(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["held"]), Ecs()
    table.before_read = lambda: dc.recover({"dynamodb": table, "ecs": ecs}, gate=Gate())      # --settle cancels the recorded claim first
    with pytest.raises(dc.Stop, match="is no longer on the item") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and table.land() == [False] and table.claim() is None


def test_settle_after_the_sent_mark_landed_finds_it_sent_and_does_not_release_it_without_the_proof(tmp_path):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs(services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}])
    with pytest.raises(dc.Stop, match="not settled within 15 minutes") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 2 and table.claim() == claim("sent", {"said": "accepted"}) and len(ecs.updates) == 1
    with pytest.raises(dc.Stop, match="not settled within 15 minutes") as stop:
        dc.recover({"dynamodb": table, "ecs": ecs}, clock=iter(range(0, 10 ** 6, 20)).__next__, sleep=lambda s: None, gate=Gate())
    assert stop.value.code == 2 and table.claim() == claim("sent", {"said": "accepted"}) and len(ecs.updates) == 1


def test_a_sent_mark_whose_answer_is_lost_is_confirmed_by_its_read_back(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["lost"]), Ecs()
    assert send(table, tmp_path, ecs) == 0 and len(ecs.updates) == 1


def test_a_sent_mark_that_loses_its_condition_sends_nothing(tmp_path):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    table.before = lambda: setattr(table, "item", {"pk": {"S": "app"}})
    with pytest.raises(dc.Stop, match="is no longer on the item") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == []


def test_a_sent_mark_and_its_fence_both_unanswered_and_neither_there_is_pending(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["dropped", "dropped"]), Ecs()
    with pytest.raises(dc.Stop, match="PENDING, nothing was sent") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 2 and ecs.updates == [] and table.claim() == claim("recorded")


# --- a concurrent outcome write and release ------------------------------------------------------------------------------

def test_an_outcome_write_held_until_after_the_release_cannot_apply(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=[None, "held"]), Ecs()
    assert send(table, tmp_path, ecs) == 0 and table.claim() is None      # released by the sent text it read
    assert table.land() == [False] and table.claim() is None


def test_an_outcome_write_landing_before_the_releases_read_is_released_by_its_own_text(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=[None, "held"]), Ecs()
    table.before_read = table.land                    # the outcome arrives before the release reads the claim
    assert send(table, tmp_path, ecs) == 0 and table.claim() is None
    assert table.calls[-1]["ExpressionAttributeValues"] == {":held": {"S": text(claim("sent", {"said": "accepted"}))}}


def test_an_outcome_write_landing_between_the_releases_read_and_its_write_is_never_removed(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=[None, "held"]), Ecs()
    real = table.update_item

    def outcome_first(**asked):
        if asked["UpdateExpression"] == "REMOVE #c":
            table.land()                               # it arrives just before the release is judged
        return real(**asked)
    table.update_item = outcome_first
    with pytest.raises(dc.Stop, match="still reads") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 2 and table.claim() == claim("sent", {"said": "accepted"})


@pytest.mark.parametrize("now, code", [({"pk": {"S": "app"}}, 0), (with_claim(claim(id_=OTHER)), 0),
                                       (with_claim(claim("sent", {"said": "refused", "code": "AccessDeniedException"})), 2),
                                       (with_claim(claim("sent", target=dict(TARGET, definition=DEFN.replace(":99", ":98")))), 2)])
def test_after_the_proof_only_this_claim_in_a_releasable_form_is_removed(now, code):
    table = Table(now)
    if code:
        with pytest.raises(dc.Stop) as stop:
            settle(table, claim("sent"))
        assert stop.value.code == code
    else:
        assert settle(table, claim("sent")) == 0
    assert table.calls == [] and table.item == now                     # a foreign claim is never removed


def test_a_release_unanswered_and_still_there_is_pending():
    table = Table(with_claim(claim("sent")), faults=["dropped"])
    with pytest.raises(dc.Stop, match="still reads") as stop:
        settle(table, claim("sent"))
    assert stop.value.code == 2 and table.claim() == claim("sent")


# --- the settled-target proof ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("ecs, gate, said", [
    (Ecs(services=[refused("ServerException", "DescribeServices")]), None, "service could not be read (ServerException)"),
    (Ecs(services=[{"services": [SERVICE], "failures": [{"arn": "x"}]}]), None, "one ACTIVE service"),
    (Ecs(services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}]), None, "running 2"),
    (Ecs(services=[{"services": [dict(SERVICE, pendingCount=1)], "failures": []}]), None, "pending 1"),
    (Ecs(services=[{"services": [dict(SERVICE, desiredCount=0, runningCount=0)], "failures": []}]), None, "desired 0"),
    (Ecs(services=[{"services": [dict(SERVICE, taskDefinition=DEFN + "0")], "failures": []}]), None, "PRIMARY deployment is not the target"),
    (Ecs(services=[{"services": [dict(SERVICE, deployments=[{"status": "PRIMARY", "taskDefinition": DEFN, "rolloutState": "IN_PROGRESS"}])], "failures": []}]),
     None, "IN_PROGRESS, not COMPLETED"),
    (Ecs(services=[{"services": [dict(SERVICE, deployments=[])], "failures": []}]), None, "PRIMARY deployment is not the target"),
    (Ecs(listed=[{"taskArns": [TASK, TASK + "x"]}]), None, "lists 2 task"), (Ecs(listed=[{"taskArns": [], "nextToken": "more"}]), None, "could not be listed"),
    (Ecs(tasks=[{"tasks": [RUNNING], "failures": [{"arn": TASK}]}]), None, "did not read as the one listed"),
    (Ecs(tasks=[{"tasks": [dict(RUNNING, lastStatus="PENDING")], "failures": []}]), None, "PENDING of"),
    (Ecs(tasks=[{"tasks": [dict(RUNNING, taskDefinitionArn=DEFN + "0")], "failures": []}]), None, "not RUNNING of the target"),
    (Ecs(tasks=[{"tasks": [dict(RUNNING, capacityProviderName="FARGATE_SPOT")], "failures": []}]), None, "runs on FARGATE_SPOT, not FARGATE"),
    (Ecs(tasks=[{"tasks": [dict(RUNNING, containers=[{"imageDigest": "sha256:" + "f" * 64}])], "failures": []}]), None, "image digest"),
    (Ecs(tasks=[{"tasks": [dict(RUNNING, containers=[{"imageDigest": DIGEST}] * 2)], "failures": []}]), None, "one container"),
    (Ecs(), Gate("the app's gate: it is not the service's one task that answers"), "not the service's one task"),
])
def test_each_part_of_the_proof_holds_the_release_back(ecs, gate, said, capsys):
    table = Table(with_claim(claim("sent")))
    with pytest.raises(dc.Stop) as stop:
        settle(table, claim("sent"), ecs, gate)
    assert stop.value.code == 2 and table.claim() == claim("sent") and table.calls == []
    assert said in capsys.readouterr().out or said in stop.value.words


def test_the_proof_waits_within_its_budget_and_says_each_new_reason_once(capsys):
    ecs = Ecs(services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}] * 3 + [{"services": [SERVICE], "failures": []}],
              tasks=[{"tasks": [dict(RUNNING, capacityProviderName="FARGATE_SPOT")], "failures": []}, {"tasks": [RUNNING], "failures": []}])
    gate = Gate("the app's gate: its admission is not closed", None)
    table = Table(with_claim(claim("sent")))
    assert settle(table, claim("sent"), ecs, gate) == 0 and table.claim() is None
    out = capsys.readouterr().out
    assert out.count("running 2") == 1 and "FARGATE_SPOT" in out and "admission is not closed" in out and gate.asked == [TASK, TASK]


def test_no_read_is_begun_past_the_budget_and_nothing_is_rolled_back_or_sent_again():
    reads, slept, clock, ecs = [], [], [0.0], Ecs(services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}])
    real = ecs.describe_services
    ecs.describe_services = lambda **asked: reads.append(clock[0]) or real(**asked)
    table = Table(with_claim(claim("sent")))

    def sleep(s):
        slept.append(s)
        clock[0] += s
    with pytest.raises(dc.Stop, match="not settled within 15 minutes") as stop:
        dc.settle({"dynamodb": table, "ecs": ecs}, claim("sent"), clock=lambda: clock[0], sleep=sleep, gate=Gate())
    assert stop.value.code == 2 and len(reads) == 60 and reads[-1] == 885.0 and len(slept) == 59      # 15 minutes at 15 s; no wait past them
    assert ecs.updates == [] and table.calls == []


def test_the_proof_does_not_apply_to_a_refused_or_unsent_claim():
    for c in (claim("recorded"), claim("sent", {"said": "refused", "code": "AccessDeniedException"})):
        with pytest.raises(dc.Stop, match="does not apply") as stop:
            settle(Table(with_claim(c)), c)
        assert stop.value.code == 1


# --- a replay of the send with the same STATE (the adapter's contract, section 9, v .19) ----------------------

def pending_first(table, tmp, ecs):
    """The first invocation (attempt ATTEMPT): its ONE request's answer proves nothing (ServerException) and the service
    never settles: PENDING, the claim sent by ATTEMPT with no outcome, while STATE still says recorded."""
    with pytest.raises(dc.Stop, match="not settled within 15 minutes") as stop:
        send(table, tmp, ecs)
    assert stop.value.code == 2 and len(ecs.updates) == 1 and table.claim() == claim("sent")
    assert dc.held(tmp / "claim.json")[0] == claim("recorded")
    return tmp / "claim.json"


@pytest.mark.parametrize("fault", [None, "lost", "dropped"])
def test_a_second_send_with_the_same_state_never_sends_a_second_request_and_settle_settles_the_first(tmp_path, fault):
    """The second invocation's mark (attempt ANOTHER) loses its condition, or its answer is lost: the first attempt's sent
    text confirms nothing; then --settle settles the first request by reading only."""
    ecs = Ecs(update=refused("ServerException", "UpdateService"), services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}])
    table = Table(with_claim(claim("recorded")))
    path = pending_first(table, tmp_path, ecs)
    table.faults.append(fault)
    with pytest.raises(dc.Stop, match="nothing was sent by this attempt: the claim reads sent by another attempt") as stop:
        send(table, tmp_path, ecs, attempt=ANOTHER, path=path)
    assert stop.value.code == 1 and len(ecs.updates) == 1 and table.claim() == claim("sent")
    ecs.services = [{"services": [SERVICE], "failures": []}]
    assert dc.recover({"dynamodb": table, "ecs": ecs}, gate=Gate()) == 0 and len(ecs.updates) == 1 and table.claim() is None


def test_a_mark_that_lost_its_condition_writes_nothing_more_whatever_it_reads(tmp_path):
    """A failed condition is final: no read-back confirms it and no fence follows it, even when the item reads as recorded
    again by the time it is read."""
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    recorded = table.item
    table.before = lambda: setattr(table, "item", with_claim(claim("sent", attempt=ANOTHER)))
    table.before_read = lambda: setattr(table, "item", recorded)
    with pytest.raises(dc.Stop, match="REFUSED, nothing was sent: the sent mark lost its condition") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and [c["UpdateExpression"] for c in table.calls] == ["SET #c = :c"]


def test_a_mark_that_lost_its_condition_to_another_attempts_mark_is_never_confirmed(tmp_path):
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    table.before = lambda: setattr(table, "item", with_claim(claim("sent", attempt=ANOTHER)))      # another attempt's mark lands first
    with pytest.raises(dc.Stop, match="sent by another attempt") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and table.claim() == claim("sent", attempt=ANOTHER)


def test_an_unanswered_mark_is_confirmed_only_by_this_attempts_own_text(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["held"]), Ecs()
    table.before_read = lambda: setattr(table, "item", with_claim(claim("sent", attempt=ANOTHER)))
    with pytest.raises(dc.Stop, match="sent by another attempt") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and table.land() == [False] and table.claim() == claim("sent", attempt=ANOTHER)


def test_after_a_fence_that_did_not_settle_another_attempts_mark_confirms_nothing(tmp_path):
    table, ecs = Table(with_claim(claim("recorded")), faults=["dropped", None]), Ecs()
    real = table.update_item

    def another_first(**asked):
        if asked["UpdateExpression"] == "REMOVE #c":
            table.item = with_claim(claim("sent", attempt=ANOTHER))     # another attempt's mark lands before the fence is judged
        return real(**asked)
    table.update_item = another_first
    with pytest.raises(dc.Stop, match="sent by another attempt") as stop:
        send(table, tmp_path, ecs)
    assert stop.value.code == 1 and ecs.updates == [] and table.claim() == claim("sent", attempt=ANOTHER)


def test_after_the_proof_another_attempts_sent_claim_is_never_released():
    table = Table(with_claim(claim("sent", attempt=ANOTHER)))
    with pytest.raises(dc.Stop, match="which this proof does not release") as stop:
        settle(table, claim("sent"))
    assert stop.value.code == 2 and table.calls == [] and table.claim() == claim("sent", attempt=ANOTHER)


# --- the budget is checked where each read is begun -------------------------------------------------------------

class Timed(Ecs):
    """ECS whose reads record the time each is begun; the read named `slow` takes the clock past the budget."""

    def __init__(self, clock, slow=None, **answers):
        super().__init__(**answers)
        self.clock, self.slow, self.begun = clock, slow, []

    def timed(self, name, real, asked):
        self.begun.append((name, self.clock[0]))
        if name == self.slow:
            self.clock[0] = 901.0
        return real(**asked)

    def describe_services(self, **asked):
        return self.timed("service", super().describe_services, asked)

    def list_tasks(self, **asked):
        return self.timed("list", super().list_tasks, asked)

    def describe_tasks(self, **asked):
        return self.timed("task", super().describe_tasks, asked)


class TimedGate(Gate):
    def __init__(self, clock, begun, *answers):
        super().__init__(*answers)
        self.clock, self.begun = clock, begun

    def why(self, task):
        self.begun.append(("gate", self.clock[0]))
        return super().why(task)


def timed_settle(ecs, gate, clock, sleep=lambda s: None, table=None):
    table = table or Table(with_claim(claim("sent")))
    return table, lambda: dc.settle({"dynamodb": table, "ecs": ecs}, claim("sent"), clock=lambda: clock[0], sleep=sleep, gate=gate)


def test_a_wake_past_the_budget_begins_no_read_and_releases_nothing():
    clock = [0.0]
    ecs = Timed(clock, services=[{"services": [dict(SERVICE, runningCount=2)], "failures": []}, {"services": [SERVICE], "failures": []}])
    table, run = timed_settle(ecs, Gate(), clock, sleep=lambda s: clock.__setitem__(0, 901.0))
    with pytest.raises(dc.Stop, match="the service's read was not begun: the budget had ended; before it: the service shows") as stop:
        run()
    assert stop.value.code == 2 and ecs.begun == [("service", 0.0)] and table.claim() == claim("sent") and table.calls == []


@pytest.mark.parametrize("slow, begun", [("service", ["service"]), ("list", ["service", "list"]), ("task", ["service", "list", "task"])])
def test_a_read_that_overruns_the_budget_admits_no_later_read(slow, begun):
    clock = [0.0]
    ecs = Timed(clock, slow=slow)
    table, run = timed_settle(ecs, TimedGate(clock, ecs.begun), clock)
    with pytest.raises(dc.Stop, match="was not begun: the budget had ended") as stop:
        run()
    assert stop.value.code == 2 and [name for name, _ in ecs.begun] == begun and table.claim() == claim("sent") and table.calls == []


def test_a_last_read_begun_in_time_may_finish_after_the_budget():
    clock = [0.0]

    class LateGate(Gate):
        def why(self, task):
            clock[0] = 901.0                             # begun at 0, answered after the budget: the proof is complete
            return None
    table, run = timed_settle(Timed(clock), LateGate(), clock)
    assert run() == 0 and table.claim() is None


GATE_BODY = {"gate": {"task": TASK, "start": "s-1", "admission": "closed", "error": None, "seq": None,
                      "work": {"admission_held": False, "browser_reserved": False, "run_tasks": 0}, "busy": False}}
ZONES = {"HostedZones": [{"Name": "testrobin.ai.", "Id": "/hostedzone/Z0123ABC", "Config": {"PrivateZone": False}}], "IsTruncated": False}


class Answer:
    """urllib's answer, as the world's fetch reads it."""
    status = 200

    def __init__(self, body):
        self.body = body

    def read(self, limit):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *failed):
        return False


def reader(clock, begun, method, label, answer, slow):
    """One AWS client of the gate's reader: its one method records when it is begun; a slow one takes the clock past 900 s."""
    def call(**asked):
        begun.append((label, clock[0]))
        if slow:
            clock[0] = 901.0
        return copy.deepcopy(answer)
    return types.SimpleNamespace(**{method: call})


@pytest.mark.parametrize("slow, begun", [(None, ["account", "zones", "credential", "GET"]), ("account", ["account"]),
                                         ("zones", ["account", "zones"]), ("credential", ["account", "zones", "credential"])])
def test_the_gate_readers_own_reads_and_its_get_are_each_admitted_by_the_budget(monkeypatch, slow, begun):
    """The real Gate on activation's own reader: the account, the hosted zones, the credential and the GET are each begun
    only inside the budget; one that overruns admits no later one, and the claim stays sent."""
    clock, seen = [0.0], []

    def open_(request, timeout):
        seen.append(("GET", clock[0]))
        assert (request.full_url, request.get_method()) == ("https://app.testrobin.ai/_control/quiescence", "GET")
        return Answer(json.dumps(GATE_BODY).encode())
    given = object()                                  # the reader verifies with the operator's own TLS context (v .20)
    monkeypatch.setattr(dc.cli(), "tls", lambda: given)
    monkeypatch.setattr(dc.cli().load("owner_world"), "opener", lambda context: types.SimpleNamespace(open=open_) if context is given else None)
    table = Table(with_claim(claim("sent")))
    clients = {"dynamodb": table, "ecs": Ecs(), "ec2": None,
               "sts": reader(clock, seen, "get_caller_identity", "account", {"Account": "123456789012"}, slow == "account"),
               "route53": reader(clock, seen, "list_hosted_zones", "zones", ZONES, slow == "zones"),
               "ssm": reader(clock, seen, "get_parameter", "credential", {"Parameter": {"Value": "ab" * 16 + "\n"}}, slow == "credential")}
    if slow is None:
        assert dc.settle(clients, claim("sent"), clock=lambda: clock[0], sleep=lambda s: None) == 0 and table.claim() is None
    else:
        with pytest.raises(dc.Stop, match="was not begun: the budget had ended") as stop:
            dc.settle(clients, claim("sent"), clock=lambda: clock[0], sleep=lambda s: None)
        assert stop.value.code == 2 and table.claim() == claim("sent") and table.calls == []
    assert [label for label, _ in seen] == begun


# --- an output that fails never changes what was sent or how the call ends -------------------------------

class FailingOutput(io.StringIO):
    """stdout that fails at the line that reports ECS's answer, once or from then on."""

    def __init__(self, error, persistent):
        super().__init__()
        self.error, self.persistent, self.failed = error, persistent, False

    def write(self, value):
        if (self.persistent and self.failed) or (not self.failed and "ECS answered the deployment" in value):
            self.failed = True
            raise self.error("the output failed after the request was accepted")
        return super().write(value)


@pytest.mark.parametrize("error, persistent, code", [(OSError, False, 0), (OSError, True, 0), (ValueError, True, 0), (RuntimeError, False, 2)])
def test_an_output_failure_after_ecs_accepted_never_turns_the_sent_request_into_a_refusal(tmp_path, monkeypatch, capsys, error, persistent, code):
    """The line goes to stderr and the protocol goes on to its proof and release (0); an error that is no output failure
    takes the unexpected-error path, PENDING with the claim sent (2); never "nothing is sent", never an exception out."""
    table, ecs = Table(with_claim(claim("recorded"))), Ecs()
    monkeypatch.setattr(dc, "Gate", lambda clients, budget: Gate())
    out = FailingOutput(error, persistent)
    with contextlib.redirect_stdout(out):
        assert dc.main(["send", str(held(claim("recorded"), tmp=tmp_path)), NETS, GROUP], given={"dynamodb": table, "ecs": ecs}) == code
    words = out.getvalue() + capsys.readouterr().err
    assert out.failed and len(ecs.updates) == 1 and "nothing is sent" not in words
    if code == 0:
        assert table.claim() is None and "ECS answered the deployment's request: accepted" in words
    else:
        assert table.claim()["phase"] == "sent" and "PENDING: the send ended on an unexpected error (RuntimeError)" in words
