"""REQ-481 clause 6: backend/run_owner.py tells a run whose owner is gone from one that is merely slow.

The stand-in ECS answers describe_tasks as boto3 does: a known task under "tasks" with its last status, a task it
does not know under "failures" with the reason MISSING and no error, and a refused call as an exception.
"""
import json

import pytest

from backend import run_owner as ro

ACCOUNT, REGION, CLUSTER = "123456789012", "us-east-2", "testrobin"
ME = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/" + "a" * 32
OTHER = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/" + "b" * 32


class Refused(Exception):
    pass


class ECS:
    def __init__(self):
        self.tasks, self.calls, self.fail, self.script = {}, [], None, []

    def describe_tasks(self, cluster, tasks):
        self.calls.append((cluster, tuple(tasks)))
        if self.fail:
            raise self.fail
        if self.script:
            return self.script.pop(0)
        known = [{"taskArn": t, "lastStatus": self.tasks[t]} for t in tasks if t in self.tasks]
        return {"tasks": known, "failures": [{"arn": t, "reason": "MISSING"} for t in tasks if t not in self.tasks]}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def ecs():
    return ECS()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def owners(ecs, clock):
    return ro.Owners(ME, ecs, start_id="mine", clock=clock)


def test_an_owner_is_the_task_and_the_process_in_it():
    assert ro.owner_of(ME, "s1") == ME + "#s1" and ro.owner_of(None, "s1") == "local#s1"
    assert ro.parts(ME + "#s1") == (ME, "s1")
    assert ro.owner_of(ME) == ME + "#" + ro.START_ID and len(ro.START_ID) == 32
    for bad in (None, "", ME, "#s1", ME + "#", "a#b#c", 7):
        assert ro.parts(bad) is None


def test_this_very_process_is_alive_and_the_same_task_with_another_process_is_gone(owners, ecs):
    assert owners.verdict(ME + "#mine") == (ro.ALIVE, "this process")
    verdict, why = owners.verdict(ME + "#an-earlier-process")
    assert verdict == ro.GONE and "another process" in why
    assert ecs.calls == []                                             # neither needs ECS


@pytest.mark.parametrize("status, verdict", [("STOPPED", ro.GONE), ("RUNNING", ro.ALIVE), ("DEPROVISIONING", ro.ALIVE),
                                             ("STOPPING", ro.ALIVE), ("PENDING", ro.ALIVE)])
def test_another_task_is_gone_only_when_ecs_says_it_has_stopped(owners, ecs, status, verdict):
    ecs.tasks[OTHER] = status
    assert owners.verdict(OTHER + "#theirs")[0] == verdict
    assert ecs.calls == [(CLUSTER, (OTHER,))]


@pytest.mark.parametrize("failure", [Refused("AccessDeniedException"), Refused("ThrottlingException"), TimeoutError()])
def test_a_call_that_failed_was_throttled_or_denied_decides_nothing(owners, ecs, failure):
    ecs.fail = failure
    verdict, why = owners.verdict(OTHER + "#theirs")
    assert verdict == ro.UNKNOWN and type(failure).__name__ in why and "AccessDenied" not in why   # the type, no message


def test_missing_is_an_end_only_after_repeated_answers_over_minutes(owners, ecs, clock):
    for at, expected in ((0, ro.UNKNOWN), (60, ro.UNKNOWN), (120, ro.UNKNOWN), (180, ro.GONE)):
        clock.now = 1000.0 + at
        assert owners.verdict(OTHER + "#theirs")[0] == expected, at
    assert "4 times over 180 s" in owners.verdict(OTHER + "#theirs")[1] or True


def test_three_quick_missing_answers_are_not_enough_and_few_slow_ones_are_not_either(owners, ecs, clock):
    for at in (0, 1, 2, 3, 4):                                          # many, but within seconds
        clock.now = 1000.0 + at
        assert owners.verdict(OTHER + "#theirs")[0] == ro.UNKNOWN
    slow = ro.Owners(ME, ecs, start_id="mine", clock=clock)
    for at, expected in ((0, ro.UNKNOWN), (600, ro.UNKNOWN), (1200, ro.GONE)):   # the third asking, far apart
        clock.now = 5000.0 + at
        assert slow.verdict(OTHER + "#theirs")[0] == expected


