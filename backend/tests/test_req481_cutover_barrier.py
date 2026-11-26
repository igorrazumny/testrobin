"""REQ-481 clause 6, build plan revision 6, point 1: the barrier of the cutover step (deploy/aws/cutover_barrier.py).

The module is loaded as it is; its two doors to the outside, the aws and the git command, are replaced by a small
world that answers as the AWS CLI prints its JSON and as git exits: a registry, one service, the cluster's tasks,
the parameters of the record. Each test bends one thing of a world in which the barrier is proved.
"""
import importlib.util
import json
import re
from pathlib import Path

import pytest

from backend import run_owner

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "123456789012"
NEW, OLD = "sha256:" + "a" * 64, "sha256:" + "0" * 64
GOOD_COMMIT = "c" * 40


def load():
    spec = importlib.util.spec_from_file_location("cutover_barrier", ROOT / "deploy" / "aws" / "cutover_barrier.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


barrier = load()


def arn(n):
    return f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/{n:032x}"


def said(code, operation, text="refused"):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}\n"


class World:
    """One proved cutover: the image tagged with a commit that holds clause 6a; one completed deployment whose one
    task runs it; the old release's task written down and stopped."""

    def __init__(self):
        self.tags = {NEW: ["arm64-test", f"commit-{GOOD_COMMIT}"]}
        self.commits = {GOOD_COMMIT: 0}                 # commit -> git's exit status for "holds clause 6a"
        self.service = {"status": "ACTIVE", "desiredCount": 1, "runningCount": 1, "pendingCount": 0,
                        "deployments": [{"status": "PRIMARY", "rolloutState": "COMPLETED"}]}
        self.tasks = {arn(1): self.task("STOPPED", "STOPPED", OLD), arn(2): self.task("RUNNING", "RUNNING", NEW)}
        self.params = {}
        self.write(arn(1))
        self.fail, self.fail_named, self.calls, self.slept, self.now = {}, {}, [], [], 0.0
        self.later = {}                                 # asking number -> change of the tasks before that asking
        self.describes = 0

    @staticmethod
    def task(desired, last, digest, group="service:testrobin"):
        return {"desired": desired, "last": last, "group": group, "digests": [digest]}

    def write(self, one, **over):
        self.params[f"/testrobin/cutover/old-tasks/{one.rsplit('/', 1)[1]}"] = {"Value": one, "Type": "String", **over}

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail:
            return self.fail[cmd]
        for (one, prefix), answer in self.fail_named.items():   # a failure of one command for names under one path only
            if cmd == one and after("--name" if "--name" in args else "--path").startswith(prefix):
                return answer
        if cmd == "ecr describe-images":
            digest = after("--image-ids").split("=", 1)[1]
            if digest not in self.tags:
                return said("ImageNotFoundException", "DescribeImages")
            return 0, json.dumps({"imageDetails": [{"imageDigest": digest, "imageTags": self.tags[digest]}]}), ""
        if cmd == "ecs describe-services":
            return 0, json.dumps({"services": [self.service], "failures": []}), ""
        if cmd == "ecs list-tasks":
            return 0, json.dumps({"taskArns": [a for a, t in self.tasks.items() if t and t["desired"] == after("--desired-status")]}), ""
        if cmd == "ecs describe-tasks":
            self.describes += 1
            self.tasks.update(self.later.get(self.describes, {}))
            want = args[args.index("--tasks") + 1:]
            want = want[:next((i for i, a in enumerate(want) if a.startswith("--")), len(want))]
            tasks = [{"taskArn": a, "lastStatus": t["last"], "group": t["group"],
                      "taskDefinitionArn": f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{t.get('family', 'testrobin')}:1",
                      "containers": [{"name": "c"} if d is None else {"name": "c", "imageDigest": d} for d in t["digests"]]}
                     for a in want for t in [self.tasks.get(a)] if t and t.get("last")]
            failures = [{"arn": a, "reason": (self.tasks.get(a) or {}).get("reason", "MISSING")} for a in want
                        if not (self.tasks.get(a) and self.tasks[a].get("last")) and (self.tasks.get(a) or {}).get("reason") != "SILENT"]
            return 0, json.dumps({"tasks": tasks, "failures": failures}), ""
        if cmd == "ssm get-parameters-by-path":
            return 0, json.dumps({"Parameters": [{"Name": n, **v} for n, v in self.params.items()
                                                 if n.startswith(after("--path") + "/")]}), ""   # the path's own entries only
        if cmd == "ssm put-parameter":
            assert "--no-overwrite" in args and after("--type") == "String"
            if after("--name") in self.params:
                return said("ParameterAlreadyExists", "PutParameter")
            self.params[after("--name")] = {"Value": after("--value"), "Type": "String"}
            return 0, "{}", ""
        if cmd == "ssm get-parameter":
            if after("--name") not in self.params:
                return said("ParameterNotFound", "GetParameter")
            return 0, json.dumps({"Parameter": {"Name": after("--name"), **self.params[after("--name")]}}), ""
        if cmd == "ssm delete-parameter":
            if self.params.pop(after("--name"), None) is None:
                return said("ParameterNotFound", "DeleteParameter")
            return 0, "{}", ""
        raise AssertionError(f"unexpected call: {args}")

    def git(self, root, *args):
        commit = args[-1].split("^")[0]
        if args[0] == "cat-file":
            return 0 if commit in self.commits else 1
        assert args[:2] == ("merge-base", "--is-ancestor") and args[2] == barrier.CLAUSE_6A
        return self.commits[commit]

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def prove(self, digest=NEW, **more):
        lines = []
        return barrier.prove(ACCOUNT, digest, ROOT, say=lines.append, sleep=self.sleep, clock=lambda: self.now, **more), lines

    def refused(self, digest=NEW, **more):
        with pytest.raises(barrier.Refused) as refused:
            self.prove(digest, **more)
        return str(refused.value)

    def fences(self):
        return sorted(n for n in self.params if n.startswith(barrier.FENCES + "/"))

    def seen(self):
        return sorted(n for n in self.params if n.startswith("/testrobin/cutover/seen-tasks/"))


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(barrier, "aws", w.aws)
    monkeypatch.setattr(barrier, "git", w.git)
    return w


