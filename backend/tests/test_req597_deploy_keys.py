"""REQ-597 clauses 2 and 3 (clarified 2026-11-06): the app gets only the secrets it uses, and the role that
starts it reads and decrypts TestRobin's own settings only.

deploy/aws/deploy-fargate.sh runs as itself against a stand-in aws (no build), which records the pre-flight's
SSM reads and the registered task definition. Since REQ-594's b2.4 it runs from a copy of deploy/aws in the test's own
folder, where deploy_claim.py (the deploy's claim, which speaks to AWS through boto3) is a stand-in that records each call
beside the aws calls and answers by FAKE_CLAIM; git is a stand-in with one fixed commit; and every full deploy names the
stand-in registry's image (--image) and finds the controller's credential and the TLS pair, which it requires. deploy/aws/exec-role-policy.sh runs against a stand-in aws whose
simulate-principal-policy evaluates the stored policy as IAM would for these cases (an action, a resource
pattern, StringEquals and StringLike conditions; a missing context key matches nothing).
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "aws" / "deploy-fargate.sh"
POLICY = ROOT / "deploy" / "aws" / "exec-role-policy.sh"
# EDGE_ORIGIN_SECRET: REQ-597 clause 2 as clarified 2026-11-10 (the app checks it, REQ-594 clause 6)
BASE = ["DATABASE_URL", "RUNROBIN_JWT_SECRET", "RUNROBIN_SEED_PASSWORD", "OPENAI_API_KEY", "EDGE_ORIGIN_SECRET"]
AGENTS = ["TESTROBIN_MCP_SECRET", "TESTROBIN_A2A_KEY", "TESTROBIN_MCP_USER_EMAIL"]
UNUSED = ["COLDVAULT_API_KEY", "REDPILL_API_KEY", "DASHSCOPE_API_KEY", "MOONSHOT_API_KEY"]
ACCOUNT = "123456789012"
OWN = f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/testrobin/"
REQUIRED_NOW = ["CONTROL_SECRET", "ORIGIN_TLS_PAIR"]      # REQ-594 b2.4: required by every deploy, after the app's own
IMAGE_DIGEST = "sha256:" + "5a" * 32                     # the stand-in registry's image, a clean build of HEAD
HEAD = "ab" * 20                                         # the stand-in git's one commit

_FAKE_AWS = r'''#!/usr/bin/env python3
import fnmatch, json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2])
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(a) + "\n")
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def args_after(flag):
    out, i = [], a.index(flag) + 1
    while i < len(a) and not a[i].startswith("--"): out.append(a[i]); i += 1
    return out
ssm = set(filter(None, os.environ.get("FAKE_SSM", "").split(",")))
def refuse(code, operation, text="refused"):   # as the CLI says a failed call: a blank line, the error, 254
    print(f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}", file=sys.stderr)
    sys.exit(254)
def stored(new=None):   # REQ-481: the parameters the deploy's cutover record made (or a test put there beforehand)
    path = os.path.join(D, "params.json")
    if new is not None:
        with open(path + ".new", "w") as f: json.dump(new, f)
        os.replace(path + ".new", path)
    return json.load(open(path)) if os.path.exists(path) else {}
# REQ-594: the TLS pair's proof task (deploy/aws/prove_tls_pair.py, run by the deploy when SSM holds the pair). Its
# calls ask for JSON, as end_legacy_runs.py's runner does. FAKE_TLS_PROOF: unset = the task loads the pair; "bad" =
# it does not; "lost" = the task starts and RunTask's answer never arrives.
PROOF = os.path.join(D, "proof.json")
def proof(new=None):
    if new is not None: json.dump(new, open(PROOF, "w"))
    return json.load(open(PROOF)) if os.path.exists(PROOF) else {}
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "ab" * 16
tls = os.environ.get("FAKE_TLS_PROOF", "ok")
if cmd == "ecs register-task-definition" and not arg("--cli-input-json").startswith("file://"):
    d = json.loads(arg("--cli-input-json"))
    proof({"definition": d, "family": d["family"], "status": "ACTIVE", "log": True, "started": False})
    print("arn:aws:ecs:us-east-2:123456789012:task-definition/%s:1" % d["family"]); sys.exit(0)
if proof():
    p = proof()
    if cmd == "ecs run-task":
        p["started"] = True; proof(p)
        if tls == "lost": refuse("ServerException", "RunTask", "no answer")
        print(TASK); sys.exit(0)
    if cmd == "ecs list-tasks" and "--family" in a:
        print(json.dumps({"taskArns": [TASK] if p["started"] and tls != "lost" and arg("--desired-status") == "STOPPED" else []})); sys.exit(0)
    if cmd == "ecs describe-tasks" and TASK in a:
        print(json.dumps({"tasks": [{"taskArn": TASK, "lastStatus": "STOPPED", "containers": [{"exitCode": 1 if tls == "bad" else 0}]}],
                          "failures": []})); sys.exit(0)
    if cmd == "logs get-log-events":
        lines = (["PROOF pair: does not load (ORIGIN_TLS_PAIR does not load as a key followed by its certificate chain (SSLError); TestRobin does not start (REQ-594).)", "PROOF done rc=1"]
                 if tls == "bad" else ["PROOF pair: loaded as the app loads it", "PROOF done rc=0"])
        print(json.dumps({"events": [{"message": line} for line in lines]})); sys.exit(0)
    if cmd == "ecs list-task-definitions":
        print(json.dumps({"taskDefinitionArns": ["td/%s:1" % p["family"]] if p["status"] == arg("--status") else []})); sys.exit(0)
    if cmd in ("ecs deregister-task-definition", "ecs delete-task-definitions"):
        p["status"] = "INACTIVE" if "deregister" in cmd else "GONE"; proof(p); sys.exit(0)
    if cmd == "logs delete-log-group": p["log"] = False; proof(p); sys.exit(0)
    if cmd == "logs describe-log-groups":
        print(json.dumps({"logGroups": [{"logGroupName": "/ecs/" + p["family"]}] if p["log"] else []})); sys.exit(0)
    if cmd == "ecs stop-task": sys.exit(0)
if cmd == "sts get-caller-identity": print("123456789012")
elif cmd == "ssm describe-parameters" and "ORIGIN_TLS_PAIR" in (arg("--parameter-filters") or ""):
    # REQ-594: the TLS pair's metadata, asked as JSON before the proof (look 1) and before the service's change
    # (look 2). In FAKE_SSM = it is stored. FAKE_TLS_META: "<look>:<what>" bends that look: fail (refused), partial
    # (a NextToken), changed (a newer version), touched (the same version, another time), gone, appears, string
    # (a parameter that is no SecureString), noversion.
    looks = os.path.join(D, "tls-looks"); n = (int(open(looks).read()) if os.path.exists(looks) else 0) + 1
    open(looks, "w").write(str(n))
    bend = dict(b.split(":", 1) for b in filter(None, os.environ.get("FAKE_TLS_META", "").split(";"))).get(str(n))
    one = {"Name": "/testrobin/ORIGIN_TLS_PAIR", "Type": "SecureString", "Version": 3, "LastModifiedDate": "2026-11-20T13:51:07.123000+00:00"}
    there = "ORIGIN_TLS_PAIR" in ssm
    if bend == "fail": refuse("ThrottlingException", "DescribeParameters", "ParameterNotFound is only a word in this text")
    if bend == "changed": one["Version"] = 4
    if bend == "touched": one["LastModifiedDate"] = "2026-11-20T13:51:07.124000+00:00"
    if bend == "string": one["Type"] = "String"
    if bend == "noversion": del one["Version"]
    if bend and bend.startswith("time="): one["LastModifiedDate"] = json.loads(bend[5:])   # another value for the time
    if bend == "gone": there = False
    if bend == "appears": there = True
    answer = {"Parameters": [one] if there else []}
    if bend == "partial": answer["NextToken"] = "more"
    print(json.dumps(answer))   # NaN and Infinity print as Python writes them, which the script's reader also takes
elif cmd == "ssm describe-parameters":
    # REQ-481: whether the cutover is finished. FAKE_CUTOVER: unset = finished (the marker exists, nothing is written
    # down); "open" = no marker; "unreadable" = the read fails; anything else is printed as the answer
    mode = os.environ.get("FAKE_CUTOVER", "finished")
    if mode == "unreadable": refuse("AccessDeniedException", "DescribeParameters")
    print({"finished": "/testrobin/cutover/finished", "open": ""}.get(mode, mode))
elif cmd == "ecs list-tasks":
    # FAKE_TASKS: {"<arn>": ["<desired status>", "<last status>" or null when ECS cannot describe it]}
    if os.environ.get("FAKE_LIST_FAIL") == arg("--desired-status"): refuse("ServerException", "ListTasks")
    print("\t".join(t for t, (desired, _) in json.loads(os.environ.get("FAKE_TASKS", "{}")).items()
                    if desired == arg("--desired-status")))
elif cmd == "ecs describe-tasks":   # the deploy asks which of these are STOPPED
    if os.environ.get("FAKE_DESCRIBE_FAIL"): refuse("ServerException", "DescribeTasks")
    known = json.loads(os.environ.get("FAKE_TASKS", "{}"))
    asked = args_after("--tasks"); assert 0 < len(asked) <= 100, len(asked)
    print("\t".join(t for t in asked if known.get(t, [None, None])[1] == "STOPPED"))
elif cmd == "ssm put-parameter":
    # create-only, as SSM does it. FAKE_PUT: "denied" = refused, by a caller whose name holds the word for "exists";
    # "lost" = stored, and the answer never arrives; "dropped" = answered as stored, and nothing is
    name, params, mode = arg("--name"), stored(), os.environ.get("FAKE_PUT", "")
    if "/snapshots/" in name:   # the note that the snapshot was taken; FAKE_NOTE=denied refuses it
        if os.environ.get("FAKE_NOTE") == "denied": refuse("AccessDeniedException", "PutParameter")
        mode = ""
    if mode == "denied":
        refuse("AccessDeniedException", "PutParameter", "User: arn:aws:iam::123456789012:user/ParameterAlreadyExists is "
               "not authorized; An error occurred (ParameterAlreadyExists) when calling the PutParameter operation")
    if name in params and "--no-overwrite" in a: refuse("ParameterAlreadyExists", "PutParameter", "The parameter already exists.")
    if mode != "dropped":
        params[name] = {"Value": arg("--value"), "Type": arg("--type"), "create_only": "--no-overwrite" in a}
        stored(params)
    if mode == "lost": sys.exit(254)
elif cmd == "ssm get-parameters-by-path":
    if os.environ.get("FAKE_READBACK_FAIL"): refuse("ThrottlingException", "GetParametersByPath")
    assert arg("--output") == "json", a   # text output does not keep a value's boundaries: the deploy reads JSON
    print(json.dumps({"Parameters": [{"Name": n, "Type": v["Type"], "Value": v["Value"]} for n, v in stored().items()
                                     if n.startswith(arg("--path") + "/")]}))
elif cmd == "ecr describe-images" and (arg("--image-ids") or "").startswith("imageDigest="):
    # REQ-594 b2.4: the image asked by its digest, with its tags. FAKE_ECR: "missing" = not in the registry; "dirty" = its
    # commit tag says -dirty; "other" = another commit's; "two" = two answers; "untagged" = only the tag arm64-test. After a
    # stand-in push (and unless "untagged"), the tags it pushed.
    digest, mode = arg("--image-ids").split("=", 1)[1], os.environ.get("FAKE_ECR", "")
    assert arg("--output") == "json", a
    if mode == "missing": refuse("ImageNotFoundException", "DescribeImages")
    pushed = os.path.join(D, "pushed.txt")
    tags = (["arm64-test"] if mode == "untagged" else open(pushed).read().split() if os.path.exists(pushed) else
            ["arm64-test", "commit-" + ("cd" * 20 if mode == "other" else "ab" * 20) + ("-dirty" if mode == "dirty" else "")])
    one = {"imageDigest": digest, "imageTags": tags, "imagePushedAt": "2026-12-05T02:00:00+01:00"}
    print(json.dumps({"imageDetails": [one, one] if mode == "two" else [one]}))
elif cmd == "ecr describe-images" and "imageDigest" in (arg("--query") or "") and os.environ.get("FAKE_DIGEST_THEN"):
    # REQ-594: the tag is pushed again during the deploy: the first asking answers FAKE_DIGEST, later ones this
    asked_ = os.path.join(D, "digest-asked"); n = (int(open(asked_).read()) if os.path.exists(asked_) else 0) + 1
    open(asked_, "w").write(str(n))
    print(os.environ["FAKE_DIGEST"] if n == 1 else os.environ["FAKE_DIGEST_THEN"])
elif cmd == "ecr describe-images" and "imageDigest" in (arg("--query") or ""):   # REQ-481: the digest the deploy prints
    print(os.environ.get("FAKE_DIGEST", "None"))
elif cmd == "ecr get-login-password": print("a-registry-token")
elif cmd in ("ecr describe-repositories", "ecr describe-images", "logs create-log-group", "ecs create-cluster",
             "ecs update-service"): pass
elif cmd == "ssm get-parameter":
    if arg("--name").split("/")[-1] not in ssm: sys.exit(254)
elif cmd == "ssm get-parameters":   # FAKE_GONE: names the pre-flight found that are gone by this later read (b2.4)
    gone = os.environ.get("FAKE_GONE", "").split(",")
    print("\t".join(n for n in args_after("--names") if n.split("/")[-1] in ssm and n.split("/")[-1] not in gone))
elif cmd == "ecs describe-clusters": print("FARGATE\tFARGATE_SPOT")
elif cmd == "iam get-role" and arg("--role-name") == "testrobin-task-role":
    # REQ-481: the app's own role. FAKE_TASK_ROLE: unset or "yes" = it exists, as in the account since 2026-11-16;
    # "absent" = IAM says there is no such role (as the CLI does: nothing on stdout, a blank line, the error, 254);
    # "denied" = the read is refused, with a message that names a caller called NoSuchEntity, as a denial may;
    # "silent" = it fails and says nothing; anything else is printed
    mode = os.environ.get("FAKE_TASK_ROLE", "yes")
    if mode == "silent": sys.exit(254)
    if mode in ("absent", "denied"):
        text = ("(NoSuchEntity) when calling the GetRole operation: refused" if mode == "absent" else
                "(AccessDenied) when calling the GetRole operation: User: arn:aws:iam::123456789012:user/NoSuchEntity "
                "is not authorized to perform: iam:GetRole; An error occurred (NoSuchEntity) when calling the GetRole operation")
        print(f"\naws: [ERROR]: An error occurred {text}", file=sys.stderr)
        sys.exit(254)
    print("arn:aws:iam::123456789012:role/testrobin-task-role" if mode == "yes" else mode)
elif cmd == "iam get-role": print("arn:aws:iam::123456789012:role/" + arg("--role-name"))
elif cmd == "s3api head-bucket":   # REQ-481: FAKE_NO_BUCKET = the evidence bucket cannot be read
    assert arg("--bucket") == "testrobin-evidence-123456789012" and arg("--expected-bucket-owner") == "123456789012", a
    if os.environ.get("FAKE_NO_BUCKET"):
        print("\naws: [ERROR]: An error occurred (404) when calling the HeadBucket operation: Not Found", file=sys.stderr)
        sys.exit(254)
elif cmd == "ecs register-task-definition":
    with open(arg("--cli-input-json")[len("file://"):]) as src, open(os.path.join(D, "taskdef.json"), "w") as dst:
        dst.write(src.read())
    print("arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:99")
elif cmd == "ec2 describe-vpcs":  # FAKE_CIDRS: what the VPC's ranges query prints (REQ-594 phase 2 step 2)
    print(os.environ.get("FAKE_CIDRS", "172.31.0.0/16") if "CidrBlock" in (arg("--query") or "") else "vpc-1")
elif cmd == "elbv2 describe-load-balancers":
    print("subnet-a\tsubnet-b" if "SubnetId" in (arg("--query") or "") else "testrobin-alb-1.us-east-2.elb.amazonaws.com")
elif cmd == "ec2 describe-security-groups": print("sg-task")
elif cmd == "elbv2 describe-target-groups": print("arn:tg")
elif cmd == "ecs describe-services":   # the deploy guard's JSON read (no running task, REQ-594), then the update's
    print(json.dumps({"services": [{"status": "ACTIVE", "runningCount": 0}], "failures": []})
          if arg("--output") == "json" else "ACTIVE")
elif cmd == "iam put-role-policy":
    with open(os.path.join(D, "policy.json"), "w") as f: f.write(arg("--policy-document"))
elif cmd == "iam get-role-policy":
    doc = json.load(open(os.path.join(D, "policy.json")))
    if os.environ.get("FAKE_TAMPER"): doc["Statement"] = doc["Statement"][:1]
    print(json.dumps(doc))
elif cmd == "iam simulate-principal-policy":
    # FAKE_OLD: evaluate the policy the role had before REQ-597 (decrypt through SSM for any parameter)
    if os.environ.get("FAKE_OLD"):
        doc = {"Statement": [{"Effect": "Allow", "Action": ["ssm:GetParameters", "ssm:GetParameter"],
                              "Resource": "arn:aws:ssm:us-east-2:123456789012:parameter/testrobin/*"},
                             {"Effect": "Allow", "Action": ["kms:Decrypt"], "Resource": "*",
                              "Condition": {"StringEquals": {"kms:ViaService": "ssm.us-east-2.amazonaws.com"}}}]}
    else:
        doc = json.load(open(os.path.join(D, "policy.json")))
    action, resource = arg("--action-names"), arg("--resource-arns")
    ctx = {}
    for e in (args_after("--context-entries") if "--context-entries" in a else []):
        kv = dict(p.split("=", 1) for p in e.split(","))
        ctx[kv["ContextKeyName"]] = kv["ContextKeyValues"]
    # FAKE_SIM_FAIL (the checks that must be denied) and FAKE_SIM_FAIL_POSITIVE (the ones that must be allowed):
    # error = the call fails; none = no decision; unknown = an answer IAM never gives; explicit = explicitDeny
    negative = ("not-testrobin" in resource or any("not-testrobin" in v for v in ctx.values())
                or (action == "kms:Decrypt" and not ctx))
    mode = os.environ.get("FAKE_SIM_FAIL" if negative else "FAKE_SIM_FAIL_POSITIVE", "")
    if mode == "error":
        print("An error occurred (Throttling) when calling the SimulatePrincipalPolicy operation: Rate exceeded",
              file=sys.stderr); sys.exit(254)
    if mode in ("none", "unknown", "explicit"):
        print({"none": "None", "unknown": "maybe", "explicit": "explicitDeny"}[mode]); sys.exit(0)
    def holds(cond):
        for op, pairs in (cond or {}).items():
            for k, v in pairs.items():
                if k not in ctx: return False
                if op == "StringEquals" and ctx[k] != v: return False
                if op == "StringLike" and not fnmatch.fnmatchcase(ctx[k], v): return False
        return True
    allowed = any(s["Effect"] == "Allow" and action in s["Action"] and fnmatch.fnmatchcase(resource, s["Resource"])
                  and holds(s.get("Condition")) for s in doc["Statement"])
    print("allowed" if allowed else "implicitDeny")
else:
    print("stand-in aws: unhandled " + " ".join(a), file=sys.stderr); sys.exit(2)
'''


# REQ-594 b2.4: the deploy's claim (deploy/aws/deploy_claim.py) as a stand-in: each call recorded as ["claim", ...] beside
# the aws calls, answered by FAKE_CLAIM ("acquire:1;send:2" ends those calls with 1 and 2; unset ends every call with 0).
_FAKE_CLAIM = r'''import json, os, sys
D, a = os.environ["FAKE_DIR"], sys.argv[1:]
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(["claim"] + a) + "\n")
code = int(dict(x.split(":", 1) for x in filter(None, os.environ.get("FAKE_CLAIM", "").split(";"))).get(a[0], "0"))
if a[0] == "acquire" and code != 1:             # the run's kept claim, written before its write as the helper does
    open(a[1], "w").write(json.dumps({"text": "claimed", "confirmed": code == 0}))
print("deploy claim (stand-in): %s ends %d" % (a[0], code))
sys.exit(code)
'''
_FAKE_GIT = f'''#!/bin/sh
case "$*" in *"rev-parse --short=7"*) echo abcdef0 ;; *rev-parse*) echo {HEAD} ;; *status*) printf '' ;; *) exit 2 ;; esac
'''


def tree(fake):
    """The deploy's own folder, copied into the test's, with the claim's stand-in and the Python that runs it."""
    root = fake / "root"
    if not root.exists():
        shutil.copytree(ROOT / "deploy" / "aws", root / "deploy" / "aws", ignore=shutil.ignore_patterns("__pycache__"))
        (root / "deploy" / "aws" / "deploy_claim.py").write_text(_FAKE_CLAIM)
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python").symlink_to(sys.executable)
        (root / "Dockerfile").write_text("FROM scratch\n")
    return root / "deploy" / "aws" / "deploy-fargate.sh"


