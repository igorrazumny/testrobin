"""REQ-574 phase A: deploy/aws/setup-edge.sh, run as itself.

Stand-ins for aws, curl, dig, openssl and sleep keep the account's state in a file
(FAKE_DIR/state.json) and log every call (calls.jsonl), so the order of the changes, what each mode
leaves alone and where the origin secret goes can be checked without AWS.
"""
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "setup-edge.sh"
SECRET = "5ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7"  # what the stand-in openssl makes
ALB = "testrobin-alb-1.us-east-2.elb.amazonaws.com"
CF = "d111.cloudfront.net"
ALB_IP = "198.51.100.20"



_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2])
S = json.load(open(os.path.join(D, "state.json")))
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(["aws"] + a) + "\n")
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
def jfile(flag): return json.load(open(arg(flag)[len("file://"):]))
q = arg("--query") or ""
def save(): json.dump(S, open(os.path.join(D, "state.json"), "w"))
def out(*vals): print("\t".join("None" if v is None else str(v) for v in vals))
def fail(msg): print("\n" + msg, file=sys.stderr); sys.exit(254)   # the AWS CLI writes a blank line first
once = os.environ.get("FAKE_FAIL_ONCE")  # the first call of this command fails, as AWS throttling does
if once == cmd and S.get("failed_once") != once:
    S["failed_once"] = once; save()
    fail("An error occurred (ThrottlingException) when calling the %s operation: Rate exceeded" % a[1])
if cmd == "route53 list-hosted-zones-by-name": out("/hostedzone/ZTEST")
elif cmd == "elbv2 describe-load-balancers": out("arn:alb", "testrobin-alb-1.us-east-2.elb.amazonaws.com", "ZALB", "sg-1")
elif cmd == "elbv2 describe-listeners":
    if "--listener-arns" in a: print(json.dumps([{"Type": "forward", "TargetGroupArn": "arn:tg"}] if S["default"] == "forward"
                                               else [{"Type": "fixed-response"}]))
    else: out("arn:l443")
elif cmd == "elbv2 describe-target-groups": out("arn:tg")
elif cmd == "ec2 describe-managed-prefix-lists": out("pl-cf")
elif cmd == "acm list-certificates":
    c = S["cert"]
    out(c["arn"] if c and (c["status"] == "ISSUED" or "PENDING_VALIDATION" in a) else None)
elif cmd == "acm request-certificate":
    S["cert"] = {"arn": "arn:cert-east-1", "status": "PENDING_VALIDATION"}; save(); out("arn:cert-east-1")
elif cmd == "acm describe-certificate":
    if "Status" in q:
        if S["validation"]: S["cert"]["status"] = "ISSUED"; save()
        out(S["cert"]["status"])
    elif os.environ.get("FAKE_RECORD_LATE") and not S.get("record_asked"):
        S["record_asked"] = True; save(); print("None")  # ACM has not made the record yet: one None, as live
    else: out("_v.app.testrobin.ai.", "_v.acm-validations.aws.")
elif cmd == "route53 change-resource-record-sets":
    for ch in jfile("--change-batch")["Changes"]:
        rr = ch["ResourceRecordSet"]
        if rr["Type"] == "CNAME": S["validation"] = True
        elif rr["Type"] == "A": S["dns"] = rr["AliasTarget"]["DNSName"].rstrip(".")
    save(); out("/change/C1") if q else print("{}")
elif cmd == "route53 wait": pass
elif cmd == "route53 list-resource-record-sets": out(S["dns"] + ".")
elif cmd == "ssm get-parameter":
    # a refusal whose text names every word for "not there": only the code at its place counts (REQ-594)
    if os.environ.get("FAKE_SSM_DENIED"): fail("An error occurred (AccessDeniedException) when calling the GetParameter operation: User: arn:aws:iam::123456789012:user/NoSuchEntity is not authorized to perform it on resource ResourceNotFoundException-ParameterNotFound-InvalidPermission.NotFound")
    if os.environ.get("FAKE_SSM_UNDECRYPTABLE"): fail("An error occurred (InvalidKeyId) when calling the GetParameter operation: the key for ParameterNotFound is disabled")
    if not S["origin_value"]: fail("aws: [ERROR]: An error occurred (ParameterNotFound) when calling the GetParameter operation: ")
    out(S["origin_value"] if "Value" in q else "/testrobin/EDGE_ORIGIN_SECRET")
elif cmd == "ssm put-parameter":
    if os.environ.get("FAKE_SSM_PUT_DENIED"): fail("An error occurred (AccessDeniedException) when calling the PutParameter operation: ParameterAlreadyExists is not for you")
    if os.environ.get("FAKE_SSM_RACE"): S["origin_value"] = "a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75"; save()   # someone else created it meanwhile
    if S["origin_value"] and "--overwrite" not in a:   # SSM replaces a parameter only when asked to
        fail("An error occurred (ParameterAlreadyExists) when calling the PutParameter operation: The parameter already exists. To overwrite this value, set the overwrite option in the request to true.")
    S["origin_value"] = open(arg("--value")[len("file://"):]).read().strip(); save()
elif cmd == "wafv2 list-web-acls":
    acl = S["acl"]; out(acl["id"], acl["arn"], acl["token"]) if acl else out(None)
elif cmd == "wafv2 get-web-acl":
    acl = S["acl"]
    print(json.dumps({"WebACL": {"Name": "testrobin-app-edge", "Id": acl["id"], "Rules": acl["rules"]},
                      "LockToken": acl["token"]}))
