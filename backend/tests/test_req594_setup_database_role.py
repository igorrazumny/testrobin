"""REQ-594 phase 2 step 5, plan sections 14 and 15: deploy/aws/setup-database-role.sh and the program of its task.

Three kinds of cases:
- the operator's script, run as itself against a stand-in aws (answers and failures as the real CLI gives them:
  nothing on stdout, a blank line before the error, status 254) and a stand-in `setup-database.sh --status`. The
  stand-in does not run the task's program: it checks the task definition and gives the task's log (FAKE_TASK).
  A call that reads a parameter's value, names another cluster, family or log, or changes anything but this
  script's own parameter, task definition, task and log, is a violation;
- the program's check of its two strings (step 1), run with sh and a psql that must never be reached;
- with ROLE_DOCKER=1 and Docker, the program against a real PostgreSQL 16.13 whose master is not a superuser
  (it may create roles and databases, as the cluster's master): the statements themselves, not their plumbing.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-database-role.sh"
PROGRAM = ROOT / "deploy" / "aws" / "setup-database-role.task.sh"
PREFIX = "testrobin-db-role-"
NEXT = "/testrobin/DATABASE_URL_NEXT"
ENDPOINT = "testrobin.cluster-c1abcdefghij.us-east-2.rds.amazonaws.com"
DONE = "ROLE as the plan says (section 14): the role, its database, and nothing more"

_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"; PRE = "testrobin-db-role-"
def env(name): return os.environ.get(name, "")
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
s = json.load(open(P)) if os.path.exists(P) else {"tds": {}, "tasks": {}, "logs": [], "param": None, "puts": 0}
def save():
    with open(P + ".new", "w") as f: json.dump(s, f)
    os.replace(P + ".new", P)
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def out(v): print(json.dumps(v) if not isinstance(v, str) else v); sys.exit(0)
def fail(code, op, text="refused"):
    sys.stderr.write(f"\naws: [ERROR]: An error occurred ({code}) when calling the {op} operation: {text}\n"); sys.exit(254)
def violation(): open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)
def family_of(arn): return arn.split("/")[-1].split(":")[0]
READS = {"sts get-caller-identity", "rds list-tags-for-resource", "rds describe-db-clusters", "ssm describe-parameters",
         "iam get-role", "elbv2 describe-load-balancers", "ec2 describe-security-groups", "ecs list-tasks", "ecs describe-tasks",
         "ecs list-task-definitions", "ecs list-task-definition-families", "logs describe-log-groups", "logs get-log-events"}
OWN = {"ssm put-parameter", "logs create-log-group", "logs delete-log-group", "ecs register-task-definition", "ecs run-task",
       "ecs stop-task", "ecs deregister-task-definition", "ecs delete-task-definitions"}
if cmd not in READS | OWN: violation()                      # anything else: a read of a parameter's value included
if "--cluster" in a and arg("--cluster") != "testrobin": violation()
for flag, lead in (("--family", PRE), ("--family-prefix", PRE), ("--log-group-name", "/ecs/" + PRE), ("--log-group-name-prefix", "/ecs/" + PRE)):
    if flag in a and not arg(flag).startswith(lead): violation()
if cmd in env("FAKE_READ_FAIL").split(","): fail("AccessDenied", "Some", "User: arn:aws:iam::1:user/x is not authorized")
if cmd == "sts get-caller-identity": out(ACCT)
if cmd == "rds list-tags-for-resource":
    if arg("--resource-name") != f"arn:aws:rds:us-east-2:{ACCT}:cluster:testrobin": violation()
    out(env("FAKE_TAGS") or "project")
if cmd == "rds describe-db-clusters":
    if arg("--db-cluster-identifier") != "testrobin": violation()
    out("testrobin.cluster-c1abcdefghij.us-east-2.rds.amazonaws.com")
if cmd == "ssm describe-parameters":
    if arg("--parameter-filters") != "Key=Name,Option=Equals,Values=/testrobin/DATABASE_URL_NEXT": violation()
    n = s.get("describes", 0) + 1; s["describes"] = n; save()
    if env("FAKE_DESCRIBE_FAIL_AT") == str(n): fail("ThrottlingException", "DescribeParameters", "Rate exceeded")
    out(s["param"]["Type"] if s["param"] else "")
if cmd == "ssm put-parameter":
    body = json.load(open(arg("--cli-input-json")[len("file://"):]))
    if body.get("Name") != "/testrobin/DATABASE_URL_NEXT" or body.get("Overwrite") is not False or body.get("Type") != "SecureString": violation()
    s["puts"] += 1
    if s["param"] is not None: save(); fail("ParameterAlreadyExists", "PutParameter", "The parameter already exists. To overwrite this value, set the overwrite option in the request to true.")
    how = env("FAKE_PUT")
    if how == "refused": save(); fail("AccessDeniedException", "PutParameter", "not authorized")
    if how == "raced": s["param"] = {"Type": "SecureString", "Value": "someone-elses"}; save(); fail("ParameterAlreadyExists", "PutParameter", "The parameter already exists.")
    s["param"] = {"Type": "SecureString", "Value": body["Value"]}; save()
    if how == "lost": fail("InternalServerError", "PutParameter", "the answer was lost")
    out({"Version": 1})
if cmd == "iam get-role": out(f"arn:aws:iam::{ACCT}:role/{arg('--role-name')}")
if cmd == "elbv2 describe-load-balancers": out("subnet-a\tsubnet-b")
if cmd == "ec2 describe-security-groups": out("sg-task")
if cmd == "logs create-log-group": s["logs"].append(arg("--log-group-name")[len("/ecs/"):]); save(); sys.exit(0)
if cmd == "logs describe-log-groups":
    lead = arg("--log-group-name-prefix")[len("/ecs/"):]
    out("\t".join("/ecs/" + n for n in s["logs"] if n.startswith(lead)))
if cmd == "logs delete-log-group":
    name = arg("--log-group-name")[len("/ecs/"):]
    if name in s["logs"]: s["logs"].remove(name)
    save(); sys.exit(0)
if cmd == "logs get-log-events":
    kind = env("FAKE_TASK") or "good"
    lines = {"good": ["ROLE strings: ok", "ROLE as the plan says (section 14): the role, its database, and nothing more", "ROLE done rc=0"],
             "stopped": ["ROLE STOPPED: the role has 1 explicit membership(s); nothing was changed", "ROLE done rc=1"],
             "cut": ["ROLE strings: ok"], "exit": ["ROLE as the plan says (section 14): the role, its database, and nothing more", "ROLE done rc=0"],
             "no-word": ["ROLE done rc=0"]}[kind]
    out(lines)
if cmd == "ecs list-tasks":
    out("\t".join(k for k, t in s["tasks"].items() if t["desired"] == arg("--desired-status") and t["family"] == arg("--family")))
if cmd == "ecs describe-tasks":
    t = s["tasks"].get(arg("--tasks")) or violation()
    out(t["last"] if "lastStatus" in arg("--query") else ("1" if env("FAKE_TASK") in ("stopped", "exit") else "0"))
if cmd == "ecs list-task-definitions":
    out("\t".join(k for k, st in s["tds"].items() if st == arg("--status") and family_of(k) == arg("--family-prefix")))
if cmd == "ecs list-task-definition-families":
    out("\t".join(sorted({family_of(k) for k, st in s["tds"].items() if st in ("ACTIVE", "INACTIVE") and family_of(k).startswith(arg("--family-prefix"))})))
if cmd == "ecs register-task-definition":
    td = json.load(open(arg("--cli-input-json")[len("file://"):]))
    json.dump(td, open(os.path.join(D, "taskdef.json"), "w"))
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task-definition/{td['family']}:1"; s["tds"][arn] = "ACTIVE"; save(); out(arn)
if cmd == "ecs run-task":
    td = json.load(open(os.path.join(D, "taskdef.json")))
    if "taskRoleArn" in td or "FARGATE,weight=1" not in " ".join(a) or family_of(arg("--task-definition")) != td["family"]: violation()
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task/testrobin/{td['family'][-20:]}"
    s["tasks"][arn] = {"desired": "STOPPED", "last": "STOPPED", "family": td["family"]}; save(); out(arn)
if cmd == "ecs stop-task": s["tasks"][arg("--task")].update(desired="STOPPED", last="STOPPED"); save(); sys.exit(0)
if cmd == "ecs deregister-task-definition": s["tds"][arg("--task-definition")] = "INACTIVE"; save(); sys.exit(0)
if cmd == "ecs delete-task-definitions": s["tds"][arg("--task-definitions")] = "DELETE_IN_PROGRESS"; save(); sys.exit(0)
violation()
'''

_STATUS = r'''#!/usr/bin/env bash
# stand-in for setup-database.sh --status
[ "$1" = --status ] || { echo "$*" >> "$FAKE_DIR/violation"; exit 98; }
echo status >> "$FAKE_DIR/order"
case "${FAKE_STATUS:-ok}" in
  fail) echo "FATAL: aws is not configured" >&2; exit 1 ;;
  five) n=5 ;; *) n=6 ;;
esac
for i in $(seq 1 "$n"); do echo "part $i: as set up"; done
[ "${FAKE_STATUS:-ok}" = missing ] && echo "writer: missing"
[ "${FAKE_STATUS:-ok}" = not ] && echo "cluster: NOT as set up (MinCapacity 0.5)"
[ "${FAKE_STATUS:-ok}" = unreadable ] && echo "in the way of pausing: unreadable (AccessDenied)"
exit 0
'''


@pytest.fixture
def fake(tmp_path):
    home = tmp_path / "aws"
    (home / "bin").mkdir(parents=True)
    for name, text in (("aws", _FAKE_AWS),):
        (home / "bin" / name).write_text(text)
        (home / "bin" / name).chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(SCRIPT, scripts / SCRIPT.name)
    shutil.copy(PROGRAM, scripts / PROGRAM.name)
    (scripts / "setup-database.sh").write_text(_STATUS)
    return home, scripts


def run(fake, *args, **more):
    home, scripts = fake
    env = {**os.environ, "PATH": f"{home / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(home),
           "ROLE_SETUP_PAUSE": "0", "ROLE_SETUP_LIMIT": "3", **more}
    r = subprocess.run(["bash", str(scripts / SCRIPT.name), *args], capture_output=True, text=True, env=env, timeout=120)
    assert not (home / "violation").exists(), (home / "violation").read_text()
    return r


def state(fake):
    return json.loads((fake[0] / "state.json").read_text())


def calls(fake):
    return [" ".join(json.loads(line)[:2]) for line in (fake[0] / "calls.jsonl").read_text().splitlines()]


def nothing_left(fake):
    s = state(fake)
    return not s["logs"] and all(v == "DELETE_IN_PROGRESS" for v in s["tds"].values()) and all(t["last"] == "STOPPED" for t in s["tasks"].values())


def test_the_setup_writes_the_string_once_runs_one_task_and_removes_what_it_made(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DONE: the role runrobin and its empty database testrobin exist" in r.stdout
    s, made = state(fake), calls(fake)
    value = s["param"]["Value"]
    found = re.fullmatch(r"postgresql://runrobin:([A-Za-z0-9_-]{40,})@" + re.escape(ENDPOINT) + r":5432/testrobin", value)
    assert found and s["puts"] == 1
    assert found.group(1) not in r.stdout + r.stderr and value not in r.stdout + r.stderr      # never printed
    # the guards come before the write, the write before the task
    assert made.index("rds list-tags-for-resource") < made.index("ssm put-parameter") < made.index("ecs register-task-definition")
    assert (fake[0] / "order").read_text().split() == ["status"] and made.index("rds describe-db-clusters") < made.index("ssm put-parameter")
    td = json.loads((fake[0] / "taskdef.json").read_text())
    c = td["containerDefinitions"][0]
    assert "taskRoleArn" not in td and td["family"].startswith(PREFIX) and c["entryPoint"] == ["sh", "-c"]
    assert c["command"] == [PROGRAM.read_text()]                                               # the reviewed program, as it is
    assert {e["name"]: e["value"] for e in c["environment"]} == {
        "ROLE_MODE": "apply", "ROLE_NAME": "runrobin", "ROLE_DB": "testrobin", "ROLE_HOST": ENDPOINT, "ROLE_WRITER": "testrobin-1"}
    assert {x["name"]: x["valueFrom"] for x in c["secrets"]} == {
        "ADMIN_URL": "arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/DATABASE_ADMIN_URL",
        "NEXT_URL": "arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/DATABASE_URL_NEXT"}
    assert value not in json.dumps(td) and nothing_left(fake)
    assert "removed what this run created in ECS and the logs (checked)" in r.stdout


def test_a_string_that_is_stored_is_used_and_never_replaced(fake):
    assert run(fake).returncode == 0
    first = state(fake)["param"]["Value"]
    r = run(fake)
    assert r.returncode == 0 and "present: used as it is, never replaced" in r.stdout
    assert state(fake)["param"]["Value"] == first and state(fake)["puts"] == 1


@pytest.mark.parametrize("how, goes_on", [("lost", True), ("raced", True), ("refused", False)])
def test_a_write_that_does_not_confirm_is_followed_by_a_read_never_by_a_second_credential(fake, how, goes_on):
    r = run(fake, FAKE_PUT=how)
    s = state(fake)
    assert s["puts"] == 1 and "the write did not confirm" in r.stdout
    if goes_on:                                           # stored after all (ours, or someone's a moment earlier): used
        assert r.returncode == 0 and "ecs run-task" in calls(fake) and s["param"] is not None
    else:
        assert r.returncode == 1 and "the parameter could not be written; nothing else was done" in r.stderr
        assert "ecs register-task-definition" not in calls(fake) and s["param"] is None


def test_a_parameter_that_cannot_be_read_decides_nothing(fake):
    r = run(fake, FAKE_DESCRIBE_FAIL_AT="1")
    assert r.returncode == 1 and "could not be read" in r.stderr and "ssm put-parameter" not in calls(fake)
    r = run(fake, FAKE_DESCRIBE_FAIL_AT="3")              # the read after this run's own write
    assert r.returncode == 1 and "a stored one is used, never replaced" in r.stderr and "ecs run-task" not in calls(fake)
    assert run(fake).returncode == 0 and state(fake)["puts"] == 1          # the next run uses what was stored


def test_a_parameter_of_another_type_is_refused(fake):
    (fake[0] / "state.json").write_text(json.dumps({"tds": {}, "tasks": {}, "logs": [], "puts": 0, "param": {"Type": "String", "Value": "x"}}))
    r = run(fake)
    assert r.returncode == 1 and "is not a SecureString (String)" in r.stderr
    assert "ssm put-parameter" not in calls(fake) and "ecs register-task-definition" not in calls(fake)


@pytest.mark.parametrize("more, words", [
    ({"FAKE_STATUS": "five"}, "not as make setup-database leaves it"),
    ({"FAKE_STATUS": "missing"}, "not as make setup-database leaves it"),
    ({"FAKE_STATUS": "not"}, "not as make setup-database leaves it"),
    ({"FAKE_STATUS": "unreadable"}, "not as make setup-database leaves it"),
    ({"FAKE_STATUS": "fail"}, "the cluster's status could not be read"),
    ({"FAKE_READ_FAIL": "rds list-tags-for-resource"}, "the cluster's tags could not be read"),
    ({"FAKE_TAGS": "project\ttestrobin:used-in-production"}, "tagged as used in production"),
    ({"FAKE_READ_FAIL": "rds describe-db-clusters"}, "writer endpoint could not be read"),
])
@pytest.mark.parametrize("mode", [(), ("--check",)])
def test_a_cluster_that_is_not_this_setups_own_unused_one_stops_everything_before_any_write(fake, more, words, mode):
    r = run(fake, *mode, **more)
    made = calls(fake)
    assert r.returncode == 1 and words in r.stderr
    assert not [c for c in made if c in ("ssm put-parameter", "ssm describe-parameters", "ecs register-task-definition", "logs create-log-group")]


def test_check_writes_nothing_and_runs_the_task_read_only(fake):
    r = run(fake, "--check")
    assert r.returncode == 1 and "the parameter is missing: nothing is made yet" in r.stderr and "ssm put-parameter" not in calls(fake)
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--check")
    assert r.returncode == 0 and "CHECKED: the role runrobin and its database testrobin are as the plan says" in r.stdout
    assert "ssm put-parameter" not in calls(fake)[before:] and state(fake)["puts"] == 1
    env = {e["name"]: e["value"] for e in json.loads((fake[0] / "taskdef.json").read_text())["containerDefinitions"][0]["environment"]}
    assert env["ROLE_MODE"] == "check" and nothing_left(fake)


@pytest.mark.parametrize("kind, words", [
    ("stopped", "the container's exit code: 1"), ("cut", "the task did not finish"),
    ("exit", "the container's exit code: 1"), ("no-word", "did not read everything back as the plan says")])
def test_a_task_that_did_not_end_as_the_plan_says_is_not_done_and_is_still_removed(fake, kind, words):
    r = run(fake, FAKE_TASK=kind)
    assert r.returncode == 1 and words in r.stdout and "NOT DONE" in r.stdout and "DONE: the role" not in r.stdout
    assert nothing_left(fake)


def test_cleanup_removes_what_an_interrupted_run_left_and_leaves_a_running_one(fake):
    done, running = PREFIX + "20261118T100000Z-1-1", PREFIX + "20261118T100500Z-2-2"
    arn = lambda f: f"arn:aws:ecs:us-east-2:123456789012:task-definition/{f}:1"   # noqa: E731
    (fake[0] / "state.json").write_text(json.dumps({"puts": 0, "param": None, "logs": [done, running],
        "tds": {arn(done): "ACTIVE", arn(running): "ACTIVE"},
        "tasks": {"t-done": {"desired": "STOPPED", "last": "STOPPED", "family": done},
                  "t-run": {"desired": "RUNNING", "last": "RUNNING", "family": running}}}))
    r = run(fake, "--cleanup")
    s = state(fake)
    assert r.returncode == 1 and f"{done}: removed (checked)" in r.stdout and "its tasks are not confirmed stopped" in r.stdout
    assert s["logs"] == [running] and s["tds"][arn(done)] == "DELETE_IN_PROGRESS" and s["tds"][arn(running)] == "ACTIVE"
    assert s["tasks"]["t-run"]["last"] == "RUNNING" and "ssm put-parameter" not in calls(fake)


# --- the program's step 1: both strings, before any connection ---------------------------------------------------------
GOOD = {"ADMIN_URL": f"postgresql://testrobin_admin:adminPhrase-1_x@{ENDPOINT}:5432/postgres",
        "NEXT_URL": f"postgresql://runrobin:appPhrase-2_y@{ENDPOINT}:5432/testrobin",
        "ROLE_MODE": "apply", "ROLE_NAME": "runrobin", "ROLE_DB": "testrobin", "ROLE_HOST": ENDPOINT, "ROLE_WRITER": "testrobin-1"}


def program(tmp_path, **change):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "psql").write_text(f"#!/bin/sh\necho reached >> {tmp_path}/psql-reached\nexit 2\n")
    (bin_dir / "psql").chmod(0o755)
    tools = os.path.dirname(shutil.which("timeout") or "/usr/bin/timeout")       # GNU timeout: in the task's image; coreutils here
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin:{tools}", "ROLE_TRIES": "1", "ROLE_PAUSE": "0", **GOOD, **change}
    env = {k: v for k, v in env.items() if v is not None}
    r = subprocess.run(["sh", str(PROGRAM)], capture_output=True, text=True, env=env, timeout=60)
    return r, (tmp_path / "psql-reached").exists()


@pytest.mark.parametrize("change, words", [
    ({"NEXT_URL": GOOD["NEXT_URL"] + "?sslmode=disable"}, "the application's string is not a PostgreSQL address without options"),
    ({"NEXT_URL": GOOD["NEXT_URL"] + "?options=-c%20role%3Dx"}, "the application's string is not a PostgreSQL address without options"),
    ({"ADMIN_URL": GOOD["ADMIN_URL"] + "?host=elsewhere"}, "the master's string is not a PostgreSQL address without options"),
    ({"NEXT_URL": "mysql://runrobin:x@h:5432/testrobin"}, "the application's string is not a PostgreSQL address"),
    ({"NEXT_URL": f"postgresql://runrobin:appPhrase@elsewhere.example:5432/testrobin"}, "the application's string does not name this cluster's writer endpoint and port"),
    ({"NEXT_URL": f"postgresql://runrobin:appPhrase@{ENDPOINT}:6432/testrobin"}, "the application's string does not name this cluster's writer endpoint and port"),
    ({"NEXT_URL": f"postgresql://runrobin:appPhrase@{ENDPOINT}/testrobin"}, "the application's string is not a PostgreSQL address"),
    ({"NEXT_URL": f"postgresql://someone:appPhrase@{ENDPOINT}:5432/testrobin"}, "the application's string names another user"),
    ({"NEXT_URL": f"postgresql://runrobin:appPhrase@{ENDPOINT}:5432/runrobin"}, "the application's string names another database"),
    ({"NEXT_URL": f"postgresql://runrobin:app'Phrase@{ENDPOINT}:5432/testrobin"}, "a string's credential has a character"),
    ({"NEXT_URL": f"postgresql://runrobin:x@evil.example:5432@{ENDPOINT}:5432/testrobin"}, "a string's credential has a character"),
    ({"ADMIN_URL": f"postgresql://testrobin_admin:adminPhrase@old-db.example:5432/postgres"}, "the master's string does not name this cluster's writer endpoint and port"),
    ({"ADMIN_URL": f"postgresql://runrobin:adminPhrase@{ENDPOINT}:5432/postgres"}, "the master's string names the application's role"),
    ({"NEXT_URL": None}, "the application's string is not a PostgreSQL address"),
    ({"ROLE_MODE": "remove"}, "the mode is neither apply nor check"),
    ({"ROLE_NAME": 'runrobin"; drop role x; --'}, "not a plain name"),
    ({"ROLE_HOST": ""}, "the writer's endpoint or name was not given"),
])
def test_a_string_that_does_not_name_exactly_the_intended_target_stops_before_any_connection(tmp_path, change, words):
    r, reached = program(tmp_path, **change)
    assert r.returncode == 1 and words in r.stdout and r.stdout.strip().endswith("ROLE done rc=1") and not reached
    assert "Phrase" not in r.stdout + r.stderr


def test_without_a_timeout_program_no_call_is_made(tmp_path):
    r, reached = program(tmp_path, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin") if not os.path.exists("/usr/bin/timeout") else (None, None)
    if r is None:
        pytest.skip("this machine has /usr/bin/timeout")
    assert r.returncode == 1 and "this image has no timeout program" in r.stdout and not reached


def test_a_run_that_ends_leaves_no_process_behind(tmp_path):
    """The watchdog's sleep ends with the program, whether it stops at step 1 or later."""
    import time
    mark = "487"                                              # a deadline nobody else sleeps for
    program(tmp_path, ROLE_DEADLINE=mark, NEXT_URL="mysql://x")
    program(tmp_path, ROLE_DEADLINE=mark)
    time.sleep(0.5)
    left = subprocess.run(["pgrep", "-f", f"sleep {mark}"], capture_output=True, text=True).stdout.split()
    assert left == []


