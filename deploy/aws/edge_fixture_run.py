"""REQ-594 clause 6, step 6 part 3, the disposable half (the step 6 plan, section 3): the
run's own resources, made and removed again.

make edge-fixture ARGS=--create   makes, for one run: a role that may write its own log and nothing else (proved with
                                  IAM's simulator), a log group, the inert fixture function (deploy/aws/edge_fixture)
                                  with a function URL (AWS_IAM), an origin access control for it, and ONE CloudFront
                                  distribution without an alternate name in front of it, with no custom error response
                                  yet (the unmapped phase), and the distribution's two rights on the function
make edge-fixture ARGS=--status   what the run's record holds and what AWS shows for each resource; reads only
make edge-fixture ARGS=--remove   takes all of it away again, by dependency
The trials (the unmapped phase, the three mappings, the mapped phase, the flip) are the next change.

Nothing here touches app.testrobin.ai, its distribution, its functions, its table, DNS or the app. The function reads
no table and calls no service; its role is proved to allow nothing but its own log.

The rules it keeps:
- Every resource carries the run's id in its name (the distribution in its caller reference and comment), and the run
  and each resource are in the record (~/.testrobin/edge-fixture.json) BEFORE the request that makes it. A name is
  what makes a repeated create harmless: the services refuse a second role, function, URL, permission statement or
  access control of that name, and CloudFront gives the same distribution back for the same caller reference. So
  --create can be run again after any interruption: it reads each resource by its name and makes only what is missing.
- Nothing is adopted: a resource is the run's only when the record names it; --remove without a record does nothing.
- What was made is verified, not assumed: the function's code hash against the package that was built (the fixture's
  pinned page), its environment's run id, its role; the URL's auth type; the role's policy read back and simulated;
  the distribution's configuration compared with the one intended, key by key, and found without an alternate name,
  a web ACL or another origin.
- --remove goes by dependency and counts a resource gone only on the service's own "does not exist" for a read after
  the delete: the distribution is disabled, waited for, deleted; then the permissions, the URL, the function, the log
  group, the role's policy, the role, the access control. It can be run again after any interruption. What is not
  shown gone stays in the record and the command ends as not done.
- --status writes nothing.
What stays as it is, said plainly: a create whose answer was lost can arrive after a --remove found nothing; it would
carry this run's name, --status shows it, and --remove takes it away.
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


aws_ = _load("cutover_barrier", HERE / "cutover_barrier.py")
fixture_ = _load("edge_fixture", HERE / "edge_fixture" / "fixture.py")
Refused, REGION = aws_.Refused, aws_.REGION
PAGE = HERE / "waking-page" / "index.html"
STATE = Path.home() / ".testrobin" / "edge-fixture.json"
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"           # CloudFront's managed policy "CachingDisabled", as the cutover uses
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"     # the origin request policy the wake route uses
ORIGIN_ID, PAGE_PATH = "fixture", "/_wake/page"
DENIED = ("dynamodb:GetItem", "dynamodb:PutItem", "ecs:UpdateService", "route53:ChangeResourceRecordSets", "ssm:GetParameter",
          "lambda:InvokeFunction", "cloudfront:UpdateDistribution", "s3:GetObject", "iam:PassRole", "logs:CreateLogGroup")
ROLE_TRIES, PAUSE, DEPLOY_SECONDS, DEPLOY_PAUSE = 12, 5.0, 1200.0, 15.0
USAGE = "usage: edge_fixture_run.py --create | --status | --remove   (make edge-fixture ARGS=...)"


def say(text):
    print(text, flush=True)


def code_of(err, operation):
    return aws_.code_of(err, operation)


def read(operation, missing, *args):
    """One read as JSON: the answer, or None when the service itself says the thing does not exist (`missing` are its
    codes for that). Anything else that is not an answer is a refusal."""
    rc, out, err = aws_.aws(*args, "--output", "json")
    if rc == 0:
        try:
            answer = json.loads(out) if out.strip() else {}
        except ValueError:
            answer = None
        if isinstance(answer, dict):
            return answer
        raise Refused(f"{operation}: the answer is not a JSON object")
    if code_of(err, operation) in missing:
        return None
    raise Refused(f"{operation} failed ({aws_.first_line(err)})")


def call(operation, accept, *args):
    """One change: "done", or one of `accept` (the service's codes that mean it is already so). Anything else raises."""
    rc, out, err = aws_.aws(*args, "--output", "json")
    if rc == 0:
        return "done", out
    code = code_of(err, operation)
    if code in accept:
        return code, ""
    raise Refused(f"{operation} failed ({aws_.first_line(err)})")


def load():
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Refused(f"the run's record {STATE} cannot be read; nothing was changed") from None
    if not isinstance(state, dict) or not isinstance(state.get("resources"), dict) or not isinstance(state.get("run"), str):
        raise Refused(f"the run's record {STATE} is not this command's; nothing was changed")
    return state


def save(state):
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    part = STATE.with_suffix(f".{os.getpid()}.part")
    part.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(part, STATE)


def note(state, key, **facts):
    """Write a resource's facts into the record before going on."""
    state["resources"][key] = {**state["resources"].get(key, {}), **facts}
    save(state)


def names(run):
    name = f"testrobin-edge-fixture-{run}"
    return {"name": name, "log": f"/aws/lambda/{name}", "reference": f"edge-fixture-{run}", "comment": f"REQ-594 edge fixture {run} (disposable)"}


def package():
    """(zip bytes, facts) of the function's code: the reviewed page, neutered, and the fixture's own file."""
    try:
        return fixture_.package(PAGE.read_bytes(), (HERE / "edge_fixture" / "fixture.py").read_bytes())
    except ValueError as stop:
        raise Refused(str(stop)) from None


def account():
    found = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    if not isinstance(found, str) or not found.isdigit() or len(found) != 12:
        raise Refused("the account did not read as twelve digits")
    return found


def policy(n, acct):
    return {"Version": "2012-10-17", "Statement": [{"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                                     "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:{n['log']}:*"}]}


def ensure_role(state, n, acct):
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
    note(state, "role", name=n["name"])
    if read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) is None:
        call("CreateRole", ("EntityAlreadyExists",), "iam", "create-role", "--role-name", n["name"], "--assume-role-policy-document", json.dumps(trust),
             "--description", n["comment"])
    wanted = policy(n, acct)
    call("PutRolePolicy", (), "iam", "put-role-policy", "--role-name", n["name"], "--policy-name", n["name"], "--policy-document", json.dumps(wanted))
    role = read("GetRole", (), "iam", "get-role", "--role-name", n["name"])["Role"]
    got = read("GetRolePolicy", (), "iam", "get-role-policy", "--role-name", n["name"], "--policy-name", n["name"]).get("PolicyDocument")
    listed = read("ListRolePolicies", (), "iam", "list-role-policies", "--role-name", n["name"]).get("PolicyNames")
    attached = read("ListAttachedRolePolicies", (), "iam", "list-attached-role-policies", "--role-name", n["name"]).get("AttachedPolicies")
    if got != wanted or listed != [n["name"]] or attached != [] or role.get("AssumeRolePolicyDocument") != trust:
        raise Refused("the role does not read back as made: its trust, its one inline policy and no attached policy")
    for _ in range(ROLE_TRIES):                        # IAM's simulator can lag behind a role that was just made
        answer = read("SimulatePrincipalPolicy", ("NoSuchEntity",), "iam", "simulate-principal-policy", "--policy-source-arn", role["Arn"],
                      "--action-names", *DENIED, "--resource-arns", "*")
        results = {r.get("EvalActionName"): r.get("EvalDecision") for r in (answer or {}).get("EvaluationResults") or []}
        if set(results) == set(DENIED) and all(d == "implicitDeny" for d in results.values()):
            note(state, "role", arn=role["Arn"], proved=True)
            return role["Arn"]
        if answer is not None and set(results) == set(DENIED):
            raise Refused(f"the role is NOT limited to its own log: {sorted(a for a, d in results.items() if d != 'implicitDeny')}")
        time.sleep(PAUSE)
    raise Refused("IAM's simulator did not answer for the new role; run this again")


def ensure_log(state, n):
    note(state, "log", name=n["log"])
    call("CreateLogGroup", ("ResourceAlreadyExistsException",), "logs", "create-log-group", "--log-group-name", n["log"])
    call("PutRetentionPolicy", (), "logs", "put-retention-policy", "--log-group-name", n["log"], "--retention-in-days", "7")


def function_facts(n):
    return read("GetFunctionConfiguration", ("ResourceNotFoundException",), "lambda", "get-function-configuration", "--function-name", n["name"])


def ensure_function(state, n, role, zipped, facts):
    digest = base64.b64encode(hashlib.sha256(zipped).digest()).decode()
    note(state, "function", name=n["name"], code_sha256=digest, package=facts)
    if function_facts(n) is None:
        folder = tempfile.mkdtemp(prefix="edge-fixture-")
        try:
            path = Path(folder) / "fixture.zip"
            path.write_bytes(zipped)
            for attempt in range(ROLE_TRIES):          # a role that was just made cannot be assumed for some seconds
                rc, _, err = aws_.aws("lambda", "create-function", "--function-name", n["name"], "--runtime", "python3.13", "--handler", "fixture.handler",
                                      "--role", role, "--timeout", "10", "--memory-size", "128", "--architectures", "arm64",
                                      "--environment", json.dumps({"Variables": {"FIXTURE_RUN": state["run"]}}), "--zip-file", f"fileb://{path}", "--output", "json")
                if rc == 0 or code_of(err, "CreateFunction") == "ResourceConflictException":
                    break
                if "cannot be assumed" not in err:
                    raise Refused(f"CreateFunction failed ({aws_.first_line(err)})")
                time.sleep(PAUSE)
            else:
                raise Refused("the function could not be created: its role could still not be assumed; run this again")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    for _ in range(ROLE_TRIES):
        got = function_facts(n)
        if got and got.get("State") == "Active" and got.get("LastUpdateStatus") in ("Successful", None):
            break
        time.sleep(PAUSE)
    else:
        raise Refused("the function did not become active; run this again")
    if (got.get("CodeSha256") != digest or (got.get("Environment") or {}).get("Variables") != {"FIXTURE_RUN": state["run"]} or got.get("Role") != role
            or got.get("Handler") != "fixture.handler" or got.get("Runtime") != "python3.13"):
        raise Refused("the function is not the one this run packaged (its code hash, run id, role, handler or runtime differ); nothing is updated here")
    note(state, "function", arn=got["FunctionArn"], verified=True)
    return got["FunctionArn"]


def ensure_url(state, n):
    note(state, "url", function=n["name"])
    got = read("GetFunctionUrlConfig", ("ResourceNotFoundException",), "lambda", "get-function-url-config", "--function-name", n["name"])
    if got is None:
        call("CreateFunctionUrlConfig", ("ResourceConflictException",), "lambda", "create-function-url-config", "--function-name", n["name"], "--auth-type", "AWS_IAM")
        got = read("GetFunctionUrlConfig", (), "lambda", "get-function-url-config", "--function-name", n["name"])
    url = str(got.get("FunctionUrl", ""))
    host = url.removeprefix("https://").rstrip("/")
    if got.get("AuthType") != "AWS_IAM" or not url.startswith("https://") or not host.endswith(f".lambda-url.{REGION}.on.aws"):
        raise Refused("the function's URL is not an AWS_IAM function URL of this region")
    note(state, "url", host=host)
    return host


def access_controls():
    listing = aws_.asked("the origin access controls", "cloudfront", "list-origin-access-controls", "--no-paginate").get("OriginAccessControlList")
    if not isinstance(listing, dict) or listing.get("IsTruncated") is not False:
        raise Refused("the listing of origin access controls is not whole")
    return listing.get("Items") or []


def ensure_oac(state, n):
    note(state, "oac", name=n["name"])
    found = [o for o in access_controls() if o.get("Name") == n["name"]]
    if not found:
        config = {"Name": n["name"], "Description": n["comment"], "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
        call("CreateOriginAccessControl", ("OriginAccessControlAlreadyExists",), "cloudfront", "create-origin-access-control", "--origin-access-control-config", json.dumps(config))
        found = [o for o in access_controls() if o.get("Name") == n["name"]]
    if len(found) != 1 or (found[0].get("SigningProtocol"), found[0].get("SigningBehavior"), found[0].get("OriginAccessControlOriginType")) != ("sigv4", "always", "lambda"):
        raise Refused("the origin access control did not read as one sigv4, always-signing control for a function")
    note(state, "oac", id=found[0]["Id"])
    return found[0]["Id"]


def behaviour(**more):
    methods = {"Quantity": 2, "Items": ["HEAD", "GET"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}}
    return {"TargetOriginId": ORIGIN_ID, "ViewerProtocolPolicy": "redirect-to-https", "AllowedMethods": methods, "CachePolicyId": CACHING_DISABLED,
            "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST, "Compress": False, "SmoothStreaming": False, "FieldLevelEncryptionId": "",
            "LambdaFunctionAssociations": {"Quantity": 0}, "FunctionAssociations": {"Quantity": 0}, **more}


def intended(n, host, oac, errors=()):
    """The distribution's whole configuration. `errors` are the codes that get the custom error response (none in the
    unmapped phase)."""
    mapped = [{"ErrorCode": code, "ResponsePagePath": PAGE_PATH, "ResponseCode": "503", "ErrorCachingMinTTL": 0} for code in errors]
    return {"CallerReference": n["reference"], "Comment": n["comment"], "Enabled": True, "Aliases": {"Quantity": 0},
            "Origins": {"Quantity": 1, "Items": [{
                "Id": ORIGIN_ID, "DomainName": host, "OriginPath": "", "CustomHeaders": {"Quantity": 0},
                "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                       "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]}, "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5},
                "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False}, "OriginAccessControlId": oac}]},
            "DefaultCacheBehavior": behaviour(),
            "CacheBehaviors": {"Quantity": 1, "Items": [behaviour(PathPattern=PAGE_PATH)]},
            "CustomErrorResponses": {"Quantity": len(mapped), **({"Items": mapped} if mapped else {})},
            "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
            "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}}, "WebACLId": "", "HttpVersion": "http2and3",
            "IsIPV6Enabled": True, "PriceClass": "PriceClass_All", "DefaultRootObject": "",
            "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""}}


def differs(want, got, path="config"):
    """The paths at which `got` does not hold what `want` names. Lists are compared whole and in order, but for the two
    method lists, which CloudFront gives back in an order of its own. What `got` holds beyond `want` is not judged here."""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [path]
        return [p for key, value in want.items() for p in differs(value, got.get(key), f"{path}.{key}")]
    if isinstance(want, list) and isinstance(got, list) and path.endswith("Methods.Items"):
        return [] if sorted(want) == sorted(got) else [path]
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        return [p for i, (w, g) in enumerate(zip(want, got)) for p in differs(w, g, f"{path}[{i}]")]
    return [] if want == got else [path]


def distribution(ident):
    """(status, ETag, configuration, ARN) of a distribution, or None when CloudFront says it does not exist."""
    answer = read("GetDistribution", ("NoSuchDistribution",), "cloudfront", "get-distribution", "--id", ident)
    if answer is None:
        return None
    try:
        one = answer["Distribution"]
        return one["Status"], answer["ETag"], one["DistributionConfig"], one["ARN"], one["DomainName"]
    except (KeyError, TypeError):
        raise Refused("the distribution did not read with its status, ETag, configuration, ARN and domain name") from None


def find_distribution(n):
    listing = aws_.asked("the distributions", "cloudfront", "list-distributions", "--no-paginate").get("DistributionList")
    if not isinstance(listing, dict) or listing.get("IsTruncated") is not False:
        raise Refused("the listing of distributions is not whole")
    found = [d.get("Id") for d in listing.get("Items") or [] if isinstance(d, dict) and d.get("Comment") == n["comment"]]
    if len(found) > 1:
        raise Refused(f"{len(found)} distributions carry this run's comment")
    return found[0] if found else None


def put_config(operation, config, *args):
    """A CloudFront call whose configuration goes in as a file of this user's own."""
    folder = tempfile.mkdtemp(prefix="edge-fixture-")
    try:
        path = Path(folder) / "config.json"
        path.write_text(json.dumps(config))
        return call(operation, (), "cloudfront", *args, "--distribution-config", f"file://{path}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def verified(n, ident, want):
    status, etag, config, arn, domain = distribution(ident)
    wrong = differs(want, config)
    if wrong or config["Origins"]["Quantity"] != 1 or config["CacheBehaviors"]["Quantity"] != 1 or config.get("WebACLId") or config["Aliases"]["Quantity"] != 0:
        raise Refused("the distribution is not the one intended: " + ", ".join(wrong[:8] or ["another origin, behaviour, alias or web ACL"]))
    return status, etag, config, arn, domain


def ensure_distribution(state, n, host, oac):
    want = intended(n, host, oac, tuple(state.get("mapped") or ()))
    note(state, "distribution", reference=n["reference"])
    ident = state["resources"]["distribution"].get("id") or find_distribution(n)
    if ident is None:
        _, out = put_config("CreateDistribution", want, "create-distribution")
        try:
            ident = json.loads(out)["Distribution"]["Id"]
        except (ValueError, KeyError, TypeError):
            ident = find_distribution(n)
        if not ident:
            raise Refused("the distribution's creation gave no id and it is not listed yet; run this again")
    note(state, "distribution", id=ident)
    _, _, _, arn, domain = verified(n, ident, want)
    note(state, "distribution", arn=arn, domain=domain)
    return ident, arn, domain


RIGHTS = {"cloudfront-url": ("lambda:InvokeFunctionUrl", "StringEquals", "lambda:FunctionUrlAuthType", "aws_iam"),
          "cloudfront-invoke": ("lambda:InvokeFunction", "Bool", "lambda:InvokedViaFunctionUrl", "true")}


def right(statement, sid, function_arn, dist_arn):
    """Whether a statement of the function's policy is exactly the distribution's right `sid`, as Lambda writes it."""
    action, kind, key, value = RIGHTS[sid]
    conditions = statement.get("Condition") or {}
    source = (conditions.get("ArnLike") or conditions.get("ArnEquals") or {}).get("AWS:SourceArn")
    return (statement.get("Effect") == "Allow" and statement.get("Principal") == {"Service": "cloudfront.amazonaws.com"}
            and statement.get("Action") == action and statement.get("Resource") == function_arn and source == dist_arn
            and str((conditions.get(kind) or {}).get(key)).lower() == value and set(conditions) == {kind, "ArnLike" if "ArnLike" in conditions else "ArnEquals"})


def statements(n):
    got = read("GetPolicy", ("ResourceNotFoundException",), "lambda", "get-policy", "--function-name", n["name"])
    if got is None:
        return {}
    try:
        return {s["Sid"]: s for s in json.loads(got["Policy"])["Statement"]}
    except (KeyError, TypeError, ValueError):
        raise Refused("the function's policy did not read as statements") from None


def ensure_permissions(state, n, function_arn, dist_arn):
    note(state, "permissions", function=n["name"])
    have = statements(n)
    if "cloudfront-url" not in have:
        call("AddPermission", ("ResourceConflictException",), "lambda", "add-permission", "--function-name", n["name"], "--statement-id", "cloudfront-url",
             "--action", "lambda:InvokeFunctionUrl", "--principal", "cloudfront.amazonaws.com", "--source-arn", dist_arn, "--function-url-auth-type", "AWS_IAM")
    if "cloudfront-invoke" not in have:
        call("AddPermission", ("ResourceConflictException",), "lambda", "add-permission", "--function-name", n["name"], "--statement-id", "cloudfront-invoke",
             "--action", "lambda:InvokeFunction", "--principal", "cloudfront.amazonaws.com", "--source-arn", dist_arn, "--invoked-via-function-url")
    have = statements(n)
    if set(have) != set(RIGHTS) or not all(right(have[sid], sid, function_arn, dist_arn) for sid in RIGHTS):
        raise Refused("the function's policy is not exactly the distribution's two rights (statements: " + ", ".join(sorted(have)) + ")")
    note(state, "permissions", verified=True)


def deployed(ident):
    end = time.monotonic() + DEPLOY_SECONDS
    while True:
        got = distribution(ident)
        if got is None:
            raise Refused("the distribution does not exist any more")
        if got[0] == "Deployed":
            return got
        if time.monotonic() >= end:
            raise Refused(f"the distribution is {got[0]}, not Deployed, after {DEPLOY_SECONDS:.0f} s; nothing is wrong by that alone: run this again")
        time.sleep(DEPLOY_PAUSE)


def create():
    state = load()
    zipped, facts = package()
    if state is None:
        state = {"run": secrets.token_hex(4), "began": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "resources": {}, "mapped": [], "removed": False}
        save(state)
    if state.get("removed"):
        raise Refused(f"the record {STATE} is of a run that was removed; move it aside to begin another run")
    n, acct = names(state["run"]), account()
    say(f"run {state['run']}: resources named {n['name']}; the fixture's page is {facts['page_bytes']} bytes, SHA-256 {facts['page_sha256']}")
    role = ensure_role(state, n, acct)
    say("the role allows its own log and nothing else: proved with IAM's simulator")
    ensure_log(state, n)
    function_arn = ensure_function(state, n, role, zipped, facts)
    say("the function is the packaged one (its code hash and run id read back)")
    host = ensure_url(state, n)
    oac = ensure_oac(state, n)
    ident, dist_arn, domain = ensure_distribution(state, n, host, oac)
    ensure_permissions(state, n, function_arn, dist_arn)
    say(f"the distribution {ident} ({domain}) is as intended, with no custom error response yet; waiting until it is Deployed")
    deployed(ident)
    verified(n, ident, intended(n, host, oac, tuple(state.get("mapped") or ())))
    state["created"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save(state)
    say(f"DONE: run {state['run']} is in place at https://{domain}/ (Deployed). The way back: make edge-fixture ARGS=--remove")
    return 0


def gone(operation, missing, *args):
    return read(operation, missing, *args) is None


def remove():
    state = load()
    if state is None:
        say(f"there is no record {STATE}: nothing is this command's to remove, and nothing is adopted by name")
        return 0
    n, res, left = names(state["run"]), state["resources"], []
    ident = res.get("distribution", {}).get("id") or (find_distribution(n) if "distribution" in res else None)
    if ident and distribution(ident) is not None:
        status, etag, config, _, _ = distribution(ident)
        if config.get("Enabled"):
            put_config("UpdateDistribution", dict(config, Enabled=False), "update-distribution", "--id", ident, "--if-match", etag)
            say(f"the distribution {ident} is disabled; waiting until that is Deployed")
        status, etag, config, _, _ = deployed(ident)
        if config.get("Enabled"):
            raise Refused("the distribution is Deployed and still enabled; run this again")
        call("DeleteDistribution", ("NoSuchDistribution",), "cloudfront", "delete-distribution", "--id", ident, "--if-match", etag)
    if ident and distribution(ident) is not None:
        left.append(f"the distribution {ident}")
    if left:                                           # nothing behind the distribution is taken away while it can still exist
        raise Refused("not removed: " + ", ".join(left) + "; nothing behind it was touched; run this again")
    if "permissions" in res or "function" in res:
        for sid in ("cloudfront-url", "cloudfront-invoke"):
            if sid in statements(n):
                call("RemovePermission", ("ResourceNotFoundException",), "lambda", "remove-permission", "--function-name", n["name"], "--statement-id", sid)
    if "url" in res:
        call("DeleteFunctionUrlConfig", ("ResourceNotFoundException",), "lambda", "delete-function-url-config", "--function-name", n["name"])
    if "function" in res:
        call("DeleteFunction", ("ResourceNotFoundException",), "lambda", "delete-function", "--function-name", n["name"])
        if function_facts(n) is not None:
            left.append(f"the function {n['name']}")
    if "log" in res:
        call("DeleteLogGroup", ("ResourceNotFoundException",), "logs", "delete-log-group", "--log-group-name", n["log"])
        groups = aws_.asked("the log groups", "logs", "describe-log-groups", "--log-group-name-prefix", n["log"]).get("logGroups")
        if not isinstance(groups, list) or any(g.get("logGroupName") == n["log"] for g in groups):
            left.append(f"the log group {n['log']}")
    if "role" in res:
        call("DeleteRolePolicy", ("NoSuchEntity",), "iam", "delete-role-policy", "--role-name", n["name"], "--policy-name", n["name"])
        call("DeleteRole", ("NoSuchEntity",), "iam", "delete-role", "--role-name", n["name"])
        if not gone("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]):
            left.append(f"the role {n['name']}")
    if "oac" in res:
        for control in [o for o in access_controls() if o.get("Name") == n["name"]]:
            got = read("GetOriginAccessControl", ("NoSuchOriginAccessControl",), "cloudfront", "get-origin-access-control", "--id", control["Id"])
            if got is not None:
                call("DeleteOriginAccessControl", ("NoSuchOriginAccessControl",), "cloudfront", "delete-origin-access-control", "--id", control["Id"], "--if-match", got["ETag"])
        if any(o.get("Name") == n["name"] for o in access_controls()):
            left.append(f"the origin access control {n['name']}")
    if left:
        raise Refused("not shown gone: " + ", ".join(left) + "; run this again")
    state.update(removed=True, removed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    save(state)
    say(f"REMOVED: run {state['run']}: the distribution, the permissions, the URL, the function, its log group, the role and the access control are gone, "
        "each by the service's own answer")
    return 0


def status():
    state = load()
    if state is None:
        say(f"there is no record {STATE}: no run")
        return 0
    n, res = names(state["run"]), state["resources"]
    say(f"run {state['run']}, begun {state['began']}; created {state.get('created')}; removed {state.get('removed')}; mapped codes {state.get('mapped')}")
    ident = res.get("distribution", {}).get("id")
    got = distribution(ident) if ident else None
    say(f"  distribution: {ident or 'none recorded'}: " + (f"{got[0]}, enabled {got[2].get('Enabled')}, {got[4]}, error responses {got[2]['CustomErrorResponses']['Quantity']}" if got else "does not exist"))
    facts = function_facts(n)
    say("  function: " + (f"{facts.get('State')}, code {facts.get('CodeSha256')}" if facts else "does not exist"))
    say("  role: " + ("there" if read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) else "does not exist"))
    say("  access control: " + ("there" if any(o.get("Name") == n["name"] for o in access_controls()) else "does not exist"))
    return 0


def main(argv):
    if len(argv) != 1 or argv[0] not in ("--create", "--status", "--remove"):
        print(USAGE, file=sys.stderr)
        return 1
    try:
        if argv[0] == "--status":
            return status()
        STATE.parent.mkdir(mode=0o700, exist_ok=True)
        with open(STATE.with_suffix(".lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused("another make edge-fixture is running; nothing was changed") from None
            return create() if argv[0] == "--create" else remove()
    except Refused as stop:
        say(f"NOT DONE: {stop}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
