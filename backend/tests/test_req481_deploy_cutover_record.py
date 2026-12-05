"""REQ-481 clause 6, build plan revision 6: what the deploy writes down for the cutover's step (make end-legacy-runs).

deploy/aws/deploy-fargate.sh runs as itself against REQ-597's stand-in aws, which keeps the parameters the deploy
makes. Until the step's marker exists, every deploy writes down each task of the cluster that is not positively
stopped, one create-only parameter per task, before it changes the service; anything it cannot read or write stops
it there. A built image gets its commit as a second tag.
"""
import json
import os
import re
import shutil
import subprocess

import pytest

from backend.tests.test_req597_deploy_keys import BASE, DEPLOY, IMAGE_DIGEST, calls, fake, run  # noqa: F401  (fake is a fixture)

CLUSTER = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/"
DIGEST = IMAGE_DIGEST                     # REQ-594 b2.4: the image is named by this digest; no tag is looked up
SERVICE = {"claim send", "ecs update-service", "ecs create-service"}       # since b2.4 the one update is the claim's


def arn(n):
    return CLUSTER + f"{n:032x}"


def deploy(fake, *args, tasks=None, **env):
    if tasks is not None:
        env["FAKE_TASKS"] = json.dumps(tasks)
    return run(fake, DEPLOY, *args, ssm=BASE, **env)


def everything(fake):
    path = fake / "params.json"
    return json.loads(path.read_text()) if path.exists() else {}


def params(fake):
    """The old-task entries (the snapshot notes are looked at by notes())."""
    return {k: v for k, v in everything(fake).items() if "/snapshots/" not in k}


def notes(fake):
    return [k for k in everything(fake) if k.startswith("/testrobin/cutover/snapshots/")]


PROOF_TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "ab" * 16      # the TLS proof's task (required since b2.4)


def cutovers(fake):
    """The calls of the cutover's record: the TLS pair's proof lists and describes its own task, by family."""
    return [c for c in calls(fake) if "--family" not in c and PROOF_TASK not in c]


def order(fake):
    return [" ".join(c[:2]) for c in calls(fake)]


def service_changed(fake):
    return bool(set(order(fake)) & SERVICE)


MIXED = {arn(1): ["RUNNING", "RUNNING"], arn(2): ["STOPPED", "DEACTIVATING"], arn(3): ["STOPPED", "STOPPED"],
         arn(4): ["RUNNING", "PROVISIONING"], arn(5): ["RUNNING", None], arn(6): ["STOPPED", "STOPPING"]}
ALIVE = [arn(1), arn(2), arn(4), arn(5), arn(6)]


def test_a_finished_cutover_writes_nothing_down(fake):
    r = deploy(fake, tasks=MIXED)                      # the stand-in's default: the marker exists
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cutover: finished (/testrobin/cutover/finished); no task is written down" in r.stdout
    assert params(fake) == {} and not [c for c in cutovers(fake) if c[:2] == ["ecs", "list-tasks"]] and "make end-legacy-runs" not in r.stdout


def test_every_task_not_positively_stopped_is_written_down_before_the_service_changes(fake):
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open", FAKE_DIGEST=DIGEST)
    assert r.returncode == 0, r.stdout + r.stderr
    made = params(fake)
    assert made == {f"/testrobin/cutover/old-tasks/{one.rsplit('/', 1)[1]}": {"Value": one, "Type": "String", "create_only": True}
                    for one in ALIVE}             # also the one being started, the ones stopping, the one ECS cannot describe
    assert "cutover: 5 task(s) not stopped are written down under /testrobin/cutover/old-tasks/ (5 new, 0 there already); read back" in r.stdout
    seen = order(fake)
    writes = [i for i, c in enumerate(calls(fake)) if c[:2] == ["ssm", "put-parameter"] and "/old-tasks/" in c[c.index("--name") + 1]]
    note = next(i for i, c in enumerate(calls(fake)) if c[:2] == ["ssm", "put-parameter"] and "/snapshots/" in c[c.index("--name") + 1])
    assert max(writes) < seen.index("ssm get-parameters-by-path") < note < seen.index("claim send")
    assert len(notes(fake)) == 1 and everything(fake)[notes(fake)[0]]["create_only"] is True
    listed = [c[c.index("--desired-status") + 1] for c in cutovers(fake) if c[:2] == ["ecs", "list-tasks"]]
    assert listed == ["RUNNING", "STOPPED"]            # both: a task told to stop is not in the default listing
    assert f"make end-legacy-runs ARGS={DIGEST}" in r.stdout and "is not finished" in r.stdout


