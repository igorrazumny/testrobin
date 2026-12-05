"""REQ-594 phase 2: the deploy guard (deploy/aws/deploy_guard.py, run by deploy-fargate.sh before anything changes;
the protection-on plan, revision 2, section 7; TC-REQ-594-35).

The judgement is tested on records as the reconciler stores them (typed, then read back). The whole deploy runs as
itself against REQ-597's stand-in aws, wrapped by one that answers the guard's reads (ECS and the lifecycle record),
plays the reconciler's run, and records every call, docker's included, so a refusal is shown to change nothing.
"""
import copy
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

from backend.tests.test_req597_deploy_keys import BASE, _FAKE_AWS as FAKE_597, calls, run

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "aws" / "deploy-fargate.sh"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load("deploy_guard", ROOT / "deploy" / "aws" / "deploy_guard.py")
rec = _load("reconciler", ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py")
TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:58"
IDLE = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}


def observation(work=None, status=200, identity=True, service_error=None, item="present"):
    """A dry-run record without its time, as the reconciler's run() builds it."""
    service = {"error": service_error} if service_error else {
        "desired": 1, "running": 1, "pending": 0, "task_definition": TD, "deployments": 1}
    return {"mode": "dry run", "would": "nothing", "why": "x", "email_igor": False, "unknown_since": None,
            "alerted": False,
            "awake": None if service_error else {"identity": identity, "routing": None, "public_ready": True,
                                                 "proven": False, "why": "x"},
            "observed": {"item": item, "state": None, "service": service, "tasks": [],
                         "app": {"asked": True, "error": None, "quiescence_status": status, "quiescent": False,
                                 "idle_seconds": 10, "work": copy.deepcopy(IDLE) if work is None else work,
                                 "ready": True, "protection": {"mode": "off"}}}}


def stored(record):
    """The record as the guard reads it back: the reconciler's typed() form, through the guard's own plain()."""
    return guard.plain(rec.typed(record))


SENT, RECEIVED = 1_731_260_000.0, 1_731_260_002.0


def judged(record, before=None, at=SENT + 1):
    return guard.judge(stored(before) if before else None, stored(dict(record, at=at)), SENT, RECEIVED)


# --- the judgement ---------------------------------------------------------------------------------------------

def test_a_positive_record_goes_on():
    assert judged(observation()) == ("go", "no admission held, no browser reserved, no run task")


@pytest.mark.parametrize("work, named", [({"admission_held": True, "browser_reserved": False, "run_tasks": 0}, "admission_held true"),
                                         ({"admission_held": False, "browser_reserved": True, "run_tasks": 0}, "browser_reserved true"),
                                         ({"admission_held": False, "browser_reserved": False, "run_tasks": 2}, "run_tasks 2")])
def test_work_is_named(work, named):
    verdict, why = judged(observation(work=work))
    assert verdict == "work" and named in why


@pytest.mark.parametrize("record, said", [
    (observation(status=403), "quiescence answered 403"),                   # the firewall refusing (G1's scenario)
    (observation(status=None), "quiescence answered None"),                 # a silent control path
    (observation(identity=None), "not one attributable task"),              # an overlap or a deployment
    (observation(identity=False), "not one attributable task"),
    (observation(service_error="Unknown: per-task failures"), "did not read the item and ECS"),
    (observation(item="ConnectionError"), "did not read the item and ECS"),
])
def test_an_incomplete_observation_is_unknown(record, said):
    verdict, why = judged(record)
    assert verdict == "unknown" and said in why


@pytest.mark.parametrize("work", [
    {"admission_held": False, "browser_reserved": False},                                       # a count missing
    dict(IDLE, evidence_saving=False),                                                           # another count
    dict(IDLE, run_tasks=-1), dict(IDLE, run_tasks=0.0), dict(IDLE, run_tasks=None),
    dict(IDLE, run_tasks="0"), dict(IDLE, run_tasks=False),                                      # not a whole number
    dict(IDLE, admission_held=0), dict(IDLE, browser_reserved=None),                             # not a flag
    None, [],
])
def test_counts_missing_or_malformed_are_unknown_never_zero(work):
    record = observation()
    record["observed"]["app"]["work"] = work
    verdict, why = judged(record)
    assert verdict == "unknown" and "work counts are missing or malformed" in why