elif cmd == "wafv2 create-web-acl":
    S["acl"] = {"id": "acl1", "arn": "arn:acl", "token": "t1", "tags": {}, "rules": jfile("--rules"),
                "protection": jfile("--data-protection-config"), "visibility": arg("--visibility-config")}; save(); out("arn:acl")
elif cmd == "wafv2 update-web-acl":
    S["acl"].update(rules=jfile("--rules"), protection=jfile("--data-protection-config"), visibility=arg("--visibility-config"))
    save()
elif cmd == "wafv2 tag-resource":
    for t in a[a.index("--tags") + 1:]:
        if not t.startswith("Key="): break
        k, v = t[4:].split(",Value="); S["acl"]["tags"][k] = v
    save()
elif cmd == "wafv2 list-tags-for-resource":
    key = q.split("Key=='")[1].split("'")[0]; out(S["acl"]["tags"].get(key))
elif cmd == "wafv2 put-logging-configuration": S["waf_logging"] = jfile("--logging-configuration"); save()
elif cmd == "logs create-log-group":
    if arg("--log-group-name") in S["groups"]: fail("ResourceAlreadyExistsException")
    S["groups"].append(arg("--log-group-name")); save()
elif cmd in ("logs put-retention-policy", "logs put-delivery-source"): pass
elif cmd == "logs describe-log-groups": out("arn:aws:logs:us-east-1:1:log-group:" + arg("--log-group-name-prefix") + ":*")
elif cmd == "logs put-delivery-destination": out("arn:dest")
elif cmd == "logs describe-deliveries": out("d1" if S["delivery"] else None)
elif cmd in ("logs create-delivery", "logs update-delivery-configuration"):
    i = a.index("--record-fields") + 1; fields = []
    while i < len(a) and not a[i].startswith("--"): fields.append(a[i]); i += 1
    S["delivery"] = True; S["delivery_fields"] = fields; save()
elif cmd == "cloudfront list-distributions":
    S["listings"] = S.get("listings", 0) + 1; save()
    if os.environ.get("FAKE_EMPTY_LISTING"): sys.exit(0)   # an answer of nothing at all, exit 0
    if os.environ.get("FAKE_OTHER_LATER") and S["listings"] > 1 and S["dist"]:   # a later listing names another
        out("E-OTHER", "arn:other", "other.cloudfront.net", "Deployed"); sys.exit(0)
    d = S["dist"]; out(d["id"], d["arn"], d["domain"], "Deployed") if d else out(None)
elif cmd == "cloudfront get-distribution-config":
    if not q: print(json.dumps({"ETag": S["dist"].get("etag", "E-TAG"), "DistributionConfig": S["dist"]["config"]}))
    elif q == "DistributionConfig": print(json.dumps(S["dist"]["config"]))   # read back after each deployment
    elif "CacheBehaviors" in q:
        out(next((b["TargetOriginId"] for b in S["dist"]["config"]["CacheBehaviors"].get("Items", [])
                  if b["PathPattern"] == "/_wake*"), None))
    else: out(S["dist"]["ref"] if "CallerReference" in q else S["dist"].get("etag", "E-TAG"))
elif cmd == "lambda get-function-url-config":   # the wake function (REQ-594 step 3): not there unless a test sets it
    if os.environ.get("FAKE_WAKE") == "other":   # "not found", said of another operation than the one asked
        fail("aws: [ERROR]: An error occurred (ResourceNotFoundException) when calling the AssumeRole operation: not this call's answer")
    if os.environ.get("FAKE_WAKE") == "fail": fail("An error occurred (AccessDeniedException) when calling the GetFunctionUrlConfig operation: User: arn:aws:iam::123456789012:user/NoSuchEntity is not authorized to perform it on resource ResourceNotFoundException-ParameterNotFound-InvalidPermission.NotFound")
    if not S.get("wake_url"): fail("An error occurred (ResourceNotFoundException) when calling the GetFunctionUrlConfig operation")
    out(S["wake_url"], S.get("wake_auth", "AWS_IAM")) if "AuthType" in q else out(S["wake_url"])
elif cmd == "cloudfront list-origin-access-controls": out(S["oac"]["id"] if S.get("oac") else None)
elif cmd == "cloudfront create-origin-access-control":
    S["oac"] = {"id": "OAC1", "config": arg("--origin-access-control-config")}; save(); out("OAC1")
elif cmd == "cloudfront get-origin-access-control": out("OAC-ETAG")
elif cmd == "cloudfront delete-origin-access-control": S["oac"] = None; save()
elif cmd == "cloudfront create-distribution":
    c = jfile("--distribution-config")
    if os.environ.get("FAKE_ORIGIN") == "broken": c["broken"] = True
    if os.environ.get("FAKE_DROP") == "route": c["CacheBehaviors"] = {"Quantity": 0}   # AWS kept something else
    S["dist"] = {"id": "E1", "arn": "arn:dist", "domain": "d111.cloudfront.net", "ref": c["CallerReference"], "tags": {},
                 "config": c}; save()
    out("E1", "arn:dist", "d111.cloudfront.net")
elif cmd == "cloudfront update-distribution":   # CloudFront refuses an update whose If-Match is not the current ETag
    if arg("--if-match") != S["dist"].get("etag", "E-TAG"):
        fail("An error occurred (PreconditionFailed) when calling the UpdateDistribution operation: The If-Match version is missing or not valid")
    c = jfile("--distribution-config")
    if os.environ.get("FAKE_DROP") == "route": c["CacheBehaviors"] = {"Quantity": 0}
    S["dist"]["config"] = c; S["dist"]["etag"] = S["dist"].get("etag", "E-TAG") + "+"; save()