@pytest.fixture
def fake(tmp_path):
    d = tmp_path / "fake"
    (d / "bin").mkdir(parents=True)
    for name, body in (("aws", _FAKE_AWS), ("sleep", "#!/bin/sh\nexit 0\n")):
        p = d / "bin" / name
        p.write_text(body)
        p.chmod(0o755)
    return d


def run(fake, script, *args, ssm=(), image=True, required=True, **env):
    """The script against the stand-ins. A full deploy runs from tree(), finds REQUIRED_NOW in SSM (unless required is
    False) and names the stand-in registry's image (unless it names one itself, settles, or image is False)."""
    if script == DEPLOY:
        script = tree(fake)
        ssm = list(ssm) + ([n for n in REQUIRED_NOW if n not in ssm] if required else [])
        if image and not {"--build", "--image", "--settle"} & set(args):
            args = (*args, "--image", IMAGE_DIGEST)
        env = {"LEGACY_PAUSE": "0", **env}
        if not (fake / "bin" / "git").exists():
            (fake / "bin" / "git").write_text(_FAKE_GIT)
            (fake / "bin" / "git").chmod(0o755)
    e = {"PATH": f"{fake / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(fake), "FAKE_SSM": ",".join(ssm),
         "HOME": os.environ.get("HOME", "/tmp"), **env}
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env=e)


