"""REQ-594 step 6 part 4 (b), b2.4: make deploy-app as the BOOTSTRAP deploy (deploy/aws/deploy-fargate.sh; the adapter's
contract, section 9, v .17 to .19). The script runs as itself against the deploy suites' stand-ins (test_req597's): the
aws command, git, and the deploy's claim (deploy/aws/deploy_claim.py, whose own suites are test_req594_deploy_claim*.py),
each call recorded in order. What is checked here is the script's part: what it refuses before any call or any change,
the image's provenance, where the claim's calls stand among the deploy's own, which stops cancel the claim and which
never do, --settle, and the digest of a build's push.
"""
import json

import pytest

from backend.tests.test_req597_deploy_keys import BASE, DEPLOY, IMAGE_DIGEST, REQUIRED_NOW, calls, fake, run, task_secrets  # noqa: F401

REPO = "123456789012.dkr.ecr.us-east-2.amazonaws.com/testrobin"
IMAGE = f"{REPO}@{IMAGE_DIGEST}"
TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:99"
HEAD = "ab" * 20
CHANGES = ("logs create-log-group", "ecs create-cluster", "ecs put-cluster-capacity-providers", "ecs run-task", "ecs register-task-definition",
           "ssm put-parameter", "claim send")


def names(fake):
    return [" ".join(c[:2]) for c in calls(fake)]


def claims(fake):
    return [c[1:] for c in calls(fake) if c[0] == "claim"]


def deploy(fake, *args, **env):
    return run(fake, DEPLOY, *args, ssm=BASE, **env)


# --- refused before any call ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("args, said", [
    (("--spot",), "--spot is refused"), (("1024", "--spot", "--build"), "--spot is refused"),
    (("--build", "--image", IMAGE_DIGEST), "--build and --image name two images"),
    (("--image", "sha256:abc"), "--image takes a digest"), (("--image", "testrobin:arm64-test"), "--image takes a digest"),
    (("--image",), "--image needs the image's digest"), (("--settle", "--build"), "--settle takes no other argument"),
    (("--settle", "512"), "--settle takes no other argument"),
])
def test_a_deploy_that_cannot_be_the_bootstrap_is_refused_before_any_call(fake, args, said):
    r = deploy(fake, *args)
    assert r.returncode == 1 and said in r.stderr and calls(fake) == []


def test_a_deploy_that_names_no_image_is_refused_before_any_call(fake):
    r = run(fake, DEPLOY, ssm=BASE, image=False)
    assert r.returncode == 1 and "name the image: --build, or --image sha256:<digest>" in r.stderr and calls(fake) == []


@pytest.mark.parametrize("missing", REQUIRED_NOW)
def test_the_controllers_credential_and_the_tls_pair_are_required_before_the_claim(fake, missing):
    r = run(fake, DEPLOY, ssm=BASE + [n for n in REQUIRED_NOW if n != missing], required=False)
    assert r.returncode == 1 and f"SSM /testrobin/{missing}" in r.stderr and claims(fake) == []


def test_a_credential_gone_after_the_pre_flight_is_refused_before_the_registration_and_the_claim_cancelled(fake):
    r = deploy(fake, FAKE_GONE="CONTROL_SECRET")
    assert r.returncode == 1 and "SSM holds no /testrobin/CONTROL_SECRET: the controller's credential is required" in r.stderr
    assert "ecs register-task-definition" not in names(fake) and claims(fake)[-1][0] == "cancel" and "claim send" not in names(fake)


# --- the reused image's provenance -----------------------------------------------------------------------------------------