def test_a_second_deploy_adds_and_never_replaces(fake):
    (fake / "params.json").write_text(json.dumps({f"/testrobin/cutover/old-tasks/{arn(1).rsplit('/', 1)[1]}":
                                                  {"Value": arn(1), "Type": "String", "create_only": True, "from": "the first deploy"},
                                                  f"/testrobin/cutover/old-tasks/{arn(9).rsplit('/', 1)[1]}":
                                                  {"Value": arn(9), "Type": "String", "create_only": True}}))
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open")
    assert r.returncode == 0, r.stdout + r.stderr
    made = params(fake)
    assert "(4 new, 1 there already)" in r.stdout and len(made) == 6
    assert made[f"/testrobin/cutover/old-tasks/{arn(1).rsplit('/', 1)[1]}"]["from"] == "the first deploy"   # not rewritten
    assert f"/testrobin/cutover/old-tasks/{arn(9).rsplit('/', 1)[1]}" in made                                # an earlier entry stays
    assert all("--no-overwrite" in c and "--overwrite" not in c for c in calls(fake) if c[:2] == ["ssm", "put-parameter"])


def test_the_note_always_names_the_digest_the_service_runs(fake):
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open")          # REQ-594 b2.4: the digest is known on every path
    assert r.returncode == 0 and f"make end-legacy-runs ARGS={DIGEST}" in r.stdout and "<the digest>" not in r.stdout


@pytest.mark.parametrize("tasks, said", [
    ({}, "cutover: the cluster has no task to write down"),
    ({arn(3): ["STOPPED", "STOPPED"], arn(7): ["STOPPED", "STOPPED"]}, "cutover: every task of the cluster is stopped; none to write down"),
])
def test_a_cluster_with_nothing_alive_writes_nothing_and_goes_on(fake, tasks, said):
    r = deploy(fake, tasks=tasks, FAKE_CUTOVER="open")
    assert r.returncode == 0 and said in r.stdout and params(fake) == {} and service_changed(fake)
    assert len(notes(fake)) == 1                         # the note that it looked, although it found nothing to write down


@pytest.mark.parametrize("fault, said", [
    ({"FAKE_LIST_FAIL": "RUNNING"}, "the cluster's tasks (desired RUNNING) could not be listed"),
    ({"FAKE_LIST_FAIL": "STOPPED"}, "the cluster's tasks (desired STOPPED) could not be listed"),
    ({"FAKE_DESCRIBE_FAIL": "1"}, "the cluster's tasks could not be described"),
    ({"FAKE_PUT": "denied"}, "a task could not be written down (aws: [ERROR]: An error occurred (AccessDeniedException)"),
    ({"FAKE_PUT": "lost"}, "a task could not be written down ()"),
    ({"FAKE_PUT": "dropped"}, "a task that was written down is not in the read-back"),
    ({"FAKE_READBACK_FAIL": "1"}, "the written tasks could not be read back"),
])
def test_what_cannot_be_read_or_written_stops_the_deploy_before_the_service_changes(fake, fault, said):
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open", **fault)
    assert r.returncode == 1 and said in r.stderr, r.stdout + r.stderr
    assert "the service was not changed. Run the deploy again" in r.stderr and not service_changed(fake)


def test_a_denial_that_names_the_word_for_exists_is_not_taken_for_already_there(fake):
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open", FAKE_PUT="denied")
    assert r.returncode == 1 and "user/ParameterAlreadyExists" in r.stderr and "there already" not in r.stdout
    assert params(fake) == {} and not service_changed(fake)


def test_after_a_lost_answer_the_next_deploy_finds_the_entry_and_goes_on(fake):
    assert deploy(fake, tasks=MIXED, FAKE_CUTOVER="open", FAKE_PUT="lost").returncode == 1
    assert len(params(fake)) == 1                       # stored, the answer lost, the deploy stopped at once
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER="open")
    assert r.returncode == 0 and "(4 new, 1 there already)" in r.stdout and len(params(fake)) == 5


def key(n):
    return f"/testrobin/cutover/old-tasks/{arn(n).rsplit('/', 1)[1]}"


