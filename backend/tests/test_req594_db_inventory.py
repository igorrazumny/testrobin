"""REQ-594 phase 2 step 5: deploy/aws/db-inventory.sh reads what is in the database and around it, and only reads.

The script runs as itself against a stand-in aws. On run-task the stand-in runs the container's own program (the
text the task definition carries) with sh, giving it the secret the way ECS does, and a stand-in psql that answers
as PostgreSQL's client would. The stand-in aws answers a failure as the real CLI does (nothing on stdout, a blank
line before the error, status 254). Faults: FAKE_PG (down, echo, readwrite, query-error, late-down), FAKE_URL (the
value of DATABASE_URL), FAKE_READ_FAIL (the named reads fail), FAKE_EMPTY (the named reads answer nothing),
FAKE_NEVER_STOPS, FAKE_PRIOR, FAKE_EXIT. A call that names another cluster, family or log, that reads a parameter's
value, or that changes anything but the inventory's own task definition, task and log, is recorded as a violation.

With INVENTORY_DOCKER=1 one more case runs the container's program in the real image against a real PostgreSQL
16.13 holding the app's own schema (Docker needed): the queries themselves are then proven, not only their plumbing.
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "db-inventory.sh"
SQL = ROOT / "deploy" / "aws" / "db-inventory.sql"
PREFIX = "testrobin-db-inventory-"
OTHER = PREFIX + "20261118T100000Z-4242-7"          # another inventory, started by someone else and still at work
PASSWORD = "sentinel-PASSWORD-9f3"
HOST = "testrobin-db.c1abcdefghij.us-east-2.rds.amazonaws.com"
URL = f"postgresql+psycopg2://testrobin:{PASSWORD}@{HOST}:5432/testrobin"

_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"; PRE = "testrobin-db-inventory-"
def env(name): return os.environ.get(name, "")
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
s = json.load(open(P)) if os.path.exists(P) else {"tds": {}, "tasks": {}, "logs": []}
def save():
    with open(P + f".{os.getpid()}", "w") as f: json.dump(s, f)
    os.replace(P + f".{os.getpid()}", P)
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def out(v): print(json.dumps(v) if not isinstance(v, str) else v); sys.exit(0)
def fail(code, op, text="refused"):
    sys.stderr.write(f"\naws: [ERROR]: An error occurred ({code}) when calling the {op} operation: {text}\n"); sys.exit(254)
def violation(): open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)
def family_of(arn): return arn.split("/")[-1].split(":")[0]

READS = {"sts get-caller-identity", "rds describe-db-instances", "rds describe-db-proxies", "ec2 describe-security-groups",
         "lambda list-functions", "scheduler list-schedules", "events list-rules", "ecs list-task-definition-families",
         "ecs describe-task-definition", "iam get-role", "elbv2 describe-load-balancers", "ecs list-tasks",
         "ecs describe-tasks", "ecs list-task-definitions", "logs describe-log-groups", "logs get-log-events"}
OWN = {"logs create-log-group", "logs delete-log-group", "ecs register-task-definition", "ecs run-task", "ecs stop-task",
       "ecs deregister-task-definition", "ecs delete-task-definitions"}
if cmd not in READS | OWN: violation()                      # anything else, an SSM read of the secret included
if "--cluster" in a and arg("--cluster") != "testrobin": violation()
for flag, lead in (("--family", PRE), ("--family-prefix", PRE), ("--log-group-name", "/ecs/" + PRE), ("--log-group-name-prefix", "/ecs/" + PRE)):
    if flag in a and not arg(flag).startswith(lead): violation()
if cmd in OWN:   # what a call changes, by the inventory it belongs to: the tests ask whose it was
    whose = (arg("--log-group-name") or "")[len("/ecs/"):] or family_of(arg("--task-definition") or arg("--task-definitions") or "") \
        or s["tasks"].get(arg("--task") or "", {}).get("family", "")
    if cmd == "ecs register-task-definition": whose = json.load(open(arg("--cli-input-json")[len("file://"):]))["family"]
    with open(os.path.join(D, "changed.jsonl"), "a") as f: f.write(json.dumps([cmd, whose]) + "\n")
if cmd in env("FAKE_READ_FAIL").split(","): fail("AccessDenied", "Some", "User: arn:aws:iam::1:user/x is not authorized")
if cmd in env("FAKE_EMPTY").split(","): out("[]" if arg("--output") == "json" else "")
if cmd == "sts get-caller-identity": out(ACCT)
if cmd == "rds describe-db-instances":
    assert arg("--db-instance-identifier") == "testrobin-db", a
    out("sg-db" if arg("--output") == "text" else {"engine": "16.13", "encrypted": False, "securityGroups": ["sg-db"]})
if cmd == "rds describe-db-proxies": out([])
if cmd == "ec2 describe-security-groups":
    out([{"from": 5432, "to": 5432, "groups": ["sg-task"], "ranges": []}] if "--group-ids" in a else "sg-task")
if cmd == "lambda list-functions": out([{"name": "testrobin-lifecycle", "groups": ["sg-lambda"]}])
if cmd == "scheduler list-schedules": out([])
if cmd == "events list-rules": out([{"name": "testrobin-lifecycle-tick", "state": "ENABLED", "schedule": "rate(1 minute)"}])
if cmd == "ecs list-task-definition-families" and "--family-prefix" in a:
    # As ECS: this listing does take a beginning of a name; a family is listed while it has a definition that is
    # ACTIVE or INACTIVE (FAKE_LISTS_DELETED: also while ECS is still deleting its last one).
    assert arg("--status") == "ALL", a
    keep = ("ACTIVE", "INACTIVE", "DELETE_IN_PROGRESS") if env("FAKE_LISTS_DELETED") else ("ACTIVE", "INACTIVE")
    out("\t".join(sorted({family_of(k) for k, st in s["tds"].items() if st in keep and family_of(k).startswith(arg("--family-prefix"))})))
if cmd == "ecs list-task-definition-families": out("testrobin\ttestrobin-other")
if cmd == "ecs describe-task-definition": out("1" if arg("--task-definition") == "testrobin" else "0")
if cmd == "iam get-role": out(f"arn:aws:iam::{ACCT}:role/{arg('--role-name')}")
if cmd == "elbv2 describe-load-balancers": out("subnet-a\tsubnet-b")
if cmd == "logs create-log-group":
    name = arg("--log-group-name")[len("/ecs/"):]
    if env("FAKE_LOG_FAILS"): fail("ResourceAlreadyExistsException", "CreateLogGroup", "The specified log group already exists")
    s["logs"].append(name); save(); sys.exit(0)
if cmd == "logs describe-log-groups":
    lead = arg("--log-group-name-prefix")[len("/ecs/"):]
    out("\t".join("/ecs/" + n for n in s["logs"] if n.startswith(lead)))
if cmd == "logs delete-log-group":
    name = arg("--log-group-name")[len("/ecs/"):]
    if name in s["logs"]: s["logs"].remove(name)
    save(); sys.exit(0)
if cmd == "logs get-log-events":
    path = os.path.join(D, "task.log")
    out(open(path).read().splitlines() if os.path.exists(path) else [])
if cmd == "ecs list-tasks":
    assert arg("--desired-status") in ("RUNNING", "STOPPED"), a
    if "--family" not in a: out("arn:aws:ecs:us-east-2:123456789012:task/testrobin/the-app")   # what runs in the cluster now
    out("\t".join(k for k, t in s["tasks"].items() if t["desired"] == arg("--desired-status") and t["family"] == arg("--family")))
if cmd == "ecs list-task-definitions":
    # As ECS: --family-prefix is the family's WHOLE name here; a beginning of a name finds nothing ("testrobin" 60 revisions, "testrobi" none).
    out("\t".join(k for k, st in s["tds"].items() if st == arg("--status") and family_of(k) == arg("--family-prefix")))
if cmd == "ecs register-task-definition":
    td = json.load(open(arg("--cli-input-json")[len("file://"):]))
    json.dump(td, open(os.path.join(D, "taskdef.json"), "w"))
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task-definition/{td['family']}:1"; s["tds"][arn] = "ACTIVE"; save(); out(arn)
if cmd == "ecs run-task":
    td = json.load(open(os.path.join(D, "taskdef.json"))); c = td["containerDefinitions"][0]
    arn = f"arn:aws:ecs:us-east-2:{ACCT}:task/testrobin/{td['family'][-20:]}"
    if "taskRoleArn" in td or "FARGATE,weight=1" not in " ".join(a) or family_of(arg("--task-definition")) != td["family"]: violation()
    if env("FAKE_NEVER_STOPS"): s["tasks"][arn] = {"desired": "RUNNING", "last": "RUNNING", "family": td["family"]}; save(); out(arn)
    s["tasks"][arn] = {"desired": "STOPPED", "last": "STOPPED", "family": td["family"]}; save()
    given = {x["name"]: x["value"] for x in c["environment"]}
    given.update({x["name"]: env("FAKE_URL") for x in c["secrets"]})       # as ECS injects a secret
    if env("FAKE_DOCKER"):   # the real image, as ECS would run it
        r = subprocess.run(["docker", "run", "--rm", "--network", env("FAKE_DOCKER")] +
                           [x for k, v in given.items() for x in ("-e", f"{k}={v}")] +
                           ["--entrypoint", c["entryPoint"][0], c["image"]] + c["entryPoint"][1:] + c["command"],
                           capture_output=True, text=True, timeout=300)
    else:
        e = dict(os.environ, TMPDIR=D, PATH=os.path.join(D, "task-bin") + ":" + os.environ["PATH"], **given)
        r = subprocess.run(c["entryPoint"] + c["command"], capture_output=True, text=True, env=e, timeout=60)
    open(os.path.join(D, "task.log"), "w").write(r.stdout + r.stderr)
    s["exit"] = r.returncode; save(); out(arn)
if cmd == "ecs describe-tasks":
    if arg("--tasks").endswith("/the-app"):   # as ECS: a task it cannot describe is an empty list and a reason, no error
        if env("FAKE_APP_TASK") == "missing": out({"tasks": [], "failures": [{"arn": arg("--tasks"), "reason": "MISSING"}]})
        if env("FAKE_APP_TASK") == "silent": out({"tasks": [], "failures": []})
        if env("FAKE_APP_TASK") == "another": out({"tasks": [{"taskArn": "arn:another", "taskDefinitionArn": "arn:td"}], "failures": []})
        out({"tasks": [{"taskArn": arg("--tasks"), "taskDefinitionArn": "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:60"}], "failures": []})
    if "lastStatus" in arg("--query"):
        t = s["tasks"][arg("--tasks")]
        if t["desired"] == "STOPPED" and t["last"] != "STOPPED": t["last"] = "STOPPED"; save(); out("DEACTIVATING")
        out(t["last"])
    out(env("FAKE_EXIT") or str(s.get("exit", 0)))
if cmd == "ecs stop-task":
    t = s["tasks"][arg("--task")]; t["desired"] = "STOPPED"
    if t["last"] == "RUNNING": t["last"] = "DEACTIVATING"
    save(); sys.exit(0)
if cmd == "ecs deregister-task-definition": s["tds"][arg("--task-definition")] = "INACTIVE"; save(); sys.exit(0)
if cmd == "ecs delete-task-definitions": s["tds"][arg("--task-definitions")] = "DELETE_IN_PROGRESS"; save(); sys.exit(0)
sys.stderr.write("stand-in: unexpected " + " ".join(a) + "\n"); sys.exit(97)
'''

_FAKE_PSQL = r'''#!/usr/bin/env python3
import json, os, re, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; mode = os.environ.get("FAKE_PG", "")
url = a[0]; HOST = url.split("@")[-1].split(":")[0].split("/")[0]
with open(os.path.join(D, "psql-calls.jsonl"), "a") as f:
    f.write(json.dumps({"scheme": url.split("://")[0], "args": a[1:], "options": os.environ.get("PGOPTIONS", ""),
                        "has_url_env": "DATABASE_URL" in os.environ}) + "\n")
def refused(text):
    sys.stderr.write(f'psql: error: connection to server at "{HOST}" (10.0.1.5), port 5432 failed: {text}\n'); sys.exit(2)
if mode == "down": refused('FATAL:  password authentication failed for user "testrobin"')
if mode == "echo": refused(f'invalid connection option in "{url}"')        # a message that repeats the whole address
if "-c" in a:
    q = a[a.index("-c") + 1]
    if q == "select 1": print("1")
    elif q == "show transaction_read_only":
        read_only = "default_transaction_read_only=on" in os.environ.get("PGOPTIONS", "") and mode != "readwrite"
        print("on" if read_only else "off")
    sys.exit(0)
path = a[a.index("-f") + 1]
if mode == "late-down": refused(f"FATAL:  the database system is shutting down ({url})")
for line in open(path).read().splitlines():
    m = re.match(r"\\echo (SECTION \S+)", line)
    if m:
        print(m.group(1)); print("a|row")
        if mode == "query-error" and m.group(1) == "SECTION roles":
            sys.stderr.write(f"psql:{path}:40: ERROR:  permission denied for table pg_something\n")
'''


@pytest.fixture
def fake(tmp_path):
    folder = tmp_path / "fake"
    for sub, name, text in (("bin", "aws", _FAKE_AWS), ("task-bin", "psql", _FAKE_PSQL)):
        (folder / sub).mkdir(parents=True)
        (folder / sub / name).write_text(text)
        (folder / sub / name).chmod(0o755)
    return folder


def run(fake, *args, **env):
    e = {**os.environ, "PATH": f"{fake / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(fake), "FAKE_URL": URL,
         "INVENTORY_PAUSE": "0", "INVENTORY_LIMIT": "4", **env}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake, name="calls.jsonl"):
    path = fake / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def state(fake):
    return json.loads((fake / "state.json").read_text())


def changed(fake):
    """Every call that changed something, as [what, whose]: whose is the inventory's own name."""
    path = fake / "changed.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def another_inventory(fake):
    """Someone else's inventory, at work: its task running, its definition active, its log there."""
    (fake / "state.json").write_text(json.dumps({
        "tds": {f"arn:aws:ecs:us-east-2:123456789012:task-definition/{OTHER}:9": "ACTIVE"},
        "tasks": {"arn:aws:ecs:us-east-2:123456789012:task/testrobin/other": {"desired": "RUNNING", "last": "RUNNING", "family": OTHER}},
        "logs": [OTHER]}))


