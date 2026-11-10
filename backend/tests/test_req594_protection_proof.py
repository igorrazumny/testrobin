"""REQ-594 phase 2, step 3: deploy/aws/proof-task-protection.sh against a simulated ECS.

The stand-in aws keeps a virtual clock (each look at a task is 15 seconds later; a stand-in `date -u +%s`
reads the same clock) and plays ECS by its documented rules: a protected task is not stopped by a scale-in
or a deployment until its protection expires, protecting a task is refused while more tasks are protected
than the desired count, and every stopped task carries the time ECS began stopping it (stoppingAt). Faults:
FAKE_BAD stops protected tasks anyway; FAKE_EARLY_STOP stops the old task of a deployment 45 seconds before
its protection expires and starts the new one only after that expiry;
FAKE_NO_PROTECT keeps the task from protecting itself; FAKE_DENY_DELETE_ROLE refuses the role's deletion and
FAKE_DRAINING keeps a deleted service draining until it is waited for; FAKE_LOGS_UNREADABLE and
FAKE_ROLE_UNREADABLE make those reads fail. Every call that names a service, a cluster, a family
or a role must name the disposable one, or the stand-in records a violation.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "proof-task-protection.sh"
NAME = "testrobin-protection-proof"

_FAKE_AWS = r'''#!/usr/bin/env python3
import datetime, json, os, shutil, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); NAME = "testrobin-protection-proof"
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
s = json.load(open(P))
def save(): json.dump(s, open(P, "w"))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def gone(what): save(); sys.stderr.write(what + "\n"); sys.exit(254)
for flag, allowed in (("--service", NAME), ("--services", NAME), ("--service-name", NAME), ("--cluster", "testrobin"),
                      ("--family-prefix", NAME), ("--role-name", NAME)):
    if flag in a and arg(flag) != allowed and not (flag == "--role-name" and arg(flag) == "testrobin-exec-role" and cmd == "iam get-role"):
        open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)
MIN = int(os.environ["PROOF_MINUTES"])
EARLY = os.environ.get("FAKE_EARLY_STOP")
def start(dep):
    s["seq"] += 1; arn = f"arn:aws:ecs:us-east-2:123456789012:task/testrobin/t{s['seq']}"
    s["tasks"][arn] = {"status": "RUNNING", "dep": dep, "stopping_at": None,
                       "until": 0 if os.environ.get("FAKE_NO_PROTECT") else s["clock"] + MIN * 60}
def live(): return {k: t for k, t in s["tasks"].items() if t["status"] in ("RUNNING", "PENDING")}
def shielded(t): return t["until"] > s["clock"] and not os.environ.get("FAKE_BAD")
def stop(t): t["status"] = "STOPPED"; t["stopping_at"] = s["clock"]
def reconcile():
    svc = s["service"]
    if not svc:
        for t in live().values(): stop(t)
        return
    old = [t for t in live().values() if t["dep"] < svc["dep"]]
    current = [t for t in live().values() if t["dep"] == svc["dep"]]
    for t in current:  # FAKE_EARLY_STOP: the new task starts only once the old one's protection is over
        if t["status"] == "PENDING" and not any(o["until"] > s["clock"] for o in old): t["status"] = "RUNNING"
    for t in old:
        if EARLY and t["until"] - s["clock"] <= 45: stop(t)
        elif any(c["status"] == "RUNNING" for c in current) and not shielded(t): stop(t)
    excess = len(current) - svc["desired"]
    for t in current:
        if excess > 0 and not shielded(t): stop(t); excess -= 1
def iso(t): return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()
if cmd == "sts get-caller-identity": print("123456789012")
elif cmd == "iam get-role":
    if arg("--role-name") == "testrobin-exec-role": print("arn:aws:iam::123456789012:role/testrobin-exec-role")
    elif os.environ.get("FAKE_ROLE_UNREADABLE"): gone("An error occurred (AccessDenied) when calling the GetRole operation")
    elif s["role"]: print("arn:aws:iam::123456789012:role/" + NAME)
    else: gone("An error occurred (NoSuchEntity) when calling the GetRole operation")
elif cmd == "iam create-role": s["role"] = True
elif cmd == "iam put-role-policy": shutil.copy(arg("--policy-document")[len("file://"):], os.path.join(D, "policy.json"))
elif cmd == "iam delete-role-policy": pass
elif cmd == "iam delete-role":
    if os.environ.get("FAKE_DENY_DELETE_ROLE"): gone("An error occurred (AccessDenied)")
    s["role"] = False
elif cmd == "logs create-log-group":
    if s["log"]: gone("ResourceAlreadyExistsException")
    s["log"] = True
elif cmd == "logs delete-log-group": s["log"] = False
elif cmd == "logs describe-log-groups":
    if os.environ.get("FAKE_LOGS_UNREADABLE"): gone("An error occurred (AccessDeniedException)")
    print("/ecs/" + NAME if s["log"] else "")
elif cmd == "elbv2 describe-load-balancers": print("subnet-a\tsubnet-b")
elif cmd == "ec2 describe-security-groups": print("sg-task")
elif cmd == "ecs register-task-definition":
    doc = json.load(open(arg("--cli-input-json")[len("file://"):]))
    assert doc["family"] == NAME and doc["taskRoleArn"].endswith("/" + NAME), doc
    arn = f"arn:aws:ecs:us-east-2:123456789012:task-definition/{NAME}:{len(s['taskdefs']) + 1}"
    s["taskdefs"][arn] = "ACTIVE"; print(arn)
elif cmd == "ecs list-task-definitions": print("\t".join(k for k, v in s["taskdefs"].items() if v == arg("--status")))
elif cmd == "ecs deregister-task-definition": s["taskdefs"][arg("--task-definition")] = "INACTIVE"
elif cmd == "ecs delete-task-definitions":
    assert s["taskdefs"][arg("--task-definitions")] == "INACTIVE"; del s["taskdefs"][arg("--task-definitions")]
elif cmd == "ecs create-service":
    assert arg("--capacity-provider-strategy").startswith("capacityProvider=FARGATE,")  # not spot
    s["service"] = {"desired": 1, "dep": 1}; s["service_state"] = "ACTIVE"; start(1)
elif cmd == "ecs describe-services": print(s["service_state"] or "None")
elif cmd == "ecs wait":
    if s["service_state"] == "DRAINING": s["service_state"] = "INACTIVE"
elif cmd == "ecs update-service":
    svc = s["service"]
    if not svc: gone("ServiceNotFoundException")
    if "--force-new-deployment" in a:
        svc["dep"] += 1; start(svc["dep"])
        if EARLY: s["tasks"][f"arn:aws:ecs:us-east-2:123456789012:task/testrobin/t{s['seq']}"]["status"] = "PENDING"
    if "--desired-count" in a:
        svc["desired"] = int(arg("--desired-count"))
        for _ in range(svc["desired"] - len([t for t in live().values() if t["dep"] == svc["dep"]])): start(svc["dep"])
elif cmd == "ecs delete-service":
    s["service"] = None; s["service_state"] = "DRAINING" if os.environ.get("FAKE_DRAINING") else "INACTIVE"; reconcile()
elif cmd == "ecs list-tasks": print("\t".join(k for k, t in s["tasks"].items() if t["status"] in ("RUNNING", "PENDING")))
elif cmd == "ecs describe-tasks":
    s["clock"] += 15; reconcile(); t = s["tasks"][arg("--tasks")]
    if "stoppingAt" in arg("--query"): print(iso(t["stopping_at"]) if t["stopping_at"] is not None else "None")
    else: print(t["status"])
elif cmd == "ecs get-task-protection":
    t = s["tasks"][arg("--tasks")]
    print(f"{t['until'] > s['clock']}\t{iso(t['until']) if t['until'] else 'None'}")
elif cmd == "ecs update-task-protection":
    t = s["tasks"][arg("--tasks")]
    if "--no-protection-enabled" in a: t["until"] = 0
    elif s["service"] and s["service"]["desired"] < len([x for x in live().values() if x["until"] > s["clock"]]):
        print("0\tDEPLOYMENT_BLOCKED")
    else: t["until"] = s["clock"] + int(arg("--expires-in-minutes")) * 60; print("1\tNone")
else: gone("unexpected aws call: " + cmd)
save()
'''

_FAKE_DATE = r'''#!/bin/bash
if [ "$*" = "-u +%s" ]; then python3 -c 'import json, os; print(json.load(open(os.path.join(os.environ["FAKE_DIR"], "state.json")))["clock"])'
else exec /bin/date "$@"; fi
'''

CLEAN = {"clock": 1_000_000, "seq": 0, "role": False, "log": False, "service": None, "service_state": None,
         "tasks": {}, "taskdefs": {}}


@pytest.fixture
def fake(tmp_path):
    (tmp_path / "bin").mkdir()
    for name, body in (("aws", _FAKE_AWS), ("date", _FAKE_DATE)):
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "state.json").write_text(json.dumps(CLEAN))
    return tmp_path


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", PROOF_MINUTES="1",
             PROOF_PAUSE="0", PROOF_LIMIT="40")
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=300)


def state(fake):
    return json.loads((fake / "state.json").read_text())


def called(fake):
    path = fake / "calls.jsonl"
    return [" ".join(json.loads(line)[:2]) for line in path.read_text().splitlines()] if path.exists() else []


def cleaned_up(fake):
    s = state(fake)
    return not s["role"] and not s["log"] and s["service_state"] in (None, "INACTIVE") and s["taskdefs"] == {}


def test_ecs_keeping_its_promise_passes_every_step_and_leaves_nothing(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    for step in ("PASS: a protected task outlives a scale-in to 0 and ECS stops it only after its protection expires",
                 "PASS: a deployment starts its new task beside the protected old one, which ECS stops only after "
                 "its protection expires",
                 "its replacement running beside it", "every step passed", "removed everything the proof created (checked)"):
        assert step in r.stdout, step
    assert "answered: 0\tDEPLOYMENT_BLOCKED" in r.stdout          # recorded, as AWS documents it
    assert cleaned_up(fake) and not (fake / "violation").exists()
    policy = json.loads((fake / "policy.json").read_text())["Statement"]
    assert [s["Action"] for s in policy] == [["ecs:UpdateTaskProtection", "ecs:GetTaskProtection"]]


def test_ecs_stopping_a_protected_task_fails_the_proof_and_still_cleans_up(fake):
    r = run(fake, FAKE_BAD="1")
    assert r.returncode == 1 and "FAIL: a protected task outlives a scale-in" in r.stdout
    assert "a step failed" in r.stdout and cleaned_up(fake)


def test_an_old_task_stopped_early_during_a_deployment_fails_however_late_it_is_seen(fake):
    r = run(fake, FAKE_EARLY_STOP="1")
    assert r.returncode == 1, r.stdout
    assert "FAIL: a deployment starts its new task beside the protected old one" in r.stdout
    assert "while still protected" in r.stdout or "s after its protection expired" in r.stdout
    assert cleaned_up(fake)


def test_a_task_that_never_protects_itself_stops_the_proof_and_still_cleans_up(fake):
    r = run(fake, FAKE_NO_PROTECT="1", PROOF_LIMIT="3")
    assert r.returncode != 0 and "did not protect itself" in r.stderr and cleaned_up(fake)


def test_a_cleanup_that_leaves_something_says_so_and_fails(fake):
    r = run(fake, FAKE_DENY_DELETE_ROLE="1")
    assert r.returncode == 1 and "LEFT BEHIND: role testrobin-protection-proof" in r.stdout
    assert "removed everything" not in r.stdout and "ARGS=--cleanup" in r.stdout
    r = run(fake, "--cleanup", FAKE_DENY_DELETE_ROLE="1")
    assert r.returncode == 1 and "LEFT BEHIND" in r.stdout
    r = run(fake, "--cleanup")
    assert r.returncode == 0 and "removed everything the proof created (checked)" in r.stdout and cleaned_up(fake)


def test_a_draining_service_is_waited_for_before_the_check(fake):
    r = run(fake, FAKE_DRAINING="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ecs wait" in called(fake) and cleaned_up(fake)


MUTATIONS = {"iam create-role", "iam put-role-policy", "logs create-log-group", "ecs register-task-definition",
             "ecs create-service", "ecs update-service", "ecs delete-service", "ecs deregister-task-definition",
             "ecs delete-task-definitions", "ecs update-task-protection", "logs delete-log-group",
             "iam delete-role-policy", "iam delete-role"}
TD_ARN = f"arn:aws:ecs:us-east-2:123456789012:task-definition/{NAME}:1"
LEFTOVERS = {                    # Each one alone stops the run before it makes anything
    "a role": {"role": True},
    "a log only": {"log": True},
    "an active task definition only": {"taskdefs": {TD_ARN: "ACTIVE"}},
    "an inactive task definition only": {"taskdefs": {TD_ARN: "INACTIVE"}},
    "a draining service only": {"service_state": "DRAINING"},
    "an active service": {"service": {"desired": 1, "dep": 1}, "service_state": "ACTIVE"}}


@pytest.mark.parametrize("case", sorted(LEFTOVERS))
def test_leftovers_of_an_interrupted_run_stop_it_until_cleanup(fake, case):
    (fake / "state.json").write_text(json.dumps(dict(CLEAN, **LEFTOVERS[case])))
    r = run(fake)
    assert r.returncode != 0 and "ARGS=--cleanup" in r.stderr and "nothing was made or removed" in r.stderr, case
    assert not MUTATIONS & set(called(fake)), case
    kept = state(fake)
    assert {k: kept[k] for k in LEFTOVERS[case]} == LEFTOVERS[case]   # an earlier proof's log or task definition stays
    assert run(fake, "--cleanup").returncode == 0 and cleaned_up(fake)


@pytest.mark.parametrize("unreadable", ["FAKE_LOGS_UNREADABLE", "FAKE_ROLE_UNREADABLE"])
def test_a_check_that_cannot_read_stops_the_run_and_removes_nothing(fake, unreadable):
    r = run(fake, **{unreadable: "1"})              # nothing exists, but a failed read is never taken for absence
    assert r.returncode != 0 and "could not be checked" in r.stderr
    assert ("log group /ecs/testrobin-protection-proof (unreadable)" in r.stderr
            if unreadable == "FAKE_LOGS_UNREADABLE" else "could not confirm it is gone" in r.stderr)
    assert not MUTATIONS & set(called(fake)) and state(fake) == CLEAN


def test_the_full_check_runs_before_anything_is_made(fake):
    assert run(fake).returncode == 0
    order = called(fake)
    first_change = min(order.index(c) for c in MUTATIONS if c in order)
    assert {"ecs describe-services", "ecs list-task-definitions", "logs describe-log-groups", "iam get-role"} <= set(order[:first_change])


def test_an_unknown_argument_stops_before_any_aws_call(fake):
    r = run(fake, "--app")
    assert r.returncode == 1 and "unknown argument" in r.stderr and called(fake) == []