def test_a_reused_image_is_the_named_digest_shown_with_this_commits_clean_tag(fake):
    r = deploy(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"image: {IMAGE} (tags arm64-test, commit-{HEAD}, pushed 2026-12-05T02:00:00+01:00)" in r.stdout
    asked = [c for c in calls(fake) if c[:2] == ["ecr", "describe-images"]]
    assert asked and all(f"imageDigest={IMAGE_DIGEST}" in c for c in asked)      # by its digest; never a tag


@pytest.mark.parametrize("mode, said", [("missing", "the registry does not show the image"), ("other", f"is not shown with the tag commit-{HEAD}"),
                                        ("dirty", f"is not shown with the tag commit-{HEAD}"), ("two", f"is not shown with the tag commit-{HEAD}")])
def test_an_image_that_is_no_clean_build_of_this_commit_is_refused_before_the_claim(fake, mode, said):
    r = deploy(fake, FAKE_ECR=mode)
    assert r.returncode == 1 and said in r.stderr and "nothing was changed" in r.stderr.lower()
    assert claims(fake) == [] and not set(names(fake)) & set(CHANGES)


# --- the claim among the deploy's own steps --------------------------------------------------------------------------------

def test_the_claim_is_acquired_after_the_guard_before_any_change_recorded_after_the_registration_and_sent_last(fake):
    r = deploy(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    seen, every = names(fake), calls(fake)
    guard = max(i for i, c in enumerate(every) if c[:2] == ["ecs", "describe-services"])             # the guard's read
    acquire, record, send = (seen.index(f"claim {step}") for step in ("acquire", "record", "send"))
    first_change = min(i for i, n in enumerate(seen) if n in CHANGES)
    second_look = [i for i, c in enumerate(every) if c[:2] == ["ssm", "describe-parameters"] and any("ORIGIN_TLS_PAIR" in x for x in c)][1]
    assert guard < acquire < first_change and seen.index("ecs register-task-definition") < record < second_look < send
    state = claims(fake)[0][1]
    assert claims(fake) == [["acquire", state], ["record", state, TD, IMAGE], ["send", state, "subnet-a,subnet-b", "sg-task"]]
    assert "ecs update-service" not in seen and "ecs create-service" not in seen and "elbv2 describe-target-groups" not in seen


def test_every_definition_starts_closed_names_the_image_by_digest_and_carries_the_credential_and_the_pair(fake):
    assert deploy(fake).returncode == 0
    container = json.loads((fake / "taskdef.json").read_text())["containerDefinitions"][0]
    assert {"name": "ADMISSION_AT_START", "value": "closed"} in container["environment"] and container["image"] == IMAGE
    assert set(REQUIRED_NOW) <= set(task_secrets(fake)) and "entryPoint" not in container and "command" not in container


def test_a_settled_deploy_says_that_admission_is_closed_and_what_comes_next(fake):
    r = deploy(fake)
    assert r.returncode == 0 and f"settled: {TD}" in r.stdout and "Admission is CLOSED" in r.stdout
    assert "make origin ARGS=--live, then make owner ARGS=--activate" in r.stdout and "~2-3 min" not in r.stdout


# --- which stops cancel the claim ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("env, code", [({"FAKE_CLAIM": "record:1"}, 1), ({"FAKE_TLS_PROOF": "bad"}, 1), ({"FAKE_CLAIM": "record:2"}, 1),
                                       ({"FAKE_CLAIM": "record:2;cancel:2"}, 2), ({"FAKE_TLS_META": "2:changed"}, 1),
                                       ({"FAKE_CLAIM": "record:1;cancel:2"}, 2), ({"FAKE_TLS_PROOF": "bad", "FAKE_CLAIM": "cancel:2"}, 2)])
def test_a_stop_before_the_request_cancels_this_runs_claim(fake, env, code):
    """Pending (2) and then cancelled by this run: nothing was sent, so the deploy ends refused (1). A cancel that leaves
    the claim possibly held ends PENDING (2) whatever the step said."""
    r = deploy(fake, **env)
    assert r.returncode == code and claims(fake)[-1][0] == "cancel" and "claim send" not in names(fake)


@pytest.mark.parametrize("env", [{"FAKE_CLAIM": "record:1;cancel:1"}, {"FAKE_CLAIM": "record:2;cancel:3"}, {"FAKE_CLAIM": "acquire:1;cancel:1"},
                                 {"FAKE_TLS_PROOF": "bad", "FAKE_CLAIM": "cancel:127"}])