def test_the_record_must_be_new_and_timed_between_send_and_receive():
    """G4 with a record the run did not write, or one whose time lies more than 30 s outside
    this machine's send and receive times, is unknown; the edges of the window count."""
    old = dict(observation(), at=SENT - 60)
    assert judged(observation(), before=old, at=SENT - 60)[0] == "unknown"                        # the same record
    assert "stored no new record" in judged(observation(), before=old, at=SENT - 61)[1]          # an older one
    for at, verdict in ((SENT - 30, "go"), (SENT - 31, "unknown"), (RECEIVED + 30, "go"), (RECEIVED + 31, "unknown")):
        assert judged(observation(), at=at)[0] == verdict, at
    assert "clock is off" in judged(observation(), at=RECEIVED + 31)[1]
    for at in (float("nan"), float("inf"), None, "now", True):
        record = dict(observation(), at=at)
        assert guard.judge(None, record, SENT, RECEIVED)[0] == "unknown", at
    assert guard.judge(None, None, SENT, RECEIVED)[0] == "unknown"


@pytest.mark.parametrize("rc, out, err, kind", [
    (0, json.dumps({"services": [], "failures": [{"arn": "x", "reason": "MISSING"}]}), "", "none"),
    (0, json.dumps({"services": [{"status": "INACTIVE", "runningCount": 0}], "failures": []}), "", "none"),
    (254, "", "An error occurred (ClusterNotFoundException) when calling the DescribeServices operation", "none"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": 0}], "failures": []}), "", "idle"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": 1}], "failures": []}), "", "running"),
    (254, "", "An error occurred (AccessDeniedException) when calling the DescribeServices operation", "unknown"),
    (254, "", "An error occurred (ThrottlingException): Rate exceeded", "unknown"),
    (0, json.dumps({"services": [], "failures": [{"arn": "x", "reason": "INTERNAL"}]}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": 1}, {"status": "ACTIVE", "runningCount": 0}],
                    "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": "1"}], "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "ACTIVE"}], "failures": []}), "", "unknown"),
    (0, "ACTIVE", "", "unknown"),
    (0, "[]", "", "unknown"),
    # Nothing here is ECS's explicit word that no task runs
    (0, "{}", "", "unknown"),
    (0, json.dumps({"services": None, "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [], "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": 0}]}), "", "unknown"),   # T2: no list of failures
    (0, json.dumps({"services": [{"runningCount": 1}], "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "OTHER", "runningCount": 1}], "failures": []}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "ACTIVE", "runningCount": 0}], "failures": [{"reason": "MISSING"}]}), "", "unknown"),
    (0, json.dumps({"services": [{"status": "DRAINING", "runningCount": 1}], "failures": []}), "", "running"),
    (0, json.dumps({"services": [{"status": "DRAINING", "runningCount": 0}], "failures": []}), "", "idle"),
    (0, json.dumps({"services": [{"status": "INACTIVE", "runningCount": 1}], "failures": []}), "", "running"),
])
def test_only_ecss_explicit_answers_mean_that_nothing_runs(rc, out, err, kind):
    """G2 with no service, no cluster or no running task ends no run; a failed, partial or
    unreadable answer is unknown, never "no service"."""
    assert guard.service_state(rc, out, err)[0] == kind


# --- the whole deploy --------------------------------------------------------------------------------------------

_WRAP = r'''#!/usr/bin/env python3
import json, os, sys, time
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2])
def arg(f): return a[a.index(f) + 1] if f in a else None
def typed(v):
    if v is None: return {"NULL": True}
    if isinstance(v, bool): return {"BOOL": v}
    if isinstance(v, (int, float)): return {"N": repr(v)}
    if isinstance(v, str): return {"S": v}
    if isinstance(v, dict): return {"M": {k: typed(x) for k, x in v.items()}}
    return {"L": [typed(x) for x in v]}
P = os.path.join(D, "guard.json"); S = json.load(open(P))
def log():
    with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\n")
def fail(msg): sys.stderr.write(msg + "\n"); sys.exit(254)
if cmd == "ecs describe-services" and arg("--output") == "json":
    log()
    if S["ecs"] == "fail": fail("An error occurred (AccessDeniedException) when calling the DescribeServices operation")
    if S["ecs"] == "nocluster": fail("An error occurred (ClusterNotFoundException) when calling the DescribeServices operation")
    if S.get("ecs_json") is not None: print(S["ecs_json"]); sys.exit(0)   # any answer a test gives
    if S.get("ecs_bytes"): sys.stdout.buffer.write(b"\xff\xfe not text\n"); sys.exit(0)   # T1: the guard's own failure
    print(json.dumps({"none": {"services": [], "failures": [{"arn": "x", "reason": "MISSING"}]},
                      "idle": {"services": [{"status": "ACTIVE", "runningCount": 0}], "failures": []},
                      "running": {"services": [{"status": "ACTIVE", "runningCount": 1}], "failures": []}}[S["ecs"]]))
elif cmd == "dynamodb get-item":
    log()
    if S.get("table") == "missing": fail("An error occurred (ResourceNotFoundException) when calling the GetItem operation")
    if S.get("record"): print(json.dumps({"Item": {"pk": {"S": "app"}, "dry_run": typed(S["record"])}}))   # else nothing, as the CLI
elif cmd == "lambda invoke":   # the reconciler's run: it stores S["next"], timed by Lambda's clock
    log()
    if S.get("invoke") == "missing": fail("An error occurred (ResourceNotFoundException) when calling the Invoke operation")
    open(a[a.index("--cli-binary-format") + 2], "w").write("{}")
    if S.get("invoke") == "error": print("Unhandled"); sys.exit(0)
    if S.get("next") is not None:
        S["record"] = dict(S["next"], at=time.time() + S.get("lambda_offset", 0)); json.dump(S, open(P, "w"))
    print("None")
elif cmd == "ecr get-login-password": log(); print("pw")
else:
    os.execv(os.path.join(D, "bin", "aws597"), [os.path.join(D, "bin", "aws597")] + a)
'''

_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(["docker"] + sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["push"]:                    # REQ-594 b2.4: a push says the digest of what it pushed
    tag = sys.argv[2].rsplit(":", 1)[1]
    open(os.path.join(D, "pushed.txt"), "a").write(tag + "\n")
    print(tag + ": digest: sha256:" + "5a" * 32 + " size: 1")
'''

CHANGES = {"docker", "ecs register-task-definition", "ecs update-service", "ecs create-service", "logs create-log-group",
           "ecs create-cluster", "ecs put-cluster-capacity-providers", "ecr get-login-password",
           "claim acquire", "claim record", "claim send"}      # REQ-594 b2.4: the claim and the one update through it


@pytest.fixture
def world(tmp_path):
    d = tmp_path / "fake"
    (d / "bin").mkdir(parents=True)
    for name, body in (("aws", _WRAP), ("aws597", FAKE_597), ("docker", _DOCKER), ("sleep", "#!/bin/sh\nexit 0\n"),
                       # the version stamp's commit, the full one for the image's commit tag (REQ-481), and a
                       # tree as committed; /usr/bin/git may be blocked
                       ("git", '#!/bin/sh\ncase "$*" in *--short*) echo abc1234 ;; *rev-parse*) echo ' + "ab" * 20 + ' ;; esac\n')):
        (d / "bin" / name).write_text(body)
        (d / "bin" / name).chmod(0o755)
    return d


def deploy(d, *args, ecs="running", record="old", nxt="positive", **guard_state):
    """Run deploy-fargate.sh; record: the record before the run ("old" or None), nxt: the one the run stores."""
    nexts = {"positive": observation(), "work": observation(work=dict(IDLE, run_tasks=1)),
             "silent": observation(status=403), "overlap": observation(identity=None), None: None}
    state = {"ecs": ecs, "record": dict(observation(), at=1.0) if record == "old" else None, "next": nexts[nxt],
             **guard_state}
    (d / "guard.json").write_text(json.dumps(state))
    return run(d, DEPLOY, *args, ssm=BASE)


def names(d):
    return [c[0] if c[0] == "docker" else " ".join(c[:2]) for c in calls(d)]


def changed(d):
    return [n for n in names(d) if n in CHANGES]


@pytest.mark.parametrize("ecs, said", [("none", "no ECS service yet"), ("nocluster", "no ECS cluster yet"),
                                       ("idle", "the service has no running task")])
def test_no_service_or_no_running_task_goes_on_without_the_reconciler(world, ecs, said):
    r = deploy(world, ecs=ecs, record=None, table="missing", invoke="missing")
    assert r.returncode == 0, r.stderr
    assert f"deploy guard: {said}, so this deploy ends no run." in r.stdout
    assert not {"lambda invoke", "dynamodb get-item"} & set(names(world))
    assert "ecs register-task-definition" in names(world)


def test_a_positive_fresh_record_goes_on_and_says_the_look_is_no_lock(world):
    r = deploy(world)
    assert r.returncode == 0, r.stderr
    assert "shows one task, its quiescence answered, no admission held" in r.stdout
    assert "the look is not a lock" in r.stdout
    assert names(world).count("lambda invoke") == 1 and "claim send" in names(world)


def test_work_refuses_before_anything_changes_even_with_build(world):
    r = deploy(world, "--build", nxt="work")
    assert r.returncode == 1
    assert "a run is in progress" in r.stderr and "run_tasks 1" in r.stderr and "--end-runs" in r.stderr
    assert "Nothing was changed" in r.stderr and changed(world) == []


@pytest.mark.parametrize("state, said", [
    (dict(ecs="fail"), "ECS could not be read"),
    (dict(table="missing"), "the lifecycle table testrobin-lifecycle does not exist"),
    (dict(invoke="missing"), "the reconciler testrobin-lifecycle is not set up"),
    (dict(invoke="error"), "the reconciler's run failed (Unhandled)"),
    (dict(nxt=None), "stored no new record"),
    (dict(lambda_offset=120), "clock is off"),
    (dict(nxt="silent"), "quiescence answered 403"),
    (dict(nxt="overlap"), "not one attributable task"),
])
def test_unknown_refuses_with_its_cause_and_the_status_before_the_override(world, state, said):
    """G6: the cause first, then make setup-lifecycle ARGS=--status, and only then --end-runs."""
    r = deploy(world, **state)
    assert r.returncode == 1 and said in r.stderr, r.stderr
    assert r.stderr.index("cannot tell") < r.stderr.index("make setup-lifecycle ARGS=--status") < r.stderr.index("--end-runs")
    assert changed(world) == []


@pytest.mark.parametrize("state, saw", [(dict(nxt="work"), "a run is in progress"),
                                        (dict(nxt="silent"), "unknown: the app's control path did not answer"),
                                        (dict(ecs="fail"), "unknown: ECS could not be read")])
def test_end_runs_goes_on_and_prints_what_it_saw(world, state, saw):
    """Unknown is printed as unknown, with the statement that a run may be ended."""
    r = deploy(world, "--end-runs", **state)
    assert r.returncode == 0, r.stderr
    assert f"deploy guard: --end-runs: {saw}" in r.stdout and "a run in progress may be ended" in r.stdout
    assert "ecs register-task-definition" in names(world)


def test_the_guard_comes_before_every_change(world):
    """Before the build, the push, the log group and cluster, the task definition and the
    service, also with --build."""
    r = deploy(world, "--build")
    assert r.returncode == 0, r.stderr
    every = calls(world)
    looks = [i for i, c in enumerate(every) if c[:2] in (["lambda", "invoke"], ["dynamodb", "get-item"])
             or (c[:2] == ["ecs", "describe-services"] and "json" in c)]   # the guard's reads, not the update's status
    first_change = min(i for i, n in enumerate(names(world)) if n in CHANGES)
    assert len(looks) == 4 and max(looks) < first_change, every


def test_make_deploy_app_is_the_only_way_the_makefile_deploys_and_it_runs_the_script():
    """G3: the guard sits in the script, which every deploy entry runs."""
    makefile = (ROOT / "Makefile").read_text()
    lines = [line.strip() for line in makefile.splitlines() if "deploy-fargate.sh" in line and not line.lstrip().startswith("#")]
    assert lines == ["bash deploy/aws/deploy-fargate.sh $(ARGS)"]
    script = DEPLOY.read_text()
    guard_at = script.index('"${GUARD[@]}" || exit 1')
    for change in ('"${CLAIM[@]}" acquire', 'docker build', 'docker push', 'aws logs create-log-group', 'aws ecs create-cluster',
                   'aws ecs register-task-definition', '"${CLAIM[@]}" send'):
        assert guard_at < script.index(change), change
    assert "aws ecs update-service" not in script and "aws ecs create-service" not in script      # REQ-594 b2.4
    assert re.search(r"--end-runs\) END_RUNS=1 ;;", script)


@pytest.mark.parametrize("answer", ["{}", json.dumps({"services": None, "failures": []}),
                                    json.dumps({"services": [], "failures": []}),
                                    json.dumps({"services": [{"status": "OTHER", "runningCount": 1}], "failures": []})])
def test_an_incomplete_ecs_answer_refuses_before_anything_changes(world, answer):
    """An answer that is not ECS's explicit word never skips the look; it is unknown,
    refuses without --end-runs with nothing changed, also with --build, and is printed as unknown with --end-runs."""
    r = deploy(world, "--build", ecs_json=answer)
    assert r.returncode == 1 and "cannot tell whether a run is in progress" in r.stderr
    assert changed(world) == [] and "lambda invoke" not in names(world)
    r = deploy(world, "--end-runs", ecs_json=answer)
    assert r.returncode == 0 and "deploy guard: --end-runs: unknown:" in r.stdout


def test_a_draining_service_with_a_running_task_is_looked_at(world):
    """DG1: DRAINING with a running task is running, so the reconciler is asked; its record, which then has no service it
    can attribute, refuses (the reconciler reads only one ACTIVE service)."""
    draining = json.dumps({"services": [{"status": "DRAINING", "runningCount": 1}], "failures": []})
    world_record = observation(service_error="Unknown: the service is missing or its read failed")
    state = {"ecs": "running", "ecs_json": draining, "record": dict(observation(), at=1.0), "next": world_record}
    (world / "guard.json").write_text(json.dumps(state))
    r = run(world, DEPLOY, "--build", ssm=BASE)
    assert r.returncode == 1 and "did not read the item and ECS" in r.stderr
    assert names(world).count("lambda invoke") == 1 and changed(world) == []


# --- more cases ---------------------------------------------------------------------

def test_a_record_timed_beyond_any_date_refuses_with_its_cause(world):
    """A record timed far outside what a date can hold used to make the guard fail before it named the
    cause, with no way on even with --end-runs. It is this machine's clock off, like any record outside the window."""
    r = deploy(world, "--build", lambda_offset=1e12)
    assert r.returncode == 1 and "clock is off" in r.stderr and "guard itself failed" not in r.stderr, r.stderr
    assert r.stderr.index("cannot tell") < r.stderr.index("make setup-lifecycle ARGS=--status") < r.stderr.index("--end-runs")
    assert changed(world) == []
    r = deploy(world, "--end-runs", lambda_offset=1e12)
    assert r.returncode == 0 and "deploy guard: --end-runs: unknown: the record's time is" in r.stdout, r.stderr


@pytest.mark.parametrize("error", [RuntimeError, KeyError, TypeError, UnicodeDecodeError])
def test_the_guards_own_failure_is_unknown_and_never_no_work(monkeypatch, capsys, error):
    """A defect of the guard refuses with its cause, the status command and then the override; --end-runs goes on
    and says so, so a deploy, an urgent fix included, is never stuck behind it with no way on. T3: any exception."""
    def defect(*args):
        raise error("utf-8", b"\xff", 0, 1, "invalid") if error is UnicodeDecodeError else error("a defect")
    monkeypatch.setattr(guard, "aws", defect)
    name = error.__name__
    assert guard.entry(["testrobin", "us-east-2"]) == 1
    err = capsys.readouterr().err
    assert f"cannot tell whether a run is in progress: the guard itself failed ({name})" in err
    assert err.index("the guard itself failed") < err.index("make setup-lifecycle ARGS=--status") < err.index("--end-runs")
    assert guard.entry(["testrobin", "us-east-2", "--end-runs"]) == 0
    out = capsys.readouterr().out
    assert f"--end-runs: unknown: the guard itself failed ({name})" in out and "a run in progress may be ended" in out


@pytest.mark.parametrize("argv", [[], ["testrobin"], ["testrobin", "us-east-2", "--force"],
                                  ["testrobin", "us-east-2", "--end-runs", "extra"]])
def test_wrong_arguments_refuse_and_ask_nothing(monkeypatch, capsys, argv):
    """A gap on 6073cc4: wrong arguments refuse, before any read."""
    asked = []
    monkeypatch.setattr(guard, "aws", lambda *a: asked.append(a) or (1, "", "not expected"))
    assert guard.entry(argv) == 1 and asked == []
    assert "usage: deploy_guard.py PROJECT REGION [--end-runs]" in capsys.readouterr().err


def test_both_reads_of_the_record_are_consistent(world):
    """A gap on 6073cc4: the record is read with a consistent read, before and after the run, so the read after the
    run sees what that run wrote."""
    assert deploy(world).returncode == 0
    reads = [c for c in calls(world) if c[:2] == ["dynamodb", "get-item"]]
    assert len(reads) == 2 and all("--consistent-read" in c for c in reads), reads


def test_without_python3_the_deploy_stops_before_anything_changes(world, tmp_path):
    """A gap on 6073cc4: with no python3 on PATH the deploy stops, and never goes on unguarded. PATH holds every tool
    of /usr/bin and /bin except python, and the stand-ins run under this interpreter by its own path."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for folder in ("/usr/bin", "/bin"):
        for item in os.scandir(folder):
            if not item.name.startswith("python") and not os.path.lexists(tools / item.name):
                (tools / item.name).symlink_to(item.path)
    for name in ("aws", "aws597", "docker"):
        script = world / "bin" / name
        script.write_text(script.read_text().replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
    state = {"ecs": "running", "record": dict(observation(), at=1.0), "next": observation()}
    (world / "guard.json").write_text(json.dumps(state))
    r = run(world, DEPLOY, "--build", ssm=BASE, PATH=f"{world / 'bin'}:{tools}")
    assert r.returncode == 1 and "python3 is needed for the deploy guard" in r.stderr, r.stderr
    assert changed(world) == [] and "pre-flight OK" not in r.stdout      # since b2.4 the pre-flight reads the TLS pair's metadata with python3


def test_the_script_runs_the_last_guard_so_its_own_failure_refuses_before_anything_changes(world):
    """ECS answers bytes that are no text, so the guard's own code fails inside the whole deploy. The
    script must run entry(), not main(): a refusal with its cause and no traceback, and --end-runs goes on."""
    r = deploy(world, ecs_bytes=True)
    assert r.returncode != 0 and "the guard itself failed (UnicodeDecodeError)" in r.stderr, r.stderr
    assert "Traceback" not in r.stderr and changed(world) == []
    (world / "calls.jsonl").unlink()
    r = deploy(world, "--end-runs", ecs_bytes=True)
    assert r.returncode == 0 and "--end-runs: unknown: the guard itself failed (UnicodeDecodeError)" in r.stdout, r.stderr
    assert "docker" in names(world) or changed(world)


def test_a_reconciler_that_cannot_load_is_the_guards_own_failure(monkeypatch, capsys, tmp_path):
    """The reconciler's module loads inside entry()'s guard, so a broken copy refuses
    with its cause and --end-runs goes on, never a traceback with no way on."""
    fresh = _load("deploy_guard_w3", ROOT / "deploy" / "aws" / "deploy_guard.py")
    broken = tmp_path / "deploy_guard.py"
    (tmp_path / "lifecycle").mkdir()
    (tmp_path / "lifecycle" / "reconciler.py").write_text("def broken(:\n")
    monkeypatch.setattr(fresh, "__file__", str(broken))
    record = stored(dict(observation(), at=SENT + 1))   # a positive record: judge() reaches the shared judgement
    monkeypatch.setattr(fresh, "look", lambda p, r: (*fresh.judge(None, record, SENT, RECEIVED), None))
    monkeypatch.setattr(fresh, "service_state", lambda *a: ("running", "one task"))
    monkeypatch.setattr(fresh, "aws", lambda *a: (0, "", ""))
    assert fresh.entry(["testrobin", "us-east-2"]) == 1
    assert "the guard itself failed (SyntaxError)" in capsys.readouterr().err
    assert fresh.entry(["testrobin", "us-east-2", "--end-runs"]) == 0
