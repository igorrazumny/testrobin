"""REQ-481 clause 6, build plan revision 6: make end-legacy-runs, the operator's step (deploy/aws/end_legacy_runs.py).

The script is loaded as it is. Its door to AWS is replaced by a world that keeps roles, policies, parameters, task
definitions, tasks and logs, evaluates a role's policy as IAM does for these cases (allow, explicit deny, resources by
pattern, StringEquals conditions; a missing context key matches nothing), and runs a started task for real: the
step's own program (deploy/aws/end_legacy_runs_task.py) against the app's tables in SQLite, with an SSM that asks
the task role's policy before every call. So the whole step is run, from the barrier to the marker.
"""
import contextlib
import fnmatch
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from backend.tests.test_req481_cutover_barrier import ACCOUNT, NEW, OLD, World, arn, said
from backend.tests.test_req481_end_legacy_runs_task import IDENT, Db

ROOT = Path(__file__).resolve().parents[2]
SCOPE, MARKER = "/testrobin/cutover/legacy-runs", "/testrobin/cutover/finished"
SCOPE_ARN = f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{SCOPE}"


def load():
    spec = importlib.util.spec_from_file_location("end_legacy_runs", ROOT / "deploy" / "aws" / "end_legacy_runs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = load()


def allowed(statements, action, resource, context):
    """IAM's decision for one request: an explicit deny wins, then an allow, else nothing allows it."""
    def matches(statement):
        actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        return (action in actions and fnmatch.fnmatchcase(resource, statement["Resource"])
                and all(context.get(key) == value for key, value in statement.get("Condition", {}).get("StringEquals", {}).items()))
    hits = [s["Effect"] for s in statements if matches(s)]
    return "explicitDeny" if "Deny" in hits else "allowed" if "Allow" in hits else "implicitDeny"


class Denied(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class RoleSsm:
    """SSM as a task that has taken a role sees it."""

    def __init__(self, cloud, role):
        self.cloud, self.role = cloud, role

    def put_parameter(self, Name, Value, Type, Tier, Overwrite, **_):
        arn_ = f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{Name}"
        key = {"kms:ViaService": "ssm.us-east-2.amazonaws.com", "kms:EncryptionContext:PARAMETER_ARN": arn_}
        if (self.cloud.may(self.role, "ssm:PutParameter", arn_, {"ssm:Overwrite": "true" if Overwrite else "false"}) != "allowed"
                or self.cloud.may(self.role, "kms:GenerateDataKey", "*", key) != "allowed"):
            raise Denied("AccessDeniedException")
        self.cloud.before_put()
        if Name in self.cloud.params and not Overwrite:
            raise Denied("ParameterAlreadyExists")
        self.cloud.params[Name] = {"Value": Value, "Type": Type, "Tier": Tier}
        if self.cloud.lose_put:
            raise TimeoutError("the answer never arrived")


class Cloud(World):
    """The barrier's world, proved, plus IAM, the parameters' other calls, and ECS tasks that really run."""

    def __init__(self, db):
        super().__init__()
        self.db, self.roles, self.definitions, self.logs, self.ran = db, {}, {}, {}, []
        self.before_put, self.lose_put, self.after_task, self.never_stops, self.sim = (lambda: None), False, (lambda kind: None), False, {}
        self.unlisted = False      # ECS lists a started task only some time after it has started it
        self.lose_start = False    # the task starts, and the answer to RunTask never arrives

    def may(self, role, action, resource, context):
        return allowed(self.roles[role]["policies"].get("capture", {"Statement": []})["Statement"], action, resource, context)

    def aws(self, *args):
        args = list(args)
        cmd = " ".join(args[:2])
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail:
            self.calls.append(args)
            return self.fail[cmd]
        if cmd == "sts get-caller-identity":
            return 0, ACCOUNT, ""
        if cmd == "ssm describe-parameters":
            option, value = re.search(r"Option=(\w+),Values=(.*)", after("--parameter-filters")).groups()
            names = [n for n in self.params if (n == value if option == "Equals" else n.startswith(value))]
            return 0, json.dumps({"Parameters": [{"Name": n, "Type": self.params[n]["Type"]} for n in names]}), ""
        if cmd == "ssm get-parameter":
            name = after("--name")
            if name not in self.params:
                return said("ParameterNotFound", "GetParameter")
            return 0, json.dumps({"Parameter": {"Name": name, **{k: self.params[name][k] for k in ("Type", "Value")}}}), ""
        if cmd == "ssm delete-parameter":
            return (0, "", "") if self.params.pop(after("--name"), None) else said("ParameterNotFound", "DeleteParameter")
        if cmd == "ssm put-parameter" and after("--name") == MARKER:
            self.calls.append(args)
            if "the marker's write" in self.fail:
                return self.fail["the marker's write"]
            if MARKER in self.params:
                return said("ParameterAlreadyExists", "PutParameter")
            self.params[MARKER] = {"Value": after("--value"), "Type": after("--type")}
            return 0, "{}", ""
        if cmd.startswith("iam "):
            return self.iam(args, after)
        if cmd in ("elbv2 describe-load-balancers", "ec2 describe-security-groups"):
            return 0, "subnet-a\tsubnet-b" if cmd.startswith("elbv2") else "sg-task", ""
        if cmd in ("logs create-log-group", "logs delete-log-group"):
            (self.logs.setdefault if "create" in cmd else self.logs.pop)(after("--log-group-name"), {} if "create" in cmd else None)
            return 0, "", ""
        if cmd == "logs describe-log-groups":
            return 0, json.dumps({"logGroups": [{"logGroupName": g} for g in self.logs if g.startswith(after("--log-group-name-prefix"))]}), ""
        if cmd == "logs get-log-events":
            lines = self.logs.get(after("--log-group-name"), {}).get(after("--log-stream-name"), [])
            return 0, json.dumps({"events": [{"message": line} for line in lines]}), ""
        if cmd == "ecs register-task-definition":
            definition = json.loads(after("--cli-input-json"))
            self.definitions[definition["family"]] = {"definition": definition, "status": "ACTIVE"}
            return 0, f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/{definition['family']}:1", ""
        if cmd == "ecs run-task":
            self.calls.append(args)
            started = self.start(after("--task-definition").split("/")[1].split(":")[0])
            return said("ServerException", "RunTask", "no answer") if self.lose_start else (0, started, "")
        if cmd == "ecs stop-task":
            self.calls.append(args)
            return 0, "", ""
        if cmd in ("ecs list-task-definitions", "ecs list-task-definition-families"):
            status, prefix = after("--status"), after("--family-prefix")
            found = [f for f, d in self.definitions.items() if (status == "ALL" or d["status"] == status)
                     and (f == prefix if "definitions" in cmd else f.startswith(prefix))]
            key = "taskDefinitionArns" if "definitions" in cmd else "families"
            return 0, json.dumps({key: [f"td/{f}:1" if "definitions" in cmd else f for f in found]}), ""
        if cmd in ("ecs deregister-task-definition", "ecs delete-task-definitions"):
            family = args[3].split("/")[1].split(":")[0]
            if "delete" in cmd:
                self.definitions.pop(family, None)
            else:
                self.definitions[family]["status"] = "INACTIVE"
            return 0, "", ""
        if cmd == "ecs list-tasks" and "--family" in args:
            listed = [] if self.unlisted else [a for a, t in self.tasks.items()
                                               if t and t.get("family") == after("--family") and t["desired"] == after("--desired-status")]
            return 0, json.dumps({"taskArns": listed}), ""
        return super().aws(*args)

    def iam(self, args, after):
        cmd, name = args[1], after("--role-name") if "--role-name" in args else None
        if cmd == "simulate-principal-policy":
            role = after("--policy-source-arn").rsplit("/", 1)[1]
            context = dict(re.match(r"ContextKeyName=(.*),ContextKeyValues=(.*),ContextKeyType=string", e).groups()
                           for e in (args[args.index("--context-entries") + 1:] if "--context-entries" in args else []))
            action = after("--action-names")
            return 0, self.sim.get(action, self.may(role, action, after("--resource-arns"), context)), ""
        if cmd == "list-roles":
            return 0, json.dumps({"Roles": [{"RoleName": n} for n in sorted(self.roles)] + [{"RoleName": "testrobin-exec-role"}]}), ""
        if name == "testrobin-exec-role" and cmd == "get-role":      # the app's execution role is there, as in the account
            return 0, f"arn:aws:iam::{ACCOUNT}:role/{name}", ""
        if name not in self.roles and cmd != "create-role":
            return said("NoSuchEntity", {"get-role": "GetRole", "delete-role": "DeleteRole", "delete-role-policy": "DeleteRolePolicy"}.get(cmd, "X"))
        if cmd == "get-role" and "--query" in args:
            return 0, f"arn:aws:iam::{ACCOUNT}:role/{name}", ""
        if cmd == "get-role":
            return 0, json.dumps({"Role": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{name}", "AssumeRolePolicyDocument": self.roles[name]["trust"]}}), ""
        if cmd == "create-role":
            self.roles[name] = {"trust": json.loads(after("--assume-role-policy-document")), "policies": {}, "attached": []}
        elif cmd == "list-attached-role-policies":
            return 0, json.dumps({"AttachedPolicies": self.roles[name]["attached"]}), ""
        elif cmd == "list-role-policies":
            return 0, json.dumps({"PolicyNames": sorted(self.roles[name]["policies"])}), ""
        elif cmd == "put-role-policy":
            self.roles[name]["policies"][after("--policy-name")] = json.loads(after("--policy-document"))
        elif cmd == "get-role-policy":
            return 0, json.dumps({"PolicyDocument": self.roles[name]["policies"][after("--policy-name")]}), ""
        elif cmd == "delete-role-policy":
            self.roles[name]["policies"].pop(after("--policy-name"), None)
        elif cmd == "delete-role":
            del self.roles[name]
        return 0, "{}", ""

    def start(self, family):
        """A started task runs at once and has stopped by the first look; its lines are its log."""
        definition = self.definitions[family]["definition"]
        container = definition["containerDefinitions"][0]
        env = {e["name"]: e["value"] for e in container["environment"]}
        role = definition["taskRoleArn"].rsplit("/", 1)[1] if "taskRoleArn" in definition else None
        kind = family.split("-")[2]
        self.ran.append(kind)
        out = io.StringIO()
        if kind == "proof":
            lines, code, p = [], 0, env["P"]
            ssm = RoleSsm(self, role)
            for what, do in (("create", lambda: ssm.put_parameter(p, "proof", "SecureString", "Advanced", False)),
                             ("create again", lambda: ssm.put_parameter(p, "proof", "SecureString", "Advanced", False)),
                             ("overwrite", lambda: ssm.put_parameter(p, "other", "SecureString", "Advanced", True)),
                             ("another name", lambda: ssm.put_parameter(p + "-other", "proof", "SecureString", "Advanced", False)),
                             ("read", lambda: (_ for _ in ()).throw(Denied("AccessDeniedException"))
                              if self.may(role, "ssm:GetParameter", f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{p}", {}) != "allowed" else None),
                             ("delete", lambda: (_ for _ in ()).throw(Denied("AccessDeniedException"))
                              if self.may(role, "ssm:DeleteParameter", f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{p}", {}) != "allowed" else self.params.pop(p))):
                try:
                    do()
                    lines.append(f"PROOF {what}: allowed")
                except Denied as denied:
                    lines.append(f"PROOF {what}: {denied.response['Error']['Code']}")
            lines.append("PROOF done rc=0")
        else:
            for key, source in ((s["name"], s["valueFrom"]) for s in container["secrets"]):
                env[key] = self.params.get(source.split(":parameter", 1)[1], {}).get("Value", "postgresql://never:used@127.0.0.1:1/never")
            with contextlib.redirect_stdout(out):
                code = script.program.main(env, engine=self.db.engine, ssm=RoleSsm(self, role) if role else None,
                                           ident=lambda conn: IDENT, pause=lambda s: None)
            lines = out.getvalue().splitlines()
        one = arn(1000 + len(self.ran))
        self.tasks[one] = {"desired": "STOPPED", "last": "RUNNING" if self.never_stops else "STOPPED", "group": f"family:{family}",
                           "family": family, "digests": [container["image"].split("@")[-1] if "@sha256" in container["image"] and "aws-cli" not in container["image"] else NEW],
                           "exit": code}
        self.logs.setdefault(f"/ecs/{family}", {})[f"legacy/legacy/{one.rsplit('/', 1)[1]}"] = lines
        self.after_task(kind)
        return one


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    c = Cloud(Db(create_engine(f"sqlite:///{tmp_path}/app.db")))
    real = c.aws

    def describing(*args):   # the exit code a described task carries
        rc, out, err = real(*args)
        if rc == 0 and args[:2] == ("ecs", "describe-tasks"):
            answer = json.loads(out)
            for task in answer["tasks"]:
                task["containers"][0]["exitCode"] = c.tasks[task["taskArn"]].get("exit")
            out = json.dumps(answer)
        return rc, out, err
    monkeypatch.setattr(script.barrier, "aws", describing)
    monkeypatch.setattr(script.barrier, "git", c.git)
    monkeypatch.setattr(script, "PAUSE", 0)
    monkeypatch.setattr(script, "LIMIT", 3)
    return c


def go(capsys, cloud, *argv):
    if argv == ("--cleanup",):
        try:
            code = script.cleanup(pause=cloud.sleep)
        except script.Refused as refused:
            script.say(f"NOT DONE: {refused}")
            code = 1
        return code, capsys.readouterr().out
    code = script.main(list(argv)) if argv[0].startswith("--") and argv[0] != "--check" else None
    if code is None:
        check = argv[0] == "--check"
        try:
            code = script.step(argv[-1], check, ROOT, pause=cloud.sleep)
        except script.Refused as refused:
            script.say(f"NOT DONE: {refused}")
            code = 1
    return code, capsys.readouterr().out


def rows(cloud, *ids):
    return [cloud.db.row(one)[:2] for one in ids]


def everything_said(cloud, out):
    """Every argument of every call, every task definition and the script's whole output, as one text."""
    return out + json.dumps(cloud.calls) + json.dumps([d["definition"] for d in cloud.definitions.values()])


# --- the whole step -------------------------------------------------------------------------------------------------------------
def test_the_step_ends_the_rows_without_an_owner_and_finishes_the_cutover(capsys, cloud):
    plain, counted = cloud.db.add(), cloud.db.add(summary={"passed": 2})
    owned, ended = cloud.db.add(owner="a-task#1"), cloud.db.add(status="completed")
    seen = []
    real_start = cloud.start
    cloud.start = lambda family: seen.append(json.loads(json.dumps(cloud.definitions[family]["definition"]))) or real_start(family)
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and cloud.ran == ["capture", "write"], out
    assert rows(cloud, plain, counted, owned, ended) == [("failed", None), ("failed", None), ("running", "a-task#1"), ("completed", None)]
    assert cloud.db.row(counted)[2] == {"passed": 2, "status_message": "TestRobin stopped during the run", "interrupted": True}
    marker = json.loads(cloud.params[MARKER]["Value"])
    assert cloud.params[MARKER]["Type"] == "String" and marker["image"] == NEW and marker["rows"] == 2
    assert marker["read_back"].startswith("2 interrupted, 0 ended otherwise")
    assert "DONE: 2 interrupted" in out and "the barrier is proved at" in out and "the stored scope: 2 row(s), of this image" in out
    scope = cloud.params[SCOPE]
    assert scope["Type"] == "SecureString" and scope["Tier"] == "Advanced" and json.loads(scope["Value"])["runs"] == sorted([plain, counted])
    capture, write = seen
    image = f"{ACCOUNT}.dkr.ecr.us-east-2.amazonaws.com/testrobin@{NEW}"
    assert capture["taskRoleArn"].endswith(":role/testrobin-cutover-capture") and "taskRoleArn" not in write
    for definition in seen:
        box = definition["containerDefinitions"][0]
        assert box["image"] == image and box["entryPoint"] == ["python", "-u", "-c"] and box["command"] == [script.program_text()]
        assert box["logConfiguration"]["options"]["awslogs-group"] == f"/ecs/{definition['family']}"
    only = [{"name": "DATABASE_URL", "valueFrom": f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/testrobin/DATABASE_URL"}]
    assert only == capture["containerDefinitions"][0]["secrets"]          # the capture gets the database's address and nothing else
    assert {"name": "LEGACY_SCOPE", "valueFrom": SCOPE_ARN} in write["containerDefinitions"][0]["secrets"]   # injected, never passed
    assert {e["name"] for e in write["containerDefinitions"][0]["environment"]} == {"LEGACY_MODE", "LEGACY_IMAGE"}
    # no id anywhere outside the scope: not in the output, in an argument of a call, or in a task definition
    said_ = everything_said(cloud, out) + json.dumps(seen)
    assert not [one for one in (plain, counted, owned, ended) if one in said_]
    # what the run made is gone again: the role, the task definitions, the logs
    assert cloud.roles == {} and cloud.definitions == {} and cloud.logs == {} and "the role testrobin-cutover-capture: removed" in out
    assert out.count("removed what the task made in ECS and the logs (checked)") == 2


def test_run_again_after_it_is_done_there_is_nothing_to_do(capsys, cloud):
    one = cloud.db.add()
    assert go(capsys, cloud, NEW)[0] == 0
    cloud.ran.clear()
    later = cloud.db.add()                                # a row of today's app would have an owner; whatever it is, it is not touched
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "DONE before: the cutover is finished" in out and cloud.ran == []
    assert rows(cloud, one, later) == [("failed", None), ("running", None)]


def test_check_proves_the_barrier_counts_and_changes_nothing(capsys, cloud):
    one = cloud.db.add()
    code, out = go(capsys, cloud, "--check", NEW)
    assert code == 0 and cloud.ran == ["check"] and "CHECKED: the barrier is proved and the rows were counted" in out
    assert "LEGACY check: the server names itself (postgresql) and its database; 1 row(s)" in out
    assert rows(cloud, one) == [("running", None)] and SCOPE not in cloud.params and MARKER not in cloud.params and cloud.roles == {}


def test_without_the_barrier_no_role_is_made_no_task_runs_and_no_row_changes(capsys, cloud):
    one = cloud.db.add()
    cloud.tasks[arn(3)] = cloud.task("STOPPED", "STOPPING", OLD)
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "NOT DONE: " in out and "runs another image and is STOPPING" in out
    assert cloud.ran == [] and cloud.roles == {} and cloud.definitions == {} and SCOPE not in cloud.params and rows(cloud, one) == [("running", None)]


# --- the scope, fixed once ---------------------------------------------------------------------------------------------------------
def scope_text(*ids, image=NEW):
    return json.dumps({"v": 1, "image": image, "proved_at": "2026-11-20T10:00:00Z", "server": IDENT[0], "database": IDENT[1], "runs": sorted(ids)})


def test_a_stored_scope_is_used_as_it_is_and_never_replaced(capsys, cloud):
    listed, later = cloud.db.add(), cloud.db.add()
    cloud.params[SCOPE] = {"Value": scope_text(listed), "Type": "SecureString", "Tier": "Advanced"}
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and cloud.ran == ["write"] and "a scope is stored: it is used as it is, never replaced" in out
    assert rows(cloud, listed, later) == [("failed", None), ("running", None)]
    assert json.loads(cloud.params[SCOPE]["Value"])["runs"] == [listed]
    assert "the role testrobin-cutover-capture: created" not in out and "proved with IAM's simulator" not in out   # no role is needed


@pytest.mark.parametrize("stored, why", [
    ({"Value": scope_text("a-row", image=OLD), "Type": "SecureString"}, "names another image than this cutover's"),
    ({"Value": "not this step's", "Type": "SecureString"}, "cannot be read as this step's scope"),
    ({"Value": scope_text("a-row"), "Type": "String"}, "is not a SecureString"),
])
def test_a_scope_that_is_not_this_cutovers_stops_the_step_with_no_row_changed(capsys, cloud, stored, why):
    one = cloud.db.add()
    cloud.params[SCOPE] = dict(stored)
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and why in out and cloud.ran == [] and rows(cloud, one) == [("running", None)]
    assert cloud.params[SCOPE] == stored and MARKER not in cloud.params


def test_a_create_that_loses_to_another_creator_uses_the_stored_scope_not_its_own_list(capsys, cloud):
    listed, mine = cloud.db.add(), cloud.db.add()
    cloud.before_put = lambda: cloud.params.setdefault(SCOPE, {"Value": scope_text(listed), "Type": "SecureString", "Tier": "Advanced"})
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "the scope's parameter: already there" in out and "the stored scope: 1 row(s)" in out
    assert rows(cloud, listed, mine) == [("failed", None), ("running", None)]


def test_a_create_whose_answer_is_lost_is_followed_by_a_read_of_what_is_stored(capsys, cloud):
    one = cloud.db.add()
    cloud.lose_put = True
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "the scope's parameter: not confirmed (TimeoutError)" in out
    assert "the capture's task did not confirm its write; the stored scope decides" in out and rows(cloud, one) == [("failed", None)]


def test_a_capture_that_stored_nothing_changes_no_row(capsys, cloud, monkeypatch):
    one = cloud.db.add()
    monkeypatch.setattr(script, "policy", lambda scope_arn: {"Version": "2012-10-17", "Statement": []})   # a role that may do nothing
    monkeypatch.setattr(script, "proofs", lambda account, scope_arn: [])
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "not confirmed (Denied: AccessDeniedException)" in out and "no scope is stored; no row was changed" in out
    assert cloud.ran == ["capture"] and rows(cloud, one) == [("running", None)] and MARKER not in cloud.params


def test_a_row_that_ends_while_the_step_runs_is_left_alone(capsys, cloud):
    one, two = cloud.db.add(), cloud.db.add()
    cloud.after_task = lambda kind: kind == "capture" and cloud.db.set(one, status="completed")
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "write: 1 ended, 1 already ended" in out and rows(cloud, one, two) == [("completed", None), ("failed", None)]


# --- an unfinished cutover says so and can be run again ---------------------------------------------------------------------------
def test_a_write_that_did_not_end_every_row_leaves_the_cutover_open_and_the_next_run_finishes_it(capsys, cloud, monkeypatch):
    one = cloud.db.add()
    real = script.program.end_rows
    monkeypatch.setattr(script.program, "end_rows", lambda *a: (_ for _ in ()).throw(RuntimeError("a lock")))
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "The cutover is NOT finished: run this again" in out and MARKER not in cloud.params
    assert rows(cloud, one) == [("running", None)] and cloud.definitions == {} and cloud.logs == {}
    monkeypatch.setattr(script.program, "end_rows", real)
    cloud.ran.clear()
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and cloud.ran == ["write"] and rows(cloud, one) == [("failed", None)] and MARKER in cloud.params


def test_a_marker_that_cannot_be_written_is_said_and_the_next_run_writes_it_without_ending_anything_twice(capsys, cloud):
    one = cloud.db.add()
    cloud.fail["the marker's write"] = said("AccessDeniedException", "PutParameter", "user/ParameterAlreadyExists")
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "the rows are ended and read back, and the marker" in out and rows(cloud, one) == [("failed", None)]
    first = cloud.db.row(one)
    cloud.fail.clear()
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "write: 0 ended, 1 already ended" in out and cloud.db.row(one) == first and MARKER in cloud.params


def test_a_task_that_does_not_stop_is_unknown_and_what_it_left_is_named(capsys, cloud):
    one = cloud.db.add()
    cloud.never_stops = True
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "the task did not stop in time (last status: RUNNING); what it did is unknown" in out
    assert "LEFT BEHIND by testrobin-legacy-capture-" in out and "make end-legacy-runs ARGS=--cleanup" in out
    assert [c for c in cloud.calls if c[:2] == ["ecs", "stop-task"]] and MARKER not in cloud.params


# --- what a task made is removed only when the task is seen stopped ---------------------------
def kept(cloud, kind):
    family = next(f for f in cloud.definitions if f.startswith(f"testrobin-legacy-{kind}-"))
    return family, cloud.definitions[family]["status"], f"/ecs/{family}" in cloud.logs


def test_a_running_task_that_no_listing_shows_keeps_its_definition_and_log(capsys, cloud):
    cloud.db.add()
    cloud.never_stops, cloud.unlisted = True, True
    code, out = go(capsys, cloud, NEW)
    family, status, log = kept(cloud, "capture")
    assert code == 1 and (status, log) == ("ACTIVE", True) and "removed what the task made" not in out
    assert f"LEFT BEHIND by {family}: tasks not seen stopped: " in out and " RUNNING" in out
    assert not [c for c in cloud.calls if c[:2] in (["ecs", "deregister-task-definition"], ["ecs", "delete-task-definitions"], ["logs", "delete-log-group"])]


def test_a_start_whose_answer_is_lost_keeps_everything_for_the_cleanup(capsys, cloud):
    one = cloud.db.add()
    cloud.lose_start, cloud.never_stops, cloud.unlisted = True, True, True
    code, out = go(capsys, cloud, NEW)
    family, status, log = kept(cloud, "capture")
    assert code == 1 and (status, log) == ("ACTIVE", True)
    assert f"the start of {family}'s task was not confirmed: it may be running. Its task definition and log are KEPT" in out
    assert "removed what the task made" not in out and cloud.roles and rows(cloud, one) == [("running", None)]
    # the cleanup, while that task runs and is listed again: nothing of it goes, and neither does the role it uses
    cloud.unlisted = False
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and f"LEFT BEHIND by {family}: tasks not seen stopped" in out and "the roles and the proof's parameters are KEPT" in out
    assert kept(cloud, "capture")[1:] == ("ACTIVE", True) and script.ROLE in cloud.roles
    # once it has stopped, the cleanup removes all of it
    next(t for t in cloud.tasks.values() if t and t.get("family") == family)["last"] = "STOPPED"
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 0 and f"{family}: removed (checked)" in out and cloud.definitions == {} and cloud.logs == {} and cloud.roles == {}


def test_the_rehearsal_keeps_its_role_and_parameter_when_its_tasks_start_was_not_confirmed(capsys, cloud):
    """Regression case."""
    cloud.lose_start, cloud.never_stops, cloud.unlisted = True, True, True
    code, out = go(capsys, cloud, "--prove-role")
    assert code == 1 and "the proof's task is not known ended" in out and "are KEPT" in out
    assert len(proof_roles(cloud)) == 1 and kept(cloud, "proof")[1:] == ("ACTIVE", True)
    assert not [c for c in cloud.calls if c[:2] == ["iam", "delete-role"]] and "removed the proof's parameter and role" not in out


def test_the_cleanup_remembers_a_running_task_it_has_seen_when_later_listings_omit_it(capsys, cloud):
    """Seen running by the first look, then empty listings."""
    cloud.db.add()
    cloud.never_stops = True
    assert go(capsys, cloud, NEW)[0] == 1                      # leaves a running capture task, its definition, log and role
    family = kept(cloud, "capture")[0]
    real, looks = cloud.aws, []

    def then_empty(*args):                                      # the family's listings show the task once per state, then nothing
        if args[:2] == ("ecs", "list-tasks") and "--family" in args:
            looks.append(args)
            if len(looks) > 2:
                return 0, json.dumps({"taskArns": []}), ""
        return real(*args)
    cloud.aws = then_empty
    script.barrier.aws = lambda *a: then_empty(*a)
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and f"LEFT BEHIND by {family}: tasks not seen stopped" in out and "are KEPT" in out
    assert kept(cloud, "capture")[1:] == ("ACTIVE", True) and script.ROLE in cloud.roles and len(looks) > 2


def test_a_removal_keeps_a_task_one_of_its_own_polls_has_seen(capsys, cloud):
    """The rule: within one removal, a task a poll has shown stays known in every later
    poll, also when the removal was given no task by name and the listings then show nothing."""
    cloud.db.add()
    cloud.never_stops = True
    assert go(capsys, cloud, NEW)[0] == 1
    family = kept(cloud, "capture")[0]
    real, looks = cloud.aws, []

    def then_empty(*args):
        if args[:2] == ("ecs", "list-tasks") and "--family" in args:
            looks.append(args)
            if len(looks) > 2:
                return 0, json.dumps({"taskArns": []}), ""
        return real(*args)
    cloud.aws = then_empty
    script.barrier.aws = lambda *a: then_empty(*a)
    assert script.remove(ACCOUNT, family, stop=True, known=set(), pause=cloud.sleep) is False
    assert kept(cloud, "capture")[1:] == ("ACTIVE", True) and len(looks) > 2


def test_the_cleanup_remembers_a_task_only_its_look_at_what_is_left_has_seen(capsys, cloud):
    """The first listings show nothing, the look at what is left shows the running
    task, and the listings after it show nothing again. Every reader adds to the run's one set of known tasks."""
    cloud.db.add()
    cloud.never_stops = True
    assert go(capsys, cloud, NEW)[0] == 1
    family = kept(cloud, "capture")[0]
    real, looks = cloud.aws, []

    def shown_once(*args):                                      # looks 1 and 2: nothing; 3 and 4: the task; then nothing
        if args[:2] == ("ecs", "list-tasks") and "--family" in args:
            looks.append(args)
            if len(looks) not in (3, 4):
                return 0, json.dumps({"taskArns": []}), ""
        return real(*args)
    cloud.aws = shown_once
    script.barrier.aws = lambda *a: shown_once(*a)
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and f"LEFT BEHIND by {family}: tasks not seen stopped" in out and "are KEPT" in out
    assert kept(cloud, "capture")[1:] == ("ACTIVE", True) and script.ROLE in cloud.roles and len(looks) > 4


@pytest.mark.parametrize("role", [
    {"trust": {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::999999999999:root"}, "Action": "sts:AssumeRole"}]},
     "policies": {"capture": {"Statement": []}}, "attached": []},
    {"trust": None, "policies": {"capture": {"Statement": []}, "another": {"Statement": []}}, "attached": []},
    {"trust": None, "policies": {}, "attached": [{"PolicyName": "AdministratorAccess"}]},
])
def test_a_role_the_step_did_not_make_is_never_removed(capsys, cloud, role):
    """A role of the step's names that does not read as one the step makes is left as
    it is by the cleanup, the capture role's name and a rehearsal's alike; and a rehearsal touches no role but its own."""
    role = {**role, "trust": role["trust"] or script.TRUST}
    foreign = script.PROOF_ROLES + "20261126T000000Z-1"
    for name in (foreign, script.ROLE):
        cloud.roles[name] = json.loads(json.dumps(role))
    before = json.dumps(cloud.roles, sort_keys=True)
    code, out = go(capsys, cloud, "--prove-role")
    assert code == 0 and "PROVED" in out and json.dumps(cloud.roles, sort_keys=True) == before
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and f"the role {script.ROLE} does not read as one this step made" in out
    assert f"the role {foreign} does not read as one this step made" in out
    assert json.dumps(cloud.roles, sort_keys=True) == before


def proof_roles(cloud):
    return sorted(n for n in cloud.roles if n.startswith(script.PROOF_ROLES))


@pytest.mark.parametrize("second", ["passes", "fails IAM's simulator before any task"])
def test_a_later_rehearsal_leaves_an_earlier_rehearsals_role_and_policy_alone(capsys, cloud, second):
    """A rehearsal returns after a lost start while its task runs; the next
    rehearsal, run after it, must neither change that task's role nor remove it, whether it passes or fails early.
    Each rehearsal has a role of its own."""
    cloud.lose_start, cloud.never_stops, cloud.unlisted = True, True, True
    assert go(capsys, cloud, "--prove-role")[0] == 1
    first, = proof_roles(cloud)
    kept_role = json.dumps(cloud.roles[first], sort_keys=True)
    family = kept(cloud, "proof")[0]
    assert cloud.definitions[family]["definition"]["taskRoleArn"].endswith(":role/" + first)
    cloud.lose_start, cloud.never_stops, cloud.unlisted = False, False, False
    script.random.seed(7)                                   # another number than the first rehearsal's, also within one second
    if second == "passes":
        code, out = go(capsys, cloud, "--prove-role")
        assert code == 0 and "PROVED" in out and "removed the proof's parameter and role (checked)" in out
    else:
        cloud.sim["ssm:GetParameter"] = "allowed"
        code, out = go(capsys, cloud, "--prove-role")
        assert code == 1 and "the role is not proved limited" in out and len(cloud.ran) == 1    # no second task
    assert proof_roles(cloud) == [first] and json.dumps(cloud.roles[first], sort_keys=True) == kept_role
    assert not [c for c in cloud.calls if c[:2] == ["iam", "delete-role"] and first in c]
    assert kept(cloud, "proof")[1:] == ("ACTIVE", True)


def test_the_step_removes_the_capture_role_only_when_it_made_it_and_saw_its_task_end(capsys, cloud):
    """A role that was there before this run may serve an earlier attempt's capture
    task, and an empty listing of logs is no proof that it does not. Only a role this run created, whose one capture
    task this run saw ended, goes at the end of the step."""
    cloud.db.add()
    cloud.roles[script.ROLE] = {"trust": script.TRUST, "policies": {}, "attached": []}      # from an earlier attempt; nothing lists its task
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "DONE: " in out and f"the role {script.ROLE} is KEPT: this run did not make it" in out
    assert script.ROLE in cloud.roles


def test_the_step_keeps_the_role_it_made_when_its_capture_run_is_not_settled(capsys, cloud):
    """The role this run made stays as long as what its capture task left is not removed and checked."""
    cloud.db.add()
    cloud.fail["logs delete-log-group"] = said("ServerException", "DeleteLogGroup")
    code, out = go(capsys, cloud, NEW)
    assert code == 0 and "the role testrobin-cutover-capture: created" in out and "LEFT BEHIND by testrobin-legacy-capture-" in out
    assert f"the role {script.ROLE} is KEPT" in out and script.ROLE in cloud.roles
    cloud.fail.clear()
    cloud.db.add()
    assert go(capsys, cloud, "--cleanup")[0] == 0 and script.ROLE not in cloud.roles


def test_the_cleanup_keeps_the_roles_while_a_task_of_a_run_is_alive_whose_definition_and_log_are_gone(capsys, cloud):
    """No run's definition or log being left is not proof that no task of such a run is: the cluster's tasks are
    asked, each by what it reports of itself."""
    cloud.roles[script.ROLE] = {"trust": script.TRUST, "policies": {}, "attached": []}
    cloud.tasks[arn(8)] = {**cloud.task("RUNNING", "RUNNING", NEW, group="family:testrobin-legacy-capture-x"), "family": "testrobin-legacy-capture-x"}
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and "1 task(s) of the step's runs are not seen stopped" in out and script.ROLE in cloud.roles
    cloud.tasks[arn(8)]["last"] = "STOPPED"
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 0 and script.ROLE not in cloud.roles


def test_resolve_writes_the_named_tasks_down_and_only_then_lowers_the_fences(capsys, cloud):
    assert go(capsys, cloud, "--resolve")[1].count("no fence is raised; nothing to resolve") == 1
    fence = f"{script.barrier.FENCES}/20261126T140000Z-4711-0123456789ab"
    cloud.params[fence] = {"Value": "20261126T140000Z", "Type": "String"}
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "another attempt's fence is raised (20261126T140000Z-4711-0123456789ab)" in out and cloud.ran == []
    assert "attempts' fences raised under /testrobin/cutover/attempts: 1 (see --resolve)" in go(capsys, cloud, "--status")[1]
    code, out = go(capsys, cloud, "--resolve", "arn:aws:ecs:us-east-2:999999999999:task/other/" + "0" * 32)
    assert code == 1 and "not the ARN of a task of this cluster" in out and cloud.fences() == [fence]
    cloud.fail_named[("ssm put-parameter", script.barrier.SEEN)] = said("ThrottlingException", "PutParameter")
    assert go(capsys, cloud, "--resolve", arn(7))[0] == 1 and cloud.fences() == [fence] and cloud.seen() == []
    cloud.fail_named.clear()
    cloud.tasks[arn(7)] = {**cloud.task("RUNNING", "RUNNING", OLD), "desired": "HIDDEN"}       # runs the old image, in no listing
    code, out = go(capsys, cloud, "--resolve", arn(7))
    assert code == 0 and "RESOLVED: 1 fence(s) lowered (20261126T140000Z-4711-0123456789ab raised at 20261126T140000Z); 1 task(s) named" in out
    assert cloud.fences() == [] and cloud.seen() == [f"/testrobin/cutover/seen-tasks/{7:032x}"]
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and "runs another image and is RUNNING" in out and cloud.ran == []


def test_the_cleanup_does_not_take_a_listing_without_its_list_for_no_task(capsys, cloud):
    cloud.definitions["testrobin-legacy-capture-x"] = {"definition": {}, "status": "ACTIVE"}
    cloud.roles[script.ROLE] = {"trust": script.TRUST, "policies": {}, "attached": []}
    cloud.fail["ecs list-tasks"] = (0, json.dumps({"somethingElse": []}), "")
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 1 and "LEFT BEHIND by testrobin-legacy-capture-x: its tasks could not be read" in out
    assert "testrobin-legacy-capture-x" in cloud.definitions and script.ROLE in cloud.roles


def test_check_writes_nothing_down_even_when_it_meets_an_old_task(capsys, cloud):
    """Regression case."""
    cloud.tasks[arn(3)] = cloud.task("RUNNING", "RUNNING", OLD)
    before = json.dumps(cloud.params, sort_keys=True)
    code, out = go(capsys, cloud, "--check", NEW)
    assert code == 1 and "NOT written down (this run only reads): task" in out and "runs another image and is RUNNING" in out
    assert json.dumps(cloud.params, sort_keys=True) == before and cloud.ran == []


# --- the capture role ----------------------------------------------------------------------------------------------------------------
def test_the_role_may_create_the_scope_and_nothing_else(cloud):
    assert script.ensure_role(ACCOUNT, script.ROLE, SCOPE_ARN, pause=cloud.sleep) == f"arn:aws:iam::{ACCOUNT}:role/{script.ROLE}"
    may = lambda action, resource, **context: cloud.may(script.ROLE, action, resource, context)   # noqa: E731
    key = {"kms:ViaService": "ssm.us-east-2.amazonaws.com", "kms:EncryptionContext:PARAMETER_ARN": SCOPE_ARN}
    assert may("ssm:PutParameter", SCOPE_ARN, **{"ssm:Overwrite": "false"}) == "allowed" and may("kms:GenerateDataKey", "*", **key) == "allowed"
    assert may("ssm:PutParameter", SCOPE_ARN, **{"ssm:Overwrite": "true"}) == "explicitDeny"
    for action in ("ssm:GetParameter", "ssm:GetParameters", "ssm:DeleteParameter", "kms:Decrypt"):
        assert may(action, SCOPE_ARN, **key) == "implicitDeny"
    assert may("ssm:PutParameter", SCOPE_ARN + "-2") == "implicitDeny" and may("ssm:PutParameter", SCOPE_ARN.replace("legacy-runs", "finished")) == "implicitDeny"
    assert cloud.roles[script.ROLE]["trust"] == script.TRUST


@pytest.mark.parametrize("bend, why", [
    (lambda c, m: c.roles.update({script.ROLE: {"trust": {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"AWS": "*"}, "Action": "sts:AssumeRole"}]}, "policies": {}, "attached": []}}), "may be taken by someone else than ECS tasks alone"),
    (lambda c, m: c.roles.update({script.ROLE: {"trust": script.TRUST, "policies": {}, "attached": [{"PolicyName": "AdministratorAccess"}]}}), "carries another policy"),
    (lambda c, m: c.roles.update({script.ROLE: {"trust": script.TRUST, "policies": {"more": {"Statement": []}}, "attached": []}}), "carries another policy"),
    (lambda c, m: c.sim.update({"ssm:GetParameter": "allowed"}), "the role is not proved limited: ssm:GetParameter"),
    (lambda c, m: c.sim.update({"kms:GenerateDataKey": "implicitDeny"}), "the role is not proved limited: kms:GenerateDataKey"),
    (lambda c, m: c.sim.update({"ssm:DeleteParameter": "maybe"}), "the role is not proved limited: ssm:DeleteParameter"),
    (lambda c, m: m.setattr(script, "policy", lambda a: {"Version": "2012-10-17", "Statement": [s for s in script_policy(a)["Statement"] if s["Sid"] != "NeverOverwrite"]}), "ssm:PutParameter on /testrobin/cutover/legacy-runs with {'ssm:Overwrite': 'true'}: allowed, not explicitDeny"),
    (lambda c, m: m.setattr(script, "policy", lambda a: {"Version": "2012-10-17", "Statement": [dict(s, Resource="*") for s in script_policy(a)["Statement"]]}), "ssm:PutParameter on /testrobin/DATABASE_URL"),
    (lambda c, m: c.fail.update({"iam get-role": said("AccessDenied", "GetRole", "user/NoSuchEntity")}), "whether the role testrobin-cutover-capture exists could not be read"),
])
def test_a_role_that_is_not_proved_limited_is_given_no_task(capsys, cloud, monkeypatch, bend, why):
    one = cloud.db.add()
    bend(cloud, monkeypatch)
    code, out = go(capsys, cloud, NEW)
    assert code == 1 and why in out, out
    assert cloud.ran == [] and SCOPE not in cloud.params and rows(cloud, one) == [("running", None)]


script_policy = script.policy


def test_the_rehearsal_proves_the_roles_policy_with_real_calls_and_removes_what_it_made(capsys, cloud):
    code, out = go(capsys, cloud, "--prove-role")
    assert code == 0 and "PROVED: with the role, a task created the advanced SecureString once" in out, out
    for line in ("PROOF create: allowed", "PROOF create again: ParameterAlreadyExists", "PROOF overwrite: AccessDeniedException",
                 "PROOF another name: AccessDeniedException", "PROOF read: AccessDeniedException", "PROOF delete: AccessDeniedException"):
        assert line in out
    assert "removed the proof's parameter and role (checked)" in out
    assert cloud.roles == {} and cloud.definitions == {} and not [n for n in cloud.params if "proof" in n]
    assert re.fullmatch(r"public\.ecr\.aws/aws-cli/aws-cli@sha256:[0-9a-f]{64}", script.CLI_IMAGE)   # pinned by digest, not by a tag


def test_the_rehearsal_fails_when_a_real_call_is_not_refused(capsys, cloud, monkeypatch):
    monkeypatch.setattr(script, "policy", lambda a: {"Version": "2012-10-17", "Statement": [s for s in script_policy(a)["Statement"] if s["Sid"] != "NeverOverwrite"]})
    monkeypatch.setattr(script, "proofs", lambda account, scope_arn: [])       # the simulator is not asked: the real calls must tell
    code, out = go(capsys, cloud, "--prove-role")
    assert code == 1 and "the role is NOT proved by real calls" in out and "'overwrite': 'allowed'" in out
    assert cloud.roles == {} and not [n for n in cloud.params if "proof" in n]


# --- status, cleanup, usage ------------------------------------------------------------------------------------------------------
def test_status_only_reads(capsys, cloud):
    cloud.params[SCOPE] = {"Value": scope_text("a-row"), "Type": "SecureString"}
    before = json.dumps([cloud.params, cloud.roles])
    code, out = go(capsys, cloud, "--status")
    assert code == 0 and f"marker {MARKER}: missing" in out and f"scope {SCOPE}: SecureString" in out
    assert "old tasks written down: 1" in out and "role testrobin-cutover-capture: missing" in out and "a-row" not in out
    assert json.dumps([cloud.params, cloud.roles]) == before


def test_cleanup_removes_what_an_interrupted_run_left(capsys, cloud):
    cloud.definitions["testrobin-legacy-capture-x"] = {"definition": {}, "status": "ACTIVE"}
    cloud.logs["/ecs/testrobin-legacy-capture-x"] = {}
    cloud.roles[script.ROLE] = {"trust": script.TRUST, "policies": {"capture": {"Statement": []}}, "attached": []}
    cloud.params["/testrobin/cutover/proof-20261120T000000Z-1"] = {"Value": "proof", "Type": "SecureString"}
    code, out = go(capsys, cloud, "--cleanup")
    assert code == 0 and "testrobin-legacy-capture-x: removed (checked)" in out and "nothing of a run is left; the roles are gone" in out
    assert cloud.slept == [90.0, 90.0]            # a run that shows no task is asked about three times over three minutes first
    assert cloud.definitions == {} and cloud.logs == {} and cloud.roles == {} and len(cloud.params) == 1   # the record's entry stays


@pytest.mark.parametrize("argv", [[], ["--check"], ["--prove-role", "x"], [NEW, NEW], ["--force", NEW]])
def test_anything_else_is_a_usage_error(capsys, cloud, argv):
    assert script.main(argv) == 1 and "usage: end_legacy_runs.py" in capsys.readouterr().err and cloud.calls == []
