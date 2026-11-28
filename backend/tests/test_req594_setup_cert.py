"""REQ-594 clause 6: deploy/aws/setup-cert.sh sets up the certificate function testrobin-cert.

The script runs as itself against a stand-in aws that records every call and keeps what exists in a state file, and
a stand-in installer for the bundle's wheels (CERT_PIP). The stand-in evaluates IAM's simulator from the policy the
script stored, with the condition operators that policy uses, so the script's own proof is run against its own
policy; what real IAM, Lambda and Let's Encrypt do is the live run's to show (TC-REQ-594-39). A read of a
parameter's value, and any call the setup has no business making, fails the test.
"""
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-cert.sh"
ACCOUNT = "123456789012"
ZONE = "Z0TESTZONE123"
PARAMS = ["/testrobin/ORIGIN_TLS_PAIR", "/testrobin/ACME_ACCOUNT_KEY", "/testrobin/staging/ORIGIN_TLS_PAIR", "/testrobin/staging/ACME_ACCOUNT_KEY"]
RECORD = {"staging": {"result": "issued", "serial": "abc123", "not_after": "2027-02-16T00:00:00Z", "failures": 0}}

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, shutil, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"; NAME = "testrobin-cert"
def env(name): return os.environ.get(name, "")
def listify(v): return v if isinstance(v, list) else [v]
def condition(op, key, want, ctx):  # the IAM operators the role's policy uses
    have = ctx.get(key)
    if op == "ForAllValues:StringEquals": return have is None or all(h in listify(want) for h in have)
    if op == "ForAnyValue:StringEquals": return have is not None and any(h in listify(want) for h in have)
    if op == "StringEquals": return have is not None and any(h in listify(want) for h in have)
    if op == "Null": return (have is None) == (want == "true")
    raise SystemExit("unknown operator " + op)
def grants(s, action, resource, ctx):
    return (s["Effect"] == "Allow" and action in listify(s["Action"])
            and any(fnmatch.fnmatchcase(resource, r) for r in listify(s["Resource"]))
            and all(condition(op, k, v, ctx) for op, block in s.get("Condition", {}).items() for k, v in block.items()))
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\n")
def violation(): open(os.path.join(D, "violation"), "a").write(json.dumps(a) + "\n"); sys.exit(98)
if "--with-decryption" in a or "Parameter.Value" in " ".join(a): violation()      # a parameter's value is never read
OPS = {"iam get-role": "GetRole", "lambda get-function": "GetFunction", "lambda get-function-configuration": "GetFunctionConfiguration",
       "events describe-rule": "DescribeRule", "ssm get-parameter": "GetParameter", "dynamodb describe-table": "DescribeTable",
       "dynamodb get-item": "GetItem", "route53 list-hosted-zones-by-name": "ListHostedZonesByName", "lambda get-policy": "GetPolicy"}
if cmd in env("FAKE_DENY").split(","):   # a read refused, as AWS words it; FAKE_DENY_CALLER names the caller (any name at all)
    who = env("FAKE_DENY_CALLER") or "operator"
    sys.stderr.write(f"\naws: [ERROR]: An error occurred (AccessDenied) when calling the {OPS.get(cmd, 'Some')} operation: User: "
                     f"arn:aws:iam::{ACCT}:user/{who} is not authorized to perform this action\n"); sys.exit(254)
P = os.path.join(D, "state.json")
state = json.load(open(P)) if os.path.exists(P) else {"params": []}
def save(): json.dump(state, open(P, "w"))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def gone(what): sys.stderr.write("\n" + what + "\n"); sys.exit(254)   # as the AWS CLI writes it: a blank line first
def copy(flag, prefix, name): shutil.copy(arg(flag)[len(prefix):], os.path.join(D, name))
def named(flag): return arg(flag) == NAME or violation()
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "dynamodb describe-table":
    if arg("--table-name") != "testrobin-lifecycle": violation()
    if env("FAKE_NO_TABLE"): gone("An error occurred (ResourceNotFoundException) when calling the DescribeTable operation")
    print("ACTIVE")
