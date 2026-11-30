"""REQ-594 phase 2, step 3b: deploy/aws/setup-lifecycle.sh sets up the reconciler in dry run.

The script runs as itself against a stand-in aws that records every call and keeps what exists in a state
file, so a first run, a repeat, --status and --remove can be told apart.
"""
import importlib.util
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-lifecycle.sh"
_SPEC = importlib.util.spec_from_file_location("reconciler", ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py")
rec = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rec)
_EDGE = importlib.util.spec_from_file_location("setup_edge", ROOT / "deploy" / "aws" / "setup-edge.py")
edge = importlib.util.module_from_spec(_EDGE)
_EDGE.loader.exec_module(edge)
PROTECTION = edge.protection()    # what `make setup-edge` gives the web ACL: the preflight must accept exactly this
ACCOUNT = "123456789012"
ITEM = {"pk": {"S": "app"}, "dry_run": rec.typed({"at": 1731250000.0, "would": "nothing", "why": "in use",
                                                    "email_igor": False, "awake": {"proven": False}})}

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, shutil, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"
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
if cmd in os.environ.get("FAKE_DENY", "").split(","):   # a read refused: never taken for absence
    sys.stderr.write("\nAn error occurred (AccessDeniedException) when calling the operation\n"); sys.exit(254)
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
if cmd in os.environ.get("FAKE_OTHER_OPERATION", "").split(","):   # "not found", said of another operation than the one asked
    gone("aws: [ERROR]: An error occurred (ResourceNotFoundException) when calling the AssumeRole operation: not this call's answer")
if cmd in os.environ.get("FAKE_READ_FAIL", "").split(","): denied()   # a read refused, never "not found"
REDACTING = "authorization\tcookie\treferer" + ("" if os.environ.get("FAKE_UNREDACTED") else "\tx-testrobin-control")
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "wafv2 list-web-acls": print(f"arn:aws:wafv2:us-east-1:{ACCT}:global/webacl/testrobin-app-edge/abc\tabc")
elif cmd == "wafv2 get-logging-configuration":
    if os.environ.get("FAKE_NO_WAF_LOG"): gone("WAFNonexistentItemException")
    print(REDACTING)
elif cmd == "wafv2 get-web-acl":                 # the whole data protection, as the AWS CLI prints it
    assert arg("--query") == "WebACL.DataProtectionConfig" and arg("--output") == "json"
    if os.environ.get("FAKE_ACL_FAIL"): denied()
    print(os.environ["FAKE_PROTECTION"])
elif cmd == "ssm get-parameter":
    if not state.get("credential"): gone("ParameterNotFound")
    print("{}")
elif cmd == "ssm put-parameter":
    assert "--overwrite" not in a and arg("--type") == "SecureString" and arg("--value").startswith("file://")
    state["credential"] = open(arg("--value")[len("file://"):]).read(); save()
elif cmd == "dynamodb describe-table":
    if not state.get("table"): gone("ResourceNotFoundException")
    print("ACTIVE")
elif cmd == "dynamodb create-table": state["table"] = True; save()
elif cmd == "dynamodb describe-time-to-live":   # FAKE_TTL: the answer before this setup turns it on
    if os.environ.get("FAKE_TTL_FAIL"): denied()
    print(state.get("ttl") or os.environ.get("FAKE_TTL", "DISABLED\tNone"))
elif cmd == "dynamodb update-time-to-live":
    assert arg("--time-to-live-specification") == "Enabled=true,AttributeName=expires", a
    if not os.environ.get("FAKE_TTL_STUCK"): state["ttl"] = "ENABLING\texpires"; save()
elif cmd == "dynamodb get-item":   # the AWS CLI prints nothing at all for a missing item
    if state.get("item"): print(json.dumps({"Item": state["item"]}))
elif cmd == "iam get-role":
    if not state.get("role"): gone("NoSuchEntity")
    print(f"arn:aws:iam::{ACCT}:role/testrobin-lifecycle")