def test_the_barrier_is_proved_from_the_registry_the_tasks_and_the_record(world):
    proved, lines = world.prove()
    assert proved == {"commit": GOOD_COMMIT, "serving": 1, "stopped": 1, "gone": 0, "on_release": 1} and world.slept == []
    assert lines[0] == f"the release: the image was built from commit {GOOD_COMMIT[:12]}, which holds clause 6a"
    assert "it is serving: one completed deployment, all 1 running task(s) of the service on the image, read from the tasks" in lines
    assert ("every written task is accounted for: 1 stopped as ECS says, 0 no longer known to ECS on 3 askings over 180 s, "
            "1 seen earlier and now running the release") in lines
    order = [" ".join(c[:2]) for c in world.calls]
    assert order[0] == "ecr describe-images"
    # the one task the listings showed that was in no record is written down as seen, before it is described
    written = [c[c.index("--name") + 1] for c in world.calls if c[:2] == ["ssm", "put-parameter"]]
    # the fence first, before any listing; then the seen task, before it is described; the fence is lowered again
    assert len(written) == 2 and written[0].startswith(barrier.FENCES + "/") and written[1] == f"/testrobin/cutover/seen-tasks/{2:032x}"
    assert world.fences() == [] and order.index("ssm put-parameter") < order.index("ecs list-tasks") < order.index("ecs describe-tasks")
    # its own fence, by its own name: raised, then the fences and only then the records read, then that name deleted
    ssm = [(" ".join(c[:2]), c[c.index("--name") + 1] if "--name" in c else c[c.index("--path") + 1]) for c in world.calls if c[0] == "ssm"]
    assert ssm[:4] == [("ssm put-parameter", written[0]), ("ssm get-parameters-by-path", barrier.FENCES),
                       ("ssm get-parameters-by-path", barrier.RECORD), ("ssm get-parameters-by-path", barrier.SEEN)]
    assert ("ssm delete-parameter", written[0]) in ssm and re.fullmatch(r"\d{8}T\d{6}Z-\d+-[0-9a-f]{12}", written[0].rsplit("/", 1)[1])
    assert world.prove()[0]["on_release"] == 1    # the seen task is written once: the second run writes only its fence
    assert [c[c.index("--name") + 1] for c in world.calls if c[:2] == ["ssm", "put-parameter"]].count(f"/testrobin/cutover/seen-tasks/{2:032x}") == 1
    assert [c[c.index("--desired-status") + 1] for c in world.calls if c[:2] == ["ecs", "list-tasks"]][:2] == ["RUNNING", "STOPPED"]


def test_the_rule_for_a_task_ecs_no_longer_knows_is_the_sweeps():
    assert (barrier.MISSING_CHECKS, barrier.MISSING_SPAN_S) == (run_owner.MISSING_CHECKS, run_owner.MISSING_SPAN_S)
    account = "123456789012"
    assert barrier.task_form(account).fullmatch(arn(5)) and run_owner.TASK_ARN.fullmatch(arn(5))