def clean(fake, r):
    """Nothing of this run's inventory is left, nothing of anyone else's was touched, and no secret was shown."""
    assert not (fake / "violation").exists(), (fake / "violation").read_text()
    s = state(fake)
    own = lambda name: name.startswith(PREFIX) and name != OTHER   # noqa: E731
    assert all(t["last"] == "STOPPED" for t in s["tasks"].values() if own(t["family"]))
    assert not [name for name in s["logs"] if own(name)]
    assert all(status == "DELETE_IN_PROGRESS" for arn, status in s["tds"].items() if own(arn.split("/")[-1].split(":")[0]))
    whose = {name for _, name in changed(fake)}
    assert len(whose) <= 1 and OTHER not in whose and all(own(name) for name in whose), changed(fake)   # one name, its own
    shown = r.stdout + r.stderr
    assert PASSWORD not in shown and HOST not in shown and "10.0.1.5" not in shown, shown
    return shown


def sections():
    return re.findall(r"^\\echo SECTION (\S+)$", SQL.read_text(), flags=re.M)


def test_the_inventory_reads_every_section_in_a_read_only_session_and_leaves_nothing(fake):
    r = run(fake)
    shown = clean(fake, r)
    assert r.returncode == 0, shown
    assert "INVENTORY read-only on" in shown and "INVENTORY done rc=0" in shown
    assert "DONE: the inventory is complete" in shown and "INCOMPLETE" not in shown
    for name in sections():
        assert f"  SECTION {name}" in shown
    assert len(sections()) >= 20 and sections()[-1] == "end"
    assert "removed what the inventory created (checked)" in shown
    for around in ("instance", "proxies", "who-may-connect", "functions-in-a-network", "schedules", "rules",
                   "task-definitions-given-the-database", "task-definitions-of-running-tasks"):
        assert f"AROUND {around}" in shown
    assert "AROUND proxies\n  (none)" in shown
    assert "(the latest active revision of each family only; older revisions are not read)\n  testrobin\n" in shown   # its scope said
    assert "whatever its revision)\n  arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:60\n" in shown
    assert "what each one targets is not read here" in shown