@pytest.mark.skipif(not shutil.which("timeout"), reason="GNU timeout (in the task's image; coreutils on a developer's machine)")
def test_good_strings_pass_step_one_in_both_spellings_and_then_the_connection_is_tried(tmp_path):
    for scheme in ("postgresql://", "postgresql+psycopg2://", "postgres://"):
        r, reached = program(tmp_path, NEXT_URL=scheme + GOOD["NEXT_URL"].split("://", 1)[1])
        assert "ROLE strings: both name this cluster's writer endpoint, port 5432" in r.stdout and reached
        assert r.returncode == 1 and "the master could not connect in 1 tries" in r.stdout and "Phrase" not in r.stdout + r.stderr


# --- the program against a real PostgreSQL 16.13 whose master is not a superuser ----------------------------------------
needs_docker = pytest.mark.skipif(not (os.environ.get("ROLE_DOCKER") and shutil.which("docker")),
                                  reason="ROLE_DOCKER=1 and Docker run the task's program against a real PostgreSQL 16.13")
IMAGE = "public.ecr.aws/docker/library/postgres:16.13"
STUB = "create function public.aurora_db_instance_identifier() returns text language sql as $$ select 'testrobin-1' $$;"


@pytest.fixture
def server():
    tag = f"testrobin-roletest-{os.getpid()}"
    docker = lambda *a, **k: subprocess.run(["docker", *a], capture_output=True, text=True, timeout=k.get("timeout", 300), input=k.get("input"))  # noqa: E731
    assert docker("network", "create", tag).returncode == 0
    try:
        # every statement is logged, the successful ones too: what the tests then look for in the server's log
        assert docker("run", "-d", "--rm", "--name", tag, "--network", tag, "-e", "POSTGRES_PASSWORD=superPhrase", IMAGE,
                      "postgres", "-c", "log_statement=all").returncode == 0
        for _ in range(60):
            # over TCP: the image first runs a temporary server on its socket only, and stops it again before the
            # real one starts; a readiness check on the socket can meet that one
            if docker("exec", tag, "psql", "-h", "127.0.0.1", "-U", "postgres", "-c", "select 1").returncode == 0:
                break
            subprocess.run(["sleep", "1"])
        sql = lambda text, db="postgres": docker("exec", "-i", tag, "psql", "-U", "postgres", "-d", db, "-v", "ON_ERROR_STOP=1", "-q", "-A", "-t", input=text)  # noqa: E731
        # the master as the cluster's is: no superuser, may create roles and databases; the server names itself as the writer
        setup = sql("create role testrobin_admin login nosuperuser createrole createdb password 'adminPhrase';\n" + STUB +
                    "\nalter database template0 allow_connections true;\n\\c template0\n" + STUB +
                    "\n\\c postgres\nalter database template0 allow_connections false;\n")
        assert setup.returncode == 0, setup.stderr

        def task(mode="apply", phrase="appPhrase-1", **more):
            env = {"ADMIN_URL": f"postgresql://testrobin_admin:adminPhrase@{tag}:5432/postgres",
                   "NEXT_URL": f"postgresql+psycopg2://runrobin:{phrase}@{tag}:5432/testrobin", "ROLE_MODE": mode,
                   "ROLE_NAME": "runrobin", "ROLE_DB": "testrobin", "ROLE_HOST": tag, "ROLE_WRITER": "testrobin-1",
                   "ROLE_NO_TLS": "1", "ROLE_PAUSE": "1", **more}
            flags = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
            return docker("run", "--rm", "--network", tag, "-v", f"{PROGRAM}:/task.sh:ro", *flags, IMAGE, "sh", "/task.sh")
        task.login = lambda phrase: docker("run", "--rm", "--network", tag, "-e", f"PGPASSWORD={phrase}", IMAGE,    # over the network,
                                           "psql", "-h", tag, "-U", "runrobin", "-d", "postgres", "-c", "select 1")   # as the task connects
        task.server_log = lambda: (lambda r: r.stdout + r.stderr)(docker("logs", tag))
        task.exec = lambda *a, **k: docker("exec", *a[:0], "-i", tag, *a, **k)
        yield task, sql
    finally:
        docker("rm", "-f", tag)
        docker("network", "rm", tag)