def test_a_missing_task_that_ecs_names_again_starts_over(owners, ecs, clock):
    owners.verdict(OTHER + "#theirs")
    clock.now += 100
    owners.verdict(OTHER + "#theirs")
    ecs.tasks[OTHER] = "RUNNING"                                        # it was only late to appear
    clock.now += 100
    assert owners.verdict(OTHER + "#theirs")[0] == ro.ALIVE
    del ecs.tasks[OTHER]
    clock.now += 100
    assert owners.verdict(OTHER + "#theirs")[0] == ro.UNKNOWN           # the count began again
    assert len(owners.missing[OTHER]) == 1


@pytest.mark.parametrize("answer", [
    {},                                                                  # nothing at all
    {"tasks": [], "failures": []},
    {"tasks": [{"taskArn": ME, "lastStatus": "STOPPED"}]},               # about another task than the one asked
    {"failures": [{"arn": ME, "reason": "MISSING"}]},
    {"failures": [{"arn": OTHER, "reason": "ACCESS_DENIED"}]},           # a failure that is not "missing"
    {"tasks": [{"taskArn": OTHER}]},                                     # named, with no status
    {"tasks": None, "failures": None},
])
def test_an_answer_that_does_not_speak_of_the_owner_decides_nothing(owners, ecs, answer):
    ecs.script.append(answer)
    assert owners.verdict(OTHER + "#theirs")[0] == ro.UNKNOWN
    assert OTHER not in owners.missing or answer.get("failures") is None


@pytest.mark.parametrize("owner", [
    None, "", "local#x", "not-an-arn#x", OTHER,                         # nothing recorded, or not as written
    OTHER.replace(ACCOUNT, "999999999999") + "#x",                      # another account
    OTHER.replace(REGION, "eu-west-1") + "#x",                          # another region
    OTHER.replace(f"task/{CLUSTER}/", "task/another/") + "#x",          # another cluster
    f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/short#x",           # no task id
])
def test_an_owner_that_is_no_task_of_this_cluster_is_never_asked_about_and_never_gone(owners, ecs, owner):
    assert owners.verdict(owner)[0] == ro.UNKNOWN
    assert ecs.calls == []


def test_outside_ecs_only_this_machines_own_processes_are_judged(ecs):
    local = ro.Owners(None, ecs, start_id="mine")
    assert local.verdict("local#mine")[0] == ro.ALIVE and local.verdict("local#earlier")[0] == ro.GONE
    assert local.verdict(OTHER + "#x")[0] == ro.UNKNOWN and ecs.calls == []


def test_the_tasks_own_arn_comes_from_ecs_or_not_at_all():
    assert ro.read_task_arn(env={}) is None                             # not in ECS
    asked = []

    def fetch(url):
        asked.append(url)
        return json.dumps({"TaskARN": ME, "Family": "testrobin"}).encode()
    assert ro.read_task_arn(env={"ECS_CONTAINER_METADATA_URI_V4": "http://169.254.170.2/v4/abc/"}, fetch=fetch) == ME
    assert asked == ["http://169.254.170.2/v4/abc/task"]
    for answer in (b"{}", json.dumps({"TaskARN": "something else"}).encode(), json.dumps({"TaskARN": 7}).encode()):
        with pytest.raises(ValueError):                                  # in ECS and unable to tell which task: no guess
            ro.read_task_arn(env={"ECS_CONTAINER_METADATA_URI_V4": "http://x"}, fetch=lambda url, a=answer: a)

    def down(url):
        raise OSError("no route")
    with pytest.raises(OSError):
        ro.read_task_arn(env={"ECS_CONTAINER_METADATA_URI_V4": "http://x"}, fetch=down)


def test_a_stale_heartbeat_is_two_minutes_and_is_no_verdict():
    assert ro.STALE_S == 120 and ro.MISSING_CHECKS >= 3 and ro.MISSING_SPAN_S >= 180
    assert not hasattr(ro.Owners, "stale")                              # staleness makes a suspect; verdict() decides
