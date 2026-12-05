"""REQ-594 phase 2, step 3: deploy/aws/setup-wake.sh sets up the wake function in dry run (plan revision 3, section 6).

The script runs as itself against a stand-in aws that records every call, keeps what exists in a state file, evaluates
the role's policy in its simulator and builds the function's permissions as Lambda does. A stand-in setup-edge.sh
records that the route was taken out before anything of the function goes.
"""
import io
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-wake.sh"
ACCOUNT = "123456789012"
DIST = f"arn:aws:cloudfront::{ACCOUNT}:distribution/EXAMPLEDIST001"
FUNCTION = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:testrobin-wake"

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, shutil, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"
FUNCTION = f"arn:aws:lambda:us-east-2:{ACCT}:function:testrobin-wake"
def listify(v): return v if isinstance(v, list) else [v]
def condition(op, key, want, ctx):  # the IAM operators the role's policies use
    have = ctx.get(key)
    if op == "ForAllValues:StringEquals": return have is None or all(h in listify(want) for h in have)
    if op == "StringEquals": return have is not None and any(h in listify(want) for h in have)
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
def gone(what):
    # As the AWS CLI writes a failed call: a blank line, then the service's code and the operation that was asked. A bare
    # code is given that form here, for the call at hand; the scripts read the code from its place and for the operation.
    if " " not in what and ":" not in what:
        what = "aws: [ERROR]: An error occurred (%s) when calling the %s operation: refused" % (
            what, "".join(word.capitalize() for word in cmd.split()[1].split("-")))
    sys.stderr.write("\n" + what + "\n"); sys.exit(254)
def denied():
    # A refusal as AWS words one: the code is at its place, and the text after it names a caller and a resource that
    # hold every word for "not there". A script that looks for such a word anywhere takes this for absence.
    gone("aws: [ERROR]: An error occurred (AccessDeniedException) when calling the %s operation: User: "
         "arn:aws:iam::123456789012:user/NoSuchEntity is not authorized to perform it on resource "
         "ResourceNotFoundException-ParameterNotFound-WAFNonexistentItemException"
         % "".join(word.capitalize() for word in cmd.split()[1].split("-")))
def copy(flag, prefix, name): shutil.copy(arg(flag)[len(prefix):], os.path.join(D, name))
def nth(variable, default, counter):   # the answer of the nth call, from a comma-separated sequence (the last repeats)
    seq = os.environ.get(variable, default).split(","); i = state.get(counter, 0); state[counter] = i + 1; save()
    return seq[min(i, len(seq) - 1)]
def configured():                      # what the function's configuration now holds, as Lambda keeps it
    copy("--environment", "file://", "env.json")
    state["env"] = json.load(open(os.path.join(D, "env.json")))["Variables"]; state["timeout"] = int(arg("--timeout")); save()
EPOCH = "e" * 32
OWNER = {"owner": {"S": json.dumps({"epoch": EPOCH, "phase": "asleep", "wake": {"pending": 0, "served": 0}})}, "owner_version": {"N": "7"}}
JOURNAL = {"origin_journal": {"S": json.dumps({"active": {"epoch": EPOCH}})}, "origin_version": {"N": "3"}}
APP = {"active": dict(OWNER, **JOURNAL), "none": {}, "partial": dict(OWNER),   # the item app by activation (the store's reading)
       "foreign": dict(OWNER, origin_journal={"S": json.dumps({"active": {"epoch": "f" * 32}})}, origin_version={"N": "3"})}
if cmd in os.environ.get("FAKE_OTHER_OPERATION", "").split(","):   # "not found", said of another operation than the one asked
    gone("aws: [ERROR]: An error occurred (ResourceNotFoundException) when calling the AssumeRole operation: not this call's answer")
if cmd in os.environ.get("FAKE_READ_FAIL", "").split(","):   # a read denied or unreachable, never "not found"
    denied()
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "cloudfront list-distributions": print("None" if os.environ.get("FAKE_NO_DIST") else os.environ["FAKE_DIST"])
elif cmd == "dynamodb describe-table":
    if os.environ.get("FAKE_NO_TABLE"): gone("ResourceNotFoundException")
elif cmd == "dynamodb get-item":       # the item app: active (default), none, partial, foreign, absent (no output) or garbled
    kind = nth("FAKE_APP", "active", "app_reads")
    if kind == "garbled": print("{not json")
    elif kind != "absent": print(json.dumps({"Item": dict({"pk": {"S": "app"}}, **APP[kind])}))
elif cmd == "iam get-role":
    if not state.get("role"): gone("NoSuchEntity")
    if arg("--output") == "json" and arg("--query") is None:     # the whole role, as the inventory reads it
        trust = json.loads(os.environ["FAKE_TRUST"]) if os.environ.get("FAKE_TRUST") else json.load(open(os.path.join(D, "trust.json")))
        role = {"RoleName": "testrobin-wake", "Arn": f"arn:aws:iam::{ACCT}:role/testrobin-wake", "AssumeRolePolicyDocument": trust}
        if os.environ.get("FAKE_BOUNDARY"):
            role["PermissionsBoundary"] = {"PermissionsBoundaryType": "Policy", "PermissionsBoundaryArn": "arn:aws:iam::aws:policy/PowerUserAccess"}
        print(json.dumps({"Role": role}))
    else: print(f"arn:aws:iam::{ACCT}:role/testrobin-wake")
elif cmd == "iam list-role-policies":    # this command's one policy once it was put, and any other inline policy given
    if os.environ.get("FAKE_LISTING") == "garbled": print("{not json"); sys.exit(0)
    named = ["testrobin-wake"] if os.path.exists(os.path.join(D, "stored.json")) else []
    named += [n for n in os.environ.get("FAKE_EXTRA_INLINE", "").split(",") if n]
    print(json.dumps({"PolicyNames": named, "IsTruncated": os.environ.get("FAKE_LISTING") == "truncated"}))
elif cmd == "iam list-attached-role-policies":   # FAKE_ATTACHED: what each read shows, in turn (the last repeats)
    shown = nth("FAKE_ATTACHED", "", "attached_reads")
    attached = [{"PolicyName": n, "PolicyArn": "arn:aws:iam::aws:policy/" + n} for n in shown.split("+") if n]
    print(json.dumps({"AttachedPolicies": attached, "IsTruncated": False}))