elif cmd == "dynamodb get-item":
    if arg("--key") != '{"pk": {"S": "cert"}}': violation()
    if state.get("record"): print(json.dumps({"Item": {"record": {"S": json.dumps(state["record"])}}}))
elif cmd == "route53 list-hosted-zones-by-name":
    print(env("FAKE_ZONE") or "testrobin.ai.\t/hostedzone/Z0TESTZONE123\tFalse")
elif cmd == "iam get-role":
    named("--role-name")
    if not state.get("role"): gone("An error occurred (NoSuchEntity) when calling the GetRole operation: The role cannot be found.")
    q = arg("--query") or ""
    if "AssumeRolePolicyDocument" in q:
        if env("FAKE_TRUST_UNREADABLE"): gone("An error occurred (AccessDenied) when calling the GetRole operation: not authorized")
        print(json.dumps(state["trust"]))
    else: print(f"arn:aws:iam::{ACCT}:role/{NAME}" if "Arn" in q else NAME)
elif cmd == "iam create-role":
    named("--role-name"); copy("--assume-role-policy-document", "file://", "trust.json")
    state["role"] = True; state["trust"] = json.load(open(os.path.join(D, "trust.json"))); save()
elif cmd == "iam put-role-policy":
    named("--role-name"); named("--policy-name")
    copy("--policy-document", "file://", "policy.json")
    doc = json.load(open(os.path.join(D, "policy.json")))
    if env("FAKE_TAMPER"):      # IAM holds something else than what was sent
        for s in doc["Statement"]: s.pop("Condition", None)
    json.dump(doc, open(os.path.join(D, "stored.json"), "w"))
elif cmd == "iam get-role-policy": print(open(os.path.join(D, "stored.json")).read())
elif cmd == "iam list-role-policies": print(env("FAKE_INLINE") or NAME)
elif cmd == "iam list-attached-role-policies": print(env("FAKE_ATTACHED"))
elif cmd == "iam simulate-principal-policy":
    if env("FAKE_SIM_FAIL"): gone("An error occurred (Throttling) when calling the SimulatePrincipalPolicy operation")
    if env("FAKE_SIM_ALLOW"): print("allowed"); sys.exit(0)
    ctx = {e["ContextKeyName"]: e["ContextKeyValues"] for e in json.loads(arg("--context-entries") or "[]")}
    doc = json.load(open(os.path.join(D, "stored.json")))
    with open(os.path.join(D, "simulated.jsonl"), "a") as f:
        f.write(json.dumps([arg("--action-names"), arg("--resource-arns"), ctx]) + "\n")
    print("allowed" if any(grants(s, arg("--action-names"), arg("--resource-arns"), ctx) for s in doc["Statement"]) else "implicitDeny")
elif cmd in ("iam delete-role-policy",): named("--role-name")
elif cmd == "iam delete-role": named("--role-name"); state.pop("role", None); save()
elif cmd == "logs create-log-group":
    if arg("--log-group-name") != "/aws/lambda/" + NAME: violation()
    if state.get("log"): gone("An error occurred (ResourceAlreadyExistsException)")
    state["log"] = True; save()
elif cmd == "logs put-retention-policy": pass
elif cmd == "lambda get-function":
    named("--function-name")
    if not state.get("function"): gone("An error occurred (ResourceNotFoundException) when calling the GetFunction operation")
elif cmd in ("lambda create-function", "lambda update-function-code", "lambda update-function-configuration"):
    named("--function-name")
    if cmd == "lambda create-function":
        state["tries"] = state.get("tries", 0) + 1; save()
        if state["tries"] <= int(env("FAKE_ASSUME_FAILS") or "0"):
            gone("An error occurred (InvalidParameterValueException): The role defined for the function cannot be assumed by Lambda.")
        if arg("--architectures") != "arm64": violation()
    fn = state.get("function") or {"arch": "arm64"}
    if cmd == "lambda update-function-code" and arg("--architectures") != "arm64": violation()
    if "--zip-file" in a: copy("--zip-file", "fileb://", "function.zip"); fn["code"] = fn.get("code", 0) + 1
    if "--environment" in a:
        fn["env"] = json.load(open(arg("--environment")[len("file://"):]))["Variables"]
        fn.update(runtime=arg("--runtime"), handler=arg("--handler"), timeout=arg("--timeout"), memory=arg("--memory-size"), role=arg("--role"))
    state["function"] = fn; save()