def connects(task, phrase):
    return task.login(phrase).returncode == 0


@needs_docker
def test_on_a_real_server_the_role_and_database_are_made_read_back_and_repeatable(server):
    task, sql = server
    before = task("check")
    assert before.returncode == 1 and "not made yet: the role or its database is absent" in before.stdout
    first = task()
    assert first.returncode == 0 and DONE in first.stdout, first.stdout
    assert "ROLE role: made" in first.stdout
    # PostgreSQL 16: a master that is no superuser needs the right to act as the owner for that one statement
    assert "the master was given the right to act as the role for that statement, and it was taken away again" in first.stdout
    assert "read back: login, superuser, createdb, createrole, replication, bypassrls true|false|false|false|false|false" in first.stdout
    assert "read back: explicit memberships 0; roles that may act as it 0" in first.stdout
    assert "read back: database owner, encoding, collation, character type runrobin|UTF8|en_US.UTF-8|en_US.UTF-8" in first.stdout
    assert "read back: may create in public true; relations 0" in first.stdout
    assert "Phrase" not in first.stdout + first.stderr
    again = task(phrase="appPhrase-2")                       # repeated, with the string another run would have stored
    assert again.returncode == 0 and "ROLE role: set" in again.stdout and "ROLE database: there already" in again.stdout
    assert connects(task, "appPhrase-2") and not connects(task, "appPhrase-1")
    # the app's migrations will need this: as the database's owner the role makes and drops a table of its own
    made = sql("set role runrobin; create table public.probe (id int primary key); drop table public.probe;", "testrobin")
    assert made.returncode == 0, made.stderr