# --- 1. the release, not a revision number -----------------------------------------------------------------------------------
@pytest.mark.parametrize("bend, digest, why", [
    (lambda w: None, "testrobin:arm64-test", "was not given as sha256:<64 hex>"),
    (lambda w: None, OLD, "the registry holds no image of that digest"),
    (lambda w: w.fail.update({"ecr describe-images": said("AccessDeniedException", "DescribeImages", "user/ImageNotFoundException")}),
     NEW, "the registry could not be read"),
    (lambda w: w.tags.update({NEW: ["arm64-test"]}), NEW, "does not carry exactly one tag commit-"),          # an older deploy's image
    (lambda w: w.tags.update({NEW: [f"commit-{GOOD_COMMIT}-dirty"]}), NEW, "does not carry exactly one tag commit-"),
    (lambda w: w.tags.update({NEW: [f"commit-{GOOD_COMMIT}", "commit-" + "d" * 40]}), NEW, "does not carry exactly one tag commit-"),
    (lambda w: w.tags.update({NEW: [f"commit-{GOOD_COMMIT}", f"commit-{GOOD_COMMIT}-dirty"]}), NEW, "does not carry exactly one tag commit-"),
    (lambda w: w.commits.clear(), NEW, "this clone does not have the commit the image was built from"),
    (lambda w: w.commits.update({GOOD_COMMIT: 1}), NEW, "does not hold clause 6a"),                          # a redeploy of the old image
    (lambda w: w.commits.update({GOOD_COMMIT: 128}), NEW, "could not be told from this clone"),
])
def test_an_image_that_cannot_be_tied_to_a_build_with_clause_6a_is_refused_before_anything_else(world, bend, digest, why):
    bend(world)
    assert why in world.refused(digest)
    assert not [c for c in world.calls if c[0] in ("ecs", "ssm")]       # nothing else was even read


# --- 2. it is serving -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bend, why", [
    (lambda w: w.service["deployments"].append({"status": "ACTIVE", "rolloutState": "COMPLETED"}), "has 2 deployments"),
    (lambda w: w.service["deployments"][0].update(rolloutState="IN_PROGRESS"), "has not completed (IN_PROGRESS)"),
    (lambda w: w.service.update(runningCount=0), "not running as desired (desired 1, running 0, pending 0)"),
    (lambda w: w.service.update(pendingCount=1), "not running as desired"),
    (lambda w: w.service.update(desiredCount=0, runningCount=0), "not running as desired"),
    (lambda w: w.service.update(status="DRAINING"), "the service is not active (DRAINING)"),
    (lambda w: w.service.update(runningCount=True), "task counts are unreadable"),
    (lambda w: w.fail.update({"ecs describe-services": said("AccessDeniedException", "DescribeServices")}), "the service could not be read"),
    (lambda w: w.fail.update({"ecs describe-services": (0, "not json", "")}), "the answer is not a JSON object"),
])
def test_a_service_that_is_not_one_completed_running_deployment_is_refused(world, bend, why):
    bend(world)
    assert why in world.refused()


def test_a_completed_deployment_with_no_task_of_the_service_on_the_image_is_not_a_pass(world):
    world.tasks[arn(2)] = world.task("RUNNING", "RUNNING", NEW, group="family:testrobin-legacy-x")   # the step's own task
    assert "no task of the service is running the image" in world.refused()
    world.tasks[arn(2)] = world.task("RUNNING", "PENDING", NEW)                                       # of the service, not running yet
    assert "no task of the service is running the image" in world.refused()


# --- 3. every old writer is known and ended ---------------------------------------------------------------------------------
def test_a_task_on_another_image_that_is_not_stopped_is_written_down_and_refuses(world):
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD, group="family:something")
    world.tasks[arn(4)] = world.task("STOPPED", "DEACTIVATING", OLD)
    why = world.refused()
    assert f"task {3:032x} runs another image and is RUNNING" in why and f"task {4:032x} runs another image and is DEACTIVATING" in why
    assert world.params[f"/testrobin/cutover/old-tasks/{3:032x}"] == {"Value": arn(3), "Type": "String"}
    assert f"/testrobin/cutover/old-tasks/{4:032x}" in world.params
    assert len([n for n in world.params if "/old-tasks/" in n]) == 3
    world.tasks[arn(3)]["last"] = world.tasks[arn(4)]["last"] = "STOPPED"     # they stop: the next run proves all three
    assert world.prove()[0]["stopped"] == 3


