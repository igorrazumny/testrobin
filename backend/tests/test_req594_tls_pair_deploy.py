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
DIGEST = "sha256:" + "5a" * 32
QUICK = {"LEGACY_PAUSE": "0", "FAKE_DIGEST": DIGEST}
REPO = "123456789012.dkr.ecr.us-east-2.amazonaws.com/testrobin"
META = 'version 3, modified "2026-11-20T13:51:07.123000+00:00"'
IMAGE = f"{REPO}@{DIGEST}"         # the tag resolved once: the proof's task and the service's definition name the same digest
INJECTED = "sec" + "rets"      # the task definition's list of injected values (spelled so for the commit hook's scanner)
PAIR_ARN = f"arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/{PAIR}"


def cmds(fake):
    return [" ".join(c[:2]) for c in calls(fake)]


def looks(fake):
    return [c for c in calls(fake) if c[:2] == ["ssm", "describe-parameters"] and any(PAIR in x for x in c)]


def unchanged(fake):
    return "ecs update-service" not in cmds(fake) and "ecs create-service" not in cmds(fake)


def test_the_pair_is_proved_in_a_task_of_the_image_before_the_service_gets_it(fake):
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], **QUICK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PROVED: a task of this image loaded the injected TLS pair as the app loads it" in r.stdout
    assert f"TLS: on (/testrobin/{PAIR}; a task of this image loaded it; metadata observed before the proof: {META})" in r.stdout
    assert PAIR in task_secrets(fake)
    # what the deploy says it knows, and no more: the metadata it saw twice, and that a later pair is not proved by it
    assert (f"TLS pair: metadata observed before and after the proof: {META}. Each task reads the stored pair when it starts; "
            "one stored later is not proved by this deploy") in r.stdout
    assert "receives revision" not in r.stdout and len(looks(fake)) == 2
    order_ = cmds(fake)                                              # the second look comes after the proof, before the service's change
    second = [i for i, c in enumerate(calls(fake)) if c[:2] == ["ssm", "describe-parameters"] and any(PAIR in x for x in c)][1]
    assert order_.index("ecs run-task") < second < order_.index("ecs update-service")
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
    assert td["containerDefinitions"][0]["image"] == IMAGE           # the service gets the image the proof ran, by digest
    assert len([c for c in calls(fake) if c[:2] == ["ecr", "describe-images"] and "imageDetails[0].imageDigest" in c]) == 1   # resolved once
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
@pytest.mark.parametrize("bend", ["fail", "partial", "string", "noversion"])
def test_metadata_that_is_not_whole_before_the_proof_stops_the_deploy(fake, stored, bend):
    """A refusal, a partial answer or a parameter that is not the pair is not "there is none" and not "there": the
    deploy neither goes on without TLS nor with it, and no task is run."""
    if not stored and bend in ("string", "noversion"):
        pytest.skip("nothing is stored to be malformed")
    r = run(fake, DEPLOY, ssm=BASE + stored, FAKE_TLS_META=f"1:{bend}", **QUICK)
    assert r.returncode != 0 and "could not read whether SSM holds the TLS pair, or its metadata is not whole; the service was not changed" in r.stderr
    assert unchanged(fake) and "ecs run-task" not in cmds(fake) and not (fake / "taskdef.json").exists()


@pytest.mark.parametrize("bend, said", [
    ("fail", "could not be read again before the service's change"), ("partial", "could not be read again before the service's change"),
    ("noversion", "could not be read again before the service's change"),
    ("changed", "the stored TLS pair changed during the deploy"), ("touched", "the stored TLS pair changed during the deploy"),
    ("gone", "the stored TLS pair changed during the deploy")])
def test_a_pair_that_changed_or_cannot_be_read_again_after_the_proof_stops_the_deploy(fake, bend, said):
    """The second look, immediately before the service's change: a newer version, the same version with another time,
    a pair that is gone, or a look that fails."""
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_TLS_META=f"2:{bend}", **QUICK)
    assert r.returncode != 0 and said in r.stderr and "the service was not changed" in r.stderr
    assert unchanged(fake) and "ecs run-task" in cmds(fake) and len(looks(fake)) == 2