@needs_docker
def test_check_changes_nothing_on_a_real_server(server):
    task, sql = server
    assert task().returncode == 0
    stored = "select r.* from pg_authid r where r.rolname in ('runrobin'); select count(*) from pg_auth_members; select datname, datdba from pg_database order by 1;"

    def snapshot():   # the role's whole row (its stored credential's hash included), every membership, every database's owner
        return sql(stored).stdout
    before = snapshot()
    r = task("check")
    assert r.returncode == 0 and DONE in r.stdout and "ROLE role:" not in r.stdout and "ROLE database:" not in r.stdout
    assert snapshot() == before


@needs_docker
@pytest.mark.parametrize("spoil, words", [
    ("create table public.kept (id int);", "the database holds 1 relation(s); nothing was changed"),
    ("\\c postgres\ncreate role elders; grant elders to runrobin;", "the role has 1 explicit membership(s); nothing was changed"),
    ("\\c postgres\nalter role runrobin replication;", "has replication or the bypass of row security; nothing was changed"),
    ("\\c postgres\nalter database testrobin owner to postgres;", "the database is not owned by the role"),
])
def test_what_does_not_fit_is_refused_and_left_exactly_as_found(server, spoil, words):
    task, sql = server
    assert task().returncode == 0
    assert sql(spoil, "testrobin").returncode == 0
    r = task(phrase="appPhrase-NEW")
    assert r.returncode == 1 and words in r.stdout and "ROLE role:" not in r.stdout, r.stdout
    stored = sql("select count(*) from pg_roles where rolname='runrobin' and rolcanlogin").stdout.strip()
    assert stored == "1"
    # the credential was not set to the new string: only the old one connects
    assert task.login("appPhrase-NEW").returncode != 0 and "password authentication failed" in task.login("appPhrase-NEW").stderr
    assert task.login("appPhrase-1").returncode == 0