def calls(fake):
    path = fake / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def task_secrets(fake):
    td = json.loads((fake / "taskdef.json").read_text())
    return [s["name"] for s in td["containerDefinitions"][0]["secrets"]]


def preflight_reads(fake):
    return [c[c.index("--name") + 1].split("/")[-1] for c in calls(fake) if c[:2] == ["ssm", "get-parameter"]]


# --- clause 2: the app gets only the secrets it uses ------------------------------------------------------

def test_the_app_gets_openais_key_and_no_unused_provider_key(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS)  # the unused keys are not even in SSM
    assert r.returncode == 0, r.stderr
    assert task_secrets(fake) == BASE + REQUIRED_NOW + AGENTS
    assert preflight_reads(fake) == BASE + ["CONTROL_SECRET"]  # only what it gives; the TLS pair by its metadata, never its value
    assert not set(UNUSED) & set(task_secrets(fake))


@pytest.mark.parametrize("provider, key", [("dashscope", "DASHSCOPE_API_KEY"), ("redpill", "REDPILL_API_KEY"),
                                           ("moonshot", "MOONSHOT_API_KEY"), ("platform", "COLDVAULT_API_KEY")])
def test_another_agent_provider_adds_only_its_own_key(fake, provider, key):
    r = run(fake, DEPLOY, ssm=BASE + [key], AGENT_PROVIDER=provider, AGENT_MODEL="some-model")
    assert r.returncode == 0, r.stderr
    assert task_secrets(fake) == BASE + [key] + REQUIRED_NOW  # OpenAI's key stays: the vision checks call OpenAI directly
    assert preflight_reads(fake) == BASE + [key] + ["CONTROL_SECRET"]