@pytest.mark.parametrize("there", [
    {key(1): {"Value": f"corrupt-prefix {arn(1)} corrupt-suffix", "Type": "String"}},                    # the ARN only somewhere in the value
    {key(1): {"Value": arn(2), "Type": "String"}, key(2): {"Value": arn(1), "Type": "String"}},          # the ARN at another task's key
    {key(1): {"Value": arn(1), "Type": "SecureString"}},                                                 # another type
    {key(1): {"Value": arn(1) + "\textra", "Type": "String"}},
    # A value of several lines that holds the whole expected row
    {key(1): {"Value": f"corrupt-prefix\n{key(1)}\tString\t{arn(1)}\ncorrupt-suffix", "Type": "String"}},
])
def test_an_entry_already_there_that_is_not_the_tasks_own_record_stops_the_deploy_and_is_not_repaired(fake, there):
    """The read-back is the record itself, its name, its type and exactly its ARN."""
    (fake / "params.json").write_text(json.dumps(there))
    r = deploy(fake, tasks={arn(1): ["RUNNING", "RUNNING"], arn(2): ["STOPPED", "STOPPING"]}, FAKE_CUTOVER="open")
    assert r.returncode == 1 and "is not in the read-back as its own record" in r.stderr, r.stdout + r.stderr
    assert "the service was not changed" in r.stderr and not service_changed(fake)
    assert {k: v for k, v in params(fake).items() if k in there} == there                                # left as found


def test_a_long_record_is_read_whole(fake):
    """Thousands of entries, the wanted one first."""
    there = {key(1): {"Value": arn(1), "Type": "String"}}
    there.update({key(n): {"Value": arn(n), "Type": "String"} for n in range(10, 5010)})
    (fake / "params.json").write_text(json.dumps(there))
    r = deploy(fake, tasks={arn(1): ["RUNNING", "RUNNING"]}, FAKE_CUTOVER="open")
    assert r.returncode == 0 and "(0 new, 1 there already); read back" in r.stdout and "Broken pipe" not in r.stderr, r.stderr[-400:]


def test_without_the_note_that_the_snapshot_was_taken_the_service_is_not_changed(fake):
    r = deploy(fake, tasks={}, FAKE_CUTOVER="open", FAKE_NOTE="denied")
    assert r.returncode == 1 and "the note that the snapshot was taken could not be written; the service was not changed" in r.stderr
    assert not service_changed(fake) and notes(fake) == []


@pytest.mark.parametrize("stray", ["arn:aws:ecs:us-east-2:123456789012:task/another/" + "0" * 32,
                                   "arn:aws:ecs:us-east-2:999999999999:task/testrobin/" + "0" * 32, CLUSTER + "short", "garbage"])
def test_a_listing_that_names_something_else_than_a_task_of_this_cluster_stops_the_deploy(fake, stray):
    r = deploy(fake, tasks={arn(1): ["RUNNING", "RUNNING"], stray: ["RUNNING", "RUNNING"]}, FAKE_CUTOVER="open")
    assert r.returncode == 1 and "which is not a task of this cluster" in r.stderr
    assert params(fake) == {} and not service_changed(fake)


@pytest.mark.parametrize("answer, said", [
    ("unreadable", "could not read whether the cutover of REQ-481 is finished"),
    ("/testrobin/cutover/finished\t/testrobin/cutover/finished-too", "is neither that parameter nor nothing"),
    ("/testrobin/DATABASE_URL", "is neither that parameter nor nothing"),
])
def test_a_marker_that_cannot_be_read_stops_the_deploy_before_anything_changes(fake, answer, said):
    r = deploy(fake, tasks=MIXED, FAKE_CUTOVER=answer)
    assert r.returncode == 1 and said in r.stderr and "nothing was changed" in r.stderr, r.stdout + r.stderr
    changes = {"ecs register-task-definition", "ecs create-cluster", "logs create-log-group", "ssm put-parameter"} | SERVICE
    assert not set(order(fake)) & changes and not (fake / "taskdef.json").exists()


def test_more_tasks_than_one_description_takes_are_asked_in_parts_and_all_written(fake):
    many = {arn(n): ["RUNNING", "RUNNING"] for n in range(1, 131)}
    many.update({arn(n): ["STOPPED", "STOPPED"] for n in range(131, 141)})
    r = deploy(fake, tasks=many, FAKE_CUTOVER="open")
    assert r.returncode == 0, r.stdout + r.stderr
    asked = [len(c[c.index("--tasks") + 1:c.index("--region")]) for c in cutovers(fake) if c[:2] == ["ecs", "describe-tasks"]]
    assert asked == [100, 40] and len(params(fake)) == 130 and "130 task(s) not stopped" in r.stdout