@needs_docker
def test_a_server_that_names_itself_otherwise_is_not_touched(server):
    task, sql = server
    r = task(ROLE_WRITER="testrobin-2")
    assert r.returncode == 1 and "this server is not this plan's writer" in r.stdout
    assert sql("select count(*) from pg_roles where rolname='runrobin'").stdout.strip() == "0"
    assert sql("drop function public.aurora_db_instance_identifier();").returncode == 0
    r = task()
    assert r.returncode == 1 and "does not say which Aurora instance it is" in r.stdout
    assert sql("select count(*) from pg_roles where rolname='runrobin'").stdout.strip() == "0"


@needs_docker
def test_a_database_without_its_role_and_a_run_cut_between_the_two_steps(server):
    task, sql = server
    assert sql("create database testrobin;").returncode == 0
    r = task()
    assert r.returncode == 1 and "the database exists while the role does not; nothing was changed" in r.stdout
    assert sql("drop database testrobin;").returncode == 0
    assert sql("set role testrobin_admin; create role runrobin login password 'appPhrase-1';").returncode == 0   # as after step 5 alone
    r = task()
    assert r.returncode == 0 and "ROLE role: set" in r.stdout and "ROLE database: made" in r.stdout and DONE in r.stdout


@needs_docker
def test_a_grant_left_by_an_interrupted_run_never_passes_check_and_the_next_run_takes_it_away(server):
    task, sql = server
    assert task().returncode == 0
    left = sql("set role testrobin_admin; grant runrobin to testrobin_admin with set true, inherit false;")   # as after a kill
    assert left.returncode == 0, left.stderr
    r = task("check")
    assert r.returncode == 1 and "roles that may act as it 1" in r.stdout and "NOT as the plan says: roles-that-may-act-as-it" in r.stdout
    r = task()
    assert r.returncode == 0 and "roles that may act as it 0" in r.stdout and DONE in r.stdout
    assert task("check").returncode == 0
    assert task(phrase="appPhrase-3").returncode == 0 and connects(task, "appPhrase-3")    # the creator's admin option is still there


