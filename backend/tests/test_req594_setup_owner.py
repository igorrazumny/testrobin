"""REQ-594 step 6 part 4 (b), b2.2: deploy/aws/setup-owner.sh sets up the owner's function and leaves it inactive
(TC-REQ-594-83; the adapter's contract, section 2 and trace 25).

The script runs as itself against a stand-in aws that records every call and keeps what exists in a state file, so a
first run, a repeat, --status and --remove can be told apart. The stand-in evaluates the role's policy with the IAM
operators that policy uses, so the simulator's proofs are decided by the policy that was sent.
"""
import importlib.util
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIFE = ROOT / "deploy" / "aws" / "lifecycle"
SCRIPT = ROOT / "deploy" / "aws" / "setup-owner.sh"
_SPEC = importlib.util.spec_from_file_location("owner_world_for_setup", LIFE / "owner_world.py")
world = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(world)
ACCOUNT, REGION, ZONE = "123456789012", "us-east-2", "Z0ORIGIN0ZONE"
MODULES = ["owner_function.py", "owner_world.py", "owner_store.py", "owner.py", "origin_mover.py"]
TABLE = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/testrobin-lifecycle"
SERVICE = f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/testrobin/testrobin"
ZONE_ARN = f"arn:aws:route53:::hostedzone/{ZONE}"
CREDENTIAL = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/testrobin/CONTROL_SECRET"
MARK = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/testrobin/origin/handed-over"
NAMES, TYPES, ACTIONS = ("route53:ChangeResourceRecordSets" + key for key in ("NormalizedRecordNames", "RecordTypes", "Actions"))

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, shutil, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"; E = os.environ.get
def listify(v): return v if isinstance(v, list) else [v]
def condition(op, key, want, ctx):  # the IAM operators the role's policy uses
    have = ctx.get(key)
    if op == "ForAllValues:StringEquals": return have is None or all(h in listify(want) for h in have)
    if op in ("StringEquals", "ArnEquals"): return have is not None and any(h in listify(want) for h in have)
    if op == "StringEqualsIfExists": return have is None or any(h in listify(want) for h in have)
    if op == "Null": return (have is None) == (want == "true")
    raise SystemExit("unknown operator " + op)
def grants(s, action, resource, ctx):
    return (s["Effect"] == "Allow" and action in listify(s["Action"])
            and any(fnmatch.fnmatchcase(resource, r) for r in listify(s["Resource"]))
            and all(condition(op, k, v, ctx) for op, block in s.get("Condition", {}).items() for k, v in block.items()))
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
state = json.load(open(P)) if os.path.exists(P) else {}
def save(): json.dump(state, open(P, "w"))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
OPERATION = "".join(word.capitalize() for word in cmd.split()[1].split("-"))
def gone(code, text="refused"):   # as the AWS CLI writes a failed call: a blank line, then the code and the operation asked
    sys.stderr.write("\naws: [ERROR]: An error occurred (%s) when calling the %s operation: %s\n" % (code, OPERATION, text)); sys.exit(254)
def denied():   # a refusal whose text holds every word a careless reader takes for "not there" or "already there"
    gone("AccessDeniedException", "User: arn:aws:iam::123456789012:user/NoSuchEntity is not authorized to perform it on resource "
         "ResourceNotFoundException-ParameterNotFound-ResourceConflictException-ResourceAlreadyExistsException")
def copy(flag, prefix, name): shutil.copy(arg(flag)[len(prefix):], os.path.join(D, name))
def function(code=False, settings=False):   # the function keeps what the calls GAVE it: nothing reads as set that no call set
    import base64, hashlib
    f = state.setdefault("config", json.loads(E("FAKE_FUNCTION_NOW", "{}")))
    if code:
        f["CodeSha256"] = base64.b64encode(hashlib.sha256(open(arg("--zip-file")[len("fileb://"):], "rb").read()).digest()).decode()
        if arg("--architectures"): f["Architectures"] = [arg("--architectures")]
    if settings:
        f.update(Runtime=arg("--runtime"), Handler=arg("--handler"), Role=arg("--role"), Timeout=int(arg("--timeout")), MemorySize=int(arg("--memory-size")),
                 Environment=json.load(open(arg("--environment")[len("file://"):])))
    f.update(State="Active", LastUpdateStatus="Successful", FunctionArn=f"arn:aws:lambda:us-east-2:{ACCT}:function:testrobin-owner")
    save()
if cmd in E("FAKE_READ_FAIL", "").split(","): denied()
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "route53 list-hosted-zones":
    print(E("FAKE_ZONES") or json.dumps({"HostedZones": [
        {"Id": "/hostedzone/Z0ORIGIN0ZONE", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}},
        {"Id": "/hostedzone/Z0OTHER", "Name": "example.org.", "Config": {"PrivateZone": False}}]}))
elif cmd == "ssm get-parameter":
    assert arg("--query") == "Parameter.Name" and "--with-decryption" not in a, a   # the value never passes through
    if E("FAKE_NO_CREDENTIAL"): gone("ParameterNotFound")
    print(arg("--name"))
elif cmd == "dynamodb describe-table":
    if E("FAKE_NO_TABLE"): gone("ResourceNotFoundException")
    print("ACTIVE")
elif cmd == "ecs describe-services": print(E("FAKE_SERVICE", "ACTIVE"))
elif cmd == "dynamodb get-item":   # the AWS CLI prints nothing at all for a missing item
    assert "--consistent-read" in a and arg("--projection-expression") == "#o, owner_version" and json.loads(arg("--expression-attribute-names")) == {"#o": "owner"}, a
    if E("FAKE_ITEM"): print(E("FAKE_ITEM"))
elif cmd == "iam get-role":   # the role keeps what create-role gave it, or what FAKE_ROLE_NOW says was there before
    role = state.get("role") or json.loads(E("FAKE_ROLE_NOW", "null"))
    if not role: gone("NoSuchEntity")
    if arg("--output") == "json" and not arg("--query"):
        print(json.dumps({"Role": dict({"Arn": f"arn:aws:iam::{ACCT}:role/testrobin-owner", "AssumeRolePolicyDocument": role["trust"]},
                                       **({"PermissionsBoundary": {"PermissionsBoundaryArn": "arn:aws:iam::aws:policy/Other"}} if role.get("boundary") else {}))}))
    else: print(f"arn:aws:iam::{ACCT}:role/testrobin-owner")
elif cmd == "iam create-role":
    copy("--assume-role-policy-document", "file://", "trust.json")
    state["role"] = {"trust": json.load(open(os.path.join(D, "trust.json"))), "inline": [], "attached": []}; save()
elif cmd == "iam list-role-policies":
    role = state.get("role") or json.loads(E("FAKE_ROLE_NOW", "null"))
    print(E("FAKE_INLINE_READS") or json.dumps({"PolicyNames": role["inline"], "IsTruncated": False}))
