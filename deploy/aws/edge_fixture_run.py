"""REQ-594 clause 6, step 6 part 3, the disposable half (the step 6 plan, section 3): the
run's own resources, made and removed again.

make edge-fixture ARGS=--create       makes, for one run: a role that may write its own log and nothing else, a log
                                      group, the inert fixture function (deploy/aws/edge_fixture) with a function URL
                                      (AWS_IAM), an origin access control for it, ONE CloudFront distribution without
                                      an alternate name in front of it, with no custom error response yet, and the
                                      distribution's two rights on the function
make edge-fixture ARGS=--status       the record, every resource it names as AWS shows it now, and what is unresolved
make edge-fixture ARGS=--remove       takes all of it away again, by dependency
make edge-fixture ARGS="--waive N"    an operator's waiver for one unanswered request (below)
make edge-fixture ARGS="--create --rehearsal"   the same resources for the edge tool's REHEARSAL (the edge contract v .6,
                                      section 12, the step 6 edge route design): its ONE
                                      distribution is setup-edge.py's template exactly (edge_fixture_shape.rehearsal_intended),
                                      at the fixture function as the load balancer's stand-in; the record holds the kind,
                                      this machine's identity and the run's own origin header value, made once
The trials are the next change. Nothing here touches app.testrobin.ai, its distribution, its functions, its table, DNS
or the app.
A rehearsal run (section 12.4): its --remove and --waive hold this tool's lock AND the edge tool's executor lock for the
whole run (always in that order). Starting a removal requires the edge tool's records of this run settled, the inhibitor
not set for this run and edge#route not held by an operation of this run (read as one snapshot), and the distribution
exactly the recorded alb configuration, Enabled; "retiring" is then journaled (whole, fsynced) before any mutation and
the edge tool binds the run no more. Resuming it admits only the recorded teardown states (that configuration Enabled,
the same disabled, or absent). The other entry points refuse a run of the other kind (the trials a rehearsal's).

The rules it keeps (the measurement tooling's, the parked measurement plan, sections 10
to 15):
- The run is bound to one account and region, written down before anything is made and read again before every
  change. A record of another account changes nothing.
- A request is one attempt (the CLI's own retries are off) and is in the record before it goes out. Its outcome is
  kept as what it was: done, refused by the service itself, or unknown. An unknown request is NEVER sent again, create,
  delete or update alike: a second one would make two requests that can each arrive, and no reading could say which of
  them it shows. It stays open until a reading is evidence about that one request:
  a create by finding what it made; a delete by its thing being gone; an update by its thing reading as the update
  asked, or by its target's id no longer existing. "Not there" settles no create and "still there" no delete: the
  command stops and is run again later. While a create is unanswered and its thing is not there, --remove takes
  nothing away that the thing would depend on. --remove says REMOVED only when no request of any kind is open.
- All of this assumes that nobody else makes or deletes things under the run's names. A thing of the run's that
  another actor deleted would let a late delete of the run's hit a later thing of that name; the tool cannot see that.
- When a request never arrives, an operator can WAIVE it (--waive N, fifteen minutes after it at the earliest; that
  time proves nothing, it keeps a waiver from being a reflex). A waiver is an accepted risk and not a resolution: the
  request stays in the record as unresolved, the command may then send another one for the same thing, and --remove's
  last line names every waived request, because each can still arrive and make or delete a thing of the run's name.
  Beside a waived request no reading settles anything of that kind for that thing: the second request is resolved
  only by the service's own answer to it, and unanswered it blocks like the first until it is waived too.
- A name is a plan, not ownership. A resource is the run's only with evidence: the record holds a request that can
  have made it (answered done, or not answered; a request the service refused made nothing and is no evidence),
  it reads exactly as this run would have made it, and from then on its own identity as the service gives it (the
  role's id, the function's ARN and code, the access control's id, the distribution's id) is in the record. Before any
  write to it and before every delete that identity is read again; another generation under the same name is foreign
  and is neither changed nor deleted. Nothing is repaired: what does not read as made is refused.
- "As intended" is a complete comparison (deploy/aws/config_compare.py): what the configuration holds beyond the
  intent is a difference, unless it is a named inactive default. The function may have no layer, no network, no file
  system and no other setting than the ones made here. "Done" needs one reading that is both as intended and Deployed.
- --remove goes by dependency, and each step waits for the one before it to be shown gone: the distribution disabled,
  Deployed, deleted and read as not existing; then its rights on the function; the URL; the function; and only then the
  log group and the role; the access control after the distribution. A removed run's record authorises nothing more:
  a second --remove sends nothing.
- --status writes nothing.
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
shape_ = _load("edge_fixture_shape", HERE / "edge_fixture_shape.py")     # what each resource must look like, exactly
Refused, REGION = aws_.Refused, aws_.REGION
CACHING_DISABLED, PAGE_PATH, TRUST, RIGHTS = shape_.CACHING_DISABLED, shape_.PAGE_PATH, shape_.TRUST, shape_.RIGHTS
policy, function_wrong, intended, differs, right = shape_.policy, shape_.function_wrong, shape_.intended, shape_.differs, shape_.right
PAGE = HERE / "waking-page" / "index.html"
STATE = Path.home() / ".testrobin" / "edge-fixture.json"
DENIED = ("dynamodb:GetItem", "dynamodb:PutItem", "ecs:UpdateService", "route53:ChangeResourceRecordSets", "ssm:GetParameter",
          "lambda:InvokeFunction", "cloudfront:UpdateDistribution", "s3:GetObject", "iam:PassRole", "logs:CreateLogGroup")
UNSURE = ("InternalFailure", "InternalError", "InternalServerError", "ServiceException", "ServiceUnavailable", "ServiceUnavailableException",
          "Throttling", "ThrottlingException", "TooManyRequestsException", "RequestTimeout", "RequestTimeoutException", "RequestExpired")
WAIVE_AFTER = 900.0                                 # seconds before a waiver is taken: it proves nothing, it keeps a waiver from being a reflex
WAIVER = "; an operator who accepts that it may still arrive can say so: make edge-fixture ARGS=\"--waive N\" (a waiver, not a resolution)"
ROLE_TRIES, PAUSE, DEPLOY_SECONDS, DEPLOY_PAUSE = 12, 5.0, 1200.0, 15.0
USAGE = 'usage: edge_fixture_run.py --create [--rehearsal] | --status | --remove | --waive N   (make edge-fixture ARGS=...)'
_EDGE = []


def edge():
    """The edge tool's pieces a rehearsal run needs (its executor lock, this machine's identity, the joint reading of
    edge#route and edge#inhibit and the settlement of its records: deploy/aws/edge_route.py), loaded once, only for one."""
    if not _EDGE:
        _EDGE.append(_load("edge_route_for_fixture", HERE / "edge_route.py"))
    return _EDGE[0]