def test_the_task_gets_the_secret_from_ecs_and_this_machine_never_reads_it(fake):
    r = run(fake)
    assert r.returncode == 0, r.stdout + r.stderr
    td = json.loads((fake / "taskdef.json").read_text())
    container = td["containerDefinitions"][0]
    injected = container["secrets"]                                         # by reference: ECS reads the value, not this machine
    assert injected == [{"name": "DATABASE_URL",
                         "valueFrom": "arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/DATABASE_URL"}]
    assert "taskRoleArn" not in td and container["image"].endswith("postgres:16.13")
    assert PASSWORD not in json.dumps(td) and HOST not in json.dumps(td)
    assert not any(c[0] == "ssm" for c in calls(fake))                      # the stand-in would have refused it too
    assert [e["name"] for e in container["environment"]] == ["INVENTORY_SQL"]
    assert container["environment"][0]["value"] == SQL.read_text()


@pytest.mark.parametrize("url, scheme", [
    (URL, "postgresql"),                                                     # the app's form, with its driver named
    (f"postgresql://u:{PASSWORD}@{HOST}/db", "postgresql"),
    (f"postgres://u:{PASSWORD}@{HOST}/db", "postgres"),
])
def test_psql_is_given_an_address_it_understands_and_read_only_sessions(fake, url, scheme):
    r = run(fake, FAKE_URL=url)
    assert r.returncode == 0, r.stdout + r.stderr
    made = calls(fake, "psql-calls.jsonl")
    assert len(made) == 3 and {c["scheme"] for c in made} == {scheme}
    assert all("default_transaction_read_only=on" in c["options"] and "statement_timeout" in c["options"] for c in made)
    assert all(c["has_url_env"] is False for c in made)                      # the value is not left in the environment
    assert all("-w" in c["args"] and "-X" in c["args"] for c in made)       # never asks for a password, reads no rc file