elif cmd == "iam create-role": copy("--assume-role-policy-document", "file://", "trust.json"); state["role"] = True; save()
elif cmd == "iam put-role-policy":
    copy("--policy-document", "file://", "policy.json")
    doc = json.load(open(os.path.join(D, "policy.json")))
    if os.environ.get("FAKE_TAMPER"):      # IAM holds something else than what was sent
        for s in doc["Statement"]: s.pop("Condition", None)
    json.dump(doc, open(os.path.join(D, "stored.json"), "w"))
elif cmd == "iam get-role-policy": print(open(os.path.join(D, "stored.json")).read())
elif cmd == "iam simulate-principal-policy":
    if os.environ.get("FAKE_SIM_FAIL"): gone("Throttling")
    if os.environ.get("FAKE_SIM_ALLOW"): print("allowed"); sys.exit(0)
    ctx = {e["ContextKeyName"]: e["ContextKeyValues"] for e in json.loads(arg("--context-entries") or "[]")}
    doc = json.load(open(os.path.join(D, "stored.json")))
    with open(os.path.join(D, "simulated.jsonl"), "a") as f:
        f.write(json.dumps([arg("--action-names"), arg("--resource-arns"), ctx]) + "\n")
    print("allowed" if any(grants(s, arg("--action-names"), arg("--resource-arns"), ctx) for s in doc["Statement"])
          else "implicitDeny")
elif cmd == "route53 list-hosted-zones":
    print(os.environ.get("FAKE_ZONES") or json.dumps({"HostedZones": [
        {"Id": "/hostedzone/Z0ORIGIN0ZONE", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}},
        {"Id": "/hostedzone/Z0OTHER", "Name": "example.org.", "Config": {"PrivateZone": False}}]}))
elif cmd == "iam delete-role": state.pop("role", None); save()
elif cmd == "logs create-log-group":
    if state.get("log"): gone("ResourceAlreadyExistsException")
    state["log"] = True; save()
elif cmd == "lambda get-function":
    if not state.get("function"): gone("ResourceNotFoundException")
elif cmd == "lambda create-function":
    state["tries"] = state.get("tries", 0) + 1; save()
    if state["tries"] <= int(os.environ.get("FAKE_ASSUME_FAILS", "0")):
        gone("InvalidParameterValueException: The role defined for the function cannot be assumed by Lambda.")
    copy("--zip-file", "fileb://", "function.zip"); copy("--environment", "file://", "env.json")
    state["function"] = True; save()
elif cmd == "lambda put-function-concurrency":
    if os.environ.get("FAKE_NO_CONCURRENCY"): sys.exit(254)
elif cmd == "lambda get-function-configuration":
    if not state.get("function"): gone("ResourceNotFoundException")
    print(f"arn:aws:lambda:us-east-2:{ACCT}:function:testrobin-lifecycle" if "FunctionArn" in arg("--query") else "Active")
elif cmd == "events put-rule": state["rule"] = True; save(); print(f"arn:aws:events:us-east-2:{ACCT}:rule/testrobin-lifecycle")
elif cmd == "lambda add-permission":
    if state.get("permission"): gone("ResourceConflictException: The statement id provided already exists.")
    state["permission"] = True; save()
elif cmd == "events put-targets": print("0")
elif cmd == "lambda invoke":
    open(a[a.index("--cli-binary-format") + 2], "w").write('{"would": "nothing"}')
    state["item"] = json.loads(os.environ["FAKE_ITEM"]); save()
    print(os.environ.get("FAKE_INVOKE_ERROR", "None"))
elif cmd == "events describe-rule":
    if not state.get("rule"): gone("ResourceNotFoundException")
    print("ENABLED")
elif cmd == "events delete-rule": state.pop("rule", None); save()
elif cmd == "lambda delete-function": state.pop("function", None); save()
elif cmd in ("dynamodb wait", "logs put-retention-policy", "lambda wait", "lambda update-function-code",
             "lambda update-function-configuration", "events remove-targets", "iam delete-role-policy"): pass