def test_a_missing_key_of_the_configured_provider_stops_the_deploy(fake):
    r = run(fake, DEPLOY, ssm=BASE, AGENT_PROVIDER="dashscope", AGENT_MODEL="qwen")
    assert r.returncode != 0 and "SSM /testrobin/DASHSCOPE_API_KEY" in r.stderr
    assert not (fake / "taskdef.json").exists()


def test_an_unknown_provider_stops_the_deploy_before_any_aws_call(fake):
    r = run(fake, DEPLOY, ssm=BASE, AGENT_PROVIDER="nobody", AGENT_MODEL="x")
    assert r.returncode != 0 and "is not a provider TestRobin knows" in r.stderr
    assert calls(fake) == []


def test_the_task_definition_is_valid_json_with_the_mcp_and_a2a_settings_last(fake):
    assert run(fake, DEPLOY, ssm=BASE + AGENTS).returncode == 0
    td = json.loads((fake / "taskdef.json").read_text())
    entries = td["containerDefinitions"][0]["secrets"]
    assert all(s["valueFrom"] == f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/testrobin/{s['name']}" for s in entries)
    assert [s["name"] for s in entries][-3:] == AGENTS


# --- clause 3: the start role reads and decrypts TestRobin's own settings only ------------------------------

def test_the_policy_reads_and_decrypts_only_testrobins_own_parameters(fake):
    r = run(fake, POLICY, "--print")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    read, decrypt = doc["Statement"]
    assert read == {"Effect": "Allow", "Action": ["ssm:GetParameters", "ssm:GetParameter"], "Resource": OWN + "*"}
    assert decrypt["Action"] == ["kms:Decrypt"] and decrypt["Condition"] == {
        "StringEquals": {"kms:ViaService": "ssm.us-east-2.amazonaws.com"},
        "StringLike": {"kms:EncryptionContext:PARAMETER_ARN": OWN + "*"}}
    assert [c[:2] for c in calls(fake)] == [["sts", "get-caller-identity"]]  # --print changes nothing


def test_the_policy_is_set_read_back_and_proved(fake):
    r = run(fake, POLICY, POLICY_PAUSE="0")
    assert r.returncode == 0, r.stderr
    assert "proved with IAM's simulator" in r.stdout
    put = [c for c in calls(fake) if c[:2] == ["iam", "put-role-policy"]]
    assert len(put) == 1 and put[0][put[0].index("--role-name") + 1] == "testrobin-exec-role"
    assert put[0][put[0].index("--policy-name") + 1] == "testrobin-ssm-read"
    assert {c[:2][1] for c in calls(fake) if c[0] == "iam"} == {"put-role-policy", "get-role-policy",
                                                                 "simulate-principal-policy"}  # nothing else


def test_the_simulator_catches_a_role_that_can_decrypt_other_parameters(fake):
    # The policy the role had before REQ-597: decrypt through SSM for any parameter. The proof must fail.
    r = run(fake, POLICY, POLICY_PAUSE="0", POLICY_TRIES="2", FAKE_OLD="1")
    assert r.returncode != 0 and "limited to testrobin's own settings" in r.stderr


@pytest.mark.parametrize("mode", ["error", "none", "unknown"])
@pytest.mark.parametrize("broad", [True, False], ids=["broad role", "own-settings role"])
def test_a_failed_or_unclear_simulation_never_counts_as_a_denial(fake, mode, broad):
    # The checks for what must be denied fail, give no decision or an unknown one. Even
    # with a role that can still decrypt other parameters, the script must never call that a proof.
    env = {"POLICY_PAUSE": "0", "POLICY_TRIES": "2", "FAKE_SIM_FAIL": mode}
    if broad:
        env["FAKE_OLD"] = "1"
    r = run(fake, POLICY, **env)
    assert r.returncode != 0 and "proved" not in r.stdout
    assert "limited to testrobin's own settings" in r.stderr


@pytest.mark.parametrize("mode", ["error", "none", "unknown", "explicit"])
def test_a_failed_or_unclear_simulation_of_what_must_be_allowed_stops_too(fake, mode):
    r = run(fake, POLICY, POLICY_PAUSE="0", POLICY_TRIES="2", FAKE_SIM_FAIL_POSITIVE=mode)
    assert r.returncode != 0 and "proved" not in r.stdout


def test_an_explicit_denial_counts_as_a_denial(fake):
    r = run(fake, POLICY, POLICY_PAUSE="0", FAKE_SIM_FAIL="explicit")
    assert r.returncode == 0 and "proved with IAM's simulator" in r.stdout


def test_a_policy_that_reads_back_different_stops(fake):
    r = run(fake, POLICY, POLICY_PAUSE="0", FAKE_TAMPER="1")
    assert r.returncode != 0 and "is not the policy just set" in r.stderr
