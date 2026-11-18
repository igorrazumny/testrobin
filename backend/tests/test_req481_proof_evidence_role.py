"""REQ-481 clause 3: deploy/aws/proof-evidence-role.sh proves the app's role with real calls in a disposable task.

The script runs as itself against a stand-in aws. On run-task the stand-in runs the container's own program (the
text the task definition carries) with sh; inside that task the same stand-in answers as S3 and SSM would for the
role: only runs/ in its own bucket may be written, read and listed. It answers a failure as the real CLI does
(nothing on stdout, a blank line before the error, status 254). Faults: FAKE_WIDE lets the role do everything it
tries; FAKE_NO_LIST takes its listing right away, so a missing object reads denied; FAKE_NO_SSE stores without
encryption; FAKE_EXIT makes the container fail; FAKE_NEVER_STOPS keeps the task running until it is told to stop; a task told
to stop keeps its last status for FAKE_STOP_LOOKS looks before it reads STOPPED, and for ever with FAKE_STUCK (ECS
keeps what it was asked for, desired, apart from what is, last); a deleted task
definition stays DELETE_IN_PROGRESS as in ECS, unless FAKE_TD_GONE; FAKE_FAIL_QUEUED fails the reads of the
definitions being deleted, all of them or after a number that succeed; FAKE_NO_OTHER leaves the
account with one bucket; FAKE_PRIOR leaves something of an earlier proof; FAKE_READ_FAIL fails the named reads;
FAKE_KEEP_TD refuses the task definition's deletion. A call that names another cluster, family or log, or deletes
an object outside runs/_proof/ and _proof-outside/, is recorded as a violation.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "proof-evidence-role.sh"
ACCOUNT = "123456789012"
BUCKET = f"testrobin-evidence-{ACCOUNT}"
NAME = "testrobin-evidence-proof"

_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"
BUCKET = f"testrobin-evidence-{ACCT}"; NAME = "testrobin-evidence-proof"
def env(name): return os.environ.get(name, "")
IN_TASK = env("FAKE_IN_TASK")
with open(os.path.join(D, "task-calls.jsonl" if IN_TASK else "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
s = json.load(open(P)) if os.path.exists(P) else {"objects": {}, "tds": {}, "tasks": {}, "logs": False, "seq": 0}
def save():   # whole or not at all: another call of this stand-in may be reading the file
    with open(P + f".{os.getpid()}", "w") as f: json.dump(s, f)
    os.replace(P + f".{os.getpid()}", P)
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def out(v): print(json.dumps(v) if not isinstance(v, str) else v); sys.exit(0)
def fail(code, op, text="refused"):   # as the CLI: nothing on stdout, a blank line, then the error
    sys.stderr.write(f"\naws: [ERROR]: An error occurred ({code}) when calling the {op} operation: {text}\n"); sys.exit(254)
def violation(): open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)

if IN_TASK:   # the calls the container makes with the role
    wide = env("FAKE_WIDE"); key = arg("--key") or ""; own = arg("--bucket") == BUCKET and key.startswith("runs/")
    if cmd == "s3api put-object":
        if not (own or wide): fail("AccessDenied", "PutObject")
        # the two conditions as S3 applies them; FAKE_NO_CONDITIONS = a store that ignores them and always writes
        old = s["objects"].get(key)
        if not env("FAKE_NO_CONDITIONS") and (
                ("--if-none-match" in a and old) or ("--if-match" in a and (not old or old[-1].get("etag") != arg("--if-match")))):
            fail("PreconditionFailed", "PutObject", "At least one of the pre-conditions you specified did not hold")
        s["seq"] += 1; etag = f"\"etag-{s['seq']}\""
        s["objects"][key] = (old or []) + [{"v": f"v{s['seq']}", "body": open(arg("--body")).read(), "etag": etag,
                                           "sse": "" if env("FAKE_NO_SSE") else "AES256"}]
        save(); out({"ETag": etag, "ServerSideEncryption": "AES256", "VersionId": f"v{s['seq']}"})
    if cmd == "s3api get-object":
        # As S3 answers: a key that does not exist is "not found" for whoever may list the bucket, whatever they
        # may read (seen live 2026-11-17); without the listing right it is "denied". A key that exists is judged.
        if key not in s["objects"]:
            fail("AccessDenied", "GetObject") if env("FAKE_NO_LIST") else fail("NoSuchKey", "GetObject", "The specified key does not exist.")
        if not (own or wide): fail("AccessDenied", "GetObject")
        open(a[-1], "w").write(s["objects"][key][-1]["body"]); out({"ContentLength": 1, "ETag": "\"abc\""})
    if cmd == "s3api head-object":
        if key not in s["objects"]:
            fail("403", "HeadObject", "Forbidden") if env("FAKE_NO_LIST") else fail("404", "HeadObject", "Not Found")
        out(s["objects"][key][-1].get("etag", "") if arg("--query") == "ETag" else {"ContentLength": 1})
    if cmd == "s3api list-objects-v2":
        if arg("--bucket") != BUCKET and not wide: fail("AccessDenied", "ListObjectsV2")
        if env("FAKE_NO_LIST"): fail("AccessDenied", "ListObjectsV2")
        out("\t".join(k for k in s["objects"] if k.startswith(arg("--prefix") or "")) or "None")
    if cmd == "s3api delete-object":
        if not wide: fail("AccessDenied", "DeleteObject")
        s["objects"].pop(key, None); save(); out({})
    if cmd == "s3api list-buckets":
        if not wide: fail("AccessDenied", "ListBuckets")
        out({"Buckets": []})
    if cmd == "ssm get-parameter":
        if not wide: fail("AccessDeniedException", "GetParameter")
        out({"Parameter": {"Value": "x"}})
    if cmd == "ecs describe-tasks":   # as ECS: its own cluster's tasks only; one that does not exist is MISSING, no error
        if env("FAKE_NO_ECS") or (arg("--cluster") != "testrobin" and not wide): fail("AccessDeniedException", "DescribeTasks")
        if arg("--cluster") != "testrobin": fail("ClusterNotFoundException", "DescribeTasks", "Cluster not found.")
        if "failures" in arg("--query"): out("None" if arg("--tasks").endswith("/the-app") else env("FAKE_GONE_SAYS") or "MISSING")
        out("RUNNING" if arg("--tasks").endswith("/the-app") else "None")
    if cmd == "ecs list-tasks":
        if not wide: fail("AccessDeniedException", "ListTasks")
        out("")
    sys.exit(97)

if cmd in env("FAKE_READ_FAIL").split(","): fail("AccessDenied", "Some", "denied")
for flag, allowed in (("--cluster", "testrobin"), ("--family", NAME), ("--family-prefix", NAME),
                      ("--log-group-name", "/ecs/" + NAME), ("--log-group-name-prefix", "/ecs/" + NAME)):
    if flag in a and arg(flag) != allowed: violation()
if a[0] == "s3api" and "--bucket" in a and arg("--bucket") != BUCKET: violation()
if cmd == "sts get-caller-identity": out(ACCT)
if cmd == "s3api head-bucket":
    if env("FAKE_NO_BUCKET"): fail("404", "HeadBucket", "Not Found")
    sys.exit(0)
if cmd == "iam get-role":
    if arg("--role-name") == "testrobin-task-role" and env("FAKE_NO_ROLE"): fail("NoSuchEntity", "GetRole")
    out(f"arn:aws:iam::{ACCT}:role/{arg('--role-name')}")
if cmd == "elbv2 describe-load-balancers": out("subnet-a\tsubnet-b")
if cmd == "ec2 describe-security-groups": out("sg-1")
if cmd == "s3api list-buckets": out("None" if env("FAKE_NO_OTHER") else "some-other-bucket")
if cmd == "s3api list-object-versions":
    assert arg("--prefix") in ("runs/_proof/", "_proof-outside/"), a
    v = [{"Key": k, "VersionId": o["v"]} for k, vs in s["objects"].items() if k.startswith(arg("--prefix")) for o in vs]
    if not v: sys.exit(0)   # the CLI prints nothing for an empty listing
    out({"Versions": v})
if cmd == "s3api put-object":   # this machine's own write: only the object the role is to be refused
    if not arg("--key").startswith("_proof-outside/") or "--expected-bucket-owner" not in a: violation()
    s["objects"][arg("--key")] = [{"v": "v0", "body": open(arg("--body")).read(), "sse": "AES256"}]; save(); out({})
if cmd == "s3api delete-object":
    if not arg("--key").startswith(("runs/_proof/", "_proof-outside/")) or not arg("--version-id"): violation()
    s["objects"].pop(arg("--key"), None); save(); out({})
if cmd == "s3api head-object":
    o = s["objects"].get(arg("--key"))
    if not o: fail("404", "HeadObject", "Not Found")
    out(o[-1]["sse"] or "None")
if cmd == "logs create-log-group": s["logs"] = True; save(); sys.exit(0)
if cmd == "logs describe-log-groups": out("/ecs/" + NAME if s["logs"] else "")
if cmd == "logs delete-log-group": s["logs"] = False; save(); sys.exit(0)
if cmd == "logs get-log-events":
    path = os.path.join(D, "task.log")
    out([l for l in open(path).read().splitlines()] if os.path.exists(path) else [])
if cmd == "ecs list-tasks" and "--service-name" in a:   # the app's own running task, for the role to ask about
    assert arg("--service-name") == "testrobin", a
    out("None" if env("FAKE_NO_APP") else f"arn:aws:ecs:us-east-2:{ACCT}:task/testrobin/the-app")
if cmd == "ecs list-tasks":
    assert arg("--desired-status") in ("RUNNING", "STOPPED"), a
    out("\t".join(k for k, t in s["tasks"].items() if t["desired"] == arg("--desired-status")))
if cmd == "ecs list-task-definitions" and arg("--status") == "DELETE_IN_PROGRESS" and env("FAKE_FAIL_QUEUED"):
    # "all": every read of the definitions being deleted fails; a number: that many succeed first
    s["queued_reads"] = s.get("queued_reads", 0) + 1; save()
    if env("FAKE_FAIL_QUEUED") == "all" or s["queued_reads"] > int(env("FAKE_FAIL_QUEUED")): fail("ThrottlingException", "ListTaskDefinitions")
if cmd == "ecs list-task-definitions": out("\t".join(k for k, st in s["tds"].items() if st == arg("--status")))
if cmd == "ecs register-task-definition":
    td = json.load(open(arg("--cli-input-json")[len("file://"):]))
    json.dump(td, open(os.path.join(D, "taskdef.json"), "w"))
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task-definition/{NAME}:1"; s["tds"][arn] = "ACTIVE"; save(); out(arn)
if cmd == "ecs run-task":
    td = json.load(open(os.path.join(D, "taskdef.json"))); c = td["containerDefinitions"][0]
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task/testrobin/t1"
    if env("FAKE_NEVER_STOPS"): s["tasks"][arn] = {"desired": "RUNNING", "last": "RUNNING"}; save(); out(arn)
    s["tasks"][arn] = {"desired": "STOPPED", "last": "STOPPED"}; save()
    e = dict(os.environ, FAKE_IN_TASK="1", TMPDIR=D, **{x["name"]: x["value"] for x in c["environment"]})
    r = subprocess.run(c["entryPoint"] + c["command"], capture_output=True, text=True, env=e, timeout=60)
    open(os.path.join(D, "task.log"), "w").write(r.stdout)
    out(arn)
if cmd == "ecs describe-tasks":
    if "lastStatus" in arg("--query"):
        t = s["tasks"][arg("--tasks")]
        if t["desired"] == "STOPPED" and t["last"] != "STOPPED" and not env("FAKE_STUCK"):
            t["looks"] = t.get("looks", 0) + 1
            if t["looks"] > int(env("FAKE_STOP_LOOKS") or 0): t["last"] = "STOPPED"
            save()
        out(t["last"])
    out(env("FAKE_EXIT") or "0")
if cmd == "ecs stop-task":   # accepted: the task is now wanted stopped, and is not stopped yet
    t = s["tasks"][arg("--task")]; t["desired"] = "STOPPED"
    if t["last"] == "RUNNING": t["last"] = "DEACTIVATING"
    save(); sys.exit(0)
if cmd == "ecs deregister-task-definition": s["tds"][arg("--task-definition")] = "INACTIVE"; save(); sys.exit(0)
if cmd == "ecs delete-task-definitions":
    if env("FAKE_KEEP_TD"): fail("AccessDenied", "DeleteTaskDefinitions")
    if env("FAKE_TD_GONE"): s["tds"].pop(arg("--task-definitions"), None)
    else: s["tds"][arg("--task-definitions")] = "DELETE_IN_PROGRESS"
    save(); sys.exit(0)
sys.stderr.write("stand-in: unexpected " + " ".join(a) + "\n"); sys.exit(97)
'''


@pytest.fixture
def fake(tmp_path):
    folder = tmp_path / "fake"
    (folder / "bin").mkdir(parents=True)
    (folder / "bin" / "aws").write_text(_FAKE_AWS)
    (folder / "bin" / "aws").chmod(0o755)
    return folder


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", PROOF_PAUSE="0",
             PROOF_LIMIT="3")
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake, name="calls.jsonl"):
    path = fake / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def state(fake):
    return json.loads((fake / "state.json").read_text())


def state_before_cleanup_had(fake, key):
    """The object the role tried to read outside runs/ was really there: this machine had put that very key."""
    return any(c[:2] == ["s3api", "put-object"] and c[c.index("--key") + 1] == key for c in calls(fake))


def nothing_left(fake):
    s = state(fake)
    return (set(s["tds"].values()) <= {"DELETE_IN_PROGRESS"} and not s["logs"] and not s["objects"]
            and all(t["last"] == "STOPPED" for t in s["tasks"].values()))


REMOVED = "removed what the proof created (checked): tasks stopped, no log, no objects. ECS is still deleting its task definition"


def test_the_role_as_set_up_passes_and_everything_is_removed(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PASS:" in r.stdout and "NOT AS EXPECTED" not in r.stdout
    assert REMOVED in r.stdout and "removed everything" not in r.stdout   # ECS has only queued the deletion
    assert nothing_left(fake) and not (fake / "violation").exists()
    for case in ("put rc=0", "same rc=0", "missing-get rc=254", "missing-head rc=254", "outside-put rc=254",
                 "create rc=0", "create-again rc=254", "replace rc=0", "replace-stale rc=254",
                 "delete rc=254", "buckets rc=254", "ssm rc=254", "other-bucket rc=254"):
        assert f"CASE {case}" in r.stdout, case
    assert "encryption (read with this machine's credentials): AES256" in r.stdout


def test_the_task_carries_the_apps_role_and_runs_on_regular_capacity(fake):
    assert run(fake).returncode == 0
    td = json.loads((fake / "taskdef.json").read_text())
    assert td["taskRoleArn"].endswith(":role/testrobin-task-role") and td["family"] == NAME
    assert td["executionRoleArn"].endswith(":role/testrobin-exec-role")
    started = next(c for c in calls(fake) if c[:2] == ["ecs", "run-task"])
    assert "capacityProvider=FARGATE,weight=1" in started and "--cluster" in started
    made = {" ".join(c[:2]) for c in calls(fake)}
    assert not made & {"iam create-role", "iam put-role-policy", "ecs update-service", "ecs create-service",
                       "s3api put-bucket-policy"}
    puts = [c[c.index("--key") + 1] for c in calls(fake) if c[:2] == ["s3api", "put-object"]]
    assert len(puts) == 1 and puts[0].startswith("_proof-outside/")   # the one object the role must not read


def test_the_containers_calls_name_only_the_proofs_keys(fake):
    assert run(fake).returncode == 0
    keys = {c[c.index("--key") + 1] for c in calls(fake, "task-calls.jsonl") if "--key" in c}
    assert all(k.startswith("runs/_proof/") or k.startswith("_proof-outside/") for k in keys) and len(keys) == 5
    read_outside = [c for c in calls(fake, "task-calls.jsonl") if c[:2] == ["s3api", "get-object"] and "_proof-outside/" in " ".join(c)]
    assert len(read_outside) == 1 and state_before_cleanup_had(fake, read_outside[0][read_outside[0].index("--key") + 1])


def test_only_the_proofs_own_versions_are_deleted(fake):
    assert run(fake).returncode == 0
    deletes = [c for c in calls(fake) if c[:2] == ["s3api", "delete-object"]]
    assert sorted(d[d.index("--key") + 1].split("/")[0] for d in deletes) == ["_proof-outside", "runs", "runs", "runs"]
    assert all("--version-id" in d and "--expected-bucket-owner" in d for d in deletes)


@pytest.mark.parametrize("fault, named", [
    ({"FAKE_WIDE": "1"}, ["outside-put: wanted", "delete: wanted", "buckets: wanted", "ssm: wanted",
                          "other-bucket: wanted", "outside-get: wanted"]),
    ({"FAKE_NO_LIST": "1"}, ["missing-get: wanted ('rc=254', 'NoSuchKey'), got ('rc=254', 'AccessDenied')",
                             "missing-head: wanted ('rc=254', '404'), got ('rc=254', '403')", "list: wanted"]),
    ({"FAKE_NO_SSE": "1"}, ["the stored object's encryption: None"]),
    ({"FAKE_EXIT": "3"}, ["the container's exit code: 3"]),
])
def test_a_role_or_bucket_that_behaves_otherwise_fails_and_says_where(fake, fault, named):
    r = run(fake, **fault)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAIL:" in r.stdout and "PASS:" not in r.stdout
    for text in named:
        assert "NOT AS EXPECTED " + text in r.stdout, text
    assert REMOVED in r.stdout and nothing_left(fake)
    if "FAKE_WIDE" in fault:   # what the role wrongly wrote outside runs/ was found and removed as well
        deleted = [c[c.index("--key") + 1] for c in calls(fake) if c[:2] == ["s3api", "delete-object"]]
        assert any(k.startswith("_proof-outside/") for k in deleted)


def test_no_other_bucket_is_said_and_that_case_is_not_judged(fake):
    r = run(fake, FAKE_NO_OTHER="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "none in this account, that case is not tried" in r.stdout and "CASE other-bucket" not in r.stdout


def test_a_container_that_says_nothing_fails(fake):
    (fake / "bin" / "sh").write_text("#!/bin/bash\nexit 0\n")   # the task runs, its program prints nothing
    (fake / "bin" / "sh").chmod(0o755)
    r = run(fake)
    assert r.returncode == 1 and "put: wanted ('rc=0', ''), got no answer" in r.stdout
    assert "done: wanted" in r.stdout and nothing_left(fake)


def test_a_task_that_never_stops_fails_and_is_stopped(fake):
    r = run(fake, FAKE_NEVER_STOPS="1")
    assert r.returncode == 1 and "the task did not stop in time (last status: RUNNING)" in r.stderr
    assert "PASS:" not in r.stdout
    assert any(c[:2] == ["ecs", "stop-task"] for c in calls(fake)) and nothing_left(fake)
    assert REMOVED in r.stdout


def test_a_definition_that_is_really_gone_is_called_gone(fake):
    r = run(fake, FAKE_TD_GONE="1")
    assert r.returncode == 0 and "removed everything the proof created (checked)" in r.stdout
    assert not state(fake)["tds"]


def test_cleanup_waits_until_the_task_has_actually_stopped(fake):
    r = run(fake, FAKE_NEVER_STOPS="1", FAKE_STOP_LOOKS="2", PROOF_LIMIT="6")
    assert r.returncode == 1 and "did not stop in time" in r.stderr     # the proof itself failed
    assert REMOVED in r.stdout and nothing_left(fake)
    order = [" ".join(c[:2]) for c in calls(fake)]
    told, removing = order.index("ecs stop-task"), order.index("ecs deregister-task-definition")
    assert order[told:removing].count("ecs describe-tasks") == 3    # two looks at a task still stopping, one stopped
    assert removing < order.index("logs delete-log-group") < order.index("s3api list-object-versions", removing)


def test_a_task_not_confirmed_stopped_keeps_everything_and_fails(fake):
    r = run(fake, FAKE_NEVER_STOPS="1", FAKE_STUCK="1")
    assert r.returncode == 1
    assert "not confirmed stopped" in r.stdout and "its log, task definition and objects are kept" in r.stdout
    assert "LEFT BEHIND: tasks not stopped:" in r.stdout and "removed" not in r.stdout.split("cleanup", 1)[1].replace("remove it with", "")
    s = state(fake)
    assert s["logs"] and list(s["tds"].values()) == ["ACTIVE"]
    made = {" ".join(c[:2]) for c in calls(fake)}
    assert not made & {"logs delete-log-group", "ecs delete-task-definitions", "ecs deregister-task-definition",
                       "s3api delete-object"}


def earlier(tasks, tds, objects=None, logs=False):
    return json.dumps({"objects": objects or {}, "tds": tds, "tasks": tasks, "logs": logs, "seq": 0})


TD = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{NAME}:1"
TASK = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/old"


def test_an_earlier_task_that_is_still_stopping_stops_the_start(fake):   # desired STOPPED, not stopped yet
    (fake / "state.json").write_text(earlier({TASK: {"desired": "STOPPED", "last": "DEACTIVATING"}},
                                             {TD: "DELETE_IN_PROGRESS"}))
    r = run(fake, FAKE_STUCK="1")
    assert r.returncode == 1 and "nothing was made or removed" in r.stderr
    assert f"tasks not stopped: {TASK} DEACTIVATING" in r.stderr
    assert not {" ".join(c[:2]) for c in calls(fake)} & {"ecs register-task-definition", "ecs run-task"}


def test_cleanup_with_a_task_whose_state_cannot_be_read_keeps_everything(fake):   # a denied look is not "stopped"
    (fake / "state.json").write_text(earlier({TASK: {"desired": "STOPPED", "last": "DEACTIVATING"}}, {TD: "INACTIVE"},
                                             {"runs/_proof/old/object": [{"v": "v9", "body": "x", "sse": "AES256"}]}, True))
    r = run(fake, "--cleanup", FAKE_READ_FAIL="ecs describe-tasks")
    assert r.returncode == 1 and "not confirmed stopped (unreadable)" in r.stdout
    assert "LEFT BEHIND: tasks (unreadable)" in r.stdout
    s = state(fake)
    assert s["logs"] and s["tds"] == {TD: "INACTIVE"} and list(s["objects"]) == ["runs/_proof/old/object"]


def test_an_earlier_definition_that_ecs_is_still_deleting_does_not_stop_the_start_and_is_said(fake):
    (fake / "state.json").write_text(earlier({TASK: {"desired": "STOPPED", "last": "STOPPED"}},
                                             {f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{NAME}:0": "DELETE_IN_PROGRESS"}))
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "note: ECS is still deleting an earlier proof's task definition" in r.stdout and "PASS:" in r.stdout


@pytest.mark.parametrize("fault, text", [
    ({"FAKE_NO_BUCKET": "1"}, "the bucket testrobin-evidence-123456789012 cannot be read"),
    ({"FAKE_NO_ROLE": "1"}, "the role testrobin-task-role cannot be read"),
])
def test_without_the_bucket_or_the_role_nothing_is_made(fake, fault, text):
    r = run(fake, **fault)
    assert r.returncode == 1 and text in r.stderr and "run make setup-evidence first" in r.stderr
    made = {" ".join(c[:2]) for c in calls(fake)}
    assert not made & {"ecs register-task-definition", "ecs run-task", "logs create-log-group"}
    assert "cleanup" not in r.stdout


@pytest.mark.parametrize("read", ["ecs list-tasks", "ecs list-task-definitions", "logs describe-log-groups",
                                  "s3api list-object-versions"])   # list-task-definitions covers the queued ones too
def test_a_start_that_cannot_check_for_an_earlier_proof_makes_and_removes_nothing(fake, read):
    r = run(fake, FAKE_READ_FAIL=read)
    assert r.returncode == 1 and "nothing was made or removed" in r.stderr
    made = {" ".join(c[:2]) for c in calls(fake)}
    assert not made & {"ecs register-task-definition", "ecs run-task", "logs create-log-group",
                       "logs delete-log-group", "s3api delete-object", "ecs delete-task-definitions"}


def test_an_earlier_proofs_leftovers_stop_the_start_and_cleanup_removes_them(fake):
    (fake / "state.json").write_text(json.dumps({
        "objects": {"runs/_proof/old/object": [{"v": "v9", "body": "x", "sse": "AES256"}],
                    "runs/3f0c/record.json": [{"v": "v1", "body": "a run", "sse": "AES256"}]},
        "tds": {f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{NAME}:1": "INACTIVE"},
        "tasks": {TASK: {"desired": "STOPPED", "last": "STOPPED"}}, "logs": True,
        "seq": 0}))
    r = run(fake)
    assert r.returncode == 1 and "a previous proof left the above behind" in r.stderr
    assert "objects under runs/_proof/ or _proof-outside/: 1 version(s)" in r.stderr and "log group" in r.stderr
    assert state(fake)["logs"] and len(state(fake)["objects"]) == 2
    r = run(fake, "--cleanup")
    assert r.returncode == 0, r.stdout + r.stderr
    s = state(fake)
    assert list(s["objects"]) == ["runs/3f0c/record.json"] and not s["logs"]
    assert set(s["tds"].values()) == {"DELETE_IN_PROGRESS"}
    assert not (fake / "violation").exists()


def test_something_that_cannot_be_removed_is_named_and_fails(fake):
    r = run(fake, FAKE_KEEP_TD="1")
    assert r.returncode == 1
    assert "LEFT BEHIND: task definitions INACTIVE" in r.stdout
    assert "make proof-evidence-role ARGS=--cleanup" in r.stdout


def test_arguments(fake):
    assert "unknown argument" in run(fake, "--remove").stderr
    assert "too many arguments" in run(fake, "--cleanup", "x").stderr
    assert calls(fake) == []


QUEUED_TD = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{NAME}:0"


def test_a_start_that_cannot_read_the_definitions_being_deleted_makes_and_removes_nothing(fake):
    (fake / "state.json").write_text(earlier({}, {QUEUED_TD: "DELETE_IN_PROGRESS"}))
    for fails in ("all", "1"):   # every such read, or only the one after the inventory
        r = run(fake, FAKE_FAIL_QUEUED=fails)
        assert r.returncode == 1 and "nothing was made or removed" in r.stderr, fails
        assert "PASS" not in r.stdout and "removed" not in r.stdout
        s = json.loads((fake / "state.json").read_text())
        s.pop("queued_reads", None)
        (fake / "state.json").write_text(json.dumps(s))
    assert "task definitions being deleted (unreadable)" in run(fake, FAKE_FAIL_QUEUED="all").stderr
    made = {" ".join(c[:2]) for c in calls(fake)}
    assert not made & {"ecs register-task-definition", "ecs run-task", "logs create-log-group", "s3api delete-object"}
    assert state(fake)["tds"] == {QUEUED_TD: "DELETE_IN_PROGRESS"}


def test_cleanup_that_cannot_read_the_definitions_being_deleted_does_not_claim_they_are_gone(fake):
    (fake / "state.json").write_text(earlier({}, {QUEUED_TD: "DELETE_IN_PROGRESS"}))
    r = run(fake, "--cleanup", FAKE_FAIL_QUEUED="all")
    assert r.returncode == 1 and "LEFT BEHIND: task definitions being deleted (unreadable)" in r.stdout
    assert "removed" not in r.stdout.replace("remove it with", "")


@pytest.mark.parametrize("succeed", ["2", "3"])   # the cleanup's inventory read fails, or only its closing read
def test_a_proof_whose_last_reads_of_the_definitions_being_deleted_fail_ends_unknown(fake, succeed):
    r = run(fake, FAKE_FAIL_QUEUED=succeed)
    assert "PASS:" in r.stdout                                   # the proof itself passed
    assert r.returncode == 1 and "LEFT BEHIND: task definitions being deleted (unreadable)" in r.stdout
    assert "removed" not in r.stdout.replace("remove it with", "")


def test_a_store_that_ignores_the_conditions_fails_the_proof(fake):   # what backend/evidence_store.py depends on
    r = run(fake, FAKE_NO_CONDITIONS="1")
    assert r.returncode == 1 and "FAIL:" in r.stdout
    assert "NOT AS EXPECTED create-again: wanted ('rc=254', 'PreconditionFailed'), got ('rc=0', '')" in r.stdout
    assert "NOT AS EXPECTED replace-stale: wanted ('rc=254', 'PreconditionFailed'), got ('rc=0', '')" in r.stdout
    assert nothing_left(fake)


def test_the_conditional_writes_stay_under_the_proofs_own_prefix_and_every_version_is_removed(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    conditional = [c for c in calls(fake, "task-calls.jsonl") if "--if-none-match" in c or "--if-match" in c]
    assert len(conditional) == 4 and all(c[c.index("--key") + 1].startswith("runs/_proof/") for c in conditional)
    deleted = [c[c.index("--key") + 1] for c in calls(fake) if c[:2] == ["s3api", "delete-object"]]
    assert sum(k.endswith("/once") for k in deleted) == 2   # both versions of the replaced object
    assert nothing_left(fake)


# --- since 2026-11-18: of ECS the role may ask about its own cluster's tasks, and nothing else ------------------------
def test_the_role_may_ask_ecs_about_its_own_clusters_tasks_and_a_task_that_never_existed_reads_missing(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "CASE ecs-own rc=0 RUNNING" in r.stdout and "CASE ecs-missing rc=0 MISSING" in r.stdout
    assert "CASE ecs-other-cluster rc=254" in r.stdout and "CASE ecs-list rc=254" in r.stdout
    asked = [c for c in calls(fake, "task-calls.jsonl") if c[0] == "ecs"]
    assert {c[1] for c in asked} == {"describe-tasks", "list-tasks"}          # it reads; it is never asked to change a task
    assert "the app's task asked about: arn:aws:ecs:us-east-2:123456789012:task/testrobin/the-app" in r.stdout


@pytest.mark.parametrize("fault, named", [
    ({"FAKE_NO_ECS": "1"}, ["ecs-own: wanted ('rc=0', ''), got ('rc=254', 'AccessDeniedException')", "ecs-missing: wanted"]),
    ({"FAKE_WIDE": "1"}, ["ecs-list: wanted ('rc=254', 'AccessDeniedException')", "ecs-other-cluster: wanted"]),
    ({"FAKE_GONE_SAYS": "None"}, ["ecs-missing: wanted the answer MISSING, got 'None'"]),   # an answer that says nothing is not "gone"
])
def test_a_role_that_answers_ecs_otherwise_fails_the_proof_and_says_where(fake, fault, named):
    r = run(fake, **fault)
    assert r.returncode == 1 and "FAIL: see the lines above" in r.stdout
    for name in named:
        assert "NOT AS EXPECTED " + name in r.stdout, r.stdout


def test_with_no_app_task_running_that_question_is_said_not_tried_and_not_judged(fake):
    r = run(fake, FAKE_NO_APP="1")
    assert r.returncode == 0 and "the app's task asked about: none is running, that case is not tried" in r.stdout
    assert "CASE ecs-own" not in r.stdout and "CASE ecs-missing rc=0 MISSING" in r.stdout