def test_a_value_that_is_no_postgresql_address_is_said_without_showing_it(fake):
    r = run(fake, FAKE_URL=f"mysql://u:{PASSWORD}@{HOST}/db")
    shown = clean(fake, r)
    assert r.returncode == 1 and "the value is not a PostgreSQL address" in shown and "INCOMPLETE" in shown
    assert calls(fake, "psql-calls.jsonl") == []


@pytest.mark.parametrize("mode, said", [
    ("down", "INVENTORY connect rc=1 (password authentication failed)"),
    ("echo", "INVENTORY connect rc=1 (a cause not on the list)"),            # the client repeated the whole address
])
def test_a_connection_that_fails_names_a_cause_from_a_fixed_list_and_shows_no_address_or_password(fake, mode, said):
    r = run(fake, FAKE_PG=mode)
    shown = clean(fake, r)
    assert r.returncode == 1 and said in shown and "INCOMPLETE" in shown and "DONE:" not in shown
    assert not any("-f" in c["args"] for c in calls(fake, "psql-calls.jsonl"))


def test_a_session_that_is_not_read_only_stops_before_the_first_query(fake):
    r = run(fake, FAKE_PG="readwrite")
    shown = clean(fake, r)
    assert r.returncode == 1 and "INVENTORY read-only off" in shown
    assert "the session did not say it is read-only" in shown and "INCOMPLETE" in shown
    assert not any("-f" in c["args"] for c in calls(fake, "psql-calls.jsonl"))