# --- the image's commit ----------------------------------------------------------------------------------------------------
def commit_tag_in(repo):
    text = DEPLOY.read_text(encoding="utf-8")
    function = re.search(r"^commit_tag\(\) \{.*?^\}\n", text, re.S | re.M).group(0)
    return subprocess.run(["bash", "-c", function + 'commit_tag "$1"', "x", str(repo)], capture_output=True, text=True, env=dict(os.environ))


@pytest.mark.skipif(not shutil.which("git") or subprocess.run(["git", "--version"], capture_output=True).returncode != 0, reason="a working git")
def test_the_commit_tag_says_the_commit_and_whether_the_tree_was_as_committed(tmp_path):
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # noqa: E731
                                     "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *a], capture_output=True, text=True)
    assert commit_tag_in(tmp_path).returncode != 0                 # no repository: no tag, a failure
    assert git("init", "-q").returncode == 0
    assert commit_tag_in(tmp_path).returncode != 0                 # no commit yet
    (tmp_path / "a.txt").write_text("one\n")
    assert git("add", "a.txt").returncode == 0 and git("commit", "-q", "-m", "one").returncode == 0, git("status").stdout
    full = git("rev-parse", "HEAD").stdout.strip()
    assert commit_tag_in(tmp_path).stdout.strip() == f"commit-{full}" and re.fullmatch(r"[0-9a-f]{40}", full)
    (tmp_path / "a.txt").write_text("two\n")
    assert commit_tag_in(tmp_path).stdout.strip() == f"commit-{full}-dirty"      # a tracked file changed
    git("checkout", "-q", "a.txt")
    (tmp_path / "new.txt").write_text("the build would take this file\n")
    assert commit_tag_in(tmp_path).stdout.strip() == f"commit-{full}-dirty"      # an untracked file
    assert git("config", "status.showUntrackedFiles", "no").returncode == 0     # a display setting that hides them
    assert git("status", "--porcelain").stdout == ""                             # (it does: plain status shows nothing)
    assert commit_tag_in(tmp_path).stdout.strip() == f"commit-{full}-dirty"
    (tmp_path / "new.txt").unlink()
    assert commit_tag_in(tmp_path).stdout.strip() == f"commit-{full}"


def builders(fake, status="", fail=""):
    """A stand-in git and docker for the build: the commit is fixed, `status` is what git says of the tree."""
    (fake / "bin" / "git").write_text(f'''#!/bin/sh
case "$*" in *"rev-parse --short=7"*) echo abcdef0 ;; *rev-parse*) echo {"ab" * 20} ;; *status*) printf '%s' "{status}" ;; esac
''')
    (fake / "bin" / "docker").write_text(f'''#!/bin/sh
[ "$1" = login ] && cat >/dev/null
echo "$*" >> "{fake}/docker.txt"
case "$*" in {fail or "never-matches"}) exit 1 ;; esac
if [ "$1" = push ]; then tag="${{2##*:}}"; echo "$tag" >> "{fake}/pushed.txt"; echo "$tag: digest: {DIGEST} size: 1"; fi
''')
    for name in ("git", "docker"):
        (fake / "bin" / name).chmod(0o755)
    return lambda: (fake / "docker.txt").read_text().splitlines() if (fake / "docker.txt").exists() else []


def test_a_built_image_is_tagged_with_its_commit_before_the_service_changes(fake):
    docker = builders(fake)
    r = deploy(fake, "--build", tasks={}, FAKE_CUTOVER="open")
    assert r.returncode == 0, r.stdout + r.stderr
    image = "123456789012.dkr.ecr.us-east-2.amazonaws.com/testrobin"
    tag = "commit-" + "ab" * 20
    assert docker()[-3:] == [f"push {image}:arm64-test", f"tag {image}:arm64-test {image}:{tag}", f"push {image}:{tag}"]
    assert f"image tagged {tag}" in r.stdout and service_changed(fake)


def test_an_image_built_from_a_changed_tree_gets_a_tag_the_step_refuses(fake):
    docker = builders(fake, status=" M backend/main.py")
    assert deploy(fake, "--build", tasks={}).returncode == 0
    assert docker()[-1].endswith(":commit-" + "ab" * 20 + "-dirty")


@pytest.mark.parametrize("fail, said", [("tag*", "could not tag the image with its commit"), ("push*commit-*", "could not push the image's commit tag")])
def test_an_image_whose_commit_cannot_be_recorded_is_not_deployed(fake, fail, said):
    builders(fake, fail=fail)
    r = deploy(fake, "--build", tasks={}, FAKE_CUTOVER="open")
    assert r.returncode == 1 and said in r.stderr and "the service was not changed" in r.stderr and not service_changed(fake)
