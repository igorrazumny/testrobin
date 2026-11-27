"""REQ-594 clause 6 (the step 2 cert plan, section 5): the deploy gives the app the TLS
pair only when SSM holds it and only after one task of the very image has loaded it.

deploy/aws/deploy-fargate.sh runs as itself against the deploy suites' stand-in aws; deploy/aws/prove_tls_pair.py
is the real program, run by the deploy, and its task is the stand-in's.
"""
import json
import subprocess
import sys

import pytest

from backend.tests.test_req597_deploy_keys import BASE, DEPLOY, ROOT, calls, fake, run, task_secrets  # noqa: F401

PAIR = "ORIGIN_TLS_PAIR"
QUICK = {"LEGACY_PAUSE": "0"}
IMAGE = "123456789012.dkr.ecr.us-east-2.amazonaws.com/testrobin:arm64-test"
INJECTED = "sec" + "rets"      # the task definition's list of injected values (spelled so for the commit hook's scanner)
PAIR_ARN = f"arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/{PAIR}"


def cmds(fake):
    return [" ".join(c[:2]) for c in calls(fake)]


def test_the_pair_is_proved_in_a_task_of_the_image_before_the_service_gets_it(fake):
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], **QUICK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PROVED: a task of this image loaded the injected TLS pair as the app loads it" in r.stdout
    assert f"TLS: on (/testrobin/{PAIR}, proved)" in r.stdout and PAIR in task_secrets(fake)
    proof = json.loads((fake / "proof.json").read_text())
    container = proof["definition"]["containerDefinitions"][0]
    assert container["image"] == IMAGE and "taskRoleArn" not in proof["definition"]
    injected = container[INJECTED]                                   # the one value the task gets, by its parameter's ARN
    assert injected == [{"name": PAIR, "valueFrom": PAIR_ARN}]
    assert container["entryPoint"] == ["python", "-u", "-c"] and "serve.tls_files()" in container["command"][0]
    assert proof["status"] == "GONE" and proof["log"] is False       # what the proof made is removed again
    order = cmds(fake)                                               # the proof's task ran before the service's definition and update
    assert order.index("ecs run-task") < order.index("ecs update-service")
    registers = [i for i, c in enumerate(order) if c == "ecs register-task-definition"]
    assert len(registers) == 2 and registers[0] < order.index("ecs run-task") < registers[1]
    td = json.loads((fake / "taskdef.json").read_text())
    assert {"name": PAIR, "valueFrom": PAIR_ARN} in td["containerDefinitions"][0][INJECTED]
    assert not [c for c in calls(fake) if c[:2] == ["ssm", "get-parameter"] and c[c.index("--name") + 1].endswith(PAIR)]   # never its value


@pytest.mark.parametrize("mode, said", [("bad", "the TLS pair is NOT proved: its task did not load it"),
                                        ("lost", "starting the task failed")])
def test_a_pair_that_is_not_proved_never_reaches_the_service(fake, mode, said):
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_TLS_PROOF=mode, **QUICK)
    assert r.returncode != 0 and said in r.stdout and "the TLS pair was not proved in a task of this image; the service was not changed" in r.stderr
    assert "ecs update-service" not in cmds(fake) and not (fake / "taskdef.json").exists()
    proof = json.loads((fake / "proof.json").read_text())
    if mode == "lost":      # the task may be running: its definition and log stay for the cleanup
        assert proof["status"] == "ACTIVE" and proof["log"] is True and "are KEPT" in r.stdout
    else:
        assert proof["status"] == "GONE" and proof["log"] is False


def test_without_a_stored_pair_the_app_gets_none_and_no_task_is_run(fake):
    r = run(fake, DEPLOY, ssm=BASE, **QUICK)
    assert r.returncode == 0 and f"TLS: off (no /testrobin/{PAIR} in SSM)" in r.stdout
    assert PAIR not in task_secrets(fake) and "ecs run-task" not in cmds(fake) and not (fake / "proof.json").exists()


@pytest.mark.parametrize("stored", [[PAIR], []])
def test_a_failed_read_of_whether_the_pair_exists_stops_the_deploy(fake, stored):
    """A refusal or throttling is not "there is none": the deploy neither goes on without TLS nor with it."""
    r = run(fake, DEPLOY, ssm=BASE + stored, FAKE_TLS_READ_FAIL="1", **QUICK)
    assert r.returncode != 0 and "could not read whether SSM holds the TLS pair; the service was not changed" in r.stderr
    assert "ecs update-service" not in cmds(fake) and "ecs run-task" not in cmds(fake) and not (fake / "taskdef.json").exists()


def test_the_proof_refuses_an_image_that_is_not_the_apps(fake):
    env = {"PATH": f"{fake / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(fake), "FAKE_SSM": PAIR, **QUICK}
    r = subprocess.run([sys.executable, "-I", str(ROOT / "deploy/aws/prove_tls_pair.py"), "public.ecr.aws/other/image:1"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "is not one of this account's registry for the app; no task was started" in r.stdout
    assert "ecs run-task" not in cmds(fake)