@pytest.mark.parametrize("task, why", [
    ({"desired": "RUNNING", "last": "PROVISIONING", "group": "service:testrobin", "digests": [None]}, "its image cannot be read yet (last status PROVISIONING)"),
    ({"desired": "RUNNING", "last": "PENDING", "group": "service:testrobin", "digests": []}, "its image cannot be read yet"),
    ({"desired": "RUNNING", "last": "RUNNING", "group": "x", "digests": [NEW, None]}, "its image cannot be read yet"),
    ({"desired": "RUNNING", "last": None, "reason": "MISSING"}, "ECS lists it and cannot describe it (MISSING)"),
])
def test_a_task_that_cannot_be_judged_refuses_and_is_remembered_apart_from_the_old_tasks(world, task, why):
    world.tasks[arn(3)] = task
    assert why in world.refused() and "run this again" in world.refused()
    assert f"/testrobin/cutover/seen-tasks/{3:032x}" in world.seen()              # not among the old tasks: it may be the release's
    assert f"/testrobin/cutover/old-tasks/{3:032x}" not in world.params


def test_a_task_seen_once_is_asked_about_by_name_when_no_listing_shows_it_any_more(world):
    """Seen being started, refused; then running the old image and in no listing."""
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "PROVISIONING", "group": "service:testrobin", "digests": [None]}
    assert "its image cannot be read yet" in world.refused()
    world.tasks[arn(3)] = {"desired": "in no listing", "last": "RUNNING", "group": "service:testrobin", "digests": [OLD]}
    why = world.refused()
    assert f"task {3:032x} runs another image and is RUNNING" in why
    assert f"/testrobin/cutover/old-tasks/{3:032x}" in world.params               # now known as an old task, for good
    world.tasks[arn(3)]["last"] = "STOPPED"
    assert world.prove()[0]["stopped"] == 2


@pytest.mark.parametrize("later, counts", [
    ({"desired": "RUNNING", "last": "RUNNING", "group": "family:something", "digests": [NEW]}, {"stopped": 1, "gone": 0, "on_release": 2}),
    ({"desired": "STOPPED", "last": "STOPPED", "group": "x", "digests": [None]}, {"stopped": 2, "gone": 0, "on_release": 1}),
    (None, {"stopped": 1, "gone": 1, "on_release": 1}),      # (the service's own task is the one on the release in each case)
])
def test_a_seen_task_is_settled_by_the_releases_image_by_stopped_or_by_the_rule_for_a_task_ecs_forgot(world, later, counts):
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "PENDING", "group": "x", "digests": []}
    world.refused()
    world.tasks[arn(3)] = later
    proved = world.prove()[0]
    assert {k: proved[k] for k in counts} == counts and f"/testrobin/cutover/seen-tasks/{3:032x}" in world.seen()


@pytest.mark.parametrize("failing", ["ecs describe-tasks", "the STOPPED listing"])
def test_a_task_a_listing_showed_is_written_down_although_a_later_read_fails(world, failing):
    """Listed, then the next read fails; on the retry no listing shows it."""
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    if failing == "ecs describe-tasks":
        world.fail[failing] = said("ServerException", "DescribeTasks")
    else:
        real = world.aws
        world.aws = lambda *a: said("ServerException", "ListTasks") if a[:2] == ("ecs", "list-tasks") and "STOPPED" in a else real(*a)
        barrier.aws = world.aws
    assert "could not be read" in world.refused()
    assert f"/testrobin/cutover/seen-tasks/{3:032x}" in world.seen()          # known before the read that failed
    world.fail.clear()
    if failing != "ecs describe-tasks":
        barrier.aws = real
        world.aws = real
    world.tasks[arn(3)] = {"desired": "in no listing", "last": "RUNNING", "group": "x", "digests": [OLD]}
    assert f"task {3:032x} runs another image and is RUNNING" in world.refused()


def test_a_seen_task_counts_only_by_what_it_reports_when_it_is_asked_again(world):
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "PENDING", "group": "x", "digests": []}
    world.refused()
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "RUNNING", "group": "x", "digests": [NEW]}
    world.later = {world.describes + 2: {arn(3): {"desired": "RUNNING", "last": "RUNNING", "group": "x", "digests": [OLD]}}}   # another image by the last asking
    assert f"a task seen earlier is neither stopped nor shown to run the release (task {3:032x}, last status RUNNING)" in world.refused()