def test_a_section_that_fails_is_shown_in_place_the_rest_is_still_read_and_the_whole_is_incomplete(fake):
    r = run(fake, FAKE_PG="query-error")
    shown = clean(fake, r)
    assert r.returncode == 1 and "ERROR:  permission denied for table pg_something" in shown
    assert "  SECTION end" in shown and "INVENTORY done rc=1" in shown
    assert "INCOMPLETE" in shown and "DONE:" not in shown


def test_a_connection_lost_during_the_queries_shows_no_address_or_password(fake):
    r = run(fake, FAKE_PG="late-down")
    shown = clean(fake, r)
    assert r.returncode == 1 and "the database system is shutting down" in shown and "INCOMPLETE" in shown


@pytest.mark.parametrize("read", ["rds describe-db-proxies", "lambda list-functions", "scheduler list-schedules",
                                  "events list-rules", "ecs describe-task-definition",
                                  "rds describe-db-instances"])
def test_a_read_around_the_database_that_fails_is_unreadable_never_none(fake, read):
    r = run(fake, FAKE_READ_FAIL=read)
    shown = clean(fake, r)
    assert r.returncode == 1 and "unreadable (" in shown and "INCOMPLETE" in shown and "DONE:" not in shown
    assert "a section around the database was unreadable" in shown
    assert "INVENTORY done rc=0" in shown                                    # the database's part is still read


def test_an_empty_answer_reads_none(fake):
    r = run(fake, FAKE_EMPTY="events list-rules,lambda list-functions")
    shown = clean(fake, r)
    assert r.returncode == 0 and "AROUND functions-in-a-network\n  (none)" in shown
    assert "AROUND rules (by name; what each one targets is not read here)\n  (none)" in shown


