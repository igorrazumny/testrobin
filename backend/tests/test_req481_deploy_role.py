"""REQ-481 clause 3: the deploy gives the app its own role and its evidence bucket's name (plan revision 5, step 1).

deploy/aws/deploy-fargate.sh runs as itself against REQ-597's stand-in aws (no build), which records every call and
the registered task definition. The role and the bucket are read before anything changes.
"""
import json

import pytest

from backend.tests.test_req597_deploy_keys import BASE, DEPLOY, calls, fake, run  # noqa: F401  (fake is a fixture)

ROLE = "arn:aws:iam::123456789012:role/testrobin-task-role"
BUCKET = "testrobin-evidence-123456789012"
CHANGES = {"ecs register-task-definition", "ecs update-service", "ecs create-service", "ecs create-cluster",
           "logs create-log-group", "ecr get-login-password", "claim acquire", "claim record", "claim send"}


def deploy(fake, **env):
    return run(fake, DEPLOY, ssm=BASE, **env)


def taskdef(fake):
    return json.loads((fake / "taskdef.json").read_text())


def env_of(fake):
    return {e["name"]: e["value"] for e in taskdef(fake)["containerDefinitions"][0]["environment"]}


def changed(fake):
    return {" ".join(c[:2]) for c in calls(fake)} & CHANGES


def test_with_the_role_and_its_bucket_the_task_gets_both(fake):
    r = deploy(fake, FAKE_TASK_ROLE="yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"evidence: on (role testrobin-task-role, bucket {BUCKET})" in r.stdout
    assert taskdef(fake)["taskRoleArn"] == ROLE and env_of(fake)["EVIDENCE_BUCKET"] == BUCKET
    assert taskdef(fake)["executionRoleArn"].endswith(":role/testrobin-exec-role")   # the starting role is unchanged


def test_without_the_role_there_is_no_deploy_and_nothing_is_changed(fake):   # from the hooks on: no task without evidence
    r = deploy(fake, FAKE_TASK_ROLE="absent")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "there is no role testrobin-task-role" in r.stderr and "make setup-evidence" in r.stderr
    assert "nothing was changed" in r.stderr and "evidence: off" not in r.stdout + r.stderr
    assert changed(fake) == set() and not (fake / "taskdef.json").exists()


def test_every_task_gets_the_role_the_bucket_and_time_to_save_before_it_is_killed(fake):
    r = deploy(fake)                                  # nothing said about the role: it is there, as in the account
    assert r.returncode == 0, r.stdout + r.stderr
    container = taskdef(fake)["containerDefinitions"][0]
    assert taskdef(fake)["taskRoleArn"] == ROLE and env_of(fake)["EVIDENCE_BUCKET"] == BUCKET
    # 10 s for open connections, the runs' way out (up to 30 s for a narrative), 20 s for the worker; at most 120
    from backend import evidence_persist, serve
    from backend.evidence import _NARRATIVE_ATTACH_TIMEOUT_S
    needed = serve.GRACEFUL + _NARRATIVE_ATTACH_TIMEOUT_S + evidence_persist.DRAIN_SECONDS
    assert needed < container["stopTimeout"] <= 120 and isinstance(container["stopTimeout"], int)


@pytest.mark.parametrize("fault, said", [
    ({"FAKE_TASK_ROLE": "denied"}, "could not tell whether the role testrobin-task-role exists (aws: [ERROR]: An error occurred (AccessDenied)"),
    ({"FAKE_TASK_ROLE": "yes", "FAKE_NO_BUCKET": "1"}, f"exists but its bucket {BUCKET} cannot be read (aws: [ERROR]: An error occurred (404)"),
    ({"FAKE_TASK_ROLE": "arn:aws:iam::999999999999:role/testrobin-task-role"}, "not this account's role"),
    ({"FAKE_TASK_ROLE": "None"}, "not this account's role"),
    ({"FAKE_TASK_ROLE": "silent"}, "could not tell whether the role testrobin-task-role exists ()"),
])
def test_anything_else_stops_the_deploy_before_it_changes_anything(fake, fault, said):
    r = deploy(fake, **fault)
    assert r.returncode == 1 and said in r.stderr and "nothing was changed" in r.stderr, r.stdout + r.stderr
    assert changed(fake) == set() and not (fake / "taskdef.json").exists()


def test_the_role_and_the_bucket_are_read_before_the_first_change(fake):
    assert deploy(fake, FAKE_TASK_ROLE="yes").returncode == 0
    order = [" ".join(c[:2]) for c in calls(fake)]
    first_change = min(order.index(c) for c in changed(fake))
    role_read = next(i for i, c in enumerate(calls(fake)) if c[:2] == ["iam", "get-role"] and "testrobin-task-role" in c)
    assert role_read < order.index("s3api head-bucket") < first_change


def test_a_denial_whose_message_carries_the_words_no_such_entity_is_not_absence(fake):
    r = deploy(fake, FAKE_TASK_ROLE="denied")
    assert r.returncode == 1 and "evidence: off" not in r.stdout
    assert "user/NoSuchEntity" in r.stderr and "could not tell whether the role" in r.stderr
    assert changed(fake) == set()