def test_a_seen_task_that_still_cannot_be_judged_keeps_refusing(world):
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "PENDING", "group": "x", "digests": []}
    world.refused()
    world.tasks[arn(3)] = {"desired": "in no listing", "last": "ACTIVATING", "group": "x", "digests": [None]}
    assert "its image cannot be read yet (last status ACTIVATING)" in world.refused()


def test_one_task_on_the_image_is_no_proof_about_the_others_the_service_says_are_running(world):
    """Regression case."""
    world.service.update(desiredCount=2, runningCount=2)
    assert "the service says 2 task(s) are running, and 1 of its tasks were found running the image" in world.refused()
    world.tasks[arn(5)] = world.task("RUNNING", "RUNNING", NEW)
    assert world.prove()[0]["serving"] == 2


def test_a_run_that_only_reads_writes_nothing_down_and_says_so(world):
    """The step's --check."""
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    world.tasks[arn(4)] = {"desired": "RUNNING", "last": "PENDING", "group": "x", "digests": []}
    before = dict(world.params)
    with pytest.raises(barrier.Refused):
        lines = []
        barrier.prove(ACCOUNT, NEW, ROOT, say=lines.append, sleep=world.sleep, clock=lambda: world.now, write=False)
    assert world.params == before and not [c for c in world.calls if c[:2] == ["ssm", "put-parameter"]]
    said = [line for line in lines if line.startswith("NOT written down (this run only reads): task")]
    assert len(said) == 4 and len([line for line in said if "was listed and is in no record yet" in line]) == 3


def test_no_old_task_is_a_pass_only_with_the_deploys_note_that_it_found_none(world):
    """An empty snapshot is told from no snapshot."""
    world.params.clear()
    world.tasks.pop(arn(1))
    assert "the deploy that replaced the old release left no snapshot" in world.refused()
    world.params["/testrobin/cutover/snapshots/20261126T120000Z-1"] = {"Value": barrier.NOTE, "Type": "String"}
    assert world.prove()[0] == {"commit": GOOD_COMMIT, "serving": 1, "stopped": 0, "gone": 0, "on_release": 1}


@pytest.mark.parametrize("name, entry", [
    ("20261126T120100Z-2", {"Value": "0 tasks not stopped", "Type": "String"}),          # not the deploy's sentence
    ("20261126T120100Z-2", {"Value": "", "Type": "String"}),
    ("20261126T120100Z-2", {"Value": "x\n" + barrier.NOTE, "Type": "String"}),            # the sentence inside another value
    ("20261126T120100Z-2", {"Value": barrier.NOTE, "Type": "SecureString"}),
    ("odd", {"Value": barrier.NOTE, "Type": "String"}),                                   # not named by a time and a process
])
def test_only_the_deploys_own_note_is_a_snapshot_note(world, name, entry):
    """The note is recognised by its name, type and whole
    value, not counted as any entry under the path; one entry that is not such a note and no note is trusted."""
    world.params.clear()
    world.tasks.pop(arn(1))
    world.params["/testrobin/cutover/snapshots/20261126T120000Z-1"] = {"Value": barrier.NOTE, "Type": "String"}
    world.prove()
    world.params[f"/testrobin/cutover/snapshots/{name}"] = entry
    assert "hold an entry that is not such a note" in world.refused()


def test_the_barriers_note_is_the_one_the_deploy_writes():
    """The producer and the consumer of the snapshot note hold the same sentence and the same form of name: the
    deploy script's own put-parameter is read for both."""
    deploy = (ROOT / "deploy/aws/deploy-fargate.sh").read_text()
    assert deploy.count(f'--value "{barrier.NOTE}"') == 1
    assert deploy.count('--name "${CUTOVER}/snapshots/$(date -u +%Y%m%dT%H%M%SZ)-$$" --type String --no-overwrite') == 1
    assert 'CUTOVER="/${PROJECT}/cutover"' in deploy and barrier.SNAPSHOTS == f"/{barrier.PROJECT}/cutover/snapshots"
    assert barrier.NOTE_NAME.fullmatch("20261126T142500Z-4711") and not barrier.NOTE_NAME.fullmatch("20261126T142500Z-")