def test_a_task_that_does_not_stop_is_stopped_seen_stopped_and_removed(fake):
    r = run(fake, FAKE_NEVER_STOPS="1")
    shown = clean(fake, r)
    assert r.returncode == 1 and "the task did not stop in time" in shown
    assert any(c[:2] == ["ecs", "stop-task"] for c in calls(fake))
    assert "removed what the inventory created (checked)" in shown
    assert [c for c, _ in changed(fake)].index("ecs stop-task") < [c for c, _ in changed(fake)].index("logs delete-log-group")


def test_a_container_that_fails_makes_the_inventory_incomplete(fake):
    r = run(fake, FAKE_EXIT="137")
    shown = clean(fake, r)
    assert r.returncode == 1 and "the container's exit code: 137" in shown and "INCOMPLETE" in shown


def test_each_run_names_what_it_makes_after_itself(fake):
    names = set()
    for _ in range(2):
        assert run(fake).returncode == 0
        td = json.loads((fake / "taskdef.json").read_text())
        names.add(td["family"])
        assert td["containerDefinitions"][0]["logConfiguration"]["options"]["awslogs-group"] == "/ecs/" + td["family"]
    assert len(names) == 2 and all(re.fullmatch(PREFIX + r"\d{8}T\d{6}Z-\d+-\d+", name) for name in names)


@pytest.mark.parametrize("fault", [{}, {"FAKE_LOG_FAILS": "1"}, {"FAKE_NEVER_STOPS": "1"}, {"FAKE_PG": "down"},
                                   {"FAKE_READ_FAIL": "ecs register-task-definition"}, {"FAKE_READ_FAIL": "ecs run-task"}])
def test_another_inventory_at_work_is_never_touched_however_this_one_ends(fake, fault):
    another_inventory(fake)
    before = state(fake)
    r = run(fake, **fault)
    shown = clean(fake, r)
    after = state(fake)
    assert after["tasks"]["arn:aws:ecs:us-east-2:123456789012:task/testrobin/other"] == before["tasks"]["arn:aws:ecs:us-east-2:123456789012:task/testrobin/other"]
    assert after["tds"][f"arn:aws:ecs:us-east-2:123456789012:task-definition/{OTHER}:9"] == "ACTIVE" and OTHER in after["logs"]
    assert f"note: another inventory's resources exist ({OTHER}); they are not touched" in shown
    assert (r.returncode == 0) == (fault == {})


def test_cleanup_removes_what_an_interrupted_inventory_left_and_leaves_one_at_work_alone(fake):
    another_inventory(fake)
    s = state(fake)
    left = PREFIX + "20261117T090000Z-1-1"                               # an interrupted run: its task long stopped
    s["tds"][f"arn:aws:ecs:us-east-2:123456789012:task-definition/{left}:1"] = "ACTIVE"
    s["tasks"]["arn:aws:ecs:us-east-2:123456789012:task/testrobin/left"] = {"desired": "STOPPED", "last": "STOPPED", "family": left}
    s["logs"].append(left)
    (fake / "state.json").write_text(json.dumps(s))
    r = run(fake, "--cleanup")
    after = state(fake)
    assert r.returncode == 1 and f"{left}: removed (checked)" in r.stdout          # not everything could go
    assert left not in after["logs"] and after["tds"][f"arn:aws:ecs:us-east-2:123456789012:task-definition/{left}:1"] == "DELETE_IN_PROGRESS"
    assert f"{OTHER}: its tasks are not confirmed stopped" in r.stdout and "ends by itself; run this again afterwards" in r.stdout
    assert OTHER in after["logs"] and after["tds"][f"arn:aws:ecs:us-east-2:123456789012:task-definition/{OTHER}:9"] == "ACTIVE"
    assert after["tasks"]["arn:aws:ecs:us-east-2:123456789012:task/testrobin/other"]["last"] == "RUNNING"
    assert {name for _, name in changed(fake)} == {left} and not any(c[:2] == ["ecs", "stop-task"] for c in calls(fake))
    assert not (fake / "violation").exists()


