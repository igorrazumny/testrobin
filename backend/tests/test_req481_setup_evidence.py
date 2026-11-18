"""REQ-481 clause 3: deploy/aws/setup-evidence.sh makes the evidence bucket and the app's role (plan revision 5, step 1).

The script runs as itself against a stand-in aws that records every call, keeps what exists in a state file, answers a
missing thing and a failed read the way the real CLI does (nothing on stdout, a blank line before the error), and
evaluates the role's policy in its simulator.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-evidence.sh"
ACCOUNT = "123456789012"
BUCKET = f"testrobin-evidence-{ACCOUNT}"
ARN = f"arn:aws:s3:::{BUCKET}"
ROLE = "testrobin-task-role"

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2]); ACCT = "123456789012"
def env(name): return os.environ.get(name, "")
def listify(v): return v if isinstance(v, list) else [v]
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
P = os.path.join(D, "state.json")
state = json.load(open(P)) if os.path.exists(P) else {}
def save(): json.dump(state, open(P, "w"))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def fail(code, op, text):   # as the CLI: nothing on stdout, a blank line, then the error
    sys.stderr.write(f"\naws: [ERROR]: An error occurred ({code}) when calling the {op} operation: {text}\n"); sys.exit(254)
def doc(flag): return json.load(open(arg(flag)[len("file://"):]))
# a refusal whose message carries the very words a missing thing is told by
if cmd in env("FAKE_READ_FAIL").split(","):
    fail("AccessDenied", "Some", "denied for user/NoSuchEntity (404) NoSuchLifecycleConfiguration OwnershipControlsNotFoundError")
s3 = state.setdefault("s3", {})
def put(name, value):
    if env("FAKE_DROP") != name: s3[name] = value; save()
if a[0] == "s3api":
    assert arg("--bucket") == f"testrobin-evidence-{ACCT}", a
    if cmd != "s3api create-bucket": assert arg("--expected-bucket-owner") == ACCT, a
if cmd == "sts get-caller-identity": print(ACCT)
elif cmd == "s3api head-bucket":
    if env("FAKE_FOREIGN"): fail("403", "HeadBucket", "Forbidden")
    if not state.get("bucket"): fail("404", "HeadBucket", "Not Found")
elif cmd == "s3api create-bucket": state["bucket"] = True; save()
elif cmd == "s3api put-public-access-block": put("public-access", arg("--public-access-block-configuration"))
elif cmd == "s3api put-bucket-ownership-controls": put("ownership", arg("--ownership-controls"))
elif cmd == "s3api put-bucket-encryption": put("encryption", json.loads(arg("--server-side-encryption-configuration")))
elif cmd == "s3api put-bucket-versioning": put("versioning", arg("--versioning-configuration"))
elif cmd == "s3api put-bucket-lifecycle-configuration":
    rules = doc("--lifecycle-configuration")["Rules"]
    if env("FAKE_LIFECYCLE_EXPIRES"): rules[0]["Expiration"] = {"Days": 365}
    put("lifecycle", rules)
elif cmd == "s3api get-public-access-block":
    if "public-access" not in s3: fail("NoSuchPublicAccessBlockConfiguration", "GetPublicAccessBlock", "none")
    got = dict(p.split("=") for p in s3["public-access"].split(","))
    print("\t".join(got[k].capitalize() for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")))
elif cmd == "s3api get-bucket-ownership-controls":
    if "ownership" not in s3: fail("OwnershipControlsNotFoundError", "GetBucketOwnershipControls", "none")
    print(s3["ownership"].split("ObjectOwnership=")[1].rstrip("}]"))
elif cmd == "s3api get-bucket-encryption":
    print(s3["encryption"]["Rules"][0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] if "encryption" in s3 else "aws:kms")
elif cmd == "s3api get-bucket-versioning": print(s3["versioning"].split("=")[1] if "versioning" in s3 else "None")
elif cmd == "s3api get-bucket-lifecycle-configuration":
    if "lifecycle" not in s3: fail("NoSuchLifecycleConfiguration", "GetBucketLifecycleConfiguration", "none")
    print(json.dumps(s3["lifecycle"]))
elif cmd == "iam get-role":
    if not state.get("role"): fail("NoSuchEntity", "GetRole", "The role with name testrobin-task-role cannot be found.")
    q = arg("--query")
    if q == "Role.Arn": print(f"arn:aws:iam::{ACCT}:role/testrobin-task-role")
    elif q == "Role.AssumeRolePolicyDocument": print(json.dumps(state["trust"]))
elif cmd in ("iam create-role", "iam update-assume-role-policy"):
    state["role"] = True
    state["trust"] = doc("--assume-role-policy-document" if cmd.endswith("create-role") else "--policy-document")
    if env("FAKE_TRUST_DRIFT"): state["trust"]["Statement"][0].pop("Condition")
    save()
elif cmd == "iam put-role-policy":
    state["policy"] = doc("--policy-document")
    if env("FAKE_TAMPER"): state["policy"]["Statement"][0]["Resource"] = "*"
    save()
elif cmd == "iam get-role-policy": print(json.dumps(state["policy"]))
elif cmd == "iam list-role-policies": print("\t".join(["testrobin-task-role"] + [x for x in [env("FAKE_EXTRA_INLINE")] if x]))
elif cmd == "iam list-attached-role-policies": print(env("FAKE_ATTACHED"))
elif cmd == "iam simulate-principal-policy":
    if env("FAKE_SIM_FAIL"): fail("Throttling", "SimulatePrincipalPolicy", "Rate exceeded")
    if env("FAKE_SIM_ALLOW"): print("allowed"); sys.exit(0)
    action, resource = arg("--action-names"), arg("--resource-arns")
    ok = any(s["Effect"] == "Allow" and action in listify(s["Action"])
             and any(fnmatch.fnmatchcase(resource, r) for r in listify(s["Resource"])) for s in state["policy"]["Statement"])
    with open(os.path.join(D, "simulated.jsonl"), "a") as f:
        f.write(json.dumps([action, resource, "allowed" if ok else "implicitDeny"]) + "\n")
    print("allowed" if ok else "implicitDeny")
elif cmd == "iam delete-role-policy": state.pop("policy", None); save()
elif cmd == "iam delete-role": state.pop("role", None); save()
else: fail("Unexpected", "Fake", "unexpected aws call: " + cmd)
'''
WRITES = ("create-", "put-", "update-", "delete-")


@pytest.fixture
def fake(tmp_path):
    folder = tmp_path / "aws"
    (folder / "bin").mkdir(parents=True)
    (folder / "bin" / "aws").write_text(_FAKE_AWS)
    (folder / "bin" / "aws").chmod(0o755)
    return folder


def run(fake, *args, **env):
    e = dict(os.environ, FAKE_DIR=str(fake), PATH=f"{fake / 'bin'}:{os.environ['PATH']}", EVIDENCE_PAUSE="0",
             EVIDENCE_TRIES="2")
    e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=120)


def calls(fake):
    path = fake / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def names(fake):
    return [" ".join(c[:2]) for c in calls(fake)]


def writes(fake):
    return [n for n in names(fake) if n.split()[1].startswith(WRITES)]


def state(fake):
    return json.loads((fake / "state.json").read_text())


def forget_calls(fake):
    (fake / "calls.jsonl").unlink()


def test_the_first_setup_makes_the_bucket_private_versioned_and_never_expiring(fake):
    r = run(fake)
    assert r.returncode == 0, r.stderr
    create = [c for c in calls(fake) if c[:2] == ["s3api", "create-bucket"]][0]
    assert create[create.index("--create-bucket-configuration") + 1] == "LocationConstraint=us-east-2"
    s3 = state(fake)["s3"]
    assert s3["public-access"] == "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
    assert "BucketOwnerEnforced" in s3["ownership"] and s3["versioning"] == "Status=Enabled"
    assert s3["encryption"]["Rules"][0]["ApplyServerSideEncryptionByDefault"] == {"SSEAlgorithm": "AES256"}
    assert s3["lifecycle"] == [{"ID": "replaced-versions", "Status": "Enabled", "Filter": {},
                                "NoncurrentVersionExpiration": {"NoncurrentDays": 30}}]   # clause 5: nothing current expires
    assert "each read back" in r.stdout and "proved with IAM's simulator" in r.stdout and "no task has this role yet" in r.stdout


def test_the_role_reaches_only_its_own_evidence_and_only_ecs_tasks_of_this_account_take_it(fake):
    assert run(fake).returncode == 0
    s = state(fake)
    assert s["policy"]["Statement"] == [
        {"Sid": "OwnRunObjects", "Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"], "Resource": f"{ARN}/runs/*"},
        {"Sid": "TellMissingFromDenied", "Effect": "Allow", "Action": "s3:ListBucket", "Resource": ARN},
        {"Sid": "IsARunsOwnerStillThere", "Effect": "Allow", "Action": "ecs:DescribeTasks",
         "Resource": f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/*"}]
    trust = s["trust"]["Statement"][0]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": ACCOUNT},
                                  "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:us-east-2:{ACCOUNT}:*"}}
    simulated = [json.loads(line) for line in (fake / "simulated.jsonl").read_text().splitlines()]
    allowed = {(a, r) for a, r, d in simulated if d == "allowed"}
    task = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/0123456789abcdef0123456789abcdef"
    assert allowed == {("s3:PutObject", f"{ARN}/runs/r1/record.json"), ("s3:GetObject", f"{ARN}/runs/r1/record.json"),
                       ("s3:ListBucket", ARN), ("ecs:DescribeTasks", task)}       # of ECS: asking about its own cluster's tasks
    denied = {(a, r) for a, r, d in simulated if d != "allowed"}
    for case in (("s3:PutObject", f"{ARN}/other/r1"), ("s3:DeleteObject", f"{ARN}/runs/r1/record.json"),
                 ("s3:GetObject", f"arn:aws:s3:::not-{BUCKET}/runs/r1/record.json"), ("s3:ListBucket", f"arn:aws:s3:::not-{BUCKET}"),
                 ("s3:ListAllMyBuckets", "*"), ("s3:PutBucketPolicy", ARN), ("s3:DeleteBucket", ARN),
                 ("ssm:GetParameter", f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/testrobin/DATABASE_URL"),
                 ("ecs:DescribeTasks", task.replace("task/testrobin/", "task/not-testrobin/")), ("ecs:StopTask", task),
                 ("ecs:ListTasks", "*"), ("ecs:UpdateService", f"arn:aws:ecs:us-east-2:{ACCOUNT}:service/testrobin/testrobin"),
                 ("ecs:RunTask", f"arn:aws:ecs:us-east-2:{ACCOUNT}:task-definition/testrobin:1")):
        assert case in denied, case


def test_a_second_run_creates_nothing_again(fake):
    assert run(fake).returncode == 0
    forget_calls(fake)
    r = run(fake)
    assert r.returncode == 0, r.stderr
    assert "s3api create-bucket" not in names(fake) and "iam create-role" not in names(fake)
    assert names(fake).count("iam update-assume-role-policy") == 1 and r.stdout.count("present") == 2


def test_a_bucket_of_that_name_in_another_account_stops_before_any_change(fake):
    r = run(fake, FAKE_FOREIGN="1")
    assert r.returncode != 0 and "(403)" in r.stderr and "nothing was changed" in r.stderr
    assert writes(fake) == []


@pytest.mark.parametrize("setting", ["public-access", "ownership", "encryption", "versioning", "lifecycle"])
def test_a_setting_that_does_not_read_back_stops_before_the_role(fake, setting):
    r = run(fake, FAKE_DROP=setting)
    assert r.returncode != 0 and f"the bucket's {setting}" in r.stderr, r.stderr
    assert "iam create-role" not in names(fake)


def test_a_rule_that_would_expire_current_objects_is_refused(fake):
    r = run(fake, FAKE_LIFECYCLE_EXPIRES="1")
    assert r.returncode != 0 and "the bucket's lifecycle does not read back as set (Enabled:30:other)" in r.stderr


@pytest.mark.parametrize("env, message", [
    ({"FAKE_TAMPER": "1"}, "the role's policy is not the one just set"),
    ({"FAKE_TRUST_DRIFT": "1"}, "the role's trust is not the one just set"),
    ({"FAKE_EXTRA_INLINE": "admin"}, "policies this setup did not make"),
    ({"FAKE_ATTACHED": "AdministratorAccess"}, "policies this setup did not make"),
    ({"FAKE_SIM_FAIL": "1"}, "IAM's simulator does not show the role limited"),      # a failed call is no denial
    ({"FAKE_SIM_ALLOW": "1"}, "IAM's simulator does not show the role limited"),     # a role that may do everything
])
def test_a_role_that_is_not_exactly_this_setups_fails(fake, env, message):
    r = run(fake, **env)
    assert r.returncode != 0 and message in r.stderr, r.stderr
    assert "proved with IAM's simulator" not in r.stdout


def test_an_unreadable_role_leaves_it_unchanged(fake):
    r = run(fake, FAKE_READ_FAIL="iam get-role")
    assert r.returncode != 0 and "could not tell whether the role" in r.stderr and "AccessDenied" in r.stderr
    assert not [n for n in writes(fake) if n.startswith("iam")]


def test_status_only_reads_and_tells_missing_none_and_unreadable_apart(fake):
    r = run(fake, "--status")
    assert r.returncode == 0 and "bucket:        missing" in r.stdout and "role:          missing" in r.stdout
    assert run(fake).returncode == 0
    forget_calls(fake)
    r = run(fake, "--status")
    assert r.stdout.count("as set up") == 5 and "NOT as set up" not in r.stdout and f"role:          {ROLE}" in r.stdout
    s = state(fake); del s["s3"]["lifecycle"]; s["s3"]["versioning"] = "Status=Suspended"
    (fake / "state.json").write_text(json.dumps(s))
    r = run(fake, "--status", FAKE_READ_FAIL="s3api get-bucket-encryption,iam get-role")
    assert "lifecycle:     NOT as set up (none)" in r.stdout and "versioning:    NOT as set up (Suspended)" in r.stdout
    assert "encryption:    unreadable (aws: [ERROR]: An error occurred (AccessDenied)" in r.stdout
    assert "role:          unreadable" in r.stdout and r.returncode == 0
    assert writes(fake) == []
    r = run(fake, "--status", FAKE_FOREIGN="1")
    assert "bucket:        unreadable" in r.stdout and "missing" not in r.stdout.split("role:")[0]


def test_remove_takes_the_role_and_never_the_bucket(fake):
    assert run(fake).returncode == 0
    forget_calls(fake)
    r = run(fake, "--remove")
    assert r.returncode == 0 and "role removed" in r.stdout and f"kept: the bucket {BUCKET}" in r.stdout
    assert writes(fake) == ["iam delete-role-policy", "iam delete-role"] and state(fake)["bucket"] is True
    assert "role: none" in run(fake, "--remove").stdout
    assert run(fake).returncode == 0
    forget_calls(fake)
    r = run(fake, "--remove", FAKE_READ_FAIL="iam get-role")
    assert r.returncode != 0 and "nothing was removed" in r.stderr and writes(fake) == []


def test_an_unknown_argument_changes_nothing(fake):
    r = run(fake, "--delete-bucket")
    assert r.returncode != 0 and "unknown argument" in r.stderr and calls(fake) == []