def test_a_task_with_one_container_on_another_image_is_an_old_task(world):
    world.tasks[arn(3)] = {"desired": "RUNNING", "last": "RUNNING", "group": "service:testrobin", "digests": [NEW, OLD]}
    assert "runs another image and is RUNNING" in world.refused() and f"/testrobin/cutover/old-tasks/{3:032x}" in world.params


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.fail.update({"ecs list-tasks": said("ServerException", "ListTasks")}), "the cluster's tasks (desired RUNNING) could not be read"),
    (lambda w: w.fail.update({"ecs list-tasks": (0, json.dumps({"taskArns": [arn(2)], "nextToken": "more"}), "")}), "is not whole"),
    (lambda w: w.fail.update({"ecs list-tasks": (0, json.dumps({"taskArns": [arn(2).replace("testrobin/", "other/")]}), "")}), "not a task of this cluster"),
    (lambda w: w.fail.update({"ecs describe-tasks": said("AccessDeniedException", "DescribeTasks")}), "the tasks could not be read"),
    (lambda w: w.tasks.update({arn(3): {"desired": "RUNNING", "last": None, "reason": "SILENT"}}), "gave no clear answer about 1 task(s)"),
    (lambda w: w.fail_named.update({("ssm get-parameters-by-path", barrier.RECORD): said("AccessDeniedException", "GetParametersByPath")}), "the record /testrobin/cutover/old-tasks could not be read"),
    (lambda w: w.fail_named.update({("ssm get-parameters-by-path", barrier.RECORD): (0, json.dumps({"Parameters": [], "NextToken": "more"}), "")}), "the record /testrobin/cutover/old-tasks is not whole"),
    (lambda w: w.fail_named.update({("ssm get-parameters-by-path", barrier.FENCES): (0, json.dumps({"Parameters": [], "NextToken": "more"}), "")}), "the attempts' fences are not whole"),
    (lambda w: w.fail_named.update({("ssm get-parameters-by-path", barrier.FENCES): (0, json.dumps({"Parameters": [{"Name": "/elsewhere", "Value": "x"}]}), "")}), "the attempts' fences hold an entry that cannot be read"),
    (lambda w: w.params.clear(), "the deploy that replaced the old release left no snapshot"),
    (lambda w: w.write(arn(1), Type="SecureString"), "holds an entry that is not a task of this cluster under its own id"),
    (lambda w: w.params.update({"/testrobin/cutover/old-tasks/elsewhere": {"Value": arn(1), "Type": "String"}}), "holds an entry that is not a task"),
    (lambda w: w.params.update({f"/testrobin/cutover/old-tasks/{9:032x}": {"Value": "arn:aws:ecs:us-east-2:999999999999:task/testrobin/" + f"{9:032x}", "Type": "String"}}), "holds an entry that is not a task"),
])
def test_what_is_denied_partial_or_unreadable_proves_nothing(world, bend, why):
    bend(world)
    assert why in world.refused()


def test_an_old_task_that_cannot_be_written_down_is_said_and_a_denial_is_not_taken_for_already_there(world):
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    world.fail_named[("ssm put-parameter", barrier.RECORD)] = said("AccessDeniedException", "PutParameter", "user/ParameterAlreadyExists; An error occurred (ParameterAlreadyExists) when calling the PutParameter operation")
    assert "a task could not be written down (aws: [ERROR]: An error occurred (AccessDeniedException)" in world.refused()
    assert f"/testrobin/cutover/seen-tasks/{3:032x}" in world.params and world.fences() == []   # seen, so not lost
    world.fail_named.clear()
    world.write(arn(3))                                   # already there: the same entry, no second write
    assert "runs another image and is RUNNING" in world.refused()
    assert not [c for c in world.calls if c[:2] == ["ssm", "put-parameter"] and c[c.index("--value") + 1] == arn(3)][2:]


# --- the fence: a failed write loses nothing either, and it belongs to one attempt (210d840) -----
OTHERS = "another attempt's fence is raised"


def test_a_task_that_could_not_be_written_down_fences_every_later_run(world):
    """Its reproduction: RUNNING lists task 3 on the old image; its seen-tasks record is throttled; the next run has
    healthy writes and listings that omit task 3, which still runs the old image."""
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    world.fail_named[("ssm put-parameter", barrier.SEEN)] = said("ThrottlingException", "PutParameter")
    with pytest.raises(barrier.NotNoted) as first:
        world.prove()
    left = world.fences()
    assert arn(3) in str(first.value) and "--resolve" in str(first.value) and len(left) == 1 and left[0] in str(first.value)
    assert world.seen() == []
    world.fail_named.clear()
    world.tasks[arn(3)]["desired"] = "HIDDEN"              # no listing shows it any more; it still runs
    looked = len([c for c in world.calls if c[:2] in (["ecs", "list-tasks"], ["ecs", "describe-tasks"])])
    for more in ({}, {"write": False}):
        said_ = world.refused(**more)
        assert OTHERS in said_ and "nothing is proved until that is resolved" in said_
    assert len([c for c in world.calls if c[:2] in (["ecs", "list-tasks"], ["ecs", "describe-tasks"])]) == looked   # no look at all
    assert world.fences() == left                          # the refused runs lowered their own fences and no other
    # resolved by the operator's word (end_legacy_runs.py --resolve): the task named, written down, that fence lowered
    barrier.write_down(arn(3), barrier.SEEN)
    barrier.lower_fence(left[0])
    assert "runs another image and is RUNNING" in world.refused()      # asked about by name, in no listing