elif cmd == "iam create-role": copy("--assume-role-policy-document", "file://", "trust.json"); state["role"] = True; save()
elif cmd == "iam put-role-policy":
    copy("--policy-document", "file://", "policy.json")
    doc = json.load(open(os.path.join(D, "policy.json")))
    if os.environ.get("FAKE_TAMPER"):
        for s in doc["Statement"]: s.pop("Condition", None)
    json.dump(doc, open(os.path.join(D, "stored.json"), "w"))
elif cmd == "iam get-role-policy": print(open(os.path.join(D, "stored.json")).read())
elif cmd == "iam simulate-principal-policy":
    if os.environ.get("FAKE_SIM_FAIL"): gone("Throttling")
    if os.environ.get("FAKE_SIM_ALLOW"): print("allowed"); sys.exit(0)
    ctx = {e["ContextKeyName"]: e["ContextKeyValues"] for e in json.loads(arg("--context-entries") or "[]")}
    doc = json.load(open(os.path.join(D, "stored.json")))
    decision = "allowed" if any(grants(s, arg("--action-names"), arg("--resource-arns"), ctx) for s in doc["Statement"]) else "implicitDeny"
    with open(os.path.join(D, "simulated.jsonl"), "a") as f:
        f.write(json.dumps([arg("--action-names"), arg("--resource-arns"), ctx, decision]) + "\n")
    print(decision)
elif cmd in ("iam delete-role", "iam delete-role-policy"): state.pop("role", None); save()
elif cmd in ("logs create-log-group", "logs put-retention-policy", "lambda wait"): pass
elif cmd == "lambda get-function":
    if not state.get("function"): gone("ResourceNotFoundException")
    if arg("--query") == "Code.Location": print("file://" + os.path.join(D, "function.zip"))
elif cmd == "lambda create-function":
    state["tries"] = state.get("tries", 0) + 1; save()
    if state["tries"] <= int(os.environ.get("FAKE_ASSUME_FAILS", "0")):
        gone("InvalidParameterValueException: The role defined for the function cannot be assumed by Lambda.")
    copy("--zip-file", "fileb://", "function.zip"); configured()
    state["function"] = True; save()
elif cmd == "lambda update-function-code": copy("--zip-file", "fileb://", "function.zip")
elif cmd == "lambda update-function-configuration":
    fail = os.environ.get("FAKE_CONFIG_FAIL")    # refused: not applied; lost: applied, and its answer lost
    if os.environ.get("FAKE_GRANT_AT_SWITCH"):   # somebody grants more while the switch is made
        state.setdefault("statements", {})["late"] = {"Sid": "late", "Effect": "Allow", "Principal": "*", "Action": "lambda:InvokeFunctionUrl",
                                                      "Resource": FUNCTION}; save()
    if fail != "refused": configured()
    if fail: gone("ServiceException")
elif cmd == "lambda get-function-configuration":
    if not state.get("function"): gone("ResourceNotFoundException")
    env, q = state.get("env", {}), arg("--query")
    if q == "FunctionArn": print(FUNCTION)
    elif q == "Environment.Variables.WAKE_MODE": print(env.get("WAKE_MODE", "None"))
    elif q == "[State,Environment.Variables.WAKE_MODE]": print("Active\t" + env.get("WAKE_MODE", "None"))
    elif q.startswith("[LastUpdateStatus,"):
        if os.environ.get("FAKE_READBACK_FAIL"): denied()
        print("\t".join([os.environ.get("FAKE_CONFIG_STATUS", "Successful"), env.get("WAKE_MODE", "None"),
                         os.environ.get("FAKE_READBACK_OWNER") or env.get("OWNER_FUNCTION", "None"), env.get("LIFECYCLE_TABLE", "None"),
                         os.environ.get("FAKE_READBACK_TIMEOUT") or str(state.get("timeout"))]))
    else: gone("unexpected query: " + str(q))
elif cmd == "lambda get-account-settings": print("10\t10")
elif cmd == "lambda put-function-concurrency":
    if os.environ.get("FAKE_NO_CONCURRENCY"): gone("InvalidParameterValueException: unreserved below 100")
    state["cap"] = arg("--reserved-concurrent-executions"); save()
elif cmd == "lambda get-function-concurrency":   # the owner's (a sequence of answers), or this function's as it was put
    if arg("--function-name") == "testrobin-owner": got = nth("FAKE_OWNER_RESERVED", "1", "owner_reads")
    else: got = os.environ.get("FAKE_CAP_READ") or state.get("cap") or "none"
    if got == "unreadable": denied()
    print("None" if got == "none" else got)
elif cmd == "lambda get-function-url-config":
    if os.environ.get("FAKE_URL_FAIL"): denied()
    if not state.get("url"): gone("ResourceNotFoundException")
    q = arg("--query")
    print(state["url"] if q == "AuthType" else f"https://abc123.lambda-url.us-east-2.on.aws/\t{state['url']}")
elif cmd in ("lambda create-function-url-config", "lambda update-function-url-config"):
    if not (cmd.endswith("update-function-url-config") and os.environ.get("FAKE_URL_STUCK")):   # STUCK: no effect
        state["url"] = arg("--auth-type"); save()
elif cmd == "lambda get-policy":
    if not state.get("statements"): gone("ResourceNotFoundException")
    print(json.dumps({"Version": "2012-10-17", "Statement": list(state["statements"].values())}))
elif cmd == "lambda add-permission":
    sid = arg("--statement-id"); statements = state.setdefault("statements", {})
    if sid in statements: gone("ResourceConflictException")
    c = {"ArnLike": {"AWS:SourceArn": arg("--source-arn")}}
    if "--function-url-auth-type" in a: c["StringEquals"] = {"lambda:FunctionUrlAuthType": arg("--function-url-auth-type")}
    if "--invoked-via-function-url" in a: c["Bool"] = {"lambda:InvokedViaFunctionUrl": "true"}
    if os.environ.get("FAKE_PERMISSION_DRIFT"): c = {"ArnLike": c["ArnLike"]}   # stored without what narrows it
    statements[sid] = {"Sid": sid, "Effect": "Allow", "Principal": {"Service": arg("--principal")},
                       "Action": arg("--action"), "Resource": FUNCTION, "Condition": c}; save()
elif cmd == "lambda remove-permission":
    if arg("--statement-id") not in state.get("statements", {}): gone("ResourceNotFoundException")
    del state["statements"][arg("--statement-id")]; save()