def rehearsal(state):
    return isinstance(state, dict) and state.get("kind") == "rehearsal"


def own_machine(state):
    """Section 12.7: a rehearsal run's record is this machine's, or nothing is read of AWS and nothing written. A
    copied record holds only the other machine's locks: its removal could delete what the first machine still binds."""
    if rehearsal(state) and state.get("machine") != edge().machine():
        raise Refused(f"the rehearsal run {state.get('run')} was made on another machine" + ("" if state.get("machine") else " (its record names none)")
                      + ": only that machine creates, removes or waives it; nothing was read of AWS and nothing was changed")


def wanted_of(state, n, host, oac):
    """(the intended configuration, its complete comparison) by the run's kind."""
    if rehearsal(state):
        return shape_.rehearsal_intended(n, host, oac, state["header"]), shape_.rehearsal_differs
    return intended(n, host, oac, tuple(state.get("mapped") or ())), differs


def save_durable(state):
    """The record written whole and forced to disk with its folder (a rehearsal's retirement journal, section 12.4)."""
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    part = STATE.with_suffix(f".{os.getpid()}.part")
    with open(part, "w") as f:
        f.write(json.dumps(state, indent=1, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, STATE)
    fd = os.open(STATE.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def say(text):
    print(text, flush=True)


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Every aws call of this command is one attempt: the CLI's own retries are switched off for the whole process, reads
# included. And every call, reads and changes alike, goes through ONE function, aws_.aws: a test that replaces that one
# function has replaced all of them. (On 2026-12-01 a separate path for changes, which an older test's stand-in did not
# know, let ten real CreateRole requests through.)
os.environ["AWS_MAX_ATTEMPTS"] = "1"
os.environ["AWS_RETRY_MODE"] = "standard"


def once(*args):
    """One aws call as exactly one request: (exit status, out, err)."""
    return aws_.aws(*args, "--output", "json")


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
    if aws_.code_of(err, operation) in missing:
        return None
    raise Refused(f"{operation} failed ({aws_.first_line(err)})")


def load():
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Refused(f"the run's record {STATE} cannot be read; nothing was changed") from None
    if not isinstance(state, dict) or not isinstance(state.get("resources"), dict) or not isinstance(state.get("ops"), list) or not isinstance(state.get("run"), str):
        raise Refused(f"the run's record {STATE} is not this command's; nothing was changed")
    return state


def save(state):
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    part = STATE.with_suffix(f".{os.getpid()}.part")
    part.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(part, STATE)


def send(state, kind, resource, operation, *args):
    """One journalled request: its entry is saved before it goes out and its outcome after. Returns the entry:
    outcome "done" (with `out`), "refused" (the service's own code for this operation) or "unknown". A request of the
    same kind for the same thing that is still unanswered is NEVER sent again: what it did is looked for."""
    held = blocking(state, resource, kind)
    if held:
        raise Refused(f"request {held[0]['seq']} ({held[0]['operation']} of {held[0]['at']}) is unanswered: it can still arrive, and it is not sent again. "
                      "Nothing was sent. Run this again later: what it did is looked for" + WAIVER.replace(" N", f" {held[0]['seq']}"))
    op = {"seq": len(state["ops"]) + 1, "kind": kind, "resource": resource, "operation": operation, "at": stamp(), "epoch": time.time(), "outcome": "sending"}
    state["ops"].append(op)
    save(state)
    rc, out, err = once(*args)
    code = aws_.code_of(err, operation) if rc != 0 else None
    op["outcome"] = "done" if rc == 0 else "refused" if code and code not in UNSURE else "unknown"
    op["detail"] = None if rc == 0 else code or aws_.first_line(err)
    save(state)
    return dict(op, out=out)


def open_ops(state, resource=None, kind=None):
    """The requests whose outcome is not known and that no evidence about THAT request has settled. A waived one
    stays among them: a waiver resolves nothing."""
    return [o for o in state["ops"] if o["outcome"] in ("sending", "unknown") and not o.get("settled")
            and resource in (None, o["resource"]) and kind in (None, o["kind"])]


def blocking(state, resource=None, kind=None):
    """The unresolved requests no operator has waived: they stop a second request of their kind and a REMOVED."""
    return [o for o in open_ops(state, resource, kind) if not o.get("waived")]


def settle(state, resource, kind, how):
    """A READING as evidence about the one unanswered request of this kind for this thing. It is evidence only while
    that request is the only one that can explain it. Once a request of this kind for this thing was waived, a second
    one was allowed beside it, and no reading can say which of the two it shows: then
    nothing is settled by reading, the waived request stays unresolved, and the other one is resolved only by its own
    answer from the service; unanswered, it keeps blocking until an operator waives it too."""
    if [o for o in open_ops(state, resource, kind) if o.get("waived")]:
        return
    for op in open_ops(state, resource, kind):           # none of them is waived here
        op["settled"] = how
    save(state)


def made_by_us(state, resource):
    """Whether the record holds a create request for the resource that can have made it (answered done, or not
    answered): the evidence without which a thing found under the run's name is not the run's. A request the service
    refused made nothing and is no such evidence."""
    return any(o["resource"] == resource and o["kind"] == "create" and o["outcome"] != "refused" for o in state["ops"])


names = shape_.names                    # one naming rule for the tool and the rehearsal binding's reading of its record


def package():
    try:
        return fixture_.package(PAGE.read_bytes(), (HERE / "edge_fixture" / "fixture.py").read_bytes())
    except ValueError as stop:
        raise Refused(str(stop)) from None


def bound(state):
    """The record's account and region are the caller's, or nothing is changed."""
    found = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    if not isinstance(found, str) or not found.isdigit() or len(found) != 12:
        raise Refused("the account did not read as twelve digits")
    if state is not None and (state.get("account"), state.get("region")) != (found, REGION):
        raise Refused(f"the run's record is of account {state.get('account')} in {state.get('region')}, and this caller is {found} in {REGION}; nothing was changed")
    return found


def want(state, resource, absent, operation, *args):
    """Make a named thing exist: its create is sent when it is not there (and send refuses when an earlier create for
    it is unanswered). A refusal, "already exists" included, made nothing of this run's and stops the command. Never
    called for a thing that reads as present without this run's create."""
    if not absent:
        return None
    op = send(state, "create", resource, operation, *args)
    if op["outcome"] == "refused":
        raise Refused(f"{operation} was refused ({op['detail']}); nothing further was changed")
    return op


def ensure_role(state, n, acct):
    got = read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"])
    if got is not None and not made_by_us(state, "role"):
        raise Refused(f"a role named {n['name']} exists and this run's record holds no request that made it: it is not the run's; nothing was changed")
    want(state, "role", got is None, "CreateRole", "iam", "create-role", "--role-name", n["name"], "--assume-role-policy-document", json.dumps(TRUST), "--description", n["comment"])
    role = (read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) or {}).get("Role")
    if role is None:
        raise Refused("the role is not there after its create (its outcome is in the record); run this again")
    known = state["resources"].get("role", {}).get("id")
    if role.get("AssumeRolePolicyDocument") != TRUST or role.get("Description") != n["comment"] or (known and role.get("RoleId") != known):
        raise Refused("the role under the run's name is not the one this run made (its trust, its description or its id differ); nothing was changed")
    state["resources"]["role"] = {"name": n["name"], "id": role["RoleId"], "arn": role["Arn"]}
    settle(state, "role", "create", "found with this run's trust and description")
    wanted = policy(n, acct)
    listed = read("ListRolePolicies", (), "iam", "list-role-policies", "--role-name", n["name"]).get("PolicyNames")
    attached = read("ListAttachedRolePolicies", (), "iam", "list-attached-role-policies", "--role-name", n["name"]).get("AttachedPolicies")
    if attached != [] or listed not in ([], [n["name"]]):
        raise Refused("the role holds a policy this run did not put there; nothing was changed")
    if listed == []:                                   # written only onto the verified role, and only when it has none
        op = send(state, "create", "role-policy", "PutRolePolicy", "iam", "put-role-policy", "--role-name", n["name"], "--policy-name", n["name"], "--policy-document", json.dumps(wanted))
        if op["outcome"] == "refused":
            raise Refused(f"PutRolePolicy was refused ({op['detail']})")
    got = read("GetRolePolicy", ("NoSuchEntity",), "iam", "get-role-policy", "--role-name", n["name"], "--policy-name", n["name"])
    if got is None or got.get("PolicyDocument") != wanted:
        raise Refused("the role's policy is not the one this run writes (it is not repaired); run --status")
    settle(state, "role-policy", "create", "read back as written")
    for _ in range(ROLE_TRIES):                        # IAM's simulator can lag behind a role that was just made
        answer = read("SimulatePrincipalPolicy", ("NoSuchEntity",), "iam", "simulate-principal-policy", "--policy-source-arn", role["Arn"],
                      "--action-names", *DENIED, "--resource-arns", "*")
        results = {r.get("EvalActionName"): r.get("EvalDecision") for r in (answer or {}).get("EvaluationResults") or []}
        if set(results) == set(DENIED) and all(d == "implicitDeny" for d in results.values()):
            return role["Arn"]
        if answer is not None and set(results) == set(DENIED):
            raise Refused(f"the role is NOT limited to its own log: {sorted(a for a, d in results.items() if d != 'implicitDeny')}")
        time.sleep(PAUSE)
    raise Refused("IAM's simulator did not answer for the new role; run this again")


def log_group(n):
    groups = aws_.asked("the log groups", "logs", "describe-log-groups", "--log-group-name-prefix", n["log"]).get("logGroups")
    if not isinstance(groups, list):
        raise Refused("the log groups did not read as a list")
    found = [g for g in groups if isinstance(g, dict) and g.get("logGroupName") == n["log"]]
    return found[0] if found else None


def ensure_log(state, n):
    got = log_group(n)
    if got is not None and not made_by_us(state, "log"):
        raise Refused(f"a log group named {n['log']} exists and this run's record holds no request that made it; nothing was changed")
    want(state, "log", got is None, "CreateLogGroup", "logs", "create-log-group", "--log-group-name", n["log"])
    got = log_group(n)
    known = state["resources"].get("log", {}).get("created")
    if got is None or (known and got.get("creationTime") != known):
        raise Refused("the log group is not there after its create, or is another one than this run's; run this again")
    state["resources"]["log"] = {"name": n["log"], "created": got.get("creationTime")}
    settle(state, "log", "create", "found")
    if got.get("retentionInDays") == 7:
        settle(state, "log", "update", "read with seven days of retention")
    else:
        op = send(state, "update", "log", "PutRetentionPolicy", "logs", "put-retention-policy", "--log-group-name", n["log"], "--retention-in-days", "7")
        if op["outcome"] != "done":
            raise Refused(f"the log group's retention was not set ({op['outcome']}: {op['detail']}); run this again")


def function_facts(n):
    return read("GetFunctionConfiguration", ("ResourceNotFoundException",), "lambda", "get-function-configuration", "--function-name", n["name"])


def ensure_function(state, n, role, zipped, facts):
    digest = base64.b64encode(hashlib.sha256(zipped).digest()).decode()
    got = function_facts(n)
    if got is not None and not made_by_us(state, "function"):
        raise Refused(f"a function named {n['name']} exists and this run's record holds no request that made it; nothing was changed")
    if got is None:
        folder = tempfile.mkdtemp(prefix="edge-fixture-")
        try:
            path = Path(folder) / "fixture.zip"
            path.write_bytes(zipped)
            for _ in range(ROLE_TRIES):                # a role that was just made cannot be assumed for some seconds
                op = send(state, "create", "function", "CreateFunction", "lambda", "create-function", "--function-name", n["name"], "--runtime", "python3.13",
                          "--handler", "fixture.handler", "--role", role, "--timeout", "10", "--memory-size", "128", "--architectures", "arm64",
                          "--environment", json.dumps({"Variables": {"FIXTURE_RUN": state["run"]}}), "--zip-file", f"fileb://{path}")
                if op["outcome"] != "refused" or op["detail"] != "InvalidParameterValueException":
                    break
                time.sleep(PAUSE)                      # that refusal made nothing; the next request is a new one
            if op["outcome"] == "refused":
                raise Refused(f"CreateFunction was refused ({op['detail']}); run this again")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    for _ in range(ROLE_TRIES):
        got = function_facts(n)
        if got and got.get("State") == "Active" and got.get("LastUpdateStatus") in ("Successful", None):
            break
        time.sleep(PAUSE)
    else:
        raise Refused("the function is not there and active after its create (its outcome is in the record); run this again")
    wrong = function_wrong(got, state["run"], digest, role)
    if wrong:
        raise Refused("the function is not the one this run packaged and made (" + ", ".join(wrong) + "); nothing is updated or repaired")
    # Its identity is its ARN with this run's code and run id. (Its revision id is not used: the service may renew that
    # when a permission is added, and an identity that drifts by itself would block the run's own removal.)
    state["resources"]["function"] = {"name": n["name"], "arn": got["FunctionArn"], "code_sha256": digest, "last_modified": got.get("LastModified"), "package": facts}
    settle(state, "function", "create", "found with this run's code and run id")
    return got["FunctionArn"]


def url_facts(n):
    return read("GetFunctionUrlConfig", ("ResourceNotFoundException",), "lambda", "get-function-url-config", "--function-name", n["name"])


def ensure_url(state, n):
    got = url_facts(n)
    if got is not None and not made_by_us(state, "url"):
        raise Refused("the run's function has a URL and this run's record holds no request that made it; nothing was changed")
    want(state, "url", got is None, "CreateFunctionUrlConfig", "lambda", "create-function-url-config", "--function-name", n["name"], "--auth-type", "AWS_IAM")
    got = url_facts(n)
    if got is None:
        raise Refused("the function's URL is not there after its create; run this again")
    url = str(got.get("FunctionUrl", ""))
    host = url.removeprefix("https://").rstrip("/")
    known = state["resources"].get("url", {}).get("host")
    if (got.get("AuthType") != "AWS_IAM" or got.get("InvokeMode", "BUFFERED") != "BUFFERED" or got.get("Cors") or not url.startswith("https://")
            or not host.endswith(f".lambda-url.{REGION}.on.aws") or (known and host != known)):
        raise Refused("the function's URL is not the plain AWS_IAM function URL this run made")
    state["resources"]["url"] = {"function": n["name"], "host": host}
    settle(state, "url", "create", "found")
    return host


def access_controls(n):
    listing = aws_.asked("the origin access controls", "cloudfront", "list-origin-access-controls", "--no-paginate").get("OriginAccessControlList")
    if not isinstance(listing, dict) or listing.get("IsTruncated") is not False:
        raise Refused("the listing of origin access controls is not whole")
    return [o for o in listing.get("Items") or [] if isinstance(o, dict) and o.get("Name") == n["name"]]


def ensure_oac(state, n):
    found = access_controls(n)
    if found and not made_by_us(state, "oac"):
        raise Refused(f"an origin access control named {n['name']} exists and this run's record holds no request that made it; nothing was changed")
    config = {"Name": n["name"], "Description": n["comment"], "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
    want(state, "oac", not found, "CreateOriginAccessControl", "cloudfront", "create-origin-access-control", "--origin-access-control-config", json.dumps(config))
    found = access_controls(n)
    known = state["resources"].get("oac", {}).get("id")
    if len(found) != 1 or {k: found[0].get(k) for k in config} != config or (known and found[0].get("Id") != known):
        raise Refused("the origin access control is not there after its create, or is not the one this run made; run --status")
    state["resources"]["oac"] = {"name": n["name"], "id": found[0]["Id"]}
    settle(state, "oac", "create", "found with this run's description")
    return found[0]["Id"]


def distribution(ident):
    """(status, ETag, configuration, ARN, domain, the id AWS returned) of a distribution, or None when CloudFront says it
    does not exist."""
    answer = read("GetDistribution", ("NoSuchDistribution",), "cloudfront", "get-distribution", "--id", ident)
    if answer is None:
        return None
    try:
        one = answer["Distribution"]
        got = one["Status"], answer["ETag"], one["DistributionConfig"], one["ARN"], one["DomainName"], one.get("Id")
        if not (all(isinstance(v, str) and v for v in got[:2] + got[3:5]) and isinstance(got[2], dict) and (got[5] is None or (isinstance(got[5], str) and got[5]))):
            raise TypeError("a member is empty or of another type")     # an incomplete reading is no identity: nothing is adopted or mutated on it
        return got
    except (KeyError, TypeError):
        raise Refused("the distribution did not read with its status, ETag, configuration, ARN and domain name") from None


def find_distribution(n):
    """The id of the one distribution with this run's comment AND caller reference, or None."""
    listing = aws_.asked("the distributions", "cloudfront", "list-distributions", "--no-paginate").get("DistributionList")
    if not isinstance(listing, dict) or listing.get("IsTruncated") is not False:
        raise Refused("the listing of distributions is not whole")
    found = [d.get("Id") for d in listing.get("Items") or [] if isinstance(d, dict) and d.get("Comment") == n["comment"]]
    if len(found) > 1:
        raise Refused(f"{len(found)} distributions carry this run's comment")
    if found:
        got = distribution(found[0])
        if got is None or got[2].get("CallerReference") != n["reference"]:
            raise Refused(f"the distribution {found[0]} carries this run's comment and not its caller reference: it is not the run's")
    return found[0] if found else None


def with_config(config, call):
    """Run `call(path)` with the configuration in a file of this user's own."""
    folder = tempfile.mkdtemp(prefix="edge-fixture-")
    try:
        path = Path(folder) / "config.json"
        path.write_text(json.dumps(config))
        return call(f"file://{path}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def ensure_distribution(state, n, host, oac):
    wanted, differs = wanted_of(state, n, host, oac)
    ident = state["resources"].get("distribution", {}).get("id") or find_distribution(n)
    if ident is not None and not made_by_us(state, "distribution"):
        raise Refused(f"the distribution {ident} carries this run's comment and this run's record holds no request that made it; nothing was changed")
    if ident is None:
        op = with_config(wanted, lambda path: want(state, "distribution", True, "CreateDistribution", "cloudfront", "create-distribution", "--distribution-config", path))
        try:
            ident = json.loads(op["out"])["Distribution"]["Id"] if op["outcome"] == "done" else None
        except (ValueError, KeyError, TypeError):
            ident = None
        ident = ident or find_distribution(n)
        if not ident:
            raise Refused("the distribution is not listed after its create (its outcome is in the record); run this again")
    state["resources"]["distribution"] = {**state["resources"].get("distribution", {}), "id": ident, "reference": n["reference"]}
    save(state)
    got = distribution(ident)
    wrong = differs(wanted, got[2]) if got else ["it does not exist"]
    if wrong:
        raise Refused(f"the distribution {ident} is not the one intended: " + ", ".join(wrong[:8]) + "; nothing is updated or repaired")
    state["resources"]["distribution"].update(arn=got[3], domain=got[4])
    settle(state, "distribution", "create", "found with this run's reference and configuration")
    return ident, got[3], got[4], wanted, differs


def statements(n):
    got = read("GetPolicy", ("ResourceNotFoundException",), "lambda", "get-policy", "--function-name", n["name"])
    if got is None:
        return {}
    try:
        return {s["Sid"]: s for s in json.loads(got["Policy"])["Statement"]}
    except (KeyError, TypeError, ValueError):
        raise Refused("the function's policy did not read as statements") from None


def ensure_permissions(state, n, function_arn, dist_arn):
    have = statements(n)
    if set(have) - set(RIGHTS):
        raise Refused("the function's policy holds a statement this run did not make: " + ", ".join(sorted(set(have) - set(RIGHTS))))
    foreign = [sid for sid in have if not made_by_us(state, f"permission:{sid}")]
    if foreign:
        raise Refused("the function's policy holds a statement of this run's naming that no request of this run made: " + ", ".join(sorted(foreign)))
    for sid, (action, _, _, _, option) in RIGHTS.items():
        want(state, f"permission:{sid}", sid not in have, "AddPermission", "lambda", "add-permission", "--function-name", n["name"], "--statement-id", sid,
             "--action", action, "--principal", "cloudfront.amazonaws.com", "--source-arn", dist_arn, *option)
    have = statements(n)
    if set(have) != set(RIGHTS) or not all(right(have[sid], sid, function_arn, dist_arn) for sid in RIGHTS):
        raise Refused("the function's policy is not exactly the distribution's two rights (statements: " + ", ".join(sorted(have)) + "); nothing is repaired")
    state["resources"]["permissions"] = {"function": n["name"], "distribution": dist_arn}
    for sid in RIGHTS:
        settle(state, f"permission:{sid}", "create", "found")


def settled_deployed(ident, wanted, differs=differs):
    """Wait for ONE reading that is both as intended and Deployed; that reading."""
    end = time.monotonic() + DEPLOY_SECONDS
    while True:
        got = distribution(ident)
        if got is None:
            raise Refused("the distribution does not exist any more")
        wrong = differs(wanted, got[2])
        if wrong:
            raise Refused(f"the distribution {ident} is not the one intended: " + ", ".join(wrong[:8]))
        if got[0] == "Deployed":
            return got
        if time.monotonic() >= end:
            raise Refused(f"the distribution is {got[0]}, not Deployed, after {DEPLOY_SECONDS:.0f} s; nothing is wrong by that alone: run this again")
        time.sleep(DEPLOY_PAUSE)


def create(kind="fixture"):
    state = load()
    own_machine(state)                              # before the account's read (section 12.7)
    zipped, facts = package()
    acct = bound(state)
    if state is None:
        state = {"run": secrets.token_hex(4), "account": acct, "region": REGION, "began": stamp(), "resources": {}, "ops": [], "mapped": [], "removed": False}
        if kind == "rehearsal":                     # before the first request: the kind, this machine, the run's own header value, once
            state.update(kind="rehearsal", machine=edge().machine(), header=secrets.token_hex(20))
        save(state)
    if state.get("removed"):
        raise Refused(f"the record {STATE} is of a run that was removed; move it aside to begin another run")
    if rehearsal(state) != (kind == "rehearsal"):
        raise Refused(f"the record {STATE} is of a {'rehearsal' if rehearsal(state) else 'fixture'} run: "
                      + ("make edge-fixture ARGS=\"--create --rehearsal\"" if rehearsal(state) else "make edge-fixture ARGS=--create") + " resumes it; nothing was changed")
    if rehearsal(state) and state.get("retiring"):
        raise Refused(f"the rehearsal run {state['run']} is being removed: make edge-fixture ARGS=--remove finishes it; nothing was changed")
    n = names(state["run"])
    say(f"run {state['run']} in account {acct}: resources named {n['name']}; the fixture's page is {facts['page_bytes']} bytes, SHA-256 {facts['page_sha256']}")
    role = ensure_role(state, n, acct)
    say("the role allows its own log and nothing else: proved with IAM's simulator")
    ensure_log(state, n)
    function_arn = ensure_function(state, n, role, zipped, facts)
    say("the function is the packaged one and nothing but it (code hash, run id, no layer, no network)")
    host = ensure_url(state, n)
    oac = ensure_oac(state, n)
    ident, dist_arn, domain, wanted, differs = ensure_distribution(state, n, host, oac)
    ensure_permissions(state, n, function_arn, dist_arn)
    say(f"the distribution {ident} ({domain}) is as intended" + (" (the rehearsal's alb shape)" if rehearsal(state) else ", with no custom error response yet")
        + "; waiting for one reading that is both as intended and Deployed")
    settled_deployed(ident, wanted, differs)
    if blocking(state):
        raise Refused("requests of this run are still unresolved (make edge-fixture ARGS=--status); the run is not called created")
    state["created"] = stamp()
    save(state)
    say(f"DONE: run {state['run']} is in place at https://{domain}/ (as intended and Deployed in one reading). The way back: make edge-fixture ARGS=--remove"
        + ("; the rehearsal: make setup-edge ARGS=\"--to-origin --rehearsal\", then \"--to-alb --rehearsal\"" if rehearsal(state) else ""))
    return 0


# What can only be made while a thing exists: an unanswered create of one of these can still arrive and need it.
NEEDED_BY = {"oac": ("distribution",), "url": ("distribution",), "log": ("function",), "role-policy": (), "role": ("function", "role-policy"),
             "function": ("url", "permission:cloudfront-url", "permission:cloudfront-invoke", "distribution")}


def drop(state, resource, there, same, operation, *args):
    """Delete one of the run's things: nothing when it is not there; refused when what is there is not the run's own
    generation, or while an unanswered, unwaived create of something that needs it is open, whether that something is
    there at the moment or was just taken away (Beside a waived request a
    second create stays open after its thing was deleted, and what it would need must stay); otherwise one journalled
    delete. A thing that is found settles the create that made it."""
    if not there:
        return
    if not same:
        raise Refused(f"what is there under the run's name for {resource} is not the one this run made (another generation); it is not deleted")
    held = [o for needs in NEEDED_BY.get(resource, ()) for o in blocking(state, needs, "create")]
    if held:
        raise Refused(f"NOT REMOVED: request {held[0]['seq']} ({held[0]['operation']} of {held[0]['at']}) is unanswered: it can still arrive and make a thing "
                      f"that needs the run's {resource}, which is therefore kept. Run --remove again later" + WAIVER.replace(" N", f" {held[0]['seq']}"))
    settle(state, resource, "create", "found, then removed")
    op = send(state, "delete", resource, operation, *args)
    if op["outcome"] == "refused" and op["detail"] not in ("NoSuchEntity", "ResourceNotFoundException", "NoSuchDistribution", "NoSuchOriginAccessControl"):
        raise Refused(f"{operation} was refused ({op['detail']}); nothing behind it was touched; run this again")


def gate(state, resource, there):
    """Before a step of the removal. An unanswered create of a thing that is not there can still make it: the removal
    stops, so that nothing it would depend on is taken away. An unanswered delete of a thing that is still there is
    not sent again. An unanswered delete whose thing is gone is settled by that reading."""
    for op in blocking(state, resource):
        if (op["kind"], there) in (("create", False), ("delete", True)):
            raise Refused(f"NOT REMOVED: request {op['seq']} ({op['operation']} of {op['at']}) is unanswered and "
                          + ("what it makes is not there: it can still arrive, and nothing it would depend on was taken away" if op["kind"] == "create"
                             else "what it deletes is still there: it is not sent again") + ". Run --remove again later" + WAIVER.replace(" N", f" {op['seq']}"))
    if not there:
        settle(state, resource, "delete", "read as not existing")


def identity(state, n, res):
    """Section 12.7: the distribution's WHOLE identity in the record before a removal journals retiring. Returns its
    reading, or None for a run that never made one. A recorded id: read by it, every member already recorded, the id AWS
    returns, the caller reference and the complete alb profile verified, then only the missing members filled. No id:
    this run's create evidence and discovery by its reference. A recorded successful create is never taken for 'never
    created'; evidence that does not read or conflicts refuses, and the run is not retiring."""
    dist = res.get("distribution") or {}
    ident = dist.get("id")
    if ident is None:
        made = [o for o in state["ops"] if o["resource"] == "distribution" and o["kind"] == "create" and o["outcome"] != "refused"]
        ident = find_distribution(n) if made else None
        if ident is None:
            if any(o["outcome"] == "done" for o in made):
                raise Refused("the record holds an answered create of the distribution, names no id, and none is listed with this run's comment and reference: "
                              "it is not taken for never created; nothing was removed and the run is not retiring")
            if blocking(state, "distribution", "create"):
                op = blocking(state, "distribution", "create")[0]
                raise Refused(f"request {op['seq']} (CreateDistribution of {op['at']}) is unanswered and what it makes is not there: it can still arrive; "
                              "nothing was removed and the run is not retiring. Run --remove again later" + WAIVER.replace(" N", f" {op['seq']}"))
            return None                              # never asked, refused, or waived by an operator: as before
    got = distribution(ident)
    if got is None:
        raise Refused(f"the recorded distribution {ident} does not read: nothing is taken for gone at the start of a removal; nothing was removed")
    host, oac = (res.get("url") or {}).get("host"), (res.get("oac") or {}).get("id")
    if not (host and oac):
        raise Refused("the record does not name the function URL's host and the access control its distribution was made with; nothing was removed")
    alb, compare = wanted_of(state, n, host, oac)
    known = {"id": got[5], "arn": got[3], "domain": got[4], "reference": got[2].get("CallerReference")}
    expected = {"id": ident, "reference": n["reference"], "arn": dist.get("arn"), "domain": dist.get("domain")}     # None: not recorded yet
    wrong = [k for k in known if (expected[k] is not None and known[k] != expected[k])          # the run's expected identity,
             or (dist.get(k) is not None and dist[k] != known[k])]                               # and every member the record already holds
    if wrong or compare(alb, got[2]):
        raise Refused(f"the distribution {ident} is not exactly the recorded alb configuration, Enabled, with the run's identity"
                      + (f" (its {', '.join(wrong)})" if wrong else "") + " (--to-alb --rehearsal first, or it was changed elsewhere); nothing was removed")
    if any(dist.get(k) != v for k, v in known.items()):
        res["distribution"] = dict(dist, **known)    # only what was missing: every recorded member was verified equal
        save_durable(state)
    return got


def retire(state, n, res):
    """Section 12.4, a rehearsal run's removal. STARTING it: the edge tool's records of this machine settled first
    (edge_route.reconcile), then ONE snapshot of edge#route and edge#inhibit: the inhibitor not set for this run,
    edge#route not held by an operation of this run; the distribution exactly the recorded alb configuration, Enabled
    (absent only for a run never created, which nothing could bind). Then "retiring" is journaled, whole and fsynced,
    before any mutation. RESUMING it (the record retiring): nothing more here; the teardown admits only the recorded
    teardown states."""
    if state.get("retiring"):
        say(f"the rehearsal run {state['run']} resumes its removal (retiring since {state['retiring']})")
        return
    route = edge()
    try:
        route.reconcile()                    # a write of this machine's rehearsal records that stays unresolved: nothing is removed
        (_, held), (_, inhibit) = route.joint()
    except (route.Unreadable, route.Refused, route.Busy) as stop:
        raise Refused(f"the edge tool's state does not read settled ({stop}); nothing was removed") from None
    if inhibit is not None and inhibit["inhibit"] and inhibit["run"] == state["run"]:
        raise Refused(f"the edge tool's inhibitor is set for this run (operation {inhibit['operation']}): make setup-edge ARGS=\"--to-alb --rehearsal\" "
                      "clears it at a quiet alb first; nothing was removed")
    if held is not None and held["phase"] not in route.TERMINAL and held["bound"].get("rehearsal") == state["run"]:
        raise Refused(f"edge#route is held by operation {held['id']} of this run ({held['phase']}): it ends first; nothing was removed")
    got = identity(state, n, res)            # the whole identity verified and journaled first (section 12.7); the alb form, Enabled
    if got is None and state.get("created"):
        raise Refused("the run was created and its recorded distribution does not read: nothing is taken for gone at the start of a removal; nothing was removed")
    state["retiring"] = stamp()
    save_durable(state)
    say(f"the rehearsal run {state['run']} is retiring from now on: the edge tool binds it no more; its removal begins")


def late(state, n, res, ident, got):
    """Section 12.7: a rehearsal run retiring with no recorded distribution finds one of its reference (a
    waived create that arrived late). Before any mutation its identity is verified from the run's evidence (a create
    request of this run, the id AWS returns, the caller reference, exactly the profile's alb configuration or the same
    disabled) and journaled durably; every later reading, the one that supplies the delete's ETag included, is then
    held to it by teardown_state. On evidence that does not suffice the object is kept and nothing is mutated."""
    host, oac = (res.get("url") or {}).get("host"), (res.get("oac") or {}).get("id")
    if not made_by_us(state, "distribution"):
        raise Refused(f"the distribution {ident} carries this run's comment and reference and the record holds no request that made it; it is kept, nothing was mutated")
    if not (host and oac):
        raise Refused(f"the distribution {ident} arrived after the retirement began and the record does not name the function URL's host and the access control "
                      "it was made with: its profile cannot be verified; it is kept, nothing was mutated")
    alb, compare = wanted_of(state, n, host, oac)
    if got[5] != ident or got[2].get("CallerReference") != n["reference"] or (compare(alb, got[2]) and compare(dict(alb, Enabled=False), got[2])):
        raise Refused(f"the distribution {ident} arrived after the retirement began and is neither the run's alb configuration nor the same disabled: "
                      "it is kept, nothing was mutated")
    res["distribution"] = {"id": ident, "arn": got[3], "domain": got[4], "reference": n["reference"]}
    save_durable(state)
    say(f"the distribution {ident} was made late by a waived create: its identity is verified and recorded before anything is changed")


def teardown_state(state, n, res, got):
    """Section 12.4, resuming: a rehearsal's distribution must read as the recorded alb configuration, Enabled or the
    same disabled, with its recorded ARN and domain; anything else is drift and nothing is mutated."""
    host, oac = (res.get("url") or {}).get("host"), (res.get("oac") or {}).get("id")
    if not (host and oac):
        raise Refused("the record does not name the function URL's host and the access control its distribution was made with; nothing was mutated")
    alb, compare = wanted_of(state, n, host, oac)
    if ((got[5], got[3], got[4], got[2].get("CallerReference")) != (res["distribution"].get("id"), res["distribution"].get("arn"), res["distribution"].get("domain"), n["reference"])
            or (compare(alb, got[2]) and compare(dict(alb, Enabled=False), got[2]))):
        raise Refused(f"the distribution {res['distribution']['id']} is neither the recorded alb configuration nor the same disabled: a drift during the teardown; "
                      "nothing was mutated")


def remove():
    state = load()
    if state is None:
        say(f"there is no record {STATE}: nothing is this command's to remove, and nothing is adopted by name")
        return 0
    if state.get("removed"):
        say(f"run {state['run']} was removed at {state.get('removed_at')}; its record authorises nothing more and nothing is sent. --status reads what AWS shows now")
        return 0
    own_machine(state)                              # a fresh removal and a resumed one alike, before the account's read (section 12.7)
    bound(state)
    n, res = names(state["run"]), state["resources"]
    if rehearsal(state):
        retire(state, n, res)
    # 1. the distribution: disabled, Deployed, deleted, and read as not existing before anything behind it is touched
    ident = res.get("distribution", {}).get("id") or (find_distribution(n) if made_by_us(state, "distribution") else None)
    got = distribution(ident) if ident else None
    gate(state, "distribution", got is not None)
    if got is not None:
        if got[2].get("CallerReference") != n["reference"]:
            raise Refused(f"the distribution {ident} does not carry this run's caller reference; it is not deleted")
        bindable = rehearsal(state)
        if bindable and not res.get("distribution", {}).get("id"):
            late(state, n, res, ident, got)              # a waived create that arrived after the retirement began: its identity first
        if bindable:
            teardown_state(state, n, res, got)
        if got[2].get("Enabled"):
            op = with_config(dict(got[2], Enabled=False), lambda path: send(state, "update", "distribution", "UpdateDistribution", "cloudfront", "update-distribution",
                                                                        "--id", ident, "--if-match", got[1], "--distribution-config", path))
            if op["outcome"] == "refused":
                raise Refused(f"the distribution could not be disabled ({op['detail']}); run this again")
            say(f"the distribution {ident} is being disabled; waiting until that is Deployed")
        end = time.monotonic() + DEPLOY_SECONDS
        while True:
            got = distribution(ident)
            if got is not None and bindable:             # section 12.7: each reading, and so the one whose ETag deletes
                teardown_state(state, n, res, got)
            if got is None or (got[0] == "Deployed" and not got[2].get("Enabled")):
                break
            if time.monotonic() >= end:
                raise Refused("the distribution is not disabled and Deployed yet; nothing behind it was touched; run this again")
            time.sleep(DEPLOY_PAUSE)
        if got is not None:
            settle(state, "distribution", "update", "read as disabled")
            drop(state, "distribution", True, True, "DeleteDistribution", "cloudfront", "delete-distribution", "--id", ident, "--if-match", got[1])
    if ident and distribution(ident) is not None:
        raise Refused(f"not removed: the distribution {ident} is still there; nothing behind it was touched; run this again")
    settle(state, "distribution", "delete", "read as not existing")
    settle(state, "distribution", "update", "its distribution's id does not exist any more, and an id is not given twice")
    # 2. behind it, each step only when the one before it is shown gone: the rights, the URL, the function; then log and role
    facts = function_facts(n)
    digest = base64.b64encode(hashlib.sha256(package()[0]).digest()).decode()
    ours = (facts is not None and made_by_us(state, "function") and facts.get("CodeSha256") == res.get("function", {}).get("code_sha256", digest)
            and (facts.get("Environment") or {}).get("Variables") == {"FIXTURE_RUN": state["run"]}
            and facts.get("FunctionArn") == res.get("function", {}).get("arn", facts.get("FunctionArn")))
    if facts is not None and not ours:
        raise Refused(f"the function {n['name']} is not the one this run made (another generation, or one it never verified); it and what it depends on are not deleted")
    have = statements(n)
    for sid in RIGHTS:
        gate(state, f"permission:{sid}", sid in have)
        drop(state, f"permission:{sid}", sid in have, made_by_us(state, f"permission:{sid}"), "RemovePermission", "lambda", "remove-permission", "--function-name", n["name"], "--statement-id", sid)
    if set(statements(n)) & set(RIGHTS):
        raise Refused("the distribution's rights on the function are still there; run this again")
    url = url_facts(n)
    gate(state, "url", url is not None)
    drop(state, "url", url is not None, url is None or (made_by_us(state, "url") and str(url.get("FunctionUrl", "")).removeprefix("https://").rstrip("/") == res.get("url", {}).get("host")),
         "DeleteFunctionUrlConfig", "lambda", "delete-function-url-config", "--function-name", n["name"])
    if url_facts(n) is not None:
        raise Refused("the function's URL is still there; run this again")
    gate(state, "function", facts is not None)
    drop(state, "function", facts is not None, True, "DeleteFunction", "lambda", "delete-function", "--function-name", n["name"])
    if function_facts(n) is not None:
        raise Refused(f"not removed: the function {n['name']} is still there; its log group and its role were not touched; run this again")
    for key in ("function", "url", "permission:cloudfront-url", "permission:cloudfront-invoke"):
        settle(state, key, "delete", "read as not existing")
    group = log_group(n)
    gate(state, "log", group is not None)
    drop(state, "log", group is not None, group is None or (made_by_us(state, "log") and group.get("creationTime") == res.get("log", {}).get("created", group.get("creationTime"))),
         "DeleteLogGroup", "logs", "delete-log-group", "--log-group-name", n["log"])
    role = (read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) or {}).get("Role")
    listed = (read("ListRolePolicies", (), "iam", "list-role-policies", "--role-name", n["name"]).get("PolicyNames") or []) if role is not None else []
    gate(state, "role-policy", n["name"] in listed)
    gate(state, "role", role is not None)
    if role is not None:
        if not made_by_us(state, "role") or role.get("RoleId") != res.get("role", {}).get("id", role.get("RoleId")) or role.get("Description") != n["comment"]:
            raise Refused(f"the role {n['name']} is not the one this run made (another id or description); it is not deleted")
        settle(state, "role", "create", "found, then removed")
        drop(state, "role-policy", n["name"] in listed, True, "DeleteRolePolicy", "iam", "delete-role-policy", "--role-name", n["name"], "--policy-name", n["name"])
        drop(state, "role", True, True, "DeleteRole", "iam", "delete-role", "--role-name", n["name"])
    found = access_controls(n)
    gate(state, "oac", bool(found))
    for control in found:
        etag = (read("GetOriginAccessControl", ("NoSuchOriginAccessControl",), "cloudfront", "get-origin-access-control", "--id", control["Id"]) or {}).get("ETag")
        drop(state, "oac", etag is not None, made_by_us(state, "oac") and control.get("Id") == res.get("oac", {}).get("id", control.get("Id")) and control.get("Description") == n["comment"],
             "DeleteOriginAccessControl", "cloudfront", "delete-origin-access-control", "--id", control["Id"], "--if-match", str(etag))
    left = (["the log group"] * (log_group(n) is not None) + ["the role"] * (read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) is not None)
            + ["the origin access control"] * bool(access_controls(n)))
    if left:
        raise Refused("not shown gone: " + ", ".join(left) + "; run this again")
    for key in ("log", "role", "role-policy", "oac"):
        settle(state, key, "delete", "read as not existing")
    still = blocking(state)
    if still:
        raise Refused("everything that is there was taken away, but the outcome of " + ", ".join(f"request {o['seq']} ({o['operation']} of {o['at']})" for o in still)
                      + " is not known: it can still arrive. NOT REMOVED. Run --remove again later; what has appeared by then is taken away" + WAIVER)
    waived = [o["seq"] for o in open_ops(state)]
    state.update(removed=True, removed_at=stamp(), waived_unresolved=waived)
    save(state)
    say(f"REMOVED: run {state['run']}: the distribution, its rights, the URL, the function, its log group, the role and the access control are gone, each by "
        "the service's own answer, " + (f"BUT {len(waived)} request(s) ({', '.join(map(str, waived))}) were WAIVED by an operator and are NOT resolved: each can "
                                        "still arrive and make or delete a thing of this run's name; make edge-fixture ARGS=--status reads what AWS shows"
                                        if waived else "and no request of the run is unresolved"))
    return 0


def waive(seq):
    """An operator accepts that one unanswered request may still arrive. It resolves nothing and is recorded as what
    it is; from then on the command may send another request for that thing, and --remove says so in its last line."""
    state = load()
    if state is None:
        raise Refused("there is no record")
    own_machine(state)
    bound(state)
    found = [o for o in blocking(state) if str(o["seq"]) == seq]
    if not found:
        raise Refused(f"request {seq} is not an unanswered, unwaived request of this run")
    age = time.time() - found[0]["epoch"]
    if age < WAIVE_AFTER:
        raise Refused(f"request {seq} was sent {age:.0f} s ago; a waiver is taken {WAIVE_AFTER:.0f} s after it at the earliest (that time proves nothing; "
                      "run the command again meanwhile: what the request did is looked for)")
    found[0]["waived"] = f"WAIVED by the operator at {stamp()}: an accepted risk, not a resolution; nothing shows that the request can no longer arrive"
    save(state)
    say(f"request {seq} ({found[0]['operation']} of {found[0]['at']}) is recorded as WAIVED, not resolved: it can still arrive. The command may now send "
        "another request for the same thing; --remove will say in its last line that this request was waived")
    return 0


def status():
    state = load()
    if state is None:
        say(f"there is no record {STATE}: no run")
        return 0
    n, res = names(state["run"]), state["resources"]
    say(f"run {state['run']}" + (" (a REHEARSAL run" + (f", retiring since {state['retiring']}" if state.get("retiring") else "") + ")" if rehearsal(state) else "")
        + f", account {state.get('account')} {state.get('region')}, begun {state['began']}; created {state.get('created')}; "
        f"removed {state.get('removed')}; mapped codes {state.get('mapped')}")
    if rehearsal(state) and state.get("machine") != edge().machine():
        say("  THIS RECORD IS OF ANOTHER MACHINE: only that machine creates, removes or waives the run; this one only reads")
    ident = res.get("distribution", {}).get("id") or find_distribution(n)
    got = distribution(ident) if ident else None
    say(f"  distribution: {ident or 'no id recorded and none listed with this run comment'}: "
        + (f"{got[0]}, enabled {got[2].get('Enabled')}, {got[4]}, error responses {got[2]['CustomErrorResponses']['Quantity']}" if got else "does not exist"))
    facts = function_facts(n)
    say("  function: " + (f"{facts.get('State')}, code {facts.get('CodeSha256')}" + ("" if facts.get("FunctionArn") == res.get("function", {}).get("arn") else " (NOT the recorded one)") if facts else "does not exist"))
    say("  function URL: " + ("there" if url_facts(n) else "does not exist") + "; rights: " + (", ".join(sorted(statements(n))) or "none"))
    say("  log group: " + ("there" if log_group(n) else "does not exist"))
    role = (read("GetRole", ("NoSuchEntity",), "iam", "get-role", "--role-name", n["name"]) or {}).get("Role")
    say("  role: " + (("there" + ("" if role.get("RoleId") == res.get("role", {}).get("id") else " (NOT the recorded one)")) if role else "does not exist"))
    say("  access control: " + (", ".join(o["Id"] for o in access_controls(n)) or "does not exist"))
    for op in open_ops(state):
        say(f"  UNRESOLVED request {op['seq']}: {op['operation']} for {op['resource']}, sent {op['at']}, outcome {op['outcome']} ({op.get('detail')}): it may still arrive"
            + (f" [{op['waived']}]" if op.get("waived") else ""))
    return 0


def main(argv):
    forms = (["--create"], ["--create", "--rehearsal"], ["--status"], ["--remove"])
    if not argv or (list(argv) not in forms and not (argv[0] == "--waive" and len(argv) == 2)):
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
            if argv[0] == "--create":
                return create("rehearsal" if argv[1:] == ["--rehearsal"] else "fixture")
            fd = None
            if rehearsal(load()):                    # section 12.4: the edge tool's executor lock too, for the whole run
                try:
                    fd = edge().take_lock()
                except edge().Busy as busy:
                    raise Refused(str(busy)) from None
            try:
                return remove() if argv[0] == "--remove" else waive(argv[1])
            finally:
                if fd is not None:
                    os.close(fd)
    except Refused as stop:
        say(f"NOT DONE: {stop}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