elif cmd == "cloudfront tag-resource":
    item = arg("--tags")[len("Items=[{"):-2]; k, v = item[4:].split(",Value="); S["dist"]["tags"][k] = v; save()
elif cmd == "cloudfront list-tags-for-resource":
    if os.environ.get("FAKE_CONCURRENT") and not S.get("concurrent_done"):   # someone changes it right now
        S["dist"]["config"]["DefaultRootObject"] = "concurrent.html"; S["dist"]["etag"] = S["dist"].get("etag", "E-TAG") + "*"
        S["concurrent_done"] = True; save()
    key = q.split("Key=='")[1].split("'")[0]; out(S["dist"]["tags"].get(key))
elif cmd == "cloudfront wait": pass
elif cmd == "elbv2 describe-rules":
    rules = [{"RuleArn": "arn:rule-default", "Priority": "default", "Conditions": [], "IsDefault": True}] + [
        {"RuleArn": "arn:rule-h", "Priority": "1", "Conditions": [{"Field": "http-header", "HttpHeaderConfig": {
            "HttpHeaderName": "X-TestRobin-Origin", "Values": [S["origin_value"]]}}]} for _ in range(S["header_rules"])]
    if q: out(*[r["RuleArn"] for r in rules[1:]]) if rules[1:] else print("")
    else: print(json.dumps({"Rules": rules}, indent=4))
elif cmd == "elbv2 create-rule":
    S["header_rules"] += 1; S["header_value"] = jfile("--conditions")[0]["HttpHeaderConfig"]["Values"][0]; save()
elif cmd == "elbv2 modify-listener":  # FAKE_LISTENER_LAG=N: the next N direct requests still get the old default
    S["default_before"], S["lag"] = S["default"], int(os.environ.get("FAKE_LISTENER_LAG", "0"))
    S["default"] = "deny" if jfile("--default-actions")[0]["Type"] == "fixed-response" else "forward"; save()