def test_only_a_cancel_that_ends_0_resolves_a_stop_before_the_request(fake, env):
    """Any other end of the cancel, one that could not run included, is no proof of it: PENDING (2), and the step's own words
    stay printed with the cancel's (the adapter's contract, section 9, v .19)."""
    r = deploy(fake, **env)
    assert r.returncode == 2 and claims(fake)[-1][0] == "cancel" and "claim send" not in names(fake)
    assert "PENDING: this run's claim is not known to be cancelled (its cancel ended" in r.stderr and "cancel ends" in r.stdout


@pytest.mark.parametrize("env, code", [({"FAKE_CLAIM": "acquire:1"}, 1), ({"FAKE_CLAIM": "acquire:2"}, 1), ({"FAKE_CLAIM": "acquire:2;cancel:2"}, 2)])
def test_a_claim_not_acquired_changes_nothing(fake, env, code):
    r = deploy(fake, **env)
    assert r.returncode == code and [c[0] for c in claims(fake)] == ["acquire", "cancel"] and not set(names(fake)) & set(CHANGES)


@pytest.mark.parametrize("ends", [1, 2])
def test_from_the_request_on_the_script_never_cancels(fake, ends):
    r = deploy(fake, FAKE_CLAIM=f"send:{ends}")
    assert r.returncode == ends and [c[0] for c in claims(fake)] == ["acquire", "record", "send"] and "settled:" not in r.stdout


@pytest.mark.parametrize("ends", [0, 1, 2])
def test_settle_runs_only_the_claims_recovery_and_ends_with_its_code(fake, ends):
    r = run(fake, DEPLOY, "--settle", ssm=BASE, FAKE_CLAIM=f"recover:{ends}")
    assert r.returncode == ends and calls(fake) == [["claim", "recover"]]


# --- a build's push ---------------------------------------------------------------------------------------------------------

def pushing(fake, digest=IMAGE_DIGEST, commit=None, silent=False):
    """A stand-in docker whose push reports what it pushed (or nothing), and records the tags it pushed."""
    (fake / "bin" / "docker").write_text(f'''#!/bin/sh
[ "$1" = login ] && cat >/dev/null
echo "$*" >> "{fake}/docker.txt"
if [ "$1" = push ]; then
  tag="${{2##*:}}"; echo "$tag" >> "{fake}/pushed.txt"
  case "$tag" in commit-*) d="{commit or digest}" ;; *) d="{digest}" ;; esac
  {"" if silent else 'echo "$tag: digest: $d size: 1"'}
fi
''')
    (fake / "bin" / "docker").chmod(0o755)


def test_a_build_deploys_the_digest_its_own_push_reported_and_the_registry_shows_with_both_tags(fake):
    pushing(fake)
    r = deploy(fake, "--build")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"image: {IMAGE} (this push, verified in the registry)" in r.stdout and claims(fake)[1][3] == IMAGE
    assert [c for c in calls(fake) if c[:2] == ["ecr", "describe-images"]] and "imageTag=arm64-test" not in json.dumps(calls(fake))


@pytest.mark.parametrize("how, ecr, said", [({"silent": True}, "", "the push did not report the digest of what it pushed"),
                                            ({"commit": "sha256:" + "6b" * 32}, "", "the commit tag's push reported another digest"),
                                            ({}, "untagged", "with both tags this push set"), ({}, "missing", "could not be read for the pushed digest")])
def test_a_build_whose_digest_is_not_this_pushs_is_refused_and_its_claim_cancelled(fake, how, ecr, said):
    pushing(fake, **how)
    r = deploy(fake, "--build", FAKE_ECR=ecr)
    assert r.returncode == 1 and said in r.stderr and "the service was not changed" in r.stderr
    assert claims(fake)[-1][0] == "cancel" and "ecs register-task-definition" not in names(fake)