elif cmd == "lambda invoke":
    open(a[a.index("--cli-binary-format") + 2], "w").write(json.dumps(
        {"statusCode": int(os.environ.get("FAKE_INVOKE_STATUS", "200")),
         "body": json.dumps({"state": "awake", "since": None, "expected_seconds": None})}))
    if os.environ.get("FAKE_INVOKE_FAIL"):
        sys.stderr.write("An error occurred (TooManyRequestsException) when calling the Invoke operation\n"); sys.exit(254)
    import base64   # --log-type Tail: the log's tail, with Lambda's REPORT line, only when it is asked for
    if arg("--log-type") != "Tail": print(os.environ.get("FAKE_INVOKE_ERROR", "None") + "\tNone"); sys.exit(0)
    tail = "START RequestId: r1\nREPORT RequestId: r1\tDuration: 3.10 ms\tBilled Duration: 4 ms\tMemory Size: 128 MB\tInit Duration: 1412.00 ms\t\n"
    print(os.environ.get("FAKE_INVOKE_ERROR", "None") + "\t" + base64.b64encode(tail.encode()).decode())
elif cmd == "lambda delete-function-url-config": state.pop("url", None); save()
elif cmd == "lambda delete-function": state.pop("function", None); save()
else: gone("unexpected aws call: " + cmd)
'''

_FAKE_EDGE = '''#!/usr/bin/env bash
python3 -c 'import json, os, sys; open(os.path.join(os.environ["FAKE_DIR"], "calls.jsonl"), "a").write(json.dumps(["edge"] + sys.argv[1:]) + "\\n")' "$@"
exit "${FAKE_EDGE_STATUS:-0}"
'''


@pytest.fixture
def fake(tmp_path):
    folder = tmp_path / "aws"
    (folder / "bin").mkdir(parents=True)
    for name, text in (("aws", _FAKE_AWS), ("edge.sh", _FAKE_EDGE)):
        (folder / "bin" / name).write_text(text)
        (folder / "bin" / name).chmod(0o755)
    return folder


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", WAKE_PAUSE="0",
             FAKE_DIST=DIST, WAKE_EDGE_SCRIPT=str(fake / "bin" / "edge.sh"))
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake):
    path = fake / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def names(entries):
    return [" ".join(c[:2]) for c in entries]


def call(fake, name, nth=0):
    return [c for c in calls(fake) if " ".join(c[:2]) == name][nth]


def state(fake):
    return json.loads((fake / "state.json").read_text())


def flag(entry, name):
    return entry[entry.index(name) + 1]


def test_the_first_setup_makes_everything_and_checks_one_run(fake):
    r = run(fake)
    assert r.returncode == 0, r.stderr
    create = call(fake, "lambda create-function")
    for name, value in (("--runtime", "python3.13"), ("--architectures", "arm64"), ("--handler", "wake.handler"),
                        ("--timeout", "15"), ("--memory-size", "128")):
        assert flag(create, name) == value
    with zipfile.ZipFile(fake / "function.zip") as z:
        assert sorted(z.namelist()) == ["index.html", "wake.py"]
        assert z.read("wake.py") == (ROOT / "deploy" / "aws" / "wake" / "wake.py").read_bytes()
        assert z.read("index.html") == (ROOT / "deploy" / "aws" / "waking-page" / "index.html").read_bytes()
    assert json.loads((fake / "env.json").read_text()) == {
        "Variables": {"WAKE_MODE": "dry-run", "LIFECYCLE_TABLE": "testrobin-lifecycle"}}
    assert flag(call(fake, "lambda create-function-url-config"), "--auth-type") == "AWS_IAM"
    assert "GET /_wake/status: awake" in r.stdout and "make setup-edge" in r.stdout
    assert "first run, from Lambda REPORT line: REPORT RequestId: r1" in r.stdout and "Init Duration: 1412.00 ms" in r.stdout


def test_the_role_may_only_read_its_own_item(fake):
    assert run(fake).returncode == 0
    trust = json.loads((fake / "trust.json").read_text())
    assert [s["Principal"] for s in trust["Statement"]] == [{"Service": "lambda.amazonaws.com"}]
    statements = {s["Sid"]: s for s in json.loads((fake / "policy.json").read_text())["Statement"]}
    assert sorted(statements) == ["OwnLog", "ReadOwnItem"]
    assert statements["ReadOwnItem"]["Action"] == "dynamodb:GetItem"
    assert statements["ReadOwnItem"]["Resource"] == f"arn:aws:dynamodb:us-east-2:{ACCOUNT}:table/testrobin-lifecycle"
    assert statements["ReadOwnItem"]["Condition"]["ForAllValues:StringEquals"] == {"dynamodb:LeadingKeys": ["app"]}
    assert statements["OwnLog"]["Resource"] == f"arn:aws:logs:us-east-2:{ACCOUNT}:log-group:/aws/lambda/testrobin-wake:*"


def test_the_simulator_proves_the_read_only_boundary(fake):
    r = run(fake)
    assert r.returncode == 0 and "proved with IAM's simulator" in r.stdout
    asked = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    decided = {(action, resource.rsplit(":", 1)[-1], json.dumps(ctx, sort_keys=True)): d for action, resource, ctx, d in asked}
    assert decided[("dynamodb:GetItem", "table/testrobin-lifecycle", '{"dynamodb:LeadingKeys": ["app"]}')] == "allowed"
    assert [d for k, d in decided.items() if k[0] != "dynamodb:GetItem" or "other" in k[2]] == ["implicitDeny"] * 8
    actions = {k[0] for k in decided}
    assert {"dynamodb:UpdateItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "lambda:InvokeFunction",
            "ecs:UpdateService", "ssm:GetParameter"} <= actions


@pytest.mark.parametrize("broken, said", [("FAKE_TAMPER", "not the one just set"),
                                          ("FAKE_SIM_ALLOW", "IAM's simulator does not show"),
                                          ("FAKE_SIM_FAIL", "IAM's simulator does not show")])
def test_a_role_that_is_not_proven_read_only_stops_before_the_function(fake, broken, said):
    r = run(fake, WAKE_TRIES="2", **{broken: "1"})
    assert r.returncode != 0 and said in r.stderr
    assert "lambda create-function" not in names(calls(fake))


def test_the_distributions_two_permissions_with_their_conditions_and_no_other(fake):
    assert run(fake).returncode == 0
    statements = state(fake)["statements"]
    assert sorted(statements) == ["cloudfront-invoke", "cloudfront-url"]
    for sid, action, extra in (("cloudfront-url", "lambda:InvokeFunctionUrl",
                                {"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}),
                               ("cloudfront-invoke", "lambda:InvokeFunction",
                                {"Bool": {"lambda:InvokedViaFunctionUrl": "true"}})):
        s = statements[sid]
        assert s["Action"] == action and s["Principal"] == {"Service": "cloudfront.amazonaws.com"}
        assert s["Resource"] == FUNCTION and s["Condition"] == {"ArnLike": {"AWS:SourceArn": DIST}, **extra}


def test_a_permission_set_otherwise_is_replaced_and_a_foreign_one_stops_the_setup(fake):
    assert run(fake).returncode == 0
    s = state(fake)
    s["statements"]["cloudfront-url"]["Condition"].pop("StringEquals")        # set earlier without its condition
    (fake / "state.json").write_text(json.dumps(s))
    assert run(fake).returncode == 0
    assert "lambda remove-permission" in names(calls(fake))
    assert "StringEquals" in state(fake)["statements"]["cloudfront-url"]["Condition"]
    s = state(fake)
    s["statements"]["public"] = {"Sid": "public", "Effect": "Allow", "Principal": "*", "Action": "lambda:InvokeFunctionUrl",
                                 "Resource": FUNCTION}
    (fake / "state.json").write_text(json.dumps(s))
    r = run(fake)
    assert r.returncode != 0 and "statements this setup did not make: public" in r.stderr


STATEMENT_CHANGES = {   # each part statement_ok compares
    "the distribution": lambda s: s["Condition"]["ArnLike"].update({"AWS:SourceArn": DIST[:-4] + "OLD1"}),
    "the principal": lambda s: s.update(Principal={"Service": "lambda.amazonaws.com"}),
    "the action": lambda s: s.update(Action="lambda:GetFunction"),
    "the function": lambda s: s.update(Resource=FUNCTION + "-other"),
    "the effect": lambda s: s.update(Effect="Deny"),
}


@pytest.mark.parametrize("sid, part", [("cloudfront-url", "the distribution"), ("cloudfront-invoke", "the principal"),
                                       ("cloudfront-url", "the action"), ("cloudfront-invoke", "the function"),
                                       ("cloudfront-url", "the effect")])
def test_a_permission_that_differs_in_any_part_is_replaced(fake, sid, part):
    """A distribution made again with a new ARN, or a statement changed by hand, never reads as present: clause 6's
    "only TestRobin's own distribution" rests on comparing every part. The statement is replaced and reads back as the
    setup makes it."""
    assert run(fake).returncode == 0
    s = state(fake)
    good = json.loads(json.dumps(s["statements"][sid]))
    STATEMENT_CHANGES[part](s["statements"][sid])
    (fake / "state.json").write_text(json.dumps(s))
    before = len(calls(fake))
    r = run(fake)
    assert r.returncode == 0, r.stderr
    removed = [flag(c, "--statement-id") for c in calls(fake)[before:] if " ".join(c[:2]) == "lambda remove-permission"]
    assert removed == [sid] and f"{sid}: granted" in r.stdout
    assert state(fake)["statements"][sid] == good


def test_a_permission_that_does_not_read_back_as_set_stops_the_setup(fake):
    r = run(fake, FAKE_PERMISSION_DRIFT="1")
    assert r.returncode != 0 and "the permission cloudfront-url does not read back as set" in r.stderr


def test_a_url_that_stays_unsigned_after_its_correction_stops_the_setup(fake):
    (fake / "state.json").write_text(json.dumps({"url": "NONE"}))
    r = run(fake, FAKE_URL_STUCK="1")
    assert r.returncode != 0 and "the function's URL is not AuthType AWS_IAM (NONE)" in r.stderr
    assert "lambda add-permission" not in names(calls(fake))


def test_a_first_run_that_does_not_answer_200_stops_the_setup(fake):
    r = run(fake, FAKE_INVOKE_STATUS="500")
    assert r.returncode != 0 and "did not answer 200 with a state" in r.stderr


def test_a_url_that_is_not_aws_iam_is_corrected_and_an_unreadable_one_stops(fake):
    (fake / "state.json").write_text(json.dumps({"url": "NONE"}))
    assert run(fake).returncode == 0
    assert flag(call(fake, "lambda update-function-url-config"), "--auth-type") == "AWS_IAM"
    assert state(fake)["url"] == "AWS_IAM"
    r = run(fake, FAKE_URL_FAIL="1")
    assert r.returncode != 0 and "could not read the function's URL" in r.stderr


def test_the_accounts_concurrency_is_read_and_a_refused_cap_is_a_warning(fake):
    r = run(fake)
    assert r.returncode == 0 and "the account's concurrent executions: 10, unreserved 10" in r.stdout
    assert flag(call(fake, "lambda put-function-concurrency"), "--reserved-concurrent-executions") == "5"
    r = run(fake, FAKE_NO_CONCURRENCY="1")
    assert r.returncode == 0 and "WARNING: the wake function's runs could not be capped at 5" in r.stderr


@pytest.mark.parametrize("missing, said", [("FAKE_NO_DIST", "make setup-edge first"),
                                           ("FAKE_NO_TABLE", "make setup-lifecycle first")])
def test_without_the_distribution_or_the_table_nothing_is_made(fake, missing, said):
    r = run(fake, **{missing: "1"})
    assert r.returncode != 0 and said in r.stderr
    assert not {"iam create-role", "lambda create-function"} & set(names(calls(fake)))


def test_a_second_run_updates_and_creates_nothing(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    assert run(fake).returncode == 0
    again = set(names(calls(fake)[before:]))
    assert {"lambda update-function-code", "lambda update-function-configuration"} <= again
    assert not {"iam create-role", "lambda create-function", "lambda create-function-url-config",
                "lambda add-permission"} & again


def test_a_failed_first_run_stops_the_setup(fake):
    r = run(fake, FAKE_INVOKE_ERROR="Unhandled")
    assert r.returncode != 0 and "first run failed (Unhandled)" in r.stderr


def test_status_only_reads_and_compares_the_bundled_page(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--status")
    assert r.returncode == 0, r.stderr
    page_sha = r.stdout.split("committed ")[1].split()[0]
    assert f"bundled {page_sha}," in r.stdout and "differs" not in r.stdout
    assert "permissions: cloudfront-invoke cloudfront-url" in r.stdout and "concurrency: the account's 10" in r.stdout
    assert all(n.split()[1].startswith(("get-", "list-")) for n in names(calls(fake)[before:]))
    stale = io.BytesIO()                                       # the function still carries an older page
    with zipfile.ZipFile(stale, "w") as z:
        z.writestr("wake.py", "")
        z.writestr("index.html", "<p>an older page</p>")
    (fake / "function.zip").write_bytes(stale.getvalue())
    assert "the bundled page differs: run make setup-wake again" in run(fake, "--status").stdout


def test_remove_takes_the_route_out_first_then_the_url_the_function_and_the_role(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--remove")
    assert r.returncode == 0, r.stderr
    gone = [n for n in names(calls(fake)[before:]) if n.startswith(("edge", "lambda delete")) or n == "iam delete-role"]
    assert gone[0] == "edge --without-wake"
    assert gone.index("lambda delete-function-url-config") < gone.index("lambda delete-function") \
        < gone.index("iam delete-role")
    assert "kept: the log /aws/lambda/testrobin-wake" in r.stdout


def test_remove_deletes_nothing_when_the_route_cannot_be_taken_out(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--remove", FAKE_EDGE_STATUS="1")
    assert r.returncode != 0 and "nothing of the function was removed" in r.stderr
    assert not any(n.startswith(("lambda delete", "iam delete")) for n in names(calls(fake)[before:]))


READS = {"lambda get-function-url-config": "url", "lambda get-function": "function", "iam get-role": "role"}


ORDER = ["lambda get-function-url-config", "lambda get-function", "iam get-role"]   # the URL, the function, its role


@pytest.mark.parametrize("failing", [[ORDER[0]], [ORDER[1]], [ORDER[2]], ORDER])
def test_a_failed_read_during_removal_is_never_taken_for_absence(fake, failing):
    """Only the service's explicit not-found means absent. The first part whose read fails
    stops the removal: the parts before it are removed, it and the parts after it are kept, since an unread function may
    still need its role, and the removal ends incomplete and non-zero."""
    assert run(fake).returncode == 0
    r = run(fake, "--remove", FAKE_READ_FAIL=",".join(failing))
    assert r.returncode != 0 and "removal incomplete: could not tell whether" in r.stderr
    first = min(ORDER.index(f) for f in failing)
    left = state(fake)
    for i, read in enumerate(ORDER):
        assert bool(left.get(READS[read])) == (i >= first), (read, failing)
    assert r.stderr.count("could not tell whether") == 2   # the read that failed, and the summary


@pytest.mark.parametrize("read, said", [("lambda get-function", "function:    unreadable"),
                                        ("lambda get-function-url-config", "url:         unreadable"),
                                        ("lambda get-policy", "permissions: unreadable"),
                                        ("lambda get-account-settings", "concurrency: unreadable")])
def test_status_says_unreadable_not_missing_when_a_read_fails(fake, read, said):
    """Every read --status makes tells a failed read from an explicit not-found."""
    assert run(fake).returncode == 0
    r = run(fake, "--status", FAKE_READ_FAIL=read)
    assert r.returncode == 0 and said in r.stdout
    assert "missing" not in r.stdout and "permissions: none" not in r.stdout


@pytest.mark.parametrize("read, said, absent", [
    ("iam get-role", "could not read the role", {"iam create-role", "lambda create-function"}),
    ("dynamodb describe-table", "could not read the lifecycle table", {"iam create-role", "lambda create-function"}),
    ("lambda get-function", "could not read the function", {"lambda create-function", "lambda update-function-code"}),
])   # the function's read comes after the role is made
def test_a_failed_read_in_the_setup_stops_it_without_creating_anything(fake, read, said, absent):
    r = run(fake, FAKE_READ_FAIL=read)
    assert r.returncode != 0 and said in r.stderr and "missing" not in r.stderr
    assert not absent & set(names(calls(fake)))


def test_an_unknown_argument_stops_before_any_aws_call(fake):
    r = run(fake, "--wake")
    assert r.returncode == 1 and "unknown argument" in r.stderr and calls(fake) == []


def test_a_first_run_that_cannot_be_invoked_stops_with_the_scripts_own_message(fake):
    """The invocation's status is kept, never lost in a here-string."""
    r = run(fake, FAKE_INVOKE_FAIL="1")
    assert r.returncode != 0 and "the function's first run could not be invoked" in r.stderr, r.stderr
    assert "No such file or directory" not in r.stderr


def test_not_found_said_of_another_operation_is_not_this_reads_answer(fake):
    """REQ-594: the code counts for the operation that was asked (the rule of setup-cert.sh)."""
    r = run(fake, FAKE_OTHER_OPERATION="iam get-role")
    assert r.returncode != 0 and "could not read the role" in r.stderr and "iam create-role" not in names(calls(fake))
    assert run(fake).returncode == 0
    r = run(fake, "--status", FAKE_OTHER_OPERATION="lambda get-function-url-config,lambda get-policy")
    assert "url:         unreadable" in r.stdout and "permissions: unreadable" in r.stdout and "missing" not in r.stdout


# --- make setup-wake ARGS=--live (REQ-594 step 6 part 4 (c): the wake commands' contract v .4, sections 2 and 3.6) -----

LIVE_ENV = {"Variables": {"WAKE_MODE": "live", "LIFECYCLE_TABLE": "testrobin-lifecycle", "OWNER_FUNCTION": "testrobin-owner"}}
PURE = ("owner_store.py", "owner.py", "origin_mover.py")
TABLE_ARN = f"arn:aws:dynamodb:us-east-2:{ACCOUNT}:table/testrobin-lifecycle"
CHANGES = {"iam create-role", "iam put-role-policy", "lambda create-function", "lambda update-function-code",
           "lambda update-function-configuration", "lambda put-function-concurrency", "lambda add-permission",
           "lambda remove-permission", "lambda create-function-url-config", "lambda update-function-url-config",
           "lambda delete-function", "logs create-log-group", "logs put-retention-policy", "lambda invoke"}


def live(fake, *, first=True, **env):
    """The dry run's setup first (the live mode never makes the function), then --live: (result, its own calls)."""
    if first:
        assert run(fake).returncode == 0
    (fake / "simulated.jsonl").unlink(missing_ok=True)
    before = len(calls(fake))
    return run(fake, "--live", **env), calls(fake)[before:]


def mode(fake):
    return json.loads((fake / "env.json").read_text())["Variables"]["WAKE_MODE"]


def where(made, name, nth=0):
    return [i for i, c in enumerate(made) if " ".join(c[:2]) == name][nth]


def test_live_switches_only_after_the_owner_and_both_reservations_read_back(fake):
    r, made = live(fake)
    assert r.returncode == 0, r.stderr
    assert json.loads((fake / "env.json").read_text()) == LIVE_ENV
    assert flag(made[where(made, "lambda update-function-configuration")], "--timeout") == "30"
    reads = [i for i, c in enumerate(made) if " ".join(c[:2]) == "dynamodb get-item"]
    assert len(reads) == 2 and all("--consistent-read" in made[i] and json.loads(flag(made[i], "--key")) == {"pk": {"S": "app"}}
                                   for i in reads)
    owners = [i for i, c in enumerate(made) if " ".join(c[:2]) == "lambda get-function-concurrency"
              and flag(c, "--function-name") == "testrobin-owner"]
    caps = [i for i, c in enumerate(made) if " ".join(c[:2]) == "lambda get-function-concurrency"
            and flag(c, "--function-name") == "testrobin-wake"]
    policy, code, config = (where(made, n) for n in ("iam put-role-policy", "lambda update-function-code",
                                                     "lambda update-function-configuration"))
    assert reads[0] < owners[0] < policy               # the owner and its reservation before any change
    assert policy < where(made, "lambda put-function-concurrency") < caps[0] < owners[1] < code   # both read back first
    assert code < reads[1] < config                     # the owner once more, right before the switch
    assert len(owners) == 2 and len(caps) == 1 and "lambda create-function" not in names(made)
    assert ("the configuration reads: update Successful, WAKE_MODE live, OWNER_FUNCTION testrobin-owner, "
            "table testrobin-lifecycle, timeout 30 s") in r.stdout
    assert "switched: live" in r.stdout and "GET /_wake/status: awake" in r.stdout and "Live: a page's counted POST" in r.stdout
    assert "function:    Active\tlive" in run(fake, "--status").stdout


def test_live_bundles_the_owners_pure_modules_beside_wake_py(fake):
    assert live(fake)[0].returncode == 0
    with zipfile.ZipFile(fake / "function.zip") as z:
        assert sorted(z.namelist()) == sorted(["index.html", "wake.py", *PURE])
        assert z.read("wake.py") == (ROOT / "deploy" / "aws" / "wake" / "wake.py").read_bytes()
        for name in PURE:
            assert z.read(name) == (ROOT / "deploy" / "aws" / "lifecycle" / name).read_bytes()


def test_the_live_role_whole(fake):
    """3.6: read app and intent#live; on intent#live only pk and wake_pending, ReturnValues NONE; invoke the owner only."""
    assert live(fake)[0].returncode == 0
    statements = {s["Sid"]: s for s in json.loads((fake / "policy.json").read_text())["Statement"]}
    assert statements == {
        "ReadOwnItems": {"Sid": "ReadOwnItems", "Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": TABLE_ARN,
                         "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["app", "intent#live"]},
                                       "Null": {"dynamodb:LeadingKeys": "false"}}},
        "AskForAWake": {"Sid": "AskForAWake", "Effect": "Allow", "Action": "dynamodb:UpdateItem", "Resource": TABLE_ARN,
                        "Condition": {"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["intent#live"],
                                                                    "dynamodb:Attributes": ["pk", "wake_pending"]},
                                      "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"},
                                      "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}}},
        "NudgeTheOwner": {"Sid": "NudgeTheOwner", "Effect": "Allow", "Action": "lambda:InvokeFunction",
                          "Resource": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:testrobin-owner"},
        "OwnLog": {"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                   "Resource": f"arn:aws:logs:us-east-2:{ACCOUNT}:log-group:/aws/lambda/testrobin-wake:*"}}


def test_the_live_role_is_simulated_both_ways_with_the_complete_requests(fake):
    r, _ = live(fake)
    assert r.returncode == 0 and "invokes only the owner: proved with IAM's simulator" in r.stdout
    asked = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    decided = {(action, resource.rsplit(":", 1)[-1], json.dumps(ctx, sort_keys=True)): d for action, resource, ctx, d in asked}
    keys, attrs = "dynamodb:LeadingKeys", "dynamodb:Attributes"

    def request(action, resource, key=None, names=None, returns=None):
        ctx = dict({keys: [key]} if key else {}, **({attrs: names} if names else {}),
                   **({"dynamodb:ReturnValues": [returns]} if returns else {}))
        return (action, resource, json.dumps(ctx, sort_keys=True))
    table = "table/testrobin-lifecycle"
    allowed = {request("dynamodb:GetItem", table, "app"), request("dynamodb:GetItem", table, "intent#live"),
               request("dynamodb:UpdateItem", table, "intent#live", ["wake_pending"], "NONE"),
               request("dynamodb:UpdateItem", table, "intent#live", ["pk", "wake_pending"], "NONE"),
               request("lambda:InvokeFunction", "testrobin-owner")}
    assert {k for k, d in decided.items() if d == "allowed"} == allowed and len(decided) == len(asked) == 24
    for denied in (request("dynamodb:UpdateItem", table, "intent#live", ["seq"], "NONE"),
                   request("dynamodb:UpdateItem", table, "intent#live", ["op"], "NONE"),
                   request("dynamodb:UpdateItem", table, "intent#live", ["wake_pending", "seq"], "NONE"),
                   request("dynamodb:UpdateItem", table, "intent#live", ["wake_pending"], "ALL_NEW"),
                   request("dynamodb:UpdateItem", table, "intent#live", None, "NONE"),
                   request("dynamodb:UpdateItem", table, "app", ["wake_pending"], "NONE"),
                   request("dynamodb:UpdateItem", table, "receipt#x", ["wake_pending"], "NONE"),
                   request("dynamodb:PutItem", table, "intent#live"), request("dynamodb:DeleteItem", table, "intent#live"),
                   request("dynamodb:PutItem", table, "app"), request("dynamodb:DeleteItem", table, "app"),
                   request("dynamodb:PutItem", table, "receipt#x"), request("dynamodb:GetItem", table, "receipt#x"),
                   request("dynamodb:GetItem", table, "intent#dry-run"), request("dynamodb:GetItem", table, "other"),
                   request("lambda:InvokeFunction", "testrobin-lifecycle"), request("lambda:InvokeFunction", "testrobin-wake")):
        assert decided[denied] == "implicitDeny", denied


@pytest.mark.parametrize("broken", ["FAKE_SIM_ALLOW", "FAKE_SIM_FAIL"])
def test_a_live_role_not_proven_stops_before_the_function_changes(fake, broken):
    r, made = live(fake, WAKE_TRIES="2", **{broken: "1"})
    assert r.returncode != 0 and "IAM's simulator does not show the role limited to the live mode's requests" in r.stderr
    assert not {"lambda put-function-concurrency", "lambda update-function-code", "lambda update-function-configuration"} \
        & set(names(made))
    assert mode(fake) == "dry-run"


@pytest.mark.parametrize("app, said", [("none", "no owner is active"), ("absent", "no owner is active"),
                                       ("partial", "does not read as one activation or none"),
                                       ("foreign", "does not read as one activation or none"),
                                       ("garbled", "the answer for the item app is not JSON")])
def test_live_without_one_active_owner_is_refused_before_any_change(fake, app, said):
    r, made = live(fake, FAKE_APP=app)
    assert r.returncode != 0 and said in r.stderr and "nothing was changed" in r.stderr
    assert not CHANGES & set(names(made)) and mode(fake) == "dry-run"


def test_live_with_the_item_unreadable_is_refused_before_any_change(fake):
    r, made = live(fake, FAKE_READ_FAIL="dynamodb get-item")
    assert r.returncode != 0 and "the item app could not be read" in r.stderr and "never taken for one" in r.stderr
    assert not CHANGES & set(names(made)) and mode(fake) == "dry-run"


@pytest.mark.parametrize("reserved, said", [("none", "reads none, not 1"), ("2", "reads 2, not 1"),
                                            ("unreadable", "could not read the reserved concurrency of testrobin-owner")])
def test_live_without_the_owners_reservation_of_one_is_refused_before_any_change(fake, reserved, said):
    r, made = live(fake, FAKE_OWNER_RESERVED=reserved)
    assert r.returncode != 0 and said in r.stderr and "nothing was changed" in r.stderr
    assert not CHANGES & set(names(made)) and mode(fake) == "dry-run"


def test_live_never_makes_the_function(fake):
    r, made = live(fake, first=False)
    assert r.returncode != 0 and "make setup-wake first" in r.stderr
    assert not CHANGES & set(names(made)) and "dynamodb get-item" not in names(made)


def test_a_setup_without_live_never_takes_a_live_function_back(fake):
    assert live(fake)[0].returncode == 0
    before = len(calls(fake))
    r = run(fake)
    assert r.returncode != 0 and "never takes it back to the dry run" in r.stderr and "nothing was changed" in r.stderr
    assert not CHANGES & set(names(calls(fake)[before:])) and mode(fake) == "live"


@pytest.mark.parametrize("args", [(), ("--live",)])
def test_a_mode_that_cannot_be_read_or_is_not_known_stops_both_setups(fake, args):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, *args, FAKE_READ_FAIL="lambda get-function-configuration")
    assert r.returncode != 0 and "could not read the function's mode" in r.stderr
    s = state(fake)
    s["env"].pop("WAKE_MODE")                           # a function whose mode is no mode this setup knows
    (fake / "state.json").write_text(json.dumps(s))
    r = run(fake, *args)
    assert r.returncode != 0 and "the function's mode reads None; nothing was changed" in r.stderr
    assert not CHANGES & set(names(calls(fake)[before:]))


@pytest.mark.parametrize("env, said", [({"FAKE_NO_CONCURRENCY": "1"}, "this function's cap of 5 could not be set"),
                                       ({"FAKE_CAP_READ": "3"}, "this function's cap reads 3, not 5"),
                                       ({"FAKE_CAP_READ": "unreadable"}, "could not read this function's cap back"),
                                       ({"FAKE_OWNER_RESERVED": "1,2"}, "the owner's reserved concurrency reads 2, not 1")])
def test_reservations_that_do_not_read_back_leave_the_code_and_the_configuration(fake, env, said):
    r, made = live(fake, **env)
    assert r.returncode != 0 and said in r.stderr and "the function's code and configuration were not changed" in r.stderr
    assert not {"lambda update-function-code", "lambda update-function-configuration"} & set(names(made))
    assert mode(fake) == "dry-run"


def test_an_owner_gone_before_the_switch_leaves_the_configuration(fake):
    r, made = live(fake, FAKE_APP="active,none")
    assert r.returncode != 0 and "no owner reads as active now; the code is updated, the configuration is as it was" in r.stderr
    assert "lambda update-function-code" in names(made) and "lambda update-function-configuration" not in names(made)
    assert mode(fake) == "dry-run"


@pytest.mark.parametrize("env, ends, said", [
    ({"FAKE_CONFIG_FAIL": "lost"}, 0, "update Successful, WAKE_MODE live"),          # applied, its answer lost
    ({"FAKE_CONFIG_FAIL": "refused"}, 1, "update Successful, WAKE_MODE dry-run"),    # not applied
    ({"FAKE_CONFIG_STATUS": "Failed"}, 1, "update Failed, WAKE_MODE live"),
    ({"FAKE_READBACK_FAIL": "1"}, 1, None),
    ({"FAKE_READBACK_OWNER": "another-owner"}, 1, "update Successful, WAKE_MODE live, OWNER_FUNCTION another-owner"),   # #627's fault 51
    ({"FAKE_READBACK_TIMEOUT": "15"}, 1, "update Successful, WAKE_MODE live")])     # the dry run's 15 s, not live's 30 (#627's fault 50)
def test_the_configurations_change_is_read_back_and_said_whatever_its_answer(fake, env, ends, said):
    """Section 2: an unknown answer after the configuration's change is no proof that it stayed unchanged."""
    r, made = live(fake, **env)
    assert r.returncode == ends, r.stderr
    if "FAKE_CONFIG_FAIL" in env:
        assert "the change of the configuration was not confirmed" in r.stderr and "it is read back" in r.stderr
    if said:
        assert f"the configuration reads: {said}" in r.stdout
    if ends:
        assert "switched: live" not in r.stdout and "lambda invoke" not in names(made)
        assert ("its effect is not known" if said is None else "not the live mode this setup sets") in r.stderr


def test_live_again_on_a_live_function_proves_it_all_again_and_makes_nothing(fake):
    assert live(fake)[0].returncode == 0
    r, made = live(fake, first=False)
    assert r.returncode == 0, r.stderr
    assert "live" in r.stdout.split("### the function's mode now ###")[1].splitlines()[1]
    assert not {"iam create-role", "lambda create-function", "lambda create-function-url-config"} & set(names(made))
    assert json.loads((fake / "env.json").read_text()) == LIVE_ENV


def test_the_live_timeout_covers_the_wake_functions_live_allowances(monkeypatch):
    from backend.tests.test_req594_wake import load
    wake = load(monkeypatch, LIVE_ENV["Variables"])
    timeout = int(re.search(r"^LIVE_TIMEOUT=(\d+)", SCRIPT.read_text(), re.M).group(1))
    assert timeout >= wake.LIVE_BUDGET_SECONDS + wake.MARGIN_SECONDS


# --- The whole role and the access before any live change -------------------------------

LIVE_ONLY = {"lambda put-function-concurrency", "lambda update-function-code", "lambda update-function-configuration",
             "iam put-role-policy"}


def unchanged(made):
    return not (CHANGES | LIVE_ONLY) & set(names(made))


@pytest.mark.parametrize("env, said", [
    ({"FAKE_EXTRA_INLINE": "extra"}, 'its PolicyNames are ["testrobin-wake", "extra"]'),        # an extra grant
    ({"FAKE_ATTACHED": "PowerUserAccess"}, "its AttachedPolicies are"),
    ({"FAKE_BOUNDARY": "1"}, "it has a permissions boundary"),
    ({"FAKE_TRUST": json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"},
                                                                         "Action": "sts:AssumeRole"}]})}, "its trust is not Lambda alone"),
    ({"FAKE_LISTING": "truncated"}, "did not read as one whole list"),
    ({"FAKE_LISTING": "garbled"}, "did not read as one"),
    ({"FAKE_READ_FAIL": "iam list-role-policies"}, "AccessDeniedException"),
])
def test_a_role_that_is_not_exactly_this_commands_is_refused_before_it_gets_live_rights(fake, env, said):
    r, made = live(fake, **env)
    assert r.returncode != 0 and "is not exactly this command's role" in r.stderr and said in r.stderr and "nothing was changed" in r.stderr
    assert unchanged(made) and mode(fake) == "dry-run"
    stored = json.loads((fake / "stored.json").read_text())
    assert sorted(s["Sid"] for s in stored["Statement"]) == ["OwnLog", "ReadOwnItem"]                # the dry run's policy, as it was


def test_a_role_that_is_not_whole_after_its_policy_was_put_stops_before_the_code(fake):
    r, made = live(fake, FAKE_ATTACHED=",AdministratorAccess")
    assert r.returncode != 0 and "after its policy was put" in r.stderr and "the function's code and configuration were not changed" in r.stderr
    assert "iam put-role-policy" in names(made) and not {"lambda update-function-code", "lambda update-function-configuration"} & set(names(made))
    assert mode(fake) == "dry-run"


def edit(fake, change):
    s = state(fake)
    change(s)
    (fake / "state.json").write_text(json.dumps(s))


PUBLIC = {"Sid": "public", "Effect": "Allow", "Principal": "*", "Action": "lambda:InvokeFunctionUrl",
          "Resource": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:testrobin-wake", "Condition": {"StringEquals": {"lambda:FunctionUrlAuthType": "NONE"}}}


@pytest.mark.parametrize("change, said", [
    (lambda s: s.update(url="NONE") or s["statements"].update(public=PUBLIC), "is AuthType NONE, not AWS_IAM"),   # a further case
    (lambda s: s.pop("url"), "the function's URL could not be read, or there is none"),
    (lambda s: s["statements"].update(public=PUBLIC), "it holds: cloudfront-invoke cloudfront-url public"),
    (lambda s: s["statements"]["cloudfront-invoke"]["Condition"].pop("Bool"), "it holds: cloudfront-invoke cloudfront-url"),
    (lambda s: s.pop("statements"), "the function's policy could not be read, or there is none"),
])
def test_access_that_is_not_the_distributions_alone_is_refused_before_any_live_change(fake, change, said):
    assert run(fake).returncode == 0
    edit(fake, change)
    before, kept = len(calls(fake)), state(fake).get("statements")
    r = run(fake, "--live")
    made = calls(fake)[before:]
    assert r.returncode != 0 and said in r.stderr and "nothing was changed" in r.stderr and "make setup-wake" in r.stderr
    assert unchanged(made) and mode(fake) == "dry-run" and state(fake).get("statements") == kept   # nothing repaired, nothing removed


@pytest.mark.parametrize("env", [{"FAKE_URL_FAIL": "1"}, {"FAKE_READ_FAIL": "lambda get-policy"}])
def test_access_that_cannot_be_read_is_refused_before_any_live_change(fake, env):
    r, made = live(fake, **env)
    assert r.returncode != 0 and "could not be read" in r.stderr and "nothing was changed" in r.stderr
    assert unchanged(made) and mode(fake) == "dry-run"


def test_on_a_live_function_a_failed_access_check_keeps_the_live_setting_and_never_advises_the_dry_run(fake):
    assert live(fake)[0].returncode == 0
    edit(fake, lambda s: s["statements"].update(public=PUBLIC))
    before = len(calls(fake))
    r = run(fake, "--live")
    assert r.returncode != 0 and "on a live function" in r.stderr and "the live setting was retained" in r.stderr
    assert "the dry run's setup" not in r.stderr and unchanged(calls(fake)[before:]) and mode(fake) == "live"


def test_after_the_switch_the_access_is_read_again_and_never_repaired(fake):
    r, made = live(fake)
    assert r.returncode == 0, r.stderr
    assert not {"lambda update-function-url-config", "lambda create-function-url-config", "lambda add-permission",
                "lambda remove-permission"} & set(names(made))
    assert r.stdout.count("the URL is AuthType AWS_IAM, and the policy is exactly the distribution's two permissions") == 2
    assert where(made, "lambda get-policy") < where(made, "iam put-role-policy") < where(made, "lambda update-function-configuration") \
        < where(made, "lambda get-policy", -1)




def test_access_changed_while_the_switch_was_made_is_said_and_the_live_setting_retained(fake):
    r, made = live(fake, FAKE_GRANT_AT_SWITCH="1")
    assert r.returncode != 0 and "after the switch the function's access is not this setup's" in r.stderr and "it holds: cloudfront-invoke cloudfront-url late" in r.stderr
    assert "the live setting was retained" in r.stderr and mode(fake) == "live" and "lambda invoke" not in names(made)
    assert "late" in state(fake)["statements"] and not {"lambda add-permission", "lambda remove-permission"} & set(names(made))


def test_live_with_the_role_gone_is_refused_before_any_change(fake):
    assert run(fake).returncode == 0
    edit(fake, lambda s: s.pop("role"))
    before = len(calls(fake))
    r = run(fake, "--live")
    assert r.returncode != 0 and "the role testrobin-wake is gone" in r.stderr and "nothing was changed" in r.stderr
    assert unchanged(calls(fake)[before:]) and mode(fake) == "dry-run"