def test_cleanup_with_nothing_left_says_so_and_a_failed_listing_removes_nothing(fake):
    r = run(fake, "--cleanup")
    assert r.returncode == 0 and "nothing of an inventory was found" in r.stdout and changed(fake) == []
    another_inventory(fake)
    r = run(fake, "--cleanup", FAKE_READ_FAIL="logs describe-log-groups")
    assert r.returncode == 1 and "could not read which inventories left something; nothing was removed" in r.stderr
    assert changed(fake) == []
    r = run(fake, FAKE_READ_FAIL="ecs list-task-definition-families")      # the start cannot see who else is there
    assert r.returncode == 1 and "nothing was made" in r.stderr and changed(fake) == []
    r = run(fake, "--cleanup", FAKE_READ_FAIL="ecs list-task-definition-families")
    assert r.returncode == 1 and "nothing was removed" in r.stderr and changed(fake) == []


def test_a_run_that_cannot_read_its_own_definitions_at_the_end_says_what_may_be_left(fake):
    r = run(fake, FAKE_READ_FAIL="ecs list-task-definitions")
    assert r.returncode == 1 and "LEFT BEHIND" in r.stdout and "task definitions ACTIVE (unreadable)" in r.stdout
    assert "removed what the inventory created (checked)" not in r.stdout      # unknown is not "removed"


@pytest.mark.parametrize("left", ["an active definition and no log", "an inactive definition and no log", "a log and no definition"])
def test_cleanup_finds_an_inventory_by_its_definition_alone_or_its_log_alone(fake, left):
    name = PREFIX + "20261117T090000Z-1-1"
    arn = f"arn:aws:ecs:us-east-2:123456789012:task-definition/{name}:1"
    (fake / "state.json").write_text(json.dumps({
        "tds": {} if left.startswith("a log") else {arn: "ACTIVE" if left.startswith("an active") else "INACTIVE"},
        "tasks": {}, "logs": [name] if left.startswith("a log") else []}))
    r = run(fake, "--cleanup")
    after = state(fake)
    assert r.returncode == 0 and f"{name}: removed (checked)" in r.stdout and "nothing of an inventory was found" not in r.stdout
    assert after["logs"] == [] and all(status == "DELETE_IN_PROGRESS" for status in after["tds"].values())
    assert {whose for _, whose in changed(fake)} == {name}


def test_a_family_ecs_still_lists_while_deleting_it_is_nothing_to_do(fake):
    name = PREFIX + "20261117T090000Z-1-1"
    (fake / "state.json").write_text(json.dumps({
        "tds": {f"arn:aws:ecs:us-east-2:123456789012:task-definition/{name}:1": "DELETE_IN_PROGRESS"}, "tasks": {}, "logs": []}))
    r = run(fake, "--cleanup", FAKE_LISTS_DELETED="1")
    assert r.returncode == 0 and "nothing of an inventory was found" in r.stdout and changed(fake) == []


@pytest.mark.parametrize("how, why", [("missing", "MISSING"), ("silent", "no answer about it"), ("another", "no answer about it")])
def test_a_listed_task_that_ecs_does_not_describe_makes_that_section_unreadable(fake, how, why):
    r = run(fake, FAKE_APP_TASK=how)
    shown = clean(fake, r)
    assert r.returncode == 1 and "INCOMPLETE" in shown and "DONE:" not in shown
    assert f"whatever its revision)\n  unreadable (the task the-app was listed but ECS did not describe it ({why}))" in shown
    assert "whatever its revision)\n  (none)" not in shown


def test_bad_arguments_change_nothing(fake):
    for args in (["--remove"], ["--cleanup", "x"]):
        r = run(fake, *args)
        assert r.returncode == 1 and "usage: db-inventory.sh [--cleanup]" in r.stderr and calls(fake) == []


def test_the_queries_only_read():
    text = re.sub(r"--[^\n]*", "", SQL.read_text()).lower()
    text = re.sub(r"^\\set [^\n]*", "", text, flags=re.M)                  # psql's own variable, no statement
    text = re.sub(r"'[^']*'", "''", text)                                    # what is inside a string is not a statement
    words = set(re.findall(r"[a-z_]+", text))
    writing = {"insert", "update", "delete", "truncate", "create", "alter", "drop", "grant", "revoke", "copy", "vacuum",
               "analyze", "reindex", "refresh", "call", "do", "set", "reset", "lock", "comment", "cluster", "nextval", "setval",
               "pg_terminate_backend", "pg_cancel_backend", "lo_import", "lo_export", "dblink", "pg_read_file"}
    assert not words & writing, words & writing
    assert "query" not in words                                              # no other session's statement text
    statements = [s for s in re.split(r";|\\gexec", text) if s.strip()]
    # a setting's value is printed only through the case that withholds what could carry a credential
    assert "setconfig::text" not in text and len(re.findall(r"\(value withheld\)", SQL.read_text())) >= 3
    assert not re.search(r"select name, setting\b", text)
    for statement in statements:
        body = re.sub(r"\\(echo|t)[^\n]*", "", statement).strip()         # psql's own \echo and \t are no statements
        assert not body or body.startswith("select"), body[:80]