elif cmd == "lambda wait": pass
elif cmd == "lambda get-function-configuration":
    named("--function-name")
    fn = state.get("function")
    if not fn: gone("An error occurred (ResourceNotFoundException) when calling the GetFunctionConfiguration operation")
    q = arg("--query")
    if q == "Architectures[0]": print(fn.get("arch", "arm64"))
    elif "FunctionArn" in q: print("\t".join([env("FAKE_MODE_READ") or fn["env"]["CERT_MODE"], fn["timeout"], fn.get("arch", "arm64"), f"arn:aws:lambda:us-east-2:{ACCT}:function:{NAME}"]))
    else: print("Active\t" + fn["env"]["CERT_MODE"])
elif cmd == "events put-rule":
    named("--name")
    state["rule"] = arg("--schedule-expression"); save(); print(f"arn:aws:events:us-east-2:{ACCT}:rule/{NAME}")
elif cmd == "lambda add-permission":
    named("--function-name")
    state["adds"] = state.get("adds", 0) + 1; save()
    if state["adds"] <= int(env("FAKE_PERMISSION_BUSY") or "0"):    # Lambda busy: the same code as "already there"
        gone("An error occurred (ResourceConflictException) when calling the AddPermission operation: The operation cannot be performed at this time. An update is in progress")
    if env("FAKE_PERMISSION_NEVER"): gone("An error occurred (ResourceConflictException) when calling the AddPermission operation: An update is in progress")
    if state.get("permission"): gone("An error occurred (ResourceConflictException) when calling the AddPermission operation: The statement id provided already exists.")
    state["permission"] = {"Sid": arg("--statement-id"), "Effect": "Allow", "Principal": {"Service": arg("--principal")}, "Action": arg("--action"),
                           "Resource": f"arn:aws:lambda:us-east-2:{ACCT}:function:{NAME}", "Condition": {"ArnLike": {"AWS:SourceArn": arg("--source-arn")}}}
    save()
elif cmd == "lambda remove-permission":
    named("--function-name"); state.pop("permission", None); save()
elif cmd == "lambda get-policy":
    named("--function-name")
    if not state.get("permission"): gone("An error occurred (ResourceNotFoundException) when calling the GetPolicy operation: The resource you requested does not exist.")
    print(json.dumps({"Version": "2012-10-17", "Id": "default", "Statement": [state["permission"]]}))
elif cmd == "events put-targets": print("0")
elif cmd == "lambda invoke":
    named("--function-name")
    if "--cli-read-timeout" not in a or int(arg("--cli-read-timeout")) <= 600: violation()   # the run can take minutes
    out = [x for x in a if x.endswith("out.json")][0]
    if env("FAKE_NO_INVOKE_PERMISSION_CHECK") == "" and not state.get("permission"): violation()   # the schedule's right is settled first
    answer = json.loads(env("FAKE_ANSWER") or '{"result": "issued", "serial": "abc123", "not_after": "2027-02-16T00:00:00Z"}')
    open(out, "w").write(json.dumps(answer))
    mode = state["function"]["env"]["CERT_MODE"]
    rec = state.get("record") or {}
    if not env("FAKE_RECORD_STALE"):
        rec[mode] = {"result": answer.get("result"), "serial": "abc123", "not_after": "2027-02-16T00:00:00Z", "failures": 0,
                     "next_renewal": "2027-01-17T00:00:00Z"}
    state["record"] = rec
    if answer.get("result") == "issued" and not env("FAKE_NO_PAIR"):
        state["params"] = sorted(set(state["params"]) | {("/testrobin/staging/" if mode == "staging" else "/testrobin/") + n for n in ("ORIGIN_TLS_PAIR", "ACME_ACCOUNT_KEY")})
    save()
    print(env("FAKE_INVOKE_ERROR") or "None")
elif cmd == "ssm get-parameter":
    if arg("--name") not in state["params"]: gone("An error occurred (ParameterNotFound) when calling the GetParameter operation")
    print("SecureString" if "Type" in arg("--query") else arg("--name"))