def test_a_fence_that_cannot_be_raised_stops_the_run_before_it_looks(world):
    world.fail_named[("ssm put-parameter", barrier.FENCES)] = said("AccessDeniedException", "PutParameter")
    assert "the run's fence could not be raised" in world.refused()
    assert not [c for c in world.calls if c[:2] == ["ecs", "list-tasks"]]
    world.fail_named.clear()
    world.fail["ssm get-parameters-by-path"] = said("AccessDeniedException", "GetParametersByPath")
    assert "the attempts' fences could not be read" in world.refused()
    assert world.fences() == [] and not [c for c in world.calls if c[:2] == ["ecs", "list-tasks"]]   # its own is lowered again


@pytest.mark.parametrize("failing", ["ecs list-tasks", "ecs describe-tasks"])
def test_a_refusal_with_everything_written_down_lowers_the_fence(world, failing):
    world.fail[failing] = said("ServerException", "ListTasks")
    world.refused()
    assert world.fences() == []
    world.fail.clear()
    assert world.prove()[0]["on_release"] == 1


def test_a_fence_that_cannot_be_lowered_stays_and_says_how_it_is_lowered(world):
    world.fail["ssm delete-parameter"] = said("ThrottlingException", "DeleteParameter")
    with pytest.raises(barrier.NotNoted) as left:
        world.prove()
    assert "could not be lowered" in str(left.value) and "--resolve" in str(left.value) and len(world.fences()) == 1
    assert len([c for c in world.calls if c[:2] == ["ssm", "delete-parameter"]]) == 3
    world.fail.clear()
    assert OTHERS in world.refused()


def test_a_run_that_is_cut_off_leaves_its_fence_raised(world, monkeypatch):
    def cut(*args):
        if args[:2] == ("ecs", "describe-tasks"):
            raise KeyboardInterrupt
        return world.aws(*args)
    monkeypatch.setattr(barrier, "aws", cut)
    with pytest.raises(KeyboardInterrupt):
        world.prove()
    monkeypatch.setattr(barrier, "aws", world.aws)
    assert len(world.fences()) == 1 and OTHERS in world.refused()


def test_the_tasks_of_an_answer_that_is_then_refused_are_written_down_first(world):
    """A page that is not the whole listing, or an answer with one entry that is no task: what it names is seen."""
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    world.fail["ecs list-tasks"] = (0, json.dumps({"taskArns": [arn(3)], "nextToken": "more"}), "")
    assert "is not whole" in world.refused() and world.seen() == [f"/testrobin/cutover/seen-tasks/{3:032x}"]
    world.fail["ecs list-tasks"] = (0, json.dumps({"taskArns": [arn(4), "not-a-task"]}), "")
    assert "not a task of this cluster" in world.refused() and f"/testrobin/cutover/seen-tasks/{4:032x}" in world.seen()
    assert world.fences() == []


def test_the_records_are_read_under_the_fence_never_from_before_another_attempt(world, monkeypatch):
    """B reads the history, A then runs, writes task 3 down as old and refuses, and B
    goes on with its earlier view while its listings omit task 3. Here another attempt's whole run is put between
    B's fence and whatever B reads next: B must judge by what that attempt wrote down."""
    world.tasks[arn(3)] = world.task("RUNNING", "RUNNING", OLD)
    state = {"done": False}

    def with_a_run_in_between(*args):
        if args[:2] == ("ssm", "put-parameter") and args[args.index("--name") + 1].startswith(barrier.FENCES) and not state["done"]:
            state["done"] = True
            monkeypatch.setattr(barrier, "aws", world.aws)
            assert "runs another image and is RUNNING" in world.refused()     # attempt A: sees task 3, writes it down, ends
            world.tasks[arn(3)]["desired"] = "HIDDEN"                           # from now on no listing shows it
            monkeypatch.setattr(barrier, "aws", with_a_run_in_between)
        return world.aws(*args)
    monkeypatch.setattr(barrier, "aws", with_a_run_in_between)
    assert "runs another image and is RUNNING" in world.refused() and state["done"] and world.fences() == []