needs_docker = pytest.mark.skipif(not (os.environ.get("INVENTORY_DOCKER") and shutil.which("docker")),
                                  reason="set INVENTORY_DOCKER=1 with Docker running to try the queries on a real PostgreSQL 16.13")


@needs_docker
def test_the_real_client_reads_a_real_postgresql_holding_the_apps_schema(fake):   # the queries themselves, not their plumbing
    net, server, phrase = f"inv-net-{os.getpid()}", f"inv-db-{os.getpid()}", f"local-only-{os.getpid()}"
    image = re.search(r"^IMAGE=(\S+)", SCRIPT.read_text(), flags=re.M).group(1)
    docker = lambda *a, **k: subprocess.run(["docker", *a], capture_output=True, text=True, timeout=k.get("timeout", 300))
    try:
        assert docker("network", "create", net).returncode == 0
        started = docker("run", "-d", "--rm", "--name", server, "--network", net, "-e", f"POSTGRES_PASSWORD={phrase}",
                         "-e", "POSTGRES_USER=testrobin", "-e", "POSTGRES_DB=testrobin", "-p", "127.0.0.1::5432", image)
        assert started.returncode == 0, started.stderr
        port = docker("port", server, "5432/tcp").stdout.strip().rsplit(":", 1)[-1]
        for _ in range(60):
            if docker("exec", server, "pg_isready", "-U", "testrobin").returncode == 0:
                break
            time.sleep(1)
        local = f"postgresql+psycopg2://testrobin:{phrase}@127.0.0.1:{port}/testrobin"
        migrated = subprocess.run([str(ROOT / ".venv" / "bin" / "python"), "-c",
                                   "from backend.db import init_db; init_db()"], capture_output=True, text=True, cwd=ROOT,
                                  env=dict(os.environ, DATABASE_URL=local, RUNROBIN_USE_DB="true"), timeout=300)
        assert migrated.returncode == 0, migrated.stderr[-2000:]
        planted = f"host=db.internal.example user=someone {'pass' + 'word'}={PASSWORD}"     # a key/value connection string
        for statement in (f"alter role testrobin set app.connection to '{planted}'",
                          f"alter database testrobin set app.other to '{planted}'",
                          "alter role testrobin set search_path to public"):
            done = docker("exec", server, "psql", "-U", "testrobin", "-d", "testrobin", "-v", "ON_ERROR_STOP=1", "-c", statement)
            assert done.returncode == 0, done.stderr
        r = run(fake, FAKE_URL=f"postgresql+psycopg2://testrobin:{phrase}@{server}:5432/testrobin", FAKE_DOCKER=net,
                INVENTORY_LIMIT="30")
        shown = r.stdout + r.stderr
        if os.environ.get("INVENTORY_SHOW"):                                 # a file to read what the real run printed
            Path(os.environ["INVENTORY_SHOW"]).write_text(shown)
        assert r.returncode == 0, shown
        assert "INVENTORY read-only on" in shown and "INVENTORY done rc=0" in shown and "ERROR" not in shown
        assert phrase not in shown
        assert PASSWORD not in shown and "db.internal.example" not in shown        # a setting's value can hold anything
        assert "|app.connection|(value withheld)" in shown and "|app.other|(value withheld)" in shown
        assert "|search_path|public" in shown                                      # a name on the list is still shown
        for name in sections():
            assert f"  SECTION {name}" in shown
        assert "public.runs|" in shown and "public.alembic_version|1" in shown      # exact row counts by table
        assert re.search(r"^  [0-9a-z_]+$", shown.split("SECTION migration-version")[1], flags=re.M)
    finally:
        docker("rm", "-f", server)
        docker("network", "rm", net)