elif cmd == "events describe-rule":
    named("--name")
    if not state.get("rule"): gone("An error occurred (ResourceNotFoundException) when calling the DescribeRule operation")
    print("ENABLED\t" + state["rule"])
elif cmd == "events remove-targets": named("--rule")
elif cmd == "events delete-rule": named("--name"); state.pop("rule", None); save()
elif cmd == "lambda delete-function": named("--function-name"); state.pop("function", None); save()
else: violation()
'''

_FAKE_PIP = r'''#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
if a == ["--version"]:
    print("pip " + os.environ.get("FAKE_PIP_VERSION", "26.2.2") + " from /somewhere/pip (python 3.13)"); sys.exit(0)
open(os.path.join(os.environ["FAKE_DIR"], "pip.txt"), "w").write(" ".join(a))
if os.environ.get("FAKE_PIP_FAILS"):
    sys.stderr.write("ERROR: Hashes are required in --require-hashes mode\n"); sys.exit(1)
target = a[a.index("--target") + 1]
if not os.environ.get("FAKE_PIP_NO_ACME"):
    os.makedirs(os.path.join(target, "acme")); open(os.path.join(target, "acme", "__init__.py"), "w").write("# acme\n")
os.makedirs(os.path.join(target, "cryptography")); open(os.path.join(target, "cryptography", "x.so"), "wb").write(b"\0" * 10)
if os.environ.get("FAKE_PIP_HUGE"):
    with open(os.path.join(target, "huge.bin"), "wb") as f:
        f.truncate(251 * 1024 * 1024)