elif cmd == "iam list-attached-role-policies":
    role = state.get("role") or json.loads(E("FAKE_ROLE_NOW", "null"))
    print(json.dumps({"AttachedPolicies": role["attached"], "IsTruncated": bool(E("FAKE_ATTACHED_CUT"))}))
elif cmd == "iam put-role-policy":
    state.setdefault("role", json.loads(E("FAKE_ROLE_NOW", "null")))
    if arg("--policy-name") not in state["role"]["inline"]: state["role"]["inline"].append(arg("--policy-name"))
    save()
    copy("--policy-document", "file://", "policy.json")
    doc = json.load(open(os.path.join(D, "policy.json")))
    if E("FAKE_TAMPER"):      # IAM holds something else than what was sent
        for s in doc["Statement"]: s.pop("Condition", None)
    json.dump(doc, open(os.path.join(D, "stored.json"), "w"))
elif cmd == "iam get-role-policy": print(open(os.path.join(D, "stored.json")).read())
elif cmd == "iam simulate-principal-policy":
    if E("FAKE_SIM_FAIL"): gone("Throttling")
    if E("FAKE_SIM_ALLOW"): print("allowed"); sys.exit(0)
    ctx = {e["ContextKeyName"]: e["ContextKeyValues"] for e in json.loads(arg("--context-entries") or "[]")}
    doc = json.load(open(os.path.join(D, "stored.json")))
    with open(os.path.join(D, "simulated.jsonl"), "a") as f:
        f.write(json.dumps([arg("--action-names"), arg("--resource-arns"), ctx]) + "\n")
    print("allowed" if any(grants(s, arg("--action-names"), arg("--resource-arns"), ctx) for s in doc["Statement"]) else "implicitDeny")
elif cmd == "logs create-log-group":
    if E("FAKE_LOG_DENIED"): denied()
    if state.get("log"): gone("ResourceAlreadyExistsException")
    state["log"] = True; save()
elif cmd == "lambda get-function":
    if not state.get("function") and not E("FAKE_FUNCTION_NOW"): gone("ResourceNotFoundException")
elif cmd == "lambda create-function":
    state["tries"] = state.get("tries", 0) + 1; save()
    if state["tries"] <= int(E("FAKE_ASSUME_FAILS", "0")):
        gone("InvalidParameterValueException", "The role defined for the function cannot be assumed by Lambda.")
    copy("--zip-file", "fileb://", "function.zip"); copy("--environment", "file://", "env.json")
    state["config"] = {"LoggingConfig": {"LogFormat": "Text", "LogGroup": "/aws/lambda/testrobin-owner"}}      # what Lambda itself gives a new function: its own log, in text form, and no layer
    state["function"] = True; function(code=True, settings=True)
elif cmd == "lambda update-function-code": copy("--zip-file", "fileb://", "function.zip"); state["function"] = state["updated"] = True; function(code=True)
elif cmd == "lambda update-function-configuration": copy("--environment", "file://", "env.json"); function(settings=True)
elif cmd == "lambda get-function-configuration":
    if not state.get("function") and not E("FAKE_FUNCTION_NOW"): gone("ResourceNotFoundException")
    if E("FAKE_INSTALLED_UNREADABLE") and state.get("updated"): denied()      # the read after the package was installed fails
    if arg("--query"): print("Active")           # --status asks for the state alone
    else: print(json.dumps(dict(state.get("config") or json.loads(E("FAKE_FUNCTION_NOW", "{}")), **json.loads(E("FAKE_FUNCTION_READS", "{}")))))
elif cmd == "lambda get-function-concurrency":
    if not state.get("function"): gone("ResourceNotFoundException")
    if state.get("reserved") and E("FAKE_RESERVED_READS") == "unreadable": denied()      # the read after the put fails
    print(E("FAKE_RESERVED_READS") if state.get("reserved") and E("FAKE_RESERVED_READS") else state.get("reserved", E("FAKE_RESERVED_NOW", "None")))
elif cmd == "lambda get-account-settings":
    assert arg("--query") == "AccountLimit.UnreservedConcurrentExecutions", a
    print(E("FAKE_UNRESERVED", "1000"))
elif cmd == "lambda put-function-concurrency":
    assert arg("--reserved-concurrent-executions") == "1", a
    if E("FAKE_NO_CONCURRENCY"): gone("InvalidParameterValueException", "it decreases the account's UnreservedConcurrentExecution below its minimum value of [100]")
    state["reserved"] = "1"; save()
elif cmd == "lambda put-function-event-invoke-config":
    assert (arg("--maximum-retry-attempts"), arg("--maximum-event-age-in-seconds")) == ("0", "60"), a
    state["async"] = E("FAKE_ASYNC", "0\t60"); save()
elif cmd == "lambda get-function-event-invoke-config":
    if not state.get("async"): gone("ResourceNotFoundException")
    print(state["async"])
elif cmd == "events put-rule":   # the rule, its targets and the function's policy keep what the calls gave them, or what a case says was there
    state["rule"] = {"State": arg("--state"), "ScheduleExpression": arg("--schedule-expression")}; state.setdefault("targets", []); save()
    print(f"arn:aws:events:us-east-2:{ACCT}:rule/testrobin-owner")
elif cmd == "events enable-rule":   # FAKE_RULE_STAYS: the call is answered and the rule reads as before
    if not E("FAKE_RULE_STAYS"): state["rule"] = dict(state.get("rule") or json.loads(E("FAKE_RULE_NOW")), State="ENABLED"); save()
elif cmd == "events list-targets-by-rule":   # FAKE_TARGETS_AFTER: what is there by the time the put is read back, whoever left it
    targets = json.loads(E("FAKE_TARGETS_AFTER")) if state.get("put") and E("FAKE_TARGETS_AFTER") else state.get("targets", json.loads(E("FAKE_TARGETS_NOW", "[]")))
    print(json.dumps(dict({"Targets": targets}, **({"NextToken": "more"} if E("FAKE_TARGETS_CUT") else {}))))
elif cmd == "events put-targets":
    given = dict(part.split("=", 1) for part in arg("--targets").split(","))
    if E("FAKE_TARGETS_FAILED", "0") == "0":
        state["targets"] = [x for x in state.get("targets", json.loads(E("FAKE_TARGETS_NOW", "[]"))) if x["Id"] != given["Id"]] + [given]; state["put"] = True; save()
    print(E("FAKE_TARGETS_FAILED", "0"))
elif cmd == "lambda add-permission":
    assert arg("--statement-id") == "testrobin-owner-schedule" and arg("--principal") == "events.amazonaws.com", a
    if E("FAKE_PERMISSION_DENIED"): denied()
    if state.get("permission") or E("FAKE_POLICY_NOW"): gone("ResourceConflictException", "The statement id provided already exists.")
    state["permission"] = [{"Sid": arg("--statement-id"), "Effect": "Allow", "Principal": {"Service": arg("--principal")}, "Action": arg("--action"),
                            "Resource": f"arn:aws:lambda:us-east-2:{ACCT}:function:testrobin-owner", "Condition": {"ArnLike": {"AWS:SourceArn": arg("--source-arn")}}}]; save()