elif cmd == "elbv2 delete-rule": S["header_rules"] -= 1; save()
elif cmd == "ec2 describe-security-groups":
    perms = []
    if S["sg"]["world443"] or S["sg"]["pl443"]:
        perms.append({"FromPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}] if S["sg"]["world443"] else [],
                      "PrefixListIds": [{"PrefixListId": "pl-cf"}] if S["sg"]["pl443"] else []})
    if S["sg"]["world80"]: perms.append({"FromPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]})
    print(json.dumps({"SecurityGroups": [{"IpPermissions": perms}]}))
elif cmd in ("ec2 authorize-security-group-ingress", "ec2 revoke-security-group-ingress"):
    on = cmd.startswith("ec2 authorize")
    which = "pl443" if "--ip-permissions" in a else "world" + arg("--port")
    if on and os.environ.get("FAKE_FAIL") in ("authorize-" + which, "authorize-" + which.rstrip("0123456789")):
        fail("An error occurred (RulesPerSecurityGroupLimitExceeded) when calling the AuthorizeSecurityGroupIngress operation")
    if not on and os.environ.get("FAKE_FAIL") == "revoke-" + which:
        fail("aws: [ERROR]: An error occurred (UnauthorizedOperation) when calling the RevokeSecurityGroupIngress operation: User: arn:aws:iam::123456789012:user/NoSuchEntity is not authorized to perform it on resource ResourceNotFoundException-ParameterNotFound-InvalidPermission.NotFound")
    if on and S["sg"][which]: fail("aws: [ERROR]: An error occurred (InvalidPermission.Duplicate) when calling the AuthorizeSecurityGroupIngress operation: the rule already exists")
    if not on and not S["sg"][which]: fail("aws: [ERROR]: An error occurred (InvalidPermission.NotFound) when calling the RevokeSecurityGroupIngress operation: The specified rule does not exist in this security group.")
    S["sg"][which] = on; save()
elif cmd == "pricing-plan-manager list-subscriptions":
    p = S["plan"]
    if p and p["status"] == "SYNC_IN_PROGRESS":
        p["polls"] = p.get("polls", 0) + 1
        if p["polls"] > int(os.environ.get("FAKE_PLAN_SYNC", "0")): p["status"] = "ACTIVE"
        save()
    print(json.dumps({"subscriptionSummaries": [{"arn": p["arn"], "status": p["status"], "eTag": "e1",
                                                 "planTier": p["tier"], "resourceArns": p["resources"]}] if p else []}))
elif cmd == "pricing-plan-manager create-subscription":
    S["plan"] = {"arn": "arn:plan", "status": "PENDING_APPROVAL", "resources": a[a.index("--resource-arns") + 1:][:2],
                 "tier": arg("--plan-tier")}; save()
elif cmd == "pricing-plan-manager approve-paid-subscription":
    S["plan"]["status"] = {"failed": "FAILED", "sync": "SYNC_IN_PROGRESS"}.get(os.environ.get("FAKE_PLAN"), "ACTIVE"); save()
else: fail("stand-in aws: unhandled " + " ".join(a))
'''

_FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(["curl"] + a) + "\n")
S = json.load(open(os.path.join(D, "state.json")))
def arg(flag): return a[a.index(flag) + 1] if flag in a else None
url = [x for x in a if x.startswith("https://")][0]
path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
resolve = arg("--resolve")
ip = resolve.rsplit(":", 1)[1] if resolve else ("203.0.113.10" if S["dns"] == "d111.cloudfront.net" else "198.51.100.20")
headers = {k.lower(): v for k, v in (h.split(": ", 1) for h in [a[i + 1] for i, x in enumerate(a) if x == "-H"])}
via_cloudfront = ip == "203.0.113.10"
if via_cloudfront:
    if not S["dist"] or S["dist"]["config"].get("broken"): code, body = 502, ""
    else: headers["x-testrobin-origin"] = S["origin_value"]
if not via_cloudfront and not S["sg"]["world443"]: sys.exit(28)  # the security group drops it: a timeout
if via_cloudfront and S["dist"] and not S["dist"]["config"].get("broken") and not (S["sg"]["world443"] or S["sg"]["pl443"]):
    sys.exit(28)
default = S["default"]
wake = via_cloudfront and S["dist"] and any(b.get("PathPattern") == "/_wake*"
                                            for b in S["dist"]["config"].get("CacheBehaviors", {}).get("Items", []))
if not via_cloudfront and S.get("lag", 0) > 0:  # a load balancer node that has not got the listener change yet
    default = S["default_before"]; S["lag"] -= 1
    json.dump(S, open(os.path.join(D, "state.json"), "w"))
if wake and path.startswith("/_wake"):   # the wake function behind its route, not the load balancer
    if os.environ.get("FAKE_WAKE_STATUS") == "refused": code, body = 403, '{"Message": "Forbidden"}'   # Lambda's own
    else: code, body = (200, '{"state": "awake", "since": null, "expected_seconds": null}') if path == "/_wake/status" else (404, "")
elif not (via_cloudfront and (not S["dist"] or S["dist"]["config"].get("broken"))):
    if default == "deny" and headers.get("x-testrobin-origin") != S.get("header_value"): code, body = 403, "denied"
    elif path == "/health": code, body = 200, '{"status": "ok"}'
    elif path == "/.well-known/agent-card.json": code, body = 200, "{}"
    elif path in ("/a2a", "/traces"): code, body = 401, ""
    elif path == "/ws":
        import base64, binascii
        try: key_ok = len(base64.b64decode(headers.get("sec-websocket-key", ""), validate=True)) == 16
        except (binascii.Error, ValueError): key_ok = False
        code, body = (101 if headers.get("upgrade") == "websocket" and key_ok else 400), ""
    else: code, body = 200, "APP"
if arg("-D"):
    open(arg("-D"), "w").write(f"HTTP/2 {code}\r\n" + ("via: 1.1 x.cloudfront.net (CloudFront)\r\n" if via_cloudfront else ""))
if arg("-o") == "/dev/null": sys.stdout.write(str(code) if arg("-w") else "")
else: sys.stdout.write(body)
'''

# The edge tool's held forms as setup-edge.sh calls them (REQ-594 part 5; the tool's own suites are
# test_req594_edge_route_*.py): every call logged; --hold names a record, or refuses (state edge.busy); --held-update
# sends the update through the fake aws and says what state edge.update says (accepted by default); --back-guard
# refuses with state edge.guard; --shape-of says state edge.shape.
_FAKE_EDGE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]
with open(os.path.join(D, "calls.jsonl"), "a") as f:
    f.write(json.dumps(["edge"] + a) + "\n")
E = json.load(open(os.path.join(D, "state.json"))).get("edge") or {}
if a[0] == "--hold":
    if E.get("busy"):
        print("REFUSED: edge#route is held by operation " + "b" * 32, file=sys.stderr); sys.exit(1)
    print("h" * 32)
elif a[0] == "--held-update":
    _, ident, dist, etag, path = a
    answer = E.get("update", "accepted")
    if answer in ("accepted", "replayed"):
        r = subprocess.run(["aws", "cloudfront", "update-distribution", "--id", dist, "--if-match", etag, "--distribution-config", "file://" + path],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print("refused"); print(r.stderr, file=sys.stderr); sys.exit(2)
    print(answer); sys.exit(0 if answer == "accepted" else 2)
elif a[0] == "--back-guard" and E.get("guard"):
    print("REFUSED: " + E["guard"], file=sys.stderr); sys.exit(1)
elif a[0] == "--shape-of":
    print(E.get("shape", "other"))
'''

_FAKE_DIG = r'''#!/usr/bin/env python3
import sys
name = sys.argv[-1]
print({"d111.cloudfront.net": "203.0.113.10", "testrobin-alb-1.us-east-2.elb.amazonaws.com": "198.51.100.20"}.get(name, ""))
'''


def _world(tmp_path):
    d = tmp_path / "fake"
    (d / "bin").mkdir(parents=True)
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL), ("dig", _FAKE_DIG), ("edge-tool", _FAKE_EDGE),
                       ("openssl", f"#!/bin/sh\necho {SECRET}\n"), ("sleep", "#!/bin/sh\nexit 0\n")):
        p = d / "bin" / name
        p.write_text(body)
        p.chmod(0o755)
    (d / "state.json").write_text(json.dumps({
        "dns": ALB, "cert": None, "validation": False, "origin_value": None, "acl": None, "dist": None, "groups": [],
        "delivery": False, "header_rules": 0, "default": "forward",
        "sg": {"world443": True, "world80": True, "pl443": False}, "plan": None}))
    return d


def _run(d, *args, **env):
    e = {"PATH": f"{d / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(d), "EDGE_TRIES": "2", "EDGE_PAUSE": "0", "HOME": str(d),
         "EDGE_COMMANDS": f"python3 {d / 'bin' / 'edge-tool'}", **env}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e)


def _calls(d):
    return [json.loads(line) for line in (d / "calls.jsonl").read_text().splitlines()] if (d / "calls.jsonl").exists() else []


def _state(d):
    return json.loads((d / "state.json").read_text())


MUTATING = {"change-resource-record-sets", "create-rule", "modify-listener", "delete-rule", "authorize-security-group-ingress",
            "revoke-security-group-ingress", "request-certificate", "put-parameter", "create-web-acl", "update-web-acl",
            "tag-resource", "put-logging-configuration", "create-log-group", "put-retention-policy", "put-delivery-source",
            "put-delivery-destination", "create-delivery", "create-distribution", "update-distribution",
            "create-subscription", "approve-paid-subscription", "create-origin-access-control",
            "delete-origin-access-control"}


def _changes(d):
    return [c for c in _calls(d) if c[0] == "aws" and len(c) > 2 and c[2] in MUTATING]


def test_building_the_edge_changes_nothing_users_reach(tmp_path):
    d = _world(tmp_path)
    r = _run(d)
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["dns"] == ALB and s["default"] == "forward" and s["header_rules"] == 0  # DNS and the load balancer untouched
    assert s["sg"] == {"world443": True, "world80": True, "pl443": False}
    assert s["cert"]["status"] == "ISSUED" and s["origin_value"] == SECRET and s["acl"]["tags"]["testrobin:mode"] == "count"
    assert s["dist"]["config"]["WebACLId"] == "arn:acl" and s["delivery"] and s["plan"] is None
    assert "edge checked through d111.cloudfront.net" in r.stdout and "still points at " + ALB in r.stdout
    dns_changes = [c for c in _changes(d) if c[2] == "change-resource-record-sets"]
    assert len(dns_changes) == 1  # only the certificate's validation record
    # no credential reaches a log or a sample
    assert "SampledRequestsEnabled=false" in s["acl"]["visibility"] and s["acl"]["protection"]["DataProtections"]
    assert {"UriPath": {}} in s["waf_logging"]["RedactedFields"]
    assert s["delivery_fields"] and "cs-uri-stem" not in s["delivery_fields"] and "cs-uri-query" not in s["delivery_fields"]


def test_building_again_changes_nothing(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    first = len(_calls(d))
    assert _run(d).returncode == 0
    again = [c[2] for c in _calls(d)[first:] if c[0] == "aws" and c[2] in MUTATING]
    assert "create-web-acl" not in again and "update-web-acl" not in again
    assert "create-distribution" not in again and "update-distribution" not in again and "create-delivery" not in again


def test_a_broken_edge_stops_before_anything_moves(tmp_path):
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_ORIGIN="broken")
    assert r.returncode != 0 and "nothing users reach was changed" in r.stderr
    s = _state(d)
    assert s["dns"] == ALB and s["default"] == "forward" and s["sg"]["world443"] and s["plan"] is None


def test_the_switch_moves_dns_then_locks_the_load_balancer_then_takes_the_plan(tmp_path):
    d = _world(tmp_path)
    r = _run(d, "--switch")
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["dns"] == CF and s["default"] == "deny" and s["header_rules"] == 1
    assert s["sg"] == {"world443": False, "world80": False, "pl443": True}
    assert s["plan"]["status"] == "ACTIVE" and s["plan"]["tier"] == "PRO" and s["plan"]["resources"] == ["arn:dist", "arn:acl"]
    order = [c[2] for c in _changes(d)]
    a_record = max(i for i, c in enumerate(_changes(d)) if c[2] == "change-resource-record-sets")
    assert a_record < order.index("create-rule") < order.index("modify-listener") < order.index("authorize-security-group-ingress")
    assert order.index("modify-listener") < order.index("create-subscription") < order.index("approve-paid-subscription")
    direct = [c for c in _calls(d) if c[0] == "curl" and f"app.testrobin.ai:443:{ALB_IP}" in c]
    assert direct, "the lock is checked with a direct request"


def test_the_way_back_opens_the_load_balancer_before_dns_moves_back(tmp_path):
    d = _world(tmp_path)
    assert _run(d, "--switch").returncode == 0
    before = len(_changes(d))
    r = _run(d, "--back")
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["dns"] == ALB and s["default"] == "forward" and s["header_rules"] == 0
    assert s["sg"] == {"world443": True, "world80": True, "pl443": False}
    back = [c[2] for c in _changes(d)[before:]]
    assert back.index("modify-listener") < back.index("change-resource-record-sets")
    assert back.index("authorize-security-group-ingress") < back.index("change-resource-record-sets")


def test_block_mode_switches_the_rules_and_a_later_build_keeps_it(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    assert _run(d, "--block").returncode == 0
    s = _state(d)
    assert s["acl"]["tags"]["testrobin:mode"] == "block" and s["acl"]["rules"][4]["Action"].get("Block")
    assert _run(d, "--switch").returncode == 0
    assert _state(d)["acl"]["tags"]["testrobin:mode"] == "block"


def test_status_only_reads(tmp_path):
    d = _world(tmp_path)
    assert _run(d, "--switch").returncode == 0
    before = len(_changes(d))
    r = _run(d, "--status")
    assert r.returncode == 0, r.stderr
    assert len(_changes(d)) == before
    assert "load balancer: locked" in r.stdout and "app.testrobin.ai points at: " + CF in r.stdout


def test_the_origin_secret_never_appears_on_a_command_line(tmp_path):
    d = _world(tmp_path)
    for args in ((), ("--switch",), ("--status",), ("--back",)):
        assert _run(d, *args).returncode == 0
    assert _state(d)["origin_value"] == SECRET
    leaked = [c for c in _calls(d) if any(SECRET in str(x) for x in c)]
    assert leaked == []


def test_a_plain_rebuild_keeps_the_rules_blocking(tmp_path):
    # Build, --block, build again: the rules must still block.
    d = _world(tmp_path)
    assert _run(d).returncode == 0 and _run(d, "--block").returncode == 0
    assert _run(d).returncode == 0
    s = _state(d)
    assert s["acl"]["tags"]["testrobin:mode"] == "block" and all("Block" in r["Action"] for r in s["acl"]["rules"][4:])


def test_a_failed_cloudfront_allowance_removes_nothing(tmp_path):
    # if CloudFront's way in cannot be added, the open way in stays.
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_FAIL="authorize-pl443")
    assert r.returncode != 0 and "nothing was removed" in r.stderr
    assert _state(d)["sg"] == {"world443": True, "world80": True, "pl443": False}


def test_a_failed_reopening_on_the_way_back_removes_nothing(tmp_path):
    # if the open way in cannot be added back, CloudFront's way in stays.
    d = _world(tmp_path)
    assert _run(d, "--switch").returncode == 0
    r = _run(d, "--back", FAKE_FAIL="authorize-world")
    assert r.returncode != 0 and "nothing was removed" in r.stderr
    s = _state(d)
    assert s["sg"]["pl443"] and s["dns"] == CF and s["header_rules"] == 1


def test_a_failed_plan_is_not_reported_as_success(tmp_path):
    # the switch ends only with an ACTIVE Pro plan; otherwise it says so.
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_PLAN="failed")
    assert r.returncode != 0 and "FAILED" in r.stderr and "pay-as-you-go" in r.stderr and "switched:" not in r.stdout


def test_the_switch_waits_for_the_plan_to_become_active(tmp_path):
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_PLAN="sync", FAKE_PLAN_SYNC="1", EDGE_TRIES="4")
    assert r.returncode == 0, r.stderr
    assert "plan: Pro, ACTIVE" in r.stdout and _state(d)["plan"]["status"] == "ACTIVE"


def test_an_existing_plan_that_is_not_pro_stops_with_a_clear_message(tmp_path):
    d = _world(tmp_path)
    s = json.loads((d / "state.json").read_text())
    s["plan"] = {"arn": "arn:plan", "status": "ACTIVE", "tier": "BUSINESS", "resources": ["arn:dist", "arn:acl"]}
    (d / "state.json").write_text(json.dumps(s))
    r = _run(d, "--switch")
    assert r.returncode != 0 and "not the Pro plan" in r.stderr and _state(d)["plan"]["tier"] == "BUSINESS"


def test_the_build_waits_for_the_certificates_validation_record(tmp_path):
    # Live, 2026-11-06: right after request-certificate ACM has no validation record yet, and the query prints
    # a single None, not "None<tab>None". The first build took that for the record and stopped at once.
    d = _world(tmp_path)
    r = _run(d, FAKE_RECORD_LATE="1", EDGE_TRIES="3")
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["record_asked"] and s["validation"] and s["cert"]["status"] == "ISSUED"


def _blocking(d):
    rules = _state(d)["acl"]["rules"]
    return (all(r["OverrideAction"] == {"None": {}} for r in rules[:4])
            and all("Block" in r["Action"] for r in rules[4:]))


@pytest.mark.parametrize("read", ["wafv2 list-web-acls", "wafv2 get-web-acl"])
def test_a_failed_read_of_the_web_acl_stops_a_rebuild_before_it_changes_anything(tmp_path, read):
    # A read that fails once (AWS throttling) must never turn blocking rules
    # into counting ones; the rebuild stops before any change.
    d = _world(tmp_path)
    assert _run(d).returncode == 0 and _run(d, "--block").returncode == 0
    before = len(_changes(d))
    r = _run(d, FAKE_FAIL_ONCE=read)
    assert r.returncode != 0 and "nothing was changed" in r.stderr and "built;" not in r.stdout
    assert _changes(d)[before:] == [] and _blocking(d) and _state(d)["acl"]["tags"]["testrobin:mode"] == "block"


def test_a_failed_tag_read_keeps_the_rules_blocking(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0 and _run(d, "--block").returncode == 0
    assert _run(d, FAKE_FAIL_ONCE="wafv2 list-tags-for-resource").returncode == 0
    assert _blocking(d) and _state(d)["acl"]["tags"]["testrobin:mode"] == "block"


def test_a_rebuild_takes_the_mode_from_the_rules_not_from_a_stale_tag(tmp_path):
    # --block updated the rules, then its tag write failed: the tag still says count. A rebuild keeps blocking.
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    assert _run(d, "--block", FAKE_FAIL_ONCE="wafv2 tag-resource").returncode != 0
    assert _blocking(d) and _state(d)["acl"]["tags"]["testrobin:mode"] == "count"  # the stale tag
    assert _run(d).returncode == 0
    assert _blocking(d) and _state(d)["acl"]["tags"]["testrobin:mode"] == "block"



def test_the_lock_waits_for_the_listener_change_to_reach_the_load_balancer(tmp_path):
    # Live, 2026-11-06: the first switch checked the lock right after changing the listener, got the old answer
    # (200) from the load balancer and stopped; a minute later every node answered 403. The check now waits.
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_LISTENER_LAG="2", EDGE_TRIES="4")
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["default"] == "deny" and s["sg"] == {"world443": False, "world80": False, "pl443": True}
    assert s["plan"]["status"] == "ACTIVE"


def test_a_lock_that_never_takes_effect_stops_before_the_load_balancer_is_closed(tmp_path):
    d = _world(tmp_path)
    r = _run(d, "--switch", FAKE_LISTENER_LAG="99", EDGE_TRIES="3")
    assert r.returncode != 0 and "must get 403" in r.stderr
    assert _state(d)["sg"] == {"world443": True, "world80": True, "pl443": False} and _state(d)["plan"] is None


def test_the_way_back_waits_for_the_listener_change_too(tmp_path):
    d = _world(tmp_path)
    assert _run(d, "--switch").returncode == 0
    r = _run(d, "--back", FAKE_LISTENER_LAG="2", EDGE_TRIES="4")
    assert r.returncode == 0, r.stderr
    s = _state(d)
    assert s["dns"] == ALB and s["default"] == "forward" and s["sg"]["world443"]


@pytest.mark.parametrize("flow, refused, said", [(("--switch",), "revoke-world443", "could not remove world443"),
                                                 (("--switch",), "revoke-world80", "could not remove world80")])
def test_a_refused_removal_whose_text_names_not_found_is_not_taken_for_already_gone(tmp_path, flow, refused, said):
    """REQ-594: only EC2's own code for "the rule is not there", read from its place for that operation, lets a removal
    go on. The stand-in's refusal names a caller and a resource that hold that word."""
    d = _world(tmp_path)
    r = _run(d, *flow, FAKE_FAIL=refused)
    assert r.returncode != 0 and said in r.stderr and "An error occurred (UnauthorizedOperation)" in r.stderr, r.stdout + r.stderr
    assert _state(d)["sg"][refused[len("revoke-"):]] is True          # the rule is still there, and the script said so


# --- REQ-594: the origin secret is created only when SSM says there is none ---------------

@pytest.mark.parametrize("env, said", [
    (dict(FAKE_SSM_DENIED="1"), "the origin secret could not be read (An error occurred (AccessDeniedException)"),
    (dict(FAKE_FAIL_ONCE="ssm get-parameter"), "the origin secret could not be read (An error occurred (ThrottlingException)"),
    (dict(FAKE_SSM_UNDECRYPTABLE="1"), "the origin secret could not be read (An error occurred (InvalidKeyId)"),
])
@pytest.mark.parametrize("stored", [None, "the-value-already-stored"])
def test_a_failed_read_of_the_origin_secret_creates_nothing(tmp_path, env, said, stored):
    """A refusal, throttling or a failed decryption is not "there is none": no value is made, no create is tried and
    nothing after it is built, whether a value is stored or not."""
    d = _world(tmp_path)
    s = _state(d); s["origin_value"] = stored; (d / "state.json").write_text(json.dumps(s))
    r = _run(d, **env)
    # the message claims only what holds: the certificate's request comes before this read and may have been made
    assert r.returncode != 0 and said in r.stderr and "nothing was changed" not in r.stderr
    assert "the origin value, the firewall and the distribution were not changed" in r.stderr
    calls = _calls(d)
    assert not [c for c in calls if c[1:3] == ["ssm", "put-parameter"]] and not [c for c in calls if c[1] in ("wafv2", "cloudfront") and c[2].split("-")[0] in ("create", "update", "put", "tag", "delete")]
    assert _state(d)["origin_value"] == stored and _state(d)["acl"] is None and _state(d)["dist"] is None


def test_the_origin_secret_is_created_without_overwriting_and_read_back(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    puts = [c for c in _calls(d) if c[1:3] == ["ssm", "put-parameter"]]
    assert len(puts) == 1 and "--no-overwrite" in puts[0] and "--overwrite" not in puts[0]
    reads = [c for c in _calls(d) if c[1:3] == ["ssm", "get-parameter"] and "--with-decryption" in c]
    assert len(reads) == 2 and _state(d)["origin_value"] == SECRET


def test_another_creators_origin_secret_is_the_one_used(tmp_path):
    """The create loses to another creator: the stored value is used everywhere, never the one made here."""
    d = _world(tmp_path)
    r = _run(d, FAKE_SSM_RACE="1")
    s = _state(d)
    assert r.returncode == 0 and s["origin_value"] == "a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75"
    assert SECRET not in json.dumps(s) and "a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75a0077e75" in json.dumps(s["dist"])


def test_a_refused_create_of_the_origin_secret_stops_the_setup(tmp_path):
    d = _world(tmp_path)
    r = _run(d, FAKE_SSM_PUT_DENIED="1")
    assert r.returncode != 0 and "the origin secret could not be created (An error occurred (AccessDeniedException)" in r.stderr
    assert _state(d)["origin_value"] is None and _state(d)["acl"] is None and _state(d)["dist"] is None


# --- REQ-594 part 5: the build, the switch and the way back are executors of the edge tool's coordinator ----------
WAKE_URL = "https://abc123def456.lambda-url.us-east-2.on.aws/"


def _with(d, **changes):
    s = _state(d)
    s.update(changes)
    (d / "state.json").write_text(json.dumps(s))


def test_a_build_holds_the_edge_before_it_reads_and_releases_it_only_after_the_read_back(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    _with(d, wake_url=WAKE_URL)                                    # the route goes in: this build updates the distribution
    before = len(_calls(d))
    r = _run(d)
    assert r.returncode == 0, r.stderr
    calls = _calls(d)[before:]
    hold = calls.index(["edge", "--hold", "build"])                # before drift_check reads the distribution, and before any change
    assert hold < next(i for i, c in enumerate(calls) if c[1:3] == ["cloudfront", "list-distributions"])
    assert not [c for c in calls[:hold] if c[0] == "aws" and len(c) > 2 and c[2] in MUTATING]
    update = next(i for i, c in enumerate(calls) if c[:2] == ["edge", "--held-update"])
    assert calls[update][2] == "h" * 32 and calls[update + 1][1:3] == ["cloudfront", "update-distribution"]
    assert [i for i, c in enumerate(calls) if c[1:3] == ["cloudfront", "update-distribution"]] == [update + 1]      # never sent beside the tool
    readback = max(i for i, c in enumerate(calls) if c[1:3] == ["cloudfront", "get-distribution-config"])
    assert calls.index(["edge", "--release", "h" * 32]) > readback


@pytest.mark.parametrize("first, mode", [(None, ()), (None, ("--switch",)), ((), ("--block",)), (("--switch",), ("--back",)), ((), ("--without-wake",))])
def test_each_held_mode_releases_its_hold_as_its_very_last_effect(tmp_path, first, mode):
    """The edge contract v .5: a held path releases at the END of its whole run, after every change and check
    of it, --block included; the hold comes before any change."""
    d = _world(tmp_path)
    if first is not None:
        assert _run(d, *first).returncode == 0
    before = len(_calls(d))
    r = _run(d, *mode)
    assert r.returncode == 0, r.stderr
    calls = _calls(d)[before:]
    hold = next(i for i, c in enumerate(calls) if c[:2] == ["edge", "--hold"])
    released = calls.index(["edge", "--release", "h" * 32])
    assert not [c for c in calls[:hold] if c[0] == "aws" and len(c) > 2 and c[2] in MUTATING]
    assert [c for c in calls if c[0] == "aws" and len(c) > 2 and c[2] in MUTATING] and released == len(calls) - 1
    assert [c[:2] for c in calls if c[:2] == ["edge", "--release"]] == [["edge", "--release"]]


def test_block_is_refused_while_the_coordinator_is_held_and_changes_nothing(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    _with(d, edge={"busy": True})
    before, changes = len(_calls(d)), len(_changes(d))
    r = _run(d, "--block")
    calls = _calls(d)[before:]
    assert r.returncode == 1 and "could not be held for block" in r.stderr and calls[-1] == ["edge", "--hold", "block"]
    assert len(_changes(d)) == changes and not any(c[1:3] == ["wafv2", "get-web-acl"] for c in calls)


def test_another_edge_operation_on_this_machine_stops_the_build_before_it_reads_the_distribution(tmp_path):
    import fcntl
    import os
    d = _world(tmp_path)
    lock = d / ".testrobin" / "edge_routes" / ".executor.lock"
    lock.parent.mkdir(parents=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r = _run(d)
    finally:
        os.close(fd)
    assert r.returncode == 1 and "another edge operation runs" in r.stderr
    assert not [c for c in _calls(d) if c[0] == "edge" or (len(c) > 2 and (c[2] in MUTATING or c[1:3] == ["cloudfront", "list-distributions"]))]


def test_a_held_coordinator_stops_the_build_before_anything_is_read(tmp_path):
    d = _world(tmp_path)
    _with(d, edge={"busy": True})
    r = _run(d)
    calls = _calls(d)
    assert r.returncode == 1 and "could not be held for build" in r.stderr and calls[-1] == ["edge", "--hold", "build"]
    assert not [c for c in calls if c[0] == "aws" and len(c) > 2 and (c[2] in MUTATING or c[1:3] == ["cloudfront", "list-distributions"])]


@pytest.mark.parametrize("answer", ["unknown", "refused", "pending"])
def test_an_update_the_edge_tool_does_not_accept_ends_pending_and_keeps_the_hold(tmp_path, answer):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    _with(d, wake_url=WAKE_URL, edge={"update": answer})
    before = len(_calls(d))
    r = _run(d)
    calls = _calls(d)[before:]
    assert r.returncode == 2 and "PENDING" in r.stderr and f"update was {answer}" in r.stderr and "stays held" in r.stderr
    assert ["edge", "--release", "h" * 32] not in calls and not any(c[1:3] == ["cloudfront", "tag-resource"] for c in calls)


def test_an_earlier_runs_update_sent_again_ends_pending_untagged_and_keeps_the_hold(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    _with(d, wake_url=WAKE_URL, edge={"update": "replayed"})
    before = len(_calls(d))
    r = _run(d)
    calls = _calls(d)[before:]
    assert r.returncode == 2 and "an earlier run's stored update was sent again" in r.stderr
    assert ["edge", "--release", "h" * 32] not in calls and not any(c[1:3] == ["cloudfront", "tag-resource"] for c in calls)


def test_a_build_at_the_origin_shape_names_to_alb_and_changes_nothing(tmp_path):
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    s["dist"]["config"]["Comment"] = "changed elsewhere"             # no longer what the template builds
    s["edge"] = {"shape": "origin"}
    (d / "state.json").write_text(json.dumps(s))
    before = len(_changes(d))
    r = _run(d)
    assert r.returncode == 1 and "the edge is at the origin (route direct): make setup-edge ARGS=--to-alb first" in r.stderr
    assert len(_changes(d)) == before


def test_the_legacy_way_back_runs_only_when_the_edge_tool_allows_it(tmp_path):
    d = _world(tmp_path)
    assert _run(d, "--switch").returncode == 0
    _with(d, edge={"guard": "the owner is active: make setup-edge ARGS=--to-alb"})
    before, changes = len(_calls(d)), len(_changes(d))
    r = _run(d, "--back")
    assert r.returncode == 1 and "the way back by DNS is refused" in r.stderr and "make setup-edge ARGS=--to-alb" in r.stderr
    assert [c[:2] for c in _calls(d)[before:] if c[0] == "edge"] == [["edge", "--hold"], ["edge", "--back-guard"]] and len(_changes(d)) == changes
    _with(d, edge={})
    r = _run(d, "--back")
    assert r.returncode == 0, r.stderr
    assert _state(d)["dns"] == ALB and _calls(d)[-1] == ["edge", "--release", "h" * 32]