else: gone("unexpected aws call: " + cmd)
'''

READS = {"sts get-caller-identity", "dynamodb describe-table", "lambda get-function-configuration",
         "events describe-rule", "ssm get-parameter", "dynamodb get-item", "dynamodb describe-time-to-live"}


def make_fake(folder):
    (folder / "bin").mkdir(parents=True)
    aws = folder / "bin" / "aws"
    aws.write_text(_FAKE_AWS)
    aws.chmod(0o755)
    return folder


@pytest.fixture
def fake(tmp_path):
    return make_fake(tmp_path / "aws")


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", LIFECYCLE_PAUSE="0",
             FAKE_ITEM=json.dumps(ITEM), FAKE_PROTECTION=json.dumps(PROTECTION))
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake):
    path = fake / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def names(entries):
    return [" ".join(c[:2]) for c in entries]


def call(fake, name):
    return next(c for c in calls(fake) if " ".join(c[:2]) == name)


def test_the_first_setup_makes_everything_and_checks_one_run(fake):
    r = run(fake)
    assert r.returncode == 0, r.stderr
    made = names(calls(fake))
    for step in ("ssm put-parameter", "dynamodb create-table", "iam create-role", "iam put-role-policy",
                 "lambda create-function", "lambda put-function-concurrency", "events put-rule",
                 "lambda add-permission", "events put-targets", "lambda invoke", "dynamodb get-item"):
        assert step in made, step
    create = call(fake, "lambda create-function")
    for flag, value in (("--runtime", "python3.13"), ("--architectures", "arm64"), ("--handler", "reconciler.handler"),
                        ("--timeout", "30"), ("--memory-size", "128")):
        assert create[create.index(flag) + 1] == value
    rule = call(fake, "events put-rule")
    assert rule[rule.index("--schedule-expression") + 1] == "rate(1 minute)"
    with zipfile.ZipFile(fake / "function.zip") as z:
        assert z.namelist() == ["reconciler.py"]
        assert z.read("reconciler.py") == (ROOT / "deploy" / "aws" / "lifecycle" / "reconciler.py").read_bytes()
    assert "would: nothing" in r.stdout and "Dry run" in r.stdout


def test_the_credential_is_made_once_through_a_file_and_never_shown(fake):
    first = run(fake)
    credential = json.loads((fake / "state.json").read_text())["credential"]
    assert re.fullmatch(r"[0-9a-f]{64}", credential)     # no newline either
    second = run(fake)
    assert second.returncode == 0, second.stderr
    assert names(calls(fake)).count("ssm put-parameter") == 1       # never replaced: the app holds it
    seen = (fake / "calls.jsonl").read_text() + first.stdout + first.stderr + second.stdout + second.stderr
    assert credential not in seen and credential[:16] not in seen


def test_the_role_may_read_and_write_only_its_own_item(fake):
    assert run(fake).returncode == 0
    trust = json.loads((fake / "trust.json").read_text())
    assert [s["Principal"] for s in trust["Statement"]] == [{"Service": "lambda.amazonaws.com"}]
    statements = {s["Sid"]: s for s in json.loads((fake / "policy.json").read_text())["Statement"]}
    actions = sorted(a for s in statements.values() for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"]))
    assert actions == sorted(["dynamodb:GetItem", "dynamodb:UpdateItem", "ecs:DescribeServices", "ecs:ListTasks",
                              "ecs:DescribeTasks", "ecs:GetTaskProtection", "ssm:GetParameter", "kms:Decrypt",
                              "logs:CreateLogStream", "logs:PutLogEvents", "route53:ListResourceRecordSets"])
    assert statements["ReadOriginName"] == {"Sid": "ReadOriginName", "Effect": "Allow", "Action": "route53:ListResourceRecordSets",
                                            "Resource": "arn:aws:route53:::hostedzone/Z0ORIGIN0ZONE"}   # one zone, read only
    assert all(s["Effect"] == "Allow" for s in statements.values())
    table = f"arn:aws:dynamodb:us-east-2:{ACCOUNT}:table/testrobin-lifecycle"
    assert statements["ReadOwnItem"]["Resource"] == statements["WriteOwnRecord"]["Resource"] == table
    assert statements["ReadOwnItem"]["Condition"]["ForAllValues:StringEquals"] == {
        "dynamodb:LeadingKeys": ["app", "intent#dry-run"]}   # the operators' dry-run item, never the live one
    assert statements["WriteOwnRecord"]["Condition"]["ForAllValues:StringEquals"] == {
        "dynamodb:LeadingKeys": ["app"], "dynamodb:Attributes": ["pk", "dry_run", "dry_run_version"]}
    assert statements["ReadService"]["Resource"] == f"arn:aws:ecs:us-east-2:{ACCOUNT}:service/testrobin/testrobin"
    assert statements["ListTasks"]["Condition"] == {"ArnEquals": {"ecs:cluster": f"arn:aws:ecs:us-east-2:{ACCOUNT}:cluster/testrobin"}}
    assert statements["ReadTasks"]["Resource"] == f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/*"
    param = f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/testrobin/CONTROL_SECRET"
    assert statements["Credential"]["Resource"] == param
    assert statements["DecryptCredential"]["Condition"] == {"StringEquals": {
        "kms:ViaService": "ssm.us-east-2.amazonaws.com", "kms:EncryptionContext:PARAMETER_ARN": param}}
    assert statements["OwnLog"]["Resource"] == f"arn:aws:logs:us-east-2:{ACCOUNT}:log-group:/aws/lambda/testrobin-lifecycle:*"


def test_the_simulator_proves_the_item_record_and_credential_boundary(fake):
    r = run(fake)
    assert r.returncode == 0 and "proved with IAM's simulator" in r.stdout
    asked = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    actions = {(action, json.dumps(ctx, sort_keys=True)) for action, _, ctx in asked}
    assert ("dynamodb:UpdateItem", json.dumps({"dynamodb:Attributes": ["state"], "dynamodb:LeadingKeys": ["app"]},
                                              sort_keys=True)) in actions
    assert ("dynamodb:GetItem", json.dumps({"dynamodb:LeadingKeys": ["other"]}, sort_keys=True)) in actions
    assert {"dynamodb:PutItem", "ecs:UpdateService", "kms:Decrypt", "ssm:GetParameter"} <= {a for a, _ in actions}
    # the operators' items (operator plan, section 10): the dry-run one is read, the live one never, and neither written
    for action, ctx in (("dynamodb:GetItem", {"dynamodb:LeadingKeys": ["intent#dry-run"]}),
                        ("dynamodb:GetItem", {"dynamodb:LeadingKeys": ["intent#live"]}),
                        ("dynamodb:UpdateItem", {"dynamodb:Attributes": ["op"], "dynamodb:LeadingKeys": ["intent#dry-run"]})):
        assert (action, json.dumps(ctx, sort_keys=True)) in actions, (action, ctx)
    # the record's version beside it: the conditional write needs both
    assert ("dynamodb:UpdateItem", json.dumps({"dynamodb:Attributes": ["dry_run", "dry_run_version"],
                                               "dynamodb:LeadingKeys": ["app"]}, sort_keys=True)) in actions


def test_the_tables_time_to_live_is_turned_on_once_on_expires(fake):
    """A receipt's end deletes it only with the table's time
    to live on, so the setup turns it on, reads it back, and a second run leaves it as it is."""
    r = run(fake)
    assert r.returncode == 0 and "turned on (ENABLING)" in r.stdout, r.stderr
    made = names(calls(fake))
    assert made.count("dynamodb update-time-to-live") == 1
    assert made.index("dynamodb update-time-to-live") < made.index("iam put-role-policy")
    before = len(calls(fake))
    r = run(fake)
    assert r.returncode == 0 and "on (ENABLING)" in r.stdout
    assert "dynamodb update-time-to-live" not in names(calls(fake)[before:])


@pytest.mark.parametrize("env, said", [
    (dict(FAKE_TTL="ENABLED\tvalid_until"), "is on valid_until, not expires; the time to live was not changed"),
    (dict(FAKE_TTL="DISABLING\texpires"), "time to live is DISABLING: run this again once it has settled"),
    (dict(FAKE_TTL_FAIL="1"), "could not read the table's time to live"),
    (dict(FAKE_TTL_STUCK="1"), "did not turn on (DISABLED)"),
])
def test_a_time_to_live_set_elsewhere_settling_or_unread_stops_before_the_role(fake, env, said):
    r = run(fake, **env)
    assert r.returncode != 0 and said in r.stderr, r.stderr
    made = names(calls(fake))
    assert "iam create-role" not in made and "lambda create-function" not in made
    if "FAKE_TTL" in env:
        assert "dynamodb update-time-to-live" not in made


def test_a_policy_that_reads_back_different_stops_before_the_function(fake):
    r = run(fake, FAKE_TAMPER="1")
    assert r.returncode != 0 and "not the one just set" in r.stderr
    assert "lambda create-function" not in names(calls(fake))


@pytest.mark.parametrize("broken", ["FAKE_SIM_ALLOW", "FAKE_SIM_FAIL"])
def test_a_simulator_that_allows_everything_or_fails_never_counts_as_a_proof(fake, broken):
    r = run(fake, LIFECYCLE_TRIES="2", **{broken: "1"})
    assert r.returncode != 0 and "IAM's simulator does not show" in r.stderr
    assert "lambda create-function" not in names(calls(fake))


MADE = {"ssm put-parameter", "dynamodb create-table", "iam create-role", "lambda create-function"}
HEADERS = {"FieldType": "SINGLE_HEADER", "FieldKeys": ["authorization", "x-testrobin-control"]}
WHOLE = {"Action": "SUBSTITUTION", "ExcludeRuleMatchDetails": False, "ExcludeRateBasedDetails": False}


def protecting(*entries):
    return json.dumps({"DataProtections": list(entries)})


UNPROTECTED = {   # The key name alone is not the protection of the header
    "no entry names it": protecting(dict(WHOLE, Field={"FieldType": "SINGLE_HEADER", "FieldKeys": ["authorization"]})),
    "a cookie of that name": protecting(dict(WHOLE, Field={"FieldType": "SINGLE_COOKIE", "FieldKeys": ["x-testrobin-control"]})),
    "a query argument of that name": protecting(
        dict(WHOLE, Field={"FieldType": "SINGLE_QUERY_ARGUMENT", "FieldKeys": ["x-testrobin-control"]})),
    "kept in rule-match details": protecting(dict(WHOLE, Field=HEADERS, ExcludeRuleMatchDetails=True)),
    "kept in rate-based details": protecting(dict(WHOLE, Field=HEADERS, ExcludeRateBasedDetails=True)),
    "no action": protecting({"Field": HEADERS, "ExcludeRuleMatchDetails": False, "ExcludeRateBasedDetails": False}),
    "a second entry with an exception": protecting(dict(WHOLE, Field=HEADERS),
                                                   dict(WHOLE, Field=HEADERS, ExcludeRateBasedDetails=True)),
    "no data protection at all": "null",
    "an answer that is not the structure": "x-testrobin-control"}


@pytest.mark.parametrize("gap, said", [("FAKE_UNREDACTED", "the firewall's log does not redact x-testrobin-control"),
                                       ("FAKE_ACL_FAIL", "could not read the web ACL's data protection")])
def test_nothing_is_made_until_the_firewall_never_logs_the_credential(fake, gap, said):
    r = run(fake, **{gap: "1"})
    assert r.returncode != 0 and said in r.stderr
    assert gap == "FAKE_ACL_FAIL" or "make setup-edge" in r.stderr
    assert not MADE & set(names(calls(fake)))


@pytest.mark.parametrize("case", sorted(UNPROTECTED))
def test_a_data_protection_that_misses_the_header_anywhere_stops_the_setup(fake, case):
    r = run(fake, FAKE_PROTECTION=UNPROTECTED[case])
    assert r.returncode != 0, case
    assert "does not replace the header x-testrobin-control in every detail" in r.stderr and "make setup-edge" in r.stderr
    assert not MADE & set(names(calls(fake)))


def test_what_setup_edge_builds_passes_and_so_does_a_hash_or_another_spelling(fake):
    assert {"FieldType": "SINGLE_HEADER", "FieldKeys": edge.CREDENTIAL_HEADERS} in [p["Field"] for p in PROTECTION["DataProtections"]]
    for protection in (json.dumps(PROTECTION), protecting(dict(WHOLE, Action="HASH", Field=HEADERS)),
                       protecting({"Action": "SUBSTITUTION", "Field": {"FieldType": "SINGLE_HEADER",
                                                                       "FieldKeys": ["X-TestRobin-Control"]}})):
        r = run(fake, FAKE_PROTECTION=protection)
        assert r.returncode == 0, r.stderr
        assert "its data protection replaces the header in every detail" in r.stdout


def test_a_firewall_that_keeps_no_log_is_fine(fake):
    r = run(fake, FAKE_NO_WAF_LOG="1")                            # the free plan keeps no firewall log
    assert r.returncode == 0 and "it keeps no log" in r.stdout


def test_the_function_gets_every_setting_the_reconciler_requires(fake):
    assert run(fake).returncode == 0
    env = json.loads((fake / "env.json").read_text())["Variables"]
    assert set(rec.SETTINGS.values()) == set(env)
    assert rec.config(env)["app_url"] == "https://app.testrobin.ai"


def test_a_second_run_updates_the_code_and_settings_and_creates_nothing(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake)
    assert r.returncode == 0, r.stderr
    again = names(calls(fake)[before:])
    assert not {"ssm put-parameter", "dynamodb create-table", "iam create-role", "lambda create-function"} & set(again)
    assert "lambda update-function-code" in again and "lambda update-function-configuration" in again


def test_a_new_role_that_lambda_cannot_assume_yet_is_tried_again(tmp_path):
    fake = make_fake(tmp_path / "patient")
    assert run(fake, FAKE_ASSUME_FAILS="2").returncode == 0
    assert names(calls(fake)).count("lambda create-function") == 3
    fake = make_fake(tmp_path / "hopeless")
    r = run(fake, FAKE_ASSUME_FAILS="99", LIFECYCLE_TRIES="3")
    assert r.returncode != 0 and "could still not assume" in r.stderr
    assert names(calls(fake)).count("lambda create-function") == 3 and "events put-rule" not in names(calls(fake))


def test_a_failed_first_run_stops_the_setup(fake):
    r = run(fake, FAKE_INVOKE_ERROR="Unhandled")
    assert r.returncode != 0 and "first run failed (Unhandled)" in r.stderr


def test_one_run_at_a_time_refused_is_a_warning(fake):
    r = run(fake, FAKE_NO_CONCURRENCY="1")
    assert r.returncode == 0 and "WARNING: one run at a time could not be reserved" in r.stderr


def test_status_only_reads(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--status")
    assert r.returncode == 0 and "would: nothing" in r.stdout and "credential: present" in r.stdout
    assert "time to live: ENABLING expires" in r.stdout
    assert set(names(calls(fake)[before:])) <= READS


def test_remove_is_the_way_back_and_keeps_the_table_and_the_credential(fake):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--remove")
    assert r.returncode == 0, r.stderr
    gone = names(calls(fake)[before:])
    assert {"events delete-rule", "lambda delete-function", "iam delete-role"} <= set(gone)
    assert not any(n.endswith(("delete-table", "delete-parameter")) for n in gone)
    assert "kept: the table testrobin-lifecycle and /testrobin/CONTROL_SECRET" in r.stdout


DENIABLE = "dynamodb describe-table,lambda get-function-configuration,events describe-rule,ssm get-parameter,dynamodb get-item,dynamodb describe-time-to-live"


def test_status_says_unreadable_for_a_denied_read_never_missing(fake):
    """A failed read is not absence."""
    assert run(fake).returncode == 0
    r = run(fake, "--status", FAKE_DENY=DENIABLE)
    assert r.returncode == 0 and "missing" not in r.stdout and "no table" not in r.stdout, r.stdout
    for label in ("table:", "time to live:", "function:", "schedule:", "credential:"):
        line = next(x for x in r.stdout.splitlines() if x.startswith(label))
        assert "unreadable (An error occurred (AccessDeniedException)" in line, line
    assert "  unreadable (" in r.stdout.split("latest dry run:")[1]


def test_status_says_missing_only_when_aws_says_so(fake):
    r = run(fake, "--status")
    assert r.returncode == 0 and "table:      missing" in r.stdout and "function:   missing" in r.stdout
    assert "credential: missing" in r.stdout


@pytest.mark.parametrize("denied", ["events describe-rule", "lambda get-function", "iam get-role"])
def test_remove_stops_on_a_read_it_cannot_make_and_never_ends_0(fake, denied):
    assert run(fake).returncode == 0
    r = run(fake, "--remove", FAKE_DENY=denied)
    assert r.returncode != 0 and "could not read whether it exists: unreadable" in r.stderr, r.stderr
    assert "kept:" not in r.stdout


@pytest.mark.parametrize("denied", ["ssm get-parameter", "dynamodb describe-table", "iam get-role", "lambda get-function"])
def test_setup_stops_on_a_read_it_cannot_make_and_creates_nothing_in_its_place(fake, denied):
    r = run(fake, FAKE_DENY=denied)
    assert r.returncode != 0 and "could not read whether it exists" in r.stderr, r.stderr
    made = {"ssm put-parameter": "ssm get-parameter", "dynamodb create-table": "dynamodb describe-table",
            "iam create-role": "iam get-role", "lambda create-function": "lambda get-function"}
    assert not [n for n in names(calls(fake)) if made.get(n) == denied]


def test_an_unknown_argument_stops_before_any_aws_call(fake):
    r = run(fake, "--wake")
    assert r.returncode == 1 and "unknown argument" in r.stderr and calls(fake) == []


def test_status_before_the_reconcilers_first_run_says_no_record_yet(fake):
    """The table exists, no app item; the CLI prints nothing for it."""
    assert run(fake).returncode == 0
    state = json.loads((fake / "state.json").read_text())
    state.pop("item", None)
    (fake / "state.json").write_text(json.dumps(state))
    r = run(fake, "--status")
    assert r.returncode == 0 and "(no dry run recorded yet)" in r.stdout, r.stdout + r.stderr


# --- a refusal is never taken for "not there": the code is read from its place, for the operation asked ------------------
# (REQ-594; the rule of setup-cert.sh. The stand-in's refusal names a caller and a resource that hold every such word.)
REFUSED = "unreadable (aws: [ERROR]: An error occurred (AccessDeniedException)"


@pytest.mark.parametrize("read, never", [("ssm get-parameter", "ssm put-parameter"), ("dynamodb describe-table", "dynamodb create-table"),
                                         ("iam get-role", "iam create-role"), ("lambda get-function", "lambda create-function")])
def test_a_refused_read_whose_text_names_not_found_stops_the_setup_before_it_creates(fake, read, never):
    r = run(fake, FAKE_READ_FAIL=read)
    assert r.returncode != 0 and f"could not read whether it exists: {REFUSED}" in r.stderr, r.stdout + r.stderr
    assert "nothing more was changed" in r.stderr and never not in names(calls(fake))


@pytest.mark.parametrize("read, line", [("dynamodb describe-table", "table:"), ("dynamodb describe-time-to-live", "time to live:"),
                                        ("lambda get-function-configuration", "function:"), ("events describe-rule", "schedule:"),
                                        ("ssm get-parameter", "credential:"), ("dynamodb get-item", "  unreadable")])
def test_status_says_unreadable_for_a_refused_read_whose_text_names_not_found(fake, read, line):
    assert run(fake).returncode == 0
    r = run(fake, "--status", FAKE_READ_FAIL=read)
    said = next(text for text in r.stdout.splitlines() if text.startswith(line))
    assert r.returncode == 0 and REFUSED in said and "missing" not in said and "(no table)" not in r.stdout


@pytest.mark.parametrize("read, kept", [("events describe-rule", {"events delete-rule", "lambda delete-function", "iam delete-role"}),
                                        ("lambda get-function", {"lambda delete-function", "iam delete-role"}),
                                        ("iam get-role", {"iam delete-role"})])
def test_a_refused_read_during_removal_removes_nothing_from_there_on(fake, read, kept):
    assert run(fake).returncode == 0
    before = len(calls(fake))
    r = run(fake, "--remove", FAKE_READ_FAIL=read)
    assert r.returncode != 0 and f"could not read whether it exists: {REFUSED}" in r.stderr
    assert not kept & set(names(calls(fake)[before:]))


def test_a_refused_read_of_the_firewalls_log_is_not_taken_for_no_log(fake):
    r = run(fake, FAKE_READ_FAIL="wafv2 get-logging-configuration")
    assert r.returncode != 0 and "could not read the firewall's log configuration" in r.stderr and "it keeps no log" not in r.stdout


def test_not_found_said_of_another_operation_is_not_this_reads_answer(fake):
    r = run(fake, FAKE_OTHER_OPERATION="iam get-role")
    assert r.returncode != 0 and "could not read whether it exists: unreadable" in r.stderr and "iam create-role" not in names(calls(fake))


# --- the origin name (the origin name plan, section 4) -----------------------------------

def test_the_function_is_told_the_origin_names_zone_and_may_only_list_it(fake):
    assert run(fake).returncode == 0
    env = json.loads((fake / "env.json").read_text())["Variables"]
    assert env["ORIGIN_ZONE_ID"] == "Z0ORIGIN0ZONE" and env["ORIGIN_NAME"] == "origin.app.testrobin.ai."
    asked = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    zone = "arn:aws:route53:::hostedzone/Z0ORIGIN0ZONE"
    assert ["route53:ListResourceRecordSets", zone, {}] in asked and ["route53:ChangeResourceRecordSets", zone, {}] in asked
    assert ["route53:ListResourceRecordSets", "arn:aws:route53:::hostedzone/ZOTHERZONE000", {}] in asked
    source = (ROOT / "deploy" / "aws" / "setup-lifecycle.sh").read_text()
    assert "change-resource-record-sets" not in source and "ChangeResourceRecordSets\"" not in source.replace(
        'denies route53:ChangeResourceRecordSets "$ORIGIN_ZONE_ARN"', "")


@pytest.mark.parametrize("zones,why", [
    ({"HostedZones": []}, "0 hosted zones are named testrobin.ai."),
    ({"HostedZones": [{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}},
                      {"Id": "/hostedzone/ZB", "Name": "testrobin.ai.", "Config": {"PrivateZone": True}}]}, "2 hosted zones are named"),
    ({"HostedZones": [{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": True}}]}, "did not read as a public zone"),
    ({"HostedZones": [{"Id": "ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}]}, "did not read as a public zone"),
    ({"HostedZones": [{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}], "IsTruncated": True}, "one whole list"),
])
def test_a_zone_that_cannot_be_told_stops_the_setup_before_anything_is_made(fake, zones, why):
    done = run(fake, FAKE_ZONES=json.dumps(zones))
    assert done.returncode != 0 and why in done.stderr and "the origin name's zone could not be told; nothing was changed" in done.stderr
    calls = [json.loads(line) for line in (fake / "calls.jsonl").read_text().splitlines()]
    assert not any(c[:2] in (["iam", "create-role"], ["iam", "put-role-policy"], ["lambda", "create-function"], ["dynamodb", "create-table"],
                             ["ssm", "put-parameter"]) for c in calls)


def test_a_refused_listing_of_the_zones_stops_the_setup_before_anything_is_made(fake):
    done = run(fake, FAKE_DENY="route53 list-hosted-zones")
    assert done.returncode != 0 and "the hosted zones could not be read; nothing was changed" in done.stderr
    calls = [json.loads(line) for line in (fake / "calls.jsonl").read_text().splitlines()]
    assert not any(c[0] in ("iam", "lambda", "dynamodb") and c[1].startswith(("create", "put", "update")) for c in calls)