'''

WRITES = {"lambda remove-permission", "iam create-role", "iam put-role-policy", "iam delete-role", "iam delete-role-policy", "logs create-log-group",
          "logs put-retention-policy", "lambda create-function", "lambda update-function-code", "lambda update-function-configuration",
          "lambda add-permission", "lambda invoke", "lambda delete-function", "events put-rule", "events put-targets",
          "events remove-targets", "events delete-rule"}


@pytest.fixture
def aws(tmp_path):
    (tmp_path / "bin").mkdir()
    for name, text in (("aws", _FAKE_AWS), ("fakepip", _FAKE_PIP)):
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)

    class Aws:
        def run(self, *args, **more):
            env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path),
                   "CERT_PIP": str(tmp_path / "bin" / "fakepip"), "CERT_TRIES": "3", "CERT_PAUSE": "0", **more}
            r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=180)
            assert not (tmp_path / "violation").exists(), (tmp_path / "violation").read_text()
            return r

        def calls(self):
            p = tmp_path / "calls.jsonl"
            return [" ".join(json.loads(line)[:2]) for line in p.read_text().splitlines()] if p.exists() else []

        def writes(self):
            return [c for c in self.calls() if c in WRITES]

        @property
        def state(self):
            p = tmp_path / "state.json"
            return json.loads(p.read_text()) if p.exists() else {}

        def forget(self):
            (tmp_path / "calls.jsonl").unlink(missing_ok=True)
        path = tmp_path
    return Aws()


def test_staging_from_nothing_makes_the_role_the_function_and_the_schedule_and_checks_one_run(aws):
    r = aws.run("staging")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DONE (staging)" in r.stdout and "the run answered: issued" in r.stdout and "serial: abc123" in r.stdout
    fn = aws.state["function"]
    assert fn["env"] == {"CERT_MODE": "staging", "LIFECYCLE_TABLE": "testrobin-lifecycle", "HOSTED_ZONE_ID": ZONE}
    assert (fn["runtime"], fn["handler"], fn["timeout"], fn["memory"]) == ("python3.13", "cert.handler", "600", "256")
    assert int(fn["timeout"]) < 15 * 60 and fn["role"] == f"arn:aws:iam::{ACCOUNT}:role/testrobin-cert"   # below the lease
    assert aws.state["rule"] == "rate(12 hours)"
    names = zipfile.ZipFile(aws.path / "function.zip").namelist()
    assert "cert.py" in names and "acme/__init__.py" in names
    assert zipfile.ZipFile(aws.path / "function.zip").read("cert.py") == (ROOT / "deploy/aws/cert/cert.py").read_bytes()
    pip = (aws.path / "pip.txt").read_text()
    for flag in ("--require-hashes", "--only-binary=:all:", "--platform manylinux2014_aarch64", "--implementation cp",
                 "--python-version 3.13", "-r " + str(ROOT / "deploy/aws/cert/requirements.txt")):
        assert flag in pip
    order = aws.calls()
    # the role is proved before the function exists, and the function before its schedule
    assert order.index("iam simulate-principal-policy") < order.index("lambda create-function") < order.index("events put-rule") < order.index("lambda invoke")
    trust = json.loads((aws.path / "trust.json").read_text())
    assert trust["Statement"][0]["Principal"] == {"Service": "lambda.amazonaws.com"}


def test_the_roles_policy_is_limited_to_the_challenge_record_its_parameters_and_its_item(aws):
    assert aws.run("staging").returncode == 0
    by = {s["Sid"]: s for s in json.loads((aws.path / "policy.json").read_text())["Statement"]}
    zone = f"arn:aws:route53:::hostedzone/{ZONE}"
    change = by["ChallengeRecordOnly"]
    assert change["Action"] == "route53:ChangeResourceRecordSets" and change["Resource"] == zone
    assert change["Condition"]["ForAllValues:StringEquals"] == {
        "route53:ChangeResourceRecordSetsNormalizedRecordNames": ["_acme-challenge.app.testrobin.ai"],
        "route53:ChangeResourceRecordSetsRecordTypes": ["TXT"], "route53:ChangeResourceRecordSetsActions": ["UPSERT", "DELETE"]}
    assert set(change["Condition"]["Null"].values()) == {"false"} and len(change["Condition"]["Null"]) == 3   # an empty request matches nothing
    assert by["ReadZoneRecords"]["Resource"] == zone and by["ReadChange"]["Action"] == "route53:GetChange"
    arns = [f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{p}" for p in PARAMS]
    assert by["OwnParameters"]["Resource"] == arns and by["OwnParameters"]["Action"] == ["ssm:GetParameter", "ssm:PutParameter"]
    assert by["OwnParametersKey"]["Condition"]["ForAnyValue:StringEquals"] == {"kms:EncryptionContext:PARAMETER_ARN": arns}
    assert by["OwnItem"]["Condition"]["ForAllValues:StringEquals"] == {"dynamodb:LeadingKeys": ["cert"]}
    assert all("*" not in json.dumps(s["Action"]) for s in by.values())
    asked = [json.loads(line) for line in (aws.path / "simulated.jsonl").read_text().splitlines()]
    actions = {a for a, _, _ in asked}
    assert {"route53:ChangeResourceRecordSets", "route53:DeleteHostedZone", "ssm:GetParameter", "ssm:PutParameter", "ssm:DeleteParameter",
            "kms:Decrypt", "kms:GenerateDataKey", "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Scan"} <= actions
    # the proof asks about another record, another type, another action, another zone, and a request that names nothing
    changes = [c for a, _, c in asked if a == "route53:ChangeResourceRecordSets"]
    assert {} in changes and any(c.get("route53:ChangeResourceRecordSetsActions") == ["CREATE"] for c in changes)
    assert any("app.testrobin.ai" in c.get("route53:ChangeResourceRecordSetsNormalizedRecordNames", []) for c in changes)
    assert any(r.endswith("/ZOTHERZONE000") for a, r, _ in asked)
    assert any(r.endswith("/testrobin/DATABASE_URL") for _, r, _ in asked)


def test_production_after_staging_updates_the_function_and_names_the_mode(aws):
    assert aws.run("staging").returncode == 0
    aws.forget()
    r = aws.run("production")
    assert r.returncode == 0 and "DONE (production)" in r.stdout and "read back: mode production" in r.stdout
    assert aws.state["function"]["env"]["CERT_MODE"] == "production" and aws.state["function"]["code"] == 2
    assert "lambda create-function" not in aws.calls() and "iam create-role" not in aws.calls()
    assert sorted(aws.state["params"]) == sorted(PARAMS) and set(aws.state["record"]) == {"staging", "production"}


@pytest.mark.parametrize("args", [[], ["prod"], ["staging", "production"], ["--mode"]])
def test_a_mode_is_always_named_and_nothing_is_picked(aws, args):
    r = aws.run(*args)
    assert r.returncode == 1 and "usage: setup-cert.sh staging|production|--status|--check-served|--remove" in r.stderr and aws.calls() == []


@pytest.mark.parametrize("more, words", [
    ({"FAKE_NO_TABLE": "1"}, "the lifecycle table testrobin-lifecycle is missing"),
    ({"FAKE_DENY": "dynamodb describe-table"}, "could not read whether it exists"),
    ({"FAKE_ZONE": "testrobin.aid.\t/hostedzone/ZOTHER\tFalse"}, "no hosted zone is named testrobin.ai"),
    ({"FAKE_ZONE": "testrobin.ai.\t/hostedzone/ZPRIVATE\tTrue"}, "is not a public one"),
    ({"FAKE_DENY": "route53 list-hosted-zones-by-name"}, "could not be read"),
    ({"FAKE_PIP_FAILS": "1"}, "the bundle could not be built"),
    ({"FAKE_PIP_VERSION": "21.2.4"}, "is version 21; 22 or newer is needed"),
    ({"FAKE_PIP_NO_ACME": "1"}, "the bundle holds no acme package"),
    ({"FAKE_PIP_HUGE": "1"}, "over Lambda's 262144000"),
])
def test_what_is_missing_or_cannot_be_built_stops_before_anything_in_aws_changes(aws, more, words):
    r = aws.run("staging", **more)
    assert r.returncode == 1 and words in r.stderr and aws.writes() == []


@pytest.mark.parametrize("more, words", [
    ({"FAKE_TAMPER": "1"}, "the role's policy is not the one just set"),
    ({"FAKE_TRUST_UNREADABLE": "1"}, "who may take the role could not be read"),
    ({"FAKE_INLINE": "testrobin-cert\tsomething-else"}, "carries another inline policy"),
    ({"FAKE_ATTACHED": "AdministratorAccess"}, "has attached policies"),
    ({"FAKE_SIM_ALLOW": "1"}, "IAM's simulator does not show the role limited"),
    ({"FAKE_SIM_FAIL": "1"}, "IAM's simulator does not show the role limited"),
])
def test_a_role_that_is_not_proved_limited_gets_no_function(aws, more, words):
    r = aws.run("production", **more)
    assert r.returncode == 1 and words in r.stderr
    assert not [c for c in aws.calls() if c.startswith("lambda ") or c.startswith("events ")] and "function" not in aws.state


@pytest.mark.parametrize("more, words, done", [
    ({"FAKE_ANSWER": '{"result": "nothing to do", "next_renewal": "2027-01-17T00:00:00Z"}'}, "", True),
    ({"FAKE_ANSWER": '{"result": "failed", "failures": 1, "email_igor": false}'}, "did not issue or confirm a certificate (failed)", False),
    ({"FAKE_ANSWER": '{"result": "unknown: the record could not be read (AccessDeniedException)"}'}, "did not issue or confirm", False),
    ({"FAKE_ANSWER": '{"result": "another run holds the lease"}'}, "did not issue or confirm", False),
    ({"FAKE_ANSWER": '{"result": "waiting after a failure, 40000 s more"}'}, "did not issue or confirm", False),
    ({"FAKE_INVOKE_ERROR": "Unhandled"}, "the function's run failed (Unhandled)", False),
    ({"FAKE_NO_PAIR": "1"}, "the mode's pair is not stored as a SecureString (missing)", False),
    ({"FAKE_ANSWER": '{"result": "issued", "serial": "abc123", "not_after": "2027-02-16T00:00:00Z", "record_written": false}'},
     "its record does not stand behind it (the run could not write its record)", False),
    ({"FAKE_RECORD_STALE": "1"}, "its record does not stand behind it (the record of mode production names no certificate)", False),
    ({"FAKE_ANSWER": '{"result": "issued", "serial": "def456", "not_after": "2027-02-16T00:00:00Z"}'},
     "is not that of the certificate this run issued", False),
    ({"FAKE_MODE_READ": "staging"}, "the function is not as set: mode staging", False),
])
def test_only_a_run_that_issued_or_needs_nothing_is_done(aws, more, words, done):
    if "nothing to do" in more.get("FAKE_ANSWER", ""):
        assert aws.run("production").returncode == 0           # a certificate is there already
    r = aws.run("production", **more)
    assert (r.returncode == 0 and "DONE (production)" in r.stdout) if done else (r.returncode == 1 and words in r.stderr and "DONE" not in r.stdout)
    if not done and "not as set" not in words:
        assert aws.state.get("rule") == "rate(12 hours)" and "function" in aws.state    # they stay; the record says why


def test_a_new_role_that_lambda_cannot_assume_yet_is_tried_again(aws):
    assert aws.run("staging", FAKE_ASSUME_FAILS="2").returncode == 0 and aws.state["tries"] == 3
    aws2 = aws.run("--remove")
    assert aws2.returncode == 0


def test_status_only_reads_and_never_calls_an_unreadable_thing_missing(aws):
    r = aws.run("--status")
    assert r.returncode == 0 and aws.writes() == []
    for line in ("role:       missing", "function:   missing", "schedule:   missing", "parameter /testrobin/ORIGIN_TLS_PAIR: missing", "(no run recorded yet)"):
        assert line in r.stdout
    assert aws.run("staging").returncode == 0
    aws.forget()
    r = aws.run("--status")
    assert aws.writes() == [] and "function:   Active staging" in r.stdout and "schedule:   ENABLED rate(12 hours)" in r.stdout
    assert "parameter /testrobin/staging/ORIGIN_TLS_PAIR: present" in r.stdout and "parameter /testrobin/ORIGIN_TLS_PAIR: missing" in r.stdout
    assert "staging:" in r.stdout and "result: issued" in r.stdout and "serial: abc123" in r.stdout
    r = aws.run("--status", FAKE_DENY="lambda get-function-configuration,ssm get-parameter")
    assert "function:   unreadable (aws: [ERROR]: An error occurred (AccessDenied)" in r.stdout and "function:   missing" not in r.stdout
    assert "parameter /testrobin/staging/ORIGIN_TLS_PAIR: unreadable" in r.stdout


def test_remove_takes_the_schedule_the_function_and_the_role_and_keeps_the_parameters_and_the_item(aws):
    assert aws.run("staging").returncode == 0
    before = (aws.state["params"], aws.state["record"])
    r = aws.run("--remove")
    assert r.returncode == 0 and "kept: the parameters" in r.stdout
    left = aws.state
    assert "function" not in left and "rule" not in left and "role" not in left and (left["params"], left["record"]) == before
    assert aws.run("--remove").returncode == 0                  # again, with nothing there
    r = aws.run("--remove", FAKE_DENY="lambda get-function")
    assert r.returncode == 1 and "could not read whether it exists" in r.stderr


@pytest.mark.skipif(not os.environ.get("CERT_BUNDLE"), reason="CERT_BUNDLE=1 builds the real bundle from PyPI's pinned wheels (network needed)")
def test_the_real_bundle_builds_for_lambdas_platform_and_is_well_under_its_limits(aws, tmp_path):
    """The installer's own flags, for real: every pinned wheel exists for Linux on arm64 and Python 3.13."""
    import sys
    r = aws.run("staging", CERT_PIP=f"{sys.executable} -m pip")
    assert r.returncode == 0, r.stdout + r.stderr
    bundle = zipfile.ZipFile(aws.path / "function.zip")
    names = bundle.namelist()
    assert "cert.py" in names and "acme/__init__.py" in names and "cryptography/__init__.py" in names
    built = [n for n in names if n.endswith(".so")]
    assert built and all("aarch64-linux" in n or n.endswith("abi3.so") for n in built)       # none of this machine's own
    assert (aws.path / "function.zip").stat().st_size < 20 * 1024 * 1024 and sum(i.file_size for i in bundle.infolist()) < 80 * 1024 * 1024


# --- more cases ---------------------------------------------------------------------------
@pytest.mark.parametrize("caller", ["NoSuchEntity", "ParameterNotFound", "ResourceNotFoundException"])
@pytest.mark.parametrize("denied", ["iam get-role", "lambda get-function", "dynamodb describe-table"])
def test_a_denial_whose_caller_is_named_like_a_missing_thing_is_still_a_denial(aws, caller, denied):
    """The code is read from its place, for the operation asked; a word anywhere else in the message is not it."""
    r = aws.run("staging", FAKE_DENY=denied, FAKE_DENY_CALLER=caller)
    assert r.returncode == 1 and "could not read whether it exists" in r.stderr
    made = aws.writes()
    # nothing is made of the thing whose existence could not be read, and nothing after it
    assert not [c for c in made if c.startswith("lambda ") or c.startswith("events ")]
    assert made == [] or denied == "lambda get-function"     # the role comes before the function in the setup
    aws.forget()
    if denied != "dynamodb describe-table":
        r = aws.run("--remove", FAKE_DENY=denied, FAKE_DENY_CALLER=caller)
        assert r.returncode == 1 and not [c for c in aws.writes() if c in ("lambda delete-function", "iam delete-role")][-1:] or denied == "lambda get-function"
    if denied == "iam get-role":                              # --status reads the role with the same call
        r = aws.run("--status", FAKE_DENY=denied, FAKE_DENY_CALLER=caller)
        assert "role:       unreadable (aws: [ERROR]: An error occurred (AccessDenied)" in r.stdout and "role:       missing" not in r.stdout


def test_the_schedules_right_is_read_from_the_functions_policy_not_taken_from_a_conflict(aws):
    """A conflict can mean busy; then there is no statement, and the setup must not say done."""
    r = aws.run("staging", FAKE_PERMISSION_NEVER="1")
    assert r.returncode == 1 and "is not in the function's policy after 3 tries" in r.stderr and "lambda invoke" not in aws.calls()
    r = aws.run("staging", FAKE_PERMISSION_BUSY="1")         # busy once, then it takes
    assert r.returncode == 0 and "read from its policy" in r.stdout
    made = aws.state["permission"]
    assert made["Principal"] == {"Service": "events.amazonaws.com"} and made["Action"] == "lambda:InvokeFunction"
    assert made["Condition"] == {"ArnLike": {"AWS:SourceArn": f"arn:aws:events:us-east-2:{ACCOUNT}:rule/testrobin-cert"}}


def test_a_statement_of_that_name_for_another_rule_is_replaced_and_read_again(aws):
    assert aws.run("staging").returncode == 0
    state = aws.state
    state["permission"]["Condition"] = {"ArnLike": {"AWS:SourceArn": f"arn:aws:events:us-east-2:{ACCOUNT}:rule/another-rule"}}
    (aws.path / "state.json").write_text(json.dumps(state))
    aws.forget()
    r = aws.run("staging")
    assert r.returncode == 0 and "lambda remove-permission" in aws.calls()
    assert aws.state["permission"]["Condition"]["ArnLike"]["AWS:SourceArn"].endswith(":rule/testrobin-cert")
    r = aws.run("staging", FAKE_DENY="lambda get-policy")
    assert r.returncode == 1 and "the schedule's right to invoke it is unknown" in r.stderr


def test_an_existing_role_that_others_may_take_is_given_nothing(aws):
    """Who may take the role is checked before it gets the certificate's rights, for an existing role too."""
    assert aws.run("staging").returncode == 0
    state = aws.state
    state["trust"]["Statement"].append({"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::999999999999:root"}, "Action": "sts:AssumeRole"})
    (aws.path / "state.json").write_text(json.dumps(state))
    aws.forget()
    r = aws.run("production")
    assert r.returncode == 1 and "may be taken by someone other than Lambda alone; it was given nothing" in r.stderr
    assert aws.writes() == [] and aws.state["function"]["env"]["CERT_MODE"] == "staging"


def test_an_existing_function_of_another_architecture_is_refused_before_its_code_is_replaced(aws):
    assert aws.run("staging").returncode == 0
    state = aws.state
    state["function"]["arch"] = "x86_64"
    (aws.path / "state.json").write_text(json.dumps(state))
    r = aws.run("staging")
    assert r.returncode == 1 and "is x86_64, not arm64; nothing of it was changed" in r.stderr and aws.state["function"]["code"] == 1