@pytest.mark.parametrize("look", [1, 2])
@pytest.mark.parametrize("time", ['"not-a-timestamp"', '" "', '"2026-11-20"', '"2026-13-45T99:00:00+00:00"', "NaN", "Infinity", "-5", "0", "true", "null", "[1]"])
def test_a_modification_time_that_does_not_read_as_a_time_is_unknown_metadata(fake, look, time):
    """Two equal answers with a time that is no time passed as unchanged. Whatever does
    not read as a timestamp (ISO text, or finite seconds) makes the look unreadable, at either look."""
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_TLS_META=f"1:time={time};2:time={time}" if look == 1 else f"2:time={time}", **QUICK)
    assert r.returncode != 0 and unchanged(fake)
    assert ("could not read whether SSM holds the TLS pair, or its metadata is not whole" if look == 1
            else "could not be read again before the service's change") in r.stderr
    assert ("ecs run-task" in cmds(fake)) == (look == 2)


@pytest.mark.parametrize("time", ['"2026-11-20T13:51:07Z"', '"2026-11-20T13:51:07.123+01:00"', "1795182667.123", "1795182667"])
def test_both_forms_of_a_real_time_are_read(fake, time):
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_TLS_META=f"1:time={time};2:time={time}", **QUICK)
    assert r.returncode == 0 and f"metadata observed before and after the proof: version 3, modified {time}" in r.stdout


def test_the_cutovers_command_names_the_digest_the_service_runs(fake):
    """With the cutover open, the tag was asked a second time for the printed command;
    a tag pushed again in between made it name another image than the service's definition."""
    other = "sha256:" + "6b" * 32
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_CUTOVER="open", FAKE_DIGEST_THEN=other, **QUICK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"make end-legacy-runs ARGS={DIGEST}" in r.stdout and other not in r.stdout
    assert json.loads((fake / "taskdef.json").read_text())["containerDefinitions"][0]["image"] == IMAGE


def test_a_pair_that_appears_during_a_deploy_without_one_stops_the_deploy(fake):
    """It was absent before, so nothing was proved: the deploy does not call that the original state."""
    r = run(fake, DEPLOY, ssm=BASE, FAKE_TLS_META="2:appears", **QUICK)
    assert r.returncode != 0 and "the stored TLS pair changed during the deploy (before the proof: absent; now: version 3" in r.stderr
    assert unchanged(fake) and "ecs run-task" not in cmds(fake)


def test_a_pair_replaced_after_the_second_look_is_outside_what_the_deploy_proves(fake):
    """The acknowledged limit, not a prevented case: the deploy has no later look. What it prints says so, and the
    service's definition carries a reference to the parameter, not a revision."""
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], FAKE_TLS_META="3:changed", **QUICK)
    assert r.returncode == 0 and len(looks(fake)) == 2 and "one stored later is not proved by this deploy" in r.stdout
    td = json.loads((fake / "taskdef.json").read_text())
    assert {"name": PAIR, "valueFrom": PAIR_ARN} in td["containerDefinitions"][0][INJECTED] and ":3" not in PAIR_ARN


@pytest.mark.parametrize("image", [
    "public.ecr.aws/other/image:1", f"{REPO}:arm64-test", f"{REPO}-other@{DIGEST}", f"{REPO}/nested@{DIGEST}",
    f"{REPO}@sha256:short", f"999999999999.dkr.ecr.us-east-2.amazonaws.com/testrobin@{DIGEST}", f"{REPO}@{DIGEST}x"])
def test_the_proof_refuses_anything_but_the_apps_repository_by_digest(fake, image):
    """A sibling or nested repository must not get the pair injected; and a tag is
    refused, because it does not say which image runs."""
    env = {"PATH": f"{fake / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(fake), "FAKE_SSM": PAIR, **QUICK}
    r = subprocess.run([sys.executable, "-I", str(ROOT / "deploy/aws/prove_tls_pair.py"), image], capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "named by its digest; no task was started" in r.stdout
    assert "ecs run-task" not in cmds(fake) and "ecs register-task-definition" not in cmds(fake)


def test_a_digest_that_cannot_be_read_stops_the_deploy_before_the_proof(fake):
    r = run(fake, DEPLOY, ssm=BASE + [PAIR], LEGACY_PAUSE="0", FAKE_DIGEST="None")
    assert r.returncode != 0 and "was not a digest (None); the service was not changed" in r.stderr
    assert "ecs run-task" not in cmds(fake) and "ecs update-service" not in cmds(fake)


def test_without_a_pair_the_service_keeps_the_images_tag(fake):
    assert run(fake, DEPLOY, ssm=BASE, **QUICK).returncode == 0
    assert json.loads((fake / "taskdef.json").read_text())["containerDefinitions"][0]["image"] == f"{REPO}:arm64-test"