# --- The credential never reaches the server as text ---------------------------------------
@needs_docker
def test_the_credential_is_in_no_statement_the_server_logs_made_set_or_refused(server):
    task, sql = server
    assert task(phrase="firstPhrase-AAA111").returncode == 0                       # made
    assert task(phrase="secondPhrase-BBB222").returncode == 0                      # set again
    log = task.server_log()
    assert "create role" in log.lower() and "alter" in log.lower()                 # the statements are in the log,
    assert "firstPhrase-AAA111" not in log and "secondPhrase-BBB222" not in log    # the credential is not,
    assert "SCRAM-SHA-256$" in log                                                 # only what the client made of it
    assert connects(task, "secondPhrase-BBB222") and not connects(task, "firstPhrase-AAA111")


@needs_docker
def test_a_refused_change_leaves_no_credential_in_the_servers_log_either(server):
    task, sql = server
    # an otherwise fitting role that another administrator made: this master may not alter it
    assert sql("create role runrobin login;").returncode == 0
    r = task(phrase="refusedPhrase-CCC333")
    assert r.returncode == 1 and "the role could not be set" in r.stdout and "refusedPhrase" not in r.stdout + r.stderr
    assert "refusedPhrase-CCC333" not in task.server_log()
    assert sql("set role testrobin_admin; select 1;").returncode == 0
    assert sql("grant runrobin to testrobin_admin with admin option;").returncode == 0     # now it may alter it; the credential's own statement can still fail
    assert sql("alter role testrobin_admin nocreaterole;").returncode == 0
    r = task(phrase="refusedPhrase-DDD444")
    assert r.returncode == 1 and "refusedPhrase" not in r.stdout + r.stderr
    assert "refusedPhrase-DDD444" not in task.server_log()