def test_a_repeated_delete_cannot_lower_another_attempts_fence(world, monkeypatch):
    """A's delete succeeds and its answer is lost; B raises its fence and leaves it raised; A's
    repeated delete must not meet B's fence. Each attempt's fence has a name of its own."""
    answers = {"lost": False, "b": None}

    def lose_the_first_delete(*args):
        if args[:2] == ("ssm", "delete-parameter") and not answers["lost"]:
            answers["lost"] = True
            world.aws(*args)                                                   # deleted, and the answer never arrives
            answers["b"] = barrier.raise_fence()                               # attempt B, later, which then stays raised
            return 1, "", "TimeoutExpired"
        return world.aws(*args)
    monkeypatch.setattr(barrier, "aws", lose_the_first_delete)
    assert world.prove()[0]["on_release"] == 1
    assert world.fences() == [answers["b"]]
    monkeypatch.setattr(barrier, "aws", world.aws)
    assert OTHERS in world.refused()


def test_two_attempts_at_once_both_stand_back(world, monkeypatch):
    """Each raises its own fence first and looks for others after: neither goes on, and each lowers only its own."""
    theirs = f"{barrier.FENCES}/20261126T150000Z-1-aaaaaaaaaaaa"
    world.params[theirs] = {"Value": "20261126T150000Z", "Type": "String"}
    assert OTHERS in world.refused() and world.fences() == [theirs]
    assert not [c for c in world.calls if c[:2] == ["ecs", "list-tasks"]]


def test_an_old_task_still_stopping_is_not_ended(world):
    world.tasks[arn(1)] = world.task("STOPPED", "STOPPING", NEW)       # written down by an earlier deploy; whatever its image
    assert f"an old task has not stopped (task {1:032x}, last status STOPPING)" in world.refused()


def test_a_task_ecs_no_longer_knows_is_gone_only_after_three_askings_over_three_minutes(world):
    world.tasks[arn(1)] = None
    proved, lines = world.prove()
    assert proved["stopped"] == 0 and proved["gone"] == 1 and world.slept == [90.0, 90.0]
    assert "0 stopped as ECS says, 1 no longer known to ECS on 3 askings over 180 s" in " ".join(lines)


def test_one_absence_is_never_an_end(world):
    world.tasks[arn(1)] = None
    world.later = {4: {arn(1): world.task("STOPPED", "RUNNING", OLD)}}   # it drops out of two answers while it lives
    assert f"an old task has not stopped (task {1:032x}, last status RUNNING)" in world.refused()


def test_a_task_missing_once_and_then_stopped_is_stopped(world):
    world.tasks[arn(1)] = None
    world.later = {4: {arn(1): world.task("STOPPED", "STOPPED", OLD)}}   # missing by name and on the first asking, then stopped
    assert world.prove()[0] == {"commit": GOOD_COMMIT, "serving": 1, "stopped": 1, "gone": 0, "on_release": 1} and world.slept == [90.0]


def test_askings_that_do_not_span_the_time_confirm_nothing(world):
    world.tasks[arn(1)] = None
    world.sleep = lambda seconds: world.slept.append(seconds)             # a clock that does not move
    assert "1 written task(s) ECS no longer knows were not confirmed gone over 180 s" in world.refused()
    assert world.slept == [90.0, 90.0]


def test_a_failure_other_than_missing_is_unknown(world):
    world.tasks[arn(1)] = {"desired": "no listing shows it", "last": None, "reason": "ACCESS_DENIED"}
    assert f"ECS could not say whether a written task has stopped (task {1:032x}: ACCESS_DENIED)" in world.refused()


def test_an_errors_code_is_read_from_its_place_and_for_the_operation_asked():
    text = said("AccessDeniedException", "PutParameter", "An error occurred (ParameterAlreadyExists) when calling the PutParameter operation")[2]
    assert barrier.code_of(text, "PutParameter") == "AccessDeniedException"
    assert barrier.code_of(said("ParameterAlreadyExists", "PutParameter")[2], "PutParameter") == "ParameterAlreadyExists"
    assert barrier.code_of(said("ParameterAlreadyExists", "GetParameter")[2], "PutParameter") is None
    assert barrier.code_of("", "PutParameter") is None and barrier.code_of("TimeoutExpired", "PutParameter") is None