elif cmd == "lambda get-policy":
    statements = state.get("permission") or json.loads(E("FAKE_POLICY_NOW", "null"))
    if not statements: gone("ResourceNotFoundException")
    print(E("FAKE_POLICY_READS") or json.dumps({"Policy": json.dumps({"Version": "2012-10-17", "Id": "default", "Statement": statements}), "RevisionId": "r1"}))
elif cmd == "lambda invoke":
    open(a[a.index("--cli-binary-format") + 2], "w").write(E("FAKE_ANSWER", '{"phase": null, "state": "inactive", "steps": 1}'))
    print(E("FAKE_INVOKE_ERROR", "None"))
elif cmd == "events describe-rule":
    rule = state.get("rule") or json.loads(E("FAKE_RULE_NOW", "null"))
    if not rule: gone("ResourceNotFoundException")
    if arg("--query"): print(rule["State"])        # --status asks for the state alone
    else: print(json.dumps(dict({"Name": "testrobin-owner", "Arn": f"arn:aws:events:us-east-2:{ACCT}:rule/testrobin-owner", "EventBusName": "default"}, **rule)))
elif cmd == "events delete-rule": state.pop("rule", None); state.pop("targets", None); save()
elif cmd == "lambda delete-function": state.pop("function", None); state.pop("reserved", None); state.pop("async", None); save()
elif cmd == "iam delete-role": state.pop("role", None); save()
elif cmd in ("logs put-retention-policy", "lambda wait", "events remove-targets", "iam delete-role-policy"): pass
else: gone("UnexpectedCall", "unexpected aws call: " + cmd)
'''

READS = {"events list-targets-by-rule", "lambda get-policy", "iam list-role-policies", "iam list-attached-role-policies", "sts get-caller-identity", "route53 list-hosted-zones", "ssm get-parameter", "dynamodb describe-table", "ecs describe-services", "dynamodb get-item",
         "iam get-role", "iam get-role-policy", "iam simulate-principal-policy", "lambda get-function", "lambda get-function-configuration",
         "lambda get-function-concurrency", "lambda get-account-settings", "lambda get-function-event-invoke-config", "events describe-rule", "lambda wait"}
OWNED = json.dumps({"Item": {"owner_version": {"N": "3"}}})


@pytest.fixture
def fake(tmp_path):
    folder = tmp_path / "aws"
    (folder / "bin").mkdir(parents=True)
    aws = folder / "bin" / "aws"
    aws.write_text(_FAKE_AWS)
    aws.chmod(0o755)
    return folder


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", OWNER_PAUSE="0", OWNER_TRIES="3")
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake, since=0):
    path = fake / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()][since:] if path.exists() else []


def names(entries):
    return [" ".join(c[:2]) for c in entries]


def call(fake, name):
    return next(c for c in calls(fake) if " ".join(c[:2]) == name)


def writes(fake, since=0):
    return [name for name in names(calls(fake, since)) if name not in READS]


def test_the_first_setup_reads_first_makes_each_thing_in_its_order_and_leaves_ownership_inactive(fake):
    r = run(fake)
    assert r.returncode == 0, r.stderr
    made = names(calls(fake))
    order = ["dynamodb get-item", "iam create-role", "iam put-role-policy", "iam simulate-principal-policy", "logs create-log-group", "lambda create-function",
             "lambda get-account-settings", "lambda put-function-concurrency", "lambda put-function-event-invoke-config", "events put-rule", "lambda add-permission",
             "lambda get-policy", "events put-targets", "events enable-rule", "lambda invoke"]
    assert [made.index(step) for step in order] == sorted(made.index(step) for step in order), made
    assert max(i for i, name in enumerate(made) if name == "iam simulate-principal-policy") < made.index("lambda create-function")      # proved before the function exists
    assert made.index("lambda put-function-concurrency") < [i for i, name in enumerate(made) if name == "lambda get-function-concurrency"][-1] < made.index("events put-rule")
    assert "ssm put-parameter" not in made and "dynamodb create-table" not in made      # the credential and the table are never made here
    create = call(fake, "lambda create-function")
    for flag, value in (("--runtime", "python3.13"), ("--architectures", "arm64"), ("--handler", "owner_function.handler"), ("--timeout", "300"), ("--memory-size", "256")):
        assert create[create.index(flag) + 1] == value
    rule = call(fake, "events put-rule")
    assert rule[rule.index("--schedule-expression") + 1] == "rate(1 minute)" and rule[rule.index("--state") + 1] == "DISABLED"      # enabled last, when all is verified
    final = json.loads((fake / "state.json").read_text())
    assert final["rule"]["State"] == "ENABLED" and final["targets"] == [{"Id": "1", "Arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:testrobin-owner"}]
    assert [s["Condition"] for s in final["permission"]] == [{"ArnLike": {"AWS:SourceArn": f"arn:aws:events:{REGION}:{ACCOUNT}:rule/testrobin-owner"}}]
    with zipfile.ZipFile(fake / "function.zip") as z:
        assert z.namelist() == MODULES and all(z.read(name) == (LIFE / name).read_bytes() for name in MODULES)
    env = json.loads((fake / "env.json").read_text())["Variables"]
    cfg = world.config(env)                              # the function's own reading of its environment: nothing missing, nothing malformed
    assert set(env) == set(world.SETTINGS.values()) and env["ECS_SERVICE_ARN"] == SERVICE and (cfg["zone"], cfg["name"]) == (ZONE, "origin.app.testrobin.ai.")
    assert (env["CONTROL_CREDENTIAL_PARAM"], env["HANDOVER_MARK_PARAM"], env["LIFECYCLE_TABLE"]) == ("/testrobin/CONTROL_SECRET", "/testrobin/origin/handed-over", "testrobin-lifecycle")
    assert "it answers: inactive" in r.stdout and r.stdout.rstrip().splitlines()[-1].startswith("Ownership is INACTIVE")


def test_a_repeat_makes_nothing_twice_and_brings_the_code(fake):
    assert run(fake).returncode == 0
    since = len(calls(fake))
    r = run(fake)
    again = names(calls(fake, since))
    assert r.returncode == 0, r.stderr
    assert not {"iam create-role", "lambda create-function", "lambda put-function-concurrency", "lambda get-account-settings"} & set(again)      # reserved already: it reads 1
    assert "lambda update-function-code" in again and "lambda update-function-configuration" in again and "lambda add-permission" in again      # the permission is there: a conflict, read by its code


@pytest.mark.parametrize("env, said", [
    ({"FAKE_NO_CREDENTIAL": "1"}, "make setup-lifecycle makes it"), ({"FAKE_NO_TABLE": "1"}, "the lifecycle table testrobin-lifecycle is not there"),
    ({"FAKE_SERVICE": "DRAINING"}, "reads DRAINING, not ACTIVE"), ({"FAKE_SERVICE": "None"}, "not ACTIVE"), ({"FAKE_ITEM": OWNED}, "ownership is ACTIVE"),
    ({"FAKE_ITEM": json.dumps({"Item": {"owner": {"S": "{}"}}})}, "ownership is ACTIVE"), ({"FAKE_ITEM": "[]"}, "the item app could not be read"),
    ({"FAKE_ITEM": json.dumps({"Item": ["owner"]})}, "the item app could not be read"),
    ({"FAKE_READ_FAIL": "ssm get-parameter"}, "could not read whether it exists"), ({"FAKE_READ_FAIL": "dynamodb describe-table"}, "could not read whether it exists"),
    ({"FAKE_READ_FAIL": "ecs describe-services"}, "could not be read"), ({"FAKE_READ_FAIL": "dynamodb get-item"}, "the item app could not be read"),
    ({"FAKE_READ_FAIL": "route53 list-hosted-zones"}, "the hosted zones could not be read"),
    ({"FAKE_ZONES": json.dumps({"HostedZones": [{"Id": "/hostedzone/Z1", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}] * 2})}, "zone could not be told")])
def test_what_is_missing_unreadable_or_already_owned_stops_the_setup_before_anything_is_made(fake, env, said):
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and writes(fake) == [], (r.stderr, writes(fake))


def test_the_role_may_do_what_the_owner_does_and_nothing_else(fake):
    assert run(fake).returncode == 0
    policy = {s["Sid"]: s for s in json.loads((fake / "policy.json").read_text())["Statement"]}
    assert json.loads((fake / "trust.json").read_text())["Statement"][0]["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert policy["ReadOwnItems"]["Condition"] == {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app", "intent#live"]}, "Null": {"dynamodb:LeadingKeys": "false"}}
    assert policy["WriteOwnJournals"]["Condition"] == {
        "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app"], "dynamodb:Attributes": ["pk", "owner", "owner_version", "origin_journal", "origin_version"]},
        "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"}, "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}}
    assert (policy["TheService"]["Action"], policy["TheService"]["Resource"]) == (["ecs:DescribeServices", "ecs:UpdateService"], SERVICE)
    assert policy["ChangeOriginName"]["Resource"] == ZONE_ARN and policy["ChangeOriginName"]["Condition"] == {
        "ForAllValues:StringEquals": {NAMES: ["origin.app.testrobin.ai"], TYPES: ["A", "TXT"], ACTIONS: ["CREATE", "DELETE"]}, "Null": {NAMES: "false", TYPES: "false", ACTIONS: "false"}}
    assert policy["CredentialAndMark"]["Resource"] == [CREDENTIAL, MARK] and policy["DecryptCredential"]["Condition"]["StringEquals"]["kms:EncryptionContext:PARAMETER_ARN"] == CREDENTIAL
    actions = sorted(action for s in policy.values() for action in (s["Action"] if isinstance(s["Action"], list) else [s["Action"]]))
    assert actions == sorted(["dynamodb:GetItem", "dynamodb:UpdateItem", "ecs:DescribeServices", "ecs:UpdateService", "ecs:ListTasks", "ecs:DescribeTasks", "ecs:DescribeTaskDefinition",
                              "ec2:DescribeNetworkInterfaces", "route53:ListResourceRecordSets", "route53:ChangeResourceRecordSets", "route53:GetChange", "ssm:GetParameter",
                              "kms:Decrypt", "logs:CreateLogStream", "logs:PutLogEvents"])
    asked = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    name = {NAMES: ["origin.app.testrobin.ai"]}
    for proof in (["dynamodb:GetItem", TABLE, {"dynamodb:LeadingKeys": ["intent#dry-run"]}], ["dynamodb:UpdateItem", TABLE, {"dynamodb:LeadingKeys": ["app"], "dynamodb:Attributes": ["owner", "dry_run"]}],
                  ["dynamodb:DeleteItem", TABLE, {"dynamodb:LeadingKeys": ["app"]}], ["ecs:UpdateService", SERVICE.replace("/testrobin/testrobin", "/testrobin/another"), {}],
                  ["lambda:InvokeFunction", f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:testrobin-owner", {}], ["route53:ChangeResourceRecordSets", ZONE_ARN, {}],
                  ["route53:ChangeResourceRecordSets", ZONE_ARN, {**name, TYPES: ["CNAME"], ACTIONS: ["CREATE", "DELETE"]}],
                  ["route53:ChangeResourceRecordSets", ZONE_ARN, {**name, TYPES: ["A", "TXT"], ACTIONS: ["UPSERT"]}],
                  ["route53:ChangeResourceRecordSets", ZONE_ARN, {NAMES: ["app.testrobin.ai"], TYPES: ["A", "TXT"], ACTIONS: ["CREATE", "DELETE"]}],
                  ["route53:ChangeResourceRecordSets", "arn:aws:route53:::hostedzone/ZOTHERZONE000", {**name, TYPES: ["A", "TXT"], ACTIONS: ["CREATE", "DELETE"]}],
                  ["ssm:GetParameter", MARK, {}], ["ssm:GetParameter", CREDENTIAL.replace("CONTROL_SECRET", "DATABASE_URL"), {}],
                  ["ecs:ListTasks", "*", {"ecs:cluster": [f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/testrobin"]}], ["ecs:ListTasks", "*", {"ecs:cluster": [f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/another"]}],
                  ["ecs:ListTasks", "*", {}], ["ecs:DescribeTasks", f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/another/0123456789abcdef0123456789abcdef", {}],
                  ["ecs:DescribeTasks", f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/testrobin/0123456789abcdef0123456789abcdef", {}],
                  ["ecs:DescribeTaskDefinition", "*", {}], ["ec2:DescribeNetworkInterfaces", "*", {}], ["s3:GetObject", "*", {}]):
        assert proof in asked, proof


LAMBDA = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
BOTH = {"Version": "2012-10-17", "Statement": LAMBDA["Statement"] + [{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::999999999999:root"}, "Action": "sts:AssumeRole"}]}


def there(**role):
    return {"FAKE_ROLE_NOW": json.dumps(dict({"trust": LAMBDA, "inline": ["testrobin-owner"], "attached": []}, **role))}


@pytest.mark.parametrize("env, said", [
    (there(trust=BOTH), "its trust is not Lambda alone"), (there(inline=["testrobin-owner", "extra"]), 'its PolicyNames are ["testrobin-owner", "extra"]'),
    (there(inline=["extra"]), 'its PolicyNames are ["extra"]'), (there(attached=[{"PolicyName": "AdministratorAccess"}]), "its AttachedPolicies are"),
    (there(boundary=True), "it has a permissions boundary"), (dict(there(), FAKE_ATTACHED_CUT="1"), "AttachedPolicies did not read as one whole list"),
    (dict(there(), FAKE_INLINE_READS=json.dumps({"PolicyNames": [], "IsTruncated": True})), "PolicyNames did not read as one whole list"),
    (dict(there(), FAKE_INLINE_READS=json.dumps({"PolicyNames": ["testrobin-owner"], "Marker": "more"})), "PolicyNames did not read as one whole list"),
    (dict(there(), FAKE_INLINE_READS="{}"), "PolicyNames did not read as one whole list"),
    (dict(there(), FAKE_INLINE_READS="[]"), "did not read as one"), (dict(there(), FAKE_READ_FAIL="iam list-role-policies"), "could not be read whole"),
    (dict(there(), FAKE_READ_FAIL="iam list-attached-role-policies"), "could not be read whole")])
def test_a_role_that_is_there_and_is_not_this_commands_role_is_refused_and_not_changed(fake, env, said):
    """A reused role with another trust, another inline or attached policy, a boundary, or a
    listing that is cut or cannot be read. It is said and refused before anything of the role is put."""
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and "nothing of it was changed" in r.stderr and writes(fake) == [], (r.stderr, writes(fake))


def test_a_role_that_is_there_as_this_command_makes_it_is_used_and_read_again_after_the_policy(fake):
    assert run(fake, **there(inline=[])).returncode == 0 and "iam create-role" not in names(calls(fake))
    listed = [i for i, name in enumerate(names(calls(fake))) if name == "iam list-role-policies"]
    assert len(listed) == 2 and listed[0] < names(calls(fake)).index("iam put-role-policy") < listed[1] < names(calls(fake)).index("lambda create-function")


@pytest.mark.parametrize("env, said", [
    ({"FAKE_INLINE_READS": json.dumps({"PolicyNames": [], "IsTruncated": False})}, "its PolicyNames are []"),
    ({"FAKE_INLINE_READS": json.dumps({"PolicyNames": ["testrobin-owner", "extra"], "IsTruncated": False})}, 'its PolicyNames are ["testrobin-owner", "extra"]'),
    ({"FAKE_ATTACHED_CUT": "1"}, "AttachedPolicies did not read as one whole list")])
def test_a_role_this_run_made_is_read_whole_after_its_policy_too(fake, env, said):
    """The read after the policy is put is no formality: a role this run made is refused as well when its own policy is
    not listed, when another one is, or when a listing is cut. No function is made for it."""
    r = run(fake, **env)
    made = names(calls(fake))
    assert r.returncode == 1 and said in r.stderr and "no function was made" in r.stderr, r.stderr
    assert "iam create-role" in made and not {"lambda create-function", "logs create-log-group"} & set(made)


@pytest.mark.parametrize("env, said", [({"FAKE_TAMPER": "1"}, "the role's policy is not the one just set"), ({"FAKE_SIM_ALLOW": "1"}, "IAM's simulator does not show"),
                                       ({"FAKE_SIM_FAIL": "1"}, "IAM's simulator does not show")])
def test_a_policy_that_reads_back_different_and_a_simulator_that_proves_nothing_stop_before_the_function(fake, env, said):
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and not {"lambda create-function", "logs create-log-group", "events put-rule"} & set(names(calls(fake)))


@pytest.mark.parametrize("env, said, put", [
    ({"FAKE_UNRESERVED": "100"}, "the account has 100 unreserved and must keep 100", False), ({"FAKE_UNRESERVED": "None"}, "did not read as a number", False),
    ({"FAKE_READ_FAIL": "lambda get-account-settings"}, "unreserved concurrency could not be read", False), ({"FAKE_NO_CONCURRENCY": "1"}, "was refused", True),
    ({"FAKE_RESERVED_READS": "2"}, "reads 2, not 1", True), ({"FAKE_READ_FAIL": "lambda get-function-concurrency"}, "reservation could not be read", False),
    ({"FAKE_RESERVED_READS": "unreadable"}, "reservation could not be read back", True),
    ({"FAKE_RESERVED_NOW": "two"}, "neither none nor a whole number", False), ({"FAKE_RESERVED_NOW": "-1"}, "neither none nor a whole number", False),
    ({"FAKE_RESERVED_NOW": "2", "FAKE_UNRESERVED": "98"}, "the account has 98 unreserved and must keep 100 (the function has 2 reserved now)", False)])
def test_a_function_that_is_not_reserved_gets_no_schedule_and_the_words_say_what_exists(fake, env, said, put):
    r = run(fake, **env)
    made = names(calls(fake))
    assert r.returncode == 1 and said in r.stderr and "ownership is INACTIVE" in r.stderr and "this run made no schedule" in r.stderr, r.stderr
    assert ("lambda put-function-concurrency" in made) == put and not {"events put-rule", "lambda add-permission", "events put-targets", "lambda invoke"} & set(made)


def test_the_last_unreserved_run_the_account_may_give_is_taken(fake):
    r = run(fake, FAKE_UNRESERVED="101")
    assert r.returncode == 0 and "reserved: 1" in r.stdout


def test_a_larger_reservation_of_the_function_is_reduced_to_one_and_counted_as_what_comes_back(fake):
    """With 2 reserved and 100 unreserved, reserving 1 gives one back and leaves 101."""
    r = run(fake, FAKE_RESERVED_NOW="2", FAKE_UNRESERVED="100")
    assert r.returncode == 0 and "reserved: 1" in r.stdout and "lambda put-function-concurrency" in names(calls(fake))
    assert run(fake, FAKE_RESERVED_NOW="2", FAKE_UNRESERVED="99").returncode == 0      # reserved already: it reads 1, and nothing is asked of the account


@pytest.mark.parametrize("env, said", [({"FAKE_ASYNC": "2\t21600"}, "read 2 21600, not 0 retries and 60 s"), ({"FAKE_READ_FAIL": "lambda get-function-event-invoke-config"}, "could not be read back")])
def test_asynchronous_settings_that_do_not_read_back_stop_before_the_schedule(fake, env, said):
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and "events put-rule" not in names(calls(fake))


NOT_ENABLED = "which this run has not enabled"                                    # every stop between a rule's existence and its enabling says so
TICKING = "is ENABLED and invokes the function every minute; ownership is INACTIVE"      # and every stop after it


@pytest.mark.parametrize("env, said, words", [
    ({"FAKE_PERMISSION_DENIED": "1"}, "the schedule may not invoke the function", NOT_ENABLED), ({"FAKE_TARGETS_FAILED": "1"}, "target was refused (1 failed)", NOT_ENABLED),
    ({"FAKE_READ_FAIL": "events put-targets"}, "the schedule's target could not be put", NOT_ENABLED), ({"FAKE_INVOKE_ERROR": "Unhandled"}, "first run failed (Unhandled)", TICKING),
    ({"FAKE_ANSWER": '{"state": "progress"}'}, 'answered "progress"', TICKING), ({"FAKE_ANSWER": "[]"}, "it must answer inactive", TICKING),
    ({"FAKE_ANSWER": "{"}, "the function's answer did not read as one", TICKING),
    ({"FAKE_READ_FAIL": "lambda invoke"}, "the function could not be invoked", TICKING), ({"FAKE_LOG_DENIED": "1"}, "log could not be made", "")])
def test_a_refusal_is_read_by_its_code_and_a_first_run_that_does_not_answer_inactive_fails(fake, env, said, words):
    """The permission's refusal holds the words "ResourceConflictException" in its text: only the code at its place counts.
    And a stop says what exists by then: a rule this run has not enabled, or a schedule that is enabled and ticking."""
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and words in r.stderr, r.stderr


LOGS = {"LogFormat": "Text", "LogGroup": "/aws/lambda/testrobin-owner"}      # a function's own log, as Lambda gives it by default
UNCHANGED = "nothing was changed (not the role or its policy, not the function, its rule or its targets)"      # a function that is there and is refused
OLD = {"Architectures": ["x86_64"], "Runtime": "python3.12", "Handler": "old.handler", "Role": "arn:aws:iam::123456789012:role/other", "Timeout": 30, "MemorySize": 128,
       "Environment": {"Variables": {"LIFECYCLE_TABLE": "other"}}, "CodeSha256": "b2xk", "LoggingConfig": LOGS}
SET = {"LIFECYCLE_TABLE": "testrobin-lifecycle", "ECS_SERVICE_ARN": SERVICE, "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL_SECRET",
       "ORIGIN_ZONE_ID": ZONE, "ORIGIN_NAME": "origin.app.testrobin.ai.", "HANDOVER_MARK_PARAM": "/testrobin/origin/handed-over"}      # the environment the setup gives the function


def test_a_function_that_is_there_is_brought_to_the_whole_configuration_and_read_back(fake):
    """An existing function of another architecture and other settings. The update sets the
    architecture with the code, and ONE read-back shows everything section 2 says, the package's hash included."""
    r = run(fake, FAKE_FUNCTION_NOW=json.dumps(OLD))
    assert r.returncode == 0 and "read back: arm64" in r.stdout, r.stderr
    update = call(fake, "lambda update-function-code")
    assert update[update.index("--architectures") + 1] == "arm64" and "lambda create-function" not in names(calls(fake))
    config = json.loads((fake / "state.json").read_text())["config"]
    assert (config["Architectures"], config["Runtime"], config["Timeout"], config["MemorySize"]) == (["arm64"], "python3.13", 300, 256) and config["CodeSha256"] != "b2xk"


@pytest.mark.parametrize("reads, said", [({"Architectures": ["x86_64"]}, "Architectures reads ['x86_64']"), ({"Architectures": ["arm64", "x86_64"]}, "Architectures reads"),
                                         ({"Runtime": "python3.12"}, "Runtime reads"), ({"Handler": "owner.handler"}, "Handler reads"), ({"Role": "arn:aws:iam::123456789012:role/other"}, "Role reads"),
                                         ({"Timeout": 30}, "Timeout reads 30"), ({"MemorySize": 128}, "MemorySize reads 128"), ({"CodeSha256": "b2xk"}, "CodeSha256 reads"),
                                         ({"State": "Pending"}, "State reads 'Pending'"), ({"LastUpdateStatus": "Failed"}, "LastUpdateStatus reads 'Failed'"),
                                         ({"Environment": {"Variables": {"LIFECYCLE_TABLE": "other"}}}, "its environment is not the one just set"),
                                         ({"Environment": {"Error": {"ErrorCode": "KMSAccessDeniedException"}}}, "its environment is not the one just set"),
                                         ({"Environment": {"Variables": SET, "Error": {"ErrorCode": "KMSAccessDeniedException"}}}, "its environment is not the one just set"),
                                         ({"Environment": None}, "its environment is not the one just set"), ({"FunctionArn": None}, "no ARN"),
                                         ({"Layers": [{"Arn": "arn:aws:lambda:us-east-2:123456789012:layer:other:1", "CodeSize": 1}]}, "it has layers"),
                                         ({"LoggingConfig": dict(LOGS, LogGroup="/aws/lambda/other")}, "its log is not its own log group in text form"),
                                         ({"LoggingConfig": dict(LOGS, LogFormat="JSON")}, "its log is not its own log group in text form"),
                                         ({"LoggingConfig": None}, "its log is not its own log group in text form"),
                                         ({"VpcConfig": {"VpcId": "vpc-1", "SubnetIds": ["subnet-1"], "SecurityGroupIds": ["sg-1"]}}, "it is attached to a VPC")])
def test_a_function_that_does_not_read_back_as_it_was_set_gets_no_reservation_and_no_schedule(fake, reads, said):
    r = run(fake, FAKE_FUNCTION_READS=json.dumps(reads))
    made = names(calls(fake))
    assert r.returncode == 1 and said in r.stderr and "this run made no reservation and no schedule" in r.stderr, r.stderr
    assert not {"lambda put-function-concurrency", "lambda get-account-settings", "events put-rule", "lambda add-permission", "lambda invoke"} & set(made)


def test_the_environment_as_it_was_set_reads_back_and_a_function_that_cannot_be_read_gets_nothing_more(fake):
    assert run(fake, FAKE_FUNCTION_READS=json.dumps({"Environment": {"Variables": SET}})).returncode == 0      # the control of the cases above: these are the variables
    since = len(calls(fake))
    r = run(fake, FAKE_READ_FAIL="lambda get-function-configuration")      # a repeat: the function is there and cannot be read before anything is changed
    assert r.returncode == 1 and "the function testrobin-owner is there and could not be read; " + UNCHANGED in r.stderr, r.stderr
    assert writes(fake, since) == [], writes(fake, since)


def test_a_new_function_that_cannot_be_read_back_gets_no_reservation_and_no_schedule(fake):
    r = run(fake, FAKE_READ_FAIL="lambda get-function-configuration")
    made = names(calls(fake))
    assert r.returncode == 1 and "the function could not be read back; this run made no reservation and no schedule" in r.stderr, r.stderr
    assert "lambda create-function" in made and not {"lambda put-function-concurrency", "events put-rule", "events put-targets", "lambda invoke"} & set(made)


LAYERED = dict(OLD, Role="arn:aws:iam::123456789012:role/testrobin-owner", Layers=[{"Arn": "arn:aws:lambda:us-east-2:123456789012:layer:other:1", "CodeSize": 1}])
VPC = {"VpcId": "vpc-0123456789abcdef0", "SubnetIds": ["subnet-0123456789abcdef0"], "SecurityGroupIds": ["sg-0123456789abcdef0"]}


@pytest.mark.parametrize("before, env, said", [
    (LAYERED, there(), "it has layers"), (LAYERED, {}, "it has layers"),      # naming this command's role, which is there, or which is not there yet
    (LAYERED, dict(there(), FAKE_RULE_NOW=json.dumps({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)"}),
                   FAKE_TARGETS_NOW=json.dumps([{"Id": "1", "Arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:testrobin-owner"}])),
     "it has layers"),      # its enabled rule ticks on as it did: nothing of it is touched
    (dict(OLD, LoggingConfig=dict(LOGS, LogGroup="/aws/lambda/other")), there(), "its log is not its own log group in text form"),
    ({key: value for key, value in OLD.items() if key != "LoggingConfig"}, there(), "its log is not its own log group in text form"),
    (dict(OLD, VpcConfig=VPC), there(), "it is attached to a VPC"), (dict(OLD, VpcConfig=dict(VPC, SubnetIds=[], SecurityGroupIds=[])), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig=[]), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig={"SubnetIds": ["subnet-1"], "SecurityGroupIds": [], "VpcId": ""}), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig={"SubnetIds": [], "SecurityGroupIds": ["sg-1"], "VpcId": ""}), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig=None), there(), "it is attached to a VPC"), (dict(OLD, VpcConfig={"SubnetIds": None, "SecurityGroupIds": [], "VpcId": ""}), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig={"SubnetIds": [], "SecurityGroupIds": []}), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig={"SubnetIds": [], "SecurityGroupIds": [], "VpcId": "", "Other": 1}), there(), "it is attached to a VPC"),
    (dict(OLD, VpcConfig={"SubnetIds": [], "SecurityGroupIds": [], "VpcId": "", "Ipv6AllowedForDualStack": True}), there(), "it is attached to a VPC")])
def test_a_function_that_is_there_and_carries_what_this_command_never_sets_is_refused_before_anything_is_changed(fake, before, env, said):
    """The function may already name this command's role, so it is read BEFORE
    the role is made or its policy is put, and a layer, a log elsewhere or a VPC attachment refuses with nothing changed."""
    r = run(fake, FAKE_FUNCTION_NOW=json.dumps(before), **env)
    assert r.returncode == 1 and said in r.stderr and "carries what this command never sets; " + UNCHANGED in r.stderr, r.stderr
    assert writes(fake) == [], writes(fake)


@pytest.mark.parametrize("empty", [{"SubnetIds": [], "SecurityGroupIds": [], "VpcId": "", "Ipv6AllowedForDualStack": False}, {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""}])
def test_the_empty_vpc_form_aws_gives_a_function_without_one_is_accepted(fake, empty):
    assert run(fake, FAKE_FUNCTION_NOW=json.dumps(dict(OLD, VpcConfig=empty)), FAKE_FUNCTION_READS=json.dumps({"VpcConfig": empty})).returncode == 0


@pytest.mark.parametrize("role", [there(inline=[]), {}])
def test_a_function_that_is_there_gets_this_runs_package_verified_before_the_role_is_made_or_its_permissions_change(fake, role):
    """The answer to #613's second fix design: code first. The function may already name this role, so the role's
    permissions change only after the function runs this run's package, read back by its hash."""
    assert run(fake, FAKE_FUNCTION_NOW=json.dumps(OLD), **role).returncode == 0
    made = names(calls(fake))
    first_role_change = min(made.index(name) for name in ("iam create-role", "iam put-role-policy") if name in made)
    installed = [i for i, name in enumerate(made) if name == "lambda get-function-configuration"][1]      # the read after the package, after the one before anything
    assert made.index("lambda update-function-code") < installed < first_role_change < made.index("lambda update-function-configuration"), made


@pytest.mark.parametrize("env, said", [
    ({"FAKE_READ_FAIL": "lambda update-function-code"}, "this run's package could not be installed on the function testrobin-owner"),
    ({"FAKE_READ_FAIL": "lambda wait"}, "did not finish its update to this run's package"),
    ({"FAKE_INSTALLED_UNREADABLE": "1"}, "could not be read after its package was installed"),
    ({"FAKE_FUNCTION_READS": json.dumps({"CodeSha256": "b2xk"})}, "does not read back with this run's package on arm64"),
    ({"FAKE_FUNCTION_READS": json.dumps({"Architectures": ["x86_64"]})}, "does not read back with this run's package on arm64"),
    ({"FAKE_FUNCTION_READS": json.dumps({"LastUpdateStatus": "Failed"})}, "does not read back with this run's package on arm64")])
def test_a_package_that_cannot_be_installed_and_verified_stops_with_the_role_unchanged(fake, env, said):
    """No authority is added to make the verification possible: the role is neither made nor given its policy."""
    r = run(fake, FAKE_FUNCTION_NOW=json.dumps(OLD), **env)
    made = names(calls(fake))
    assert r.returncode == 1 and said in r.stderr and "the role and its permissions were not changed" in r.stderr, r.stderr
    assert not {"iam create-role", "iam put-role-policy", "lambda update-function-configuration", "lambda put-function-concurrency", "events put-rule"} & set(made), made


FUNCTION = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:testrobin-owner"
RULE = f"arn:aws:events:{REGION}:{ACCOUNT}:rule/testrobin-owner"
GRANT = {"Sid": "testrobin-owner-schedule", "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction", "Resource": FUNCTION,
         "Condition": {"ArnLike": {"AWS:SourceArn": RULE}}}
ELSEWHERE = dict(GRANT, Condition={"ArnLike": {"AWS:SourceArn": RULE + "-other"}})


@pytest.mark.parametrize("env, said", [
    ({"FAKE_POLICY_NOW": json.dumps([ELSEWHERE])}, "the function's policy holds"), ({"FAKE_POLICY_NOW": json.dumps([GRANT, dict(ELSEWHERE, Sid="another")])}, "the function's policy holds"),
    ({"FAKE_POLICY_NOW": json.dumps([dict(GRANT, Principal={"Service": "s3.amazonaws.com"})])}, "the function's policy holds"),
    ({"FAKE_POLICY_NOW": json.dumps([dict(GRANT, Principal={"AWS": "*"})])}, "the function's policy holds"), ({"FAKE_POLICY_READS": json.dumps({"Policy": "{"})}, "did not read as a policy"),
    ({"FAKE_POLICY_READS": "[]"}, "did not read as a policy"), ({"FAKE_POLICY_READS": "{}"}, "did not read as a policy"),
    ({"FAKE_POLICY_READS": json.dumps({"Policy": "{}"})}, "did not read as a policy"), ({"FAKE_READ_FAIL": "lambda get-policy"}, "the function's policy could not be read")])
def test_a_permission_that_is_there_already_is_read_and_anything_but_the_one_statement_is_refused(fake, env, said):
    """A statement of that id can name another rule, principal or action, and another
    statement can let somebody else in. The conflict is only a reason to read; the rule is not enabled and gets no target."""
    r = run(fake, **env)
    made = names(calls(fake))
    assert r.returncode == 1 and said in r.stderr and "this run enabled no schedule and put no target" in r.stderr and NOT_ENABLED in r.stderr, r.stderr
    assert not {"events put-targets", "events enable-rule", "lambda invoke"} & set(made) and json.loads((fake / "state.json").read_text())["rule"]["State"] == "DISABLED"


def test_a_permission_that_is_there_exactly_as_this_command_makes_it_is_accepted(fake):
    assert run(fake, FAKE_POLICY_NOW=json.dumps([GRANT])).returncode == 0


OURS = [{"Id": "1", "Arn": FUNCTION}]


@pytest.mark.parametrize("rule, targets, more", [
    ({"State": "DISABLED", "ScheduleExpression": "rate(1 minute)"}, OURS + [{"Id": "2", "Arn": FUNCTION.replace("testrobin-owner", "other")}], {}),
    ({"State": "DISABLED", "ScheduleExpression": "rate(1 minute)"}, [{"Id": "1", "Arn": FUNCTION.replace("testrobin-owner", "other")}], {}),
    ({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)"}, [dict(OURS[0], Input="{}")], {}), ({"State": "ENABLED", "ScheduleExpression": "rate(5 minutes)"}, OURS, {}),
    ({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)", "EventPattern": "{}"}, OURS, {}), ({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)"}, OURS, {"FAKE_TARGETS_CUT": "1"}),
    ({"State": "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS", "ScheduleExpression": "rate(1 minute)"}, OURS, {}),
    ({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)", "Arn": RULE.replace("rule/", "rule/custom-bus/")}, OURS, {}),
    ({"State": "ENABLED", "ScheduleExpression": "rate(1 minute)"}, OURS, {"FAKE_READ_FAIL": "events list-targets-by-rule"})])
def test_a_rule_that_is_there_with_anything_but_this_schedule_and_its_one_target_is_not_enabled_or_changed(fake, rule, targets, more):
    """Put-targets removes nothing, so a rule that is there is read with ALL
    its targets before it is enabled or changed; a second target, another target under the id, another schedule, a
    listing that is cut or cannot be read: refused, and neither enabled nor given a target by this run."""
    r = run(fake, FAKE_RULE_NOW=json.dumps(rule), FAKE_TARGETS_NOW=json.dumps(targets), **more)
    made = names(calls(fake))
    assert r.returncode == 1 and "nothing of it was changed" in r.stderr and "ownership is INACTIVE" in r.stderr, r.stderr
    assert not {"events put-rule", "events put-targets", "events enable-rule", "lambda add-permission", "lambda invoke"} & set(made)


def test_a_rule_of_an_interrupted_run_is_taken_up_and_enabled_last(fake):
    r = run(fake, FAKE_RULE_NOW=json.dumps({"State": "DISABLED", "ScheduleExpression": "rate(1 minute)"}))
    made = names(calls(fake))
    assert r.returncode == 0 and "events put-rule" not in made and made.index("lambda get-policy") < made.index("events put-targets") < made.index("events enable-rule") < made.index("lambda invoke")


@pytest.mark.parametrize("after", [[], OURS + [{"Id": "2", "Arn": FUNCTION.replace("testrobin-owner", "other")}]])
def test_a_target_that_does_not_read_back_alone_after_it_was_put_leaves_the_rule_disabled(fake, after):
    """A put can report no failure and leave nothing, and somebody else's target can appear beside this one: the rule
    is enabled only when the list of its targets reads back as this function alone."""
    r = run(fake, FAKE_TARGETS_AFTER=json.dumps(after))
    made = names(calls(fake))
    assert r.returncode == 1 and "one target does not read back as this function; this run enabled no schedule" in r.stderr and NOT_ENABLED in r.stderr, r.stderr
    assert "events put-targets" in made and not {"events enable-rule", "lambda invoke"} & set(made) and json.loads((fake / "state.json").read_text())["rule"]["State"] == "DISABLED"


@pytest.mark.parametrize("env, said", [({"FAKE_READ_FAIL": "events enable-rule"}, "the call to enable the schedule failed, and whether it applied is not known: --status shows the rule's state"),
                                       ({"FAKE_RULE_STAYS": "1"}, "the schedule does not read back enabled with its one target after this run asked for it: --status shows what it is; ownership is INACTIVE")])
def test_a_rule_that_cannot_be_enabled_or_does_not_read_back_enabled_fails_the_setup_before_its_one_run(fake, env, said):
    r = run(fake, **env)
    assert r.returncode == 1 and said in r.stderr and "lambda invoke" not in names(calls(fake)), r.stderr


def test_lambda_that_cannot_assume_the_new_role_yet_is_tried_again(fake):
    assert run(fake, FAKE_ASSUME_FAILS="2").returncode == 0 and names(calls(fake)).count("lambda create-function") == 3
    assert "function:    Active" in run(fake, "--status").stdout


@pytest.mark.parametrize("env, said", [({"FAKE_ITEM": OWNED}, "ownership is ACTIVE"), ({"FAKE_READ_FAIL": "dynamodb get-item"}, "it is not known whether an owner is active")])
def test_remove_refuses_while_an_owner_is_on_the_item_or_the_item_cannot_be_read(fake, env, said):
    assert run(fake).returncode == 0
    since = len(calls(fake))
    r = run(fake, "--remove", **env)
    assert r.returncode == 1 and said in r.stderr and "nothing was removed" in r.stderr and writes(fake, since) == []


def test_remove_takes_the_schedule_the_function_and_the_role_and_status_only_reads(fake):
    nothing = run(fake, "--status")
    assert nothing.returncode == 0 and nothing.stdout.count("missing") == 5 and "INACTIVE" in nothing.stdout and writes(fake) == []
    assert run(fake).returncode == 0
    since = len(calls(fake))
    everything = run(fake, "--status")
    assert everything.returncode == 0 and writes(fake, since) == [] and "missing" not in everything.stdout
    for line in ("reservation: 1", "asynchronous (retries, oldest event in s): 0 60", "schedule:    ENABLED", "ownership:   INACTIVE"):
        assert line in everything.stdout, everything.stdout
    assert "ACTIVE (the item holds an owner)" in run(fake, "--status", FAKE_ITEM=OWNED).stdout and "unreadable" in run(fake, "--status", FAKE_READ_FAIL="dynamodb get-item").stdout
    since = len(calls(fake))
    r = run(fake, "--remove")
    assert r.returncode == 0 and writes(fake, since) == ["events remove-targets", "events delete-rule", "lambda delete-function", "iam delete-role-policy", "iam delete-role"]
    assert "kept: the table testrobin-lifecycle" in r.stdout and run(fake, "--status").stdout.count("missing") == 5


def test_other_arguments_change_nothing(fake):
    for args in (["--live"], ["--status", "--remove"]):
        r = run(fake, *args)
        assert r.returncode == 1 and calls(fake) == []
