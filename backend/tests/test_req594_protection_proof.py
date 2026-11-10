"""REQ-594 phase 2, step 3: deploy/aws/proof-task-protection.sh against a simulated ECS.

The stand-in aws keeps a virtual clock (each look at a task is 15 seconds later; a stand-in `date -u +%s`
reads the same clock) and plays ECS by its documented rules: a protected task is not stopped by a
scale-in or a deployment until its protection expires, and protecting a task is refused while more tasks
are protected than the desired count. FAKE_BAD makes it stop protected tasks anyway, FAKE_NO_PROTECT makes
the task never protect itself. Every call that names a service, a cluster or a task definition family must
name the disposable one, or the stand-in records a violation.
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
def gone(what): sys.stderr.write(what + "\n"); sys.exit(254)
for flag, allowed in (("--service", NAME), ("--services", NAME), ("--service-name", NAME), ("--cluster", "testrobin"),
                      ("--family-prefix", NAME), ("--role-name", NAME)):
    if flag in a and arg(flag) != allowed and not (flag == "--role-name" and arg(flag) == "testrobin-exec-role" and cmd == "iam get-role"):
        open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)
MIN = int(os.environ["PROOF_MINUTES"])
def start(dep):
    s["seq"] += 1; arn = f"arn:aws:ecs:us-east-2:123456789012:task/testrobin/t{s['seq']}"
    s["tasks"][arn] = {"status": "RUNNING", "dep": dep, "until": 0 if os.environ.get("FAKE_NO_PROTECT") else s["clock"] + MIN * 60}
    return arn
def live(): return {k: t for k, t in s["tasks"].items() if t["status"] == "RUNNING"}
def shielded(t): return t["until"] > s["clock"] and not os.environ.get("FAKE_BAD")
def reconcile():
    svc = s["service"]
    if not svc:
        for t in s["tasks"].values(): t["status"] = "STOPPED"
        return
    current = [t for t in live().values() if t["dep"] == svc["dep"]]
    if current:
        for t in live().values():
            if t["dep"] < svc["dep"] and not shielded(t): t["status"] = "STOPPED"
    excess = len(current) - svc["desired"]
    for t in current:
        if excess > 0 and not shielded(t): t["status"] = "STOPPED"; excess -= 1
def iso(t): return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()
if cmd == "sts get-caller-identity": print("123456789012")
elif cmd == "iam get-role":
    if arg("--role-name") == "testrobin-exec-role": print("arn:aws:iam::123456789012:role/testrobin-exec-role")
    elif s["role"]: print("arn:aws:iam::123456789012:role/" + NAME)
    else: gone("NoSuchEntity")
elif cmd == "iam create-role": s["role"] = True
elif cmd == "iam put-role-policy": shutil.copy(arg("--policy-document")[len("file://"):], os.path.join(D, "policy.json"))
elif cmd == "iam delete-role": s["role"] = False
elif cmd == "logs create-log-group":
    if s["log"]: gone("ResourceAlreadyExistsException")
    s["log"] = True
elif cmd == "logs delete-log-group": s["log"] = False
elif cmd == "elbv2 describe-load-balancers": print("subnet-a\tsubnet-b")
elif cmd == "ec2 describe-security-groups": print("sg-task")
elif cmd == "ecs register-task-definition":
    doc = json.load(open(arg("--cli-input-json")[len("file://"):]))
    assert doc["family"] == NAME and doc["taskRoleArn"].endswith("/" + NAME), doc
    arn = f"arn:aws:ecs:us-east-2:123456789012:task-definition/{NAME}:{len(s['taskdefs']) + 1}"
    s["taskdefs"].append(arn); print(arn)
elif cmd == "ecs list-task-definitions": print("\t".join(s["taskdefs"]))
elif cmd == "ecs deregister-task-definition": pass
elif cmd == "ecs delete-task-definitions": s["taskdefs"].remove(arg("--task-definitions"))
elif cmd == "ecs create-service":
    assert arg("--capacity-provider-strategy").startswith("capacityProvider=FARGATE_SPOT")
    s["service"] = {"desired": 1, "dep": 1}; start(1)
elif cmd == "ecs describe-services": print("ACTIVE" if s["service"] else "None")
elif cmd == "ecs update-service":
    svc = s["service"]
    if not svc: gone("ServiceNotFoundException")
    if "--force-new-deployment" in a: svc["dep"] += 1; start(svc["dep"])
    if "--desired-count" in a:
        svc["desired"] = int(arg("--desired-count"))
        for _ in range(svc["desired"] - len([t for t in live().values() if t["dep"] == svc["dep"]])): start(svc["dep"])
elif cmd == "ecs delete-service": s["service"] = None; reconcile()
elif cmd == "ecs list-tasks": print("\t".join(live()))
elif cmd == "ecs describe-tasks":
    s["clock"] += 15; reconcile(); print(s["tasks"][arg("--tasks")]["status"])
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

CLEAN = {"clock": 1_000_000, "seq": 0, "role": False, "log": False, "service": None, "tasks": {}, "taskdefs": []}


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
    return [" ".join(json.loads(line)[:2]) for line in (fake / "calls.jsonl").read_text().splitlines()]


def cleaned_up(fake):
    s = state(fake)
    return not s["role"] and not s["log"] and s["service"] is None and s["taskdefs"] == []


def test_ecs_keeping_its_promise_passes_every_step_and_leaves_nothing(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    for step in ("PASS: a protected task outlives a scale-in to 0 and stops after its protection expires",
                 "PASS: the deployment starts its new task beside the protected one",
                 "PASS: the protected task of the old deployment keeps running until its protection expires",
                 "every step passed"):
        assert step in r.stdout, step
    assert "answered: 0\tDEPLOYMENT_BLOCKED" in r.stdout          # recorded, as AWS documents it
    assert cleaned_up(fake) and not (fake / "violation").exists()
    policy = json.loads((fake / "policy.json").read_text())["Statement"]
    assert [s["Action"] for s in policy] == [["ecs:UpdateTaskProtection", "ecs:GetTaskProtection"]]


def test_ecs_stopping_a_protected_task_fails_the_proof_and_still_cleans_up(fake):
    r = run(fake, FAKE_BAD="1")
    assert r.returncode == 1 and "FAIL: a protected task outlives a scale-in" in r.stdout
    assert "a step failed" in r.stdout and cleaned_up(fake)


def test_a_task_that_never_protects_itself_stops_the_proof_and_still_cleans_up(fake):
    r = run(fake, FAKE_NO_PROTECT="1", PROOF_LIMIT="3")
    assert r.returncode != 0 and "did not protect itself" in r.stderr and cleaned_up(fake)


def test_leftovers_of_an_interrupted_run_stop_it_until_cleanup(fake):
    (fake / "state.json").write_text(json.dumps(dict(CLEAN, role=True)))
    r = run(fake)
    assert r.returncode != 0 and "ARGS=--cleanup" in r.stderr
    assert not {"iam create-role", "ecs create-service"} & set(called(fake))
    assert state(fake)["role"] is True                       # nothing removed without being asked
    assert run(fake, "--cleanup").returncode == 0 and cleaned_up(fake)


def test_an_unknown_argument_stops_before_any_aws_call(fake):
    r = run(fake, "--app")
    assert r.returncode == 1 and "unknown argument" in r.stderr and not (fake / "calls.jsonl").exists()