# --- the task ends by itself: a held lock, a server that does not answer, a lost operator ------------------------------
@needs_docker
def test_a_held_lock_ends_the_statement_and_the_run_says_so(server):
    import threading
    import time
    task, sql = server
    assert task().returncode == 0
    holder = threading.Thread(target=lambda: sql("begin; alter role runrobin nocreatedb; select pg_sleep(25); commit;"))
    holder.start()
    time.sleep(2)
    began = time.monotonic()
    r = task(phrase="lockedPhrase-EEE555")
    took = time.monotonic() - began
    holder.join()
    assert r.returncode == 1 and "the role could not be set" in r.stdout and "lock timeout" in r.stdout, r.stdout
    assert took < 20                                                              # the lock was held for 25 s: the run did not wait it out
    assert not connects(task, "lockedPhrase-EEE555") and connects(task, "appPhrase-1")


def stalled(tmp_path, seconds, **change):
    """The program with a client that connects and then never answers."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "psql").write_text(f"#!/bin/sh\nexec sleep {seconds}\n")
    (bin_dir / "psql").chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin:{os.path.dirname(shutil.which('timeout'))}", "ROLE_TRIES": "1", "ROLE_PAUSE": "0", **GOOD, **change}
    import time
    began = time.monotonic()
    r = subprocess.run(["sh", str(PROGRAM)], capture_output=True, text=True, env=env, timeout=120)
    return r, time.monotonic() - began


needs_timeout = pytest.mark.skipif(not shutil.which("timeout"), reason="GNU timeout (in the task's image; coreutils on a developer's machine)")


@needs_timeout
def test_a_server_that_never_answers_ends_the_call_at_its_bound(tmp_path):
    r, took = stalled(tmp_path, 60, ROLE_CALL_S="2")
    assert r.returncode == 1 and "the master could not connect in 1 tries" in r.stdout and r.stdout.strip().endswith("ROLE done rc=1")
    assert took < 15


@needs_timeout
def test_the_program_ends_at_its_own_deadline_whoever_started_it(tmp_path):
    r, took = stalled(tmp_path, 4, ROLE_CALL_S="100", ROLE_DEADLINE="2", ROLE_TRIES="50")
    assert r.returncode == 1 and "STOPPED: the task's own deadline of 2 s was reached" in r.stdout
    assert r.stdout.strip().endswith("ROLE done rc=1") and took < 15
