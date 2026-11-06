"""REQ-574 phase A: deploy/aws/setup-edge.sh, run as itself.

Stand-ins for aws, curl, dig, openssl and sleep keep the account's state in a file
(FAKE_DIR/state.json) and log every call (calls.jsonl), so the order of the changes, what each mode
leaves alone and where the origin secret goes can be checked without AWS.
"""
import json
import subprocess
from pathlib import Path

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
def fail(msg): print(msg, file=sys.stderr); sys.exit(254)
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
    if not S["origin_value"]: fail("ParameterNotFound")
    out(S["origin_value"] if "Value" in q else "/testrobin/EDGE_ORIGIN_SECRET")
elif cmd == "ssm put-parameter":
    S["origin_value"] = open(arg("--value")[len("file://"):]).read().strip(); save()
elif cmd == "wafv2 list-web-acls":
    acl = S["acl"]; out(acl["id"], acl["arn"], acl["token"]) if acl else out(None)
elif cmd == "wafv2 create-web-acl":
    S["acl"] = {"id": "acl1", "arn": "arn:acl", "token": "t1", "tags": {}, "rules": jfile("--rules")}; save(); out("arn:acl")
elif cmd == "wafv2 update-web-acl": S["acl"]["rules"] = jfile("--rules"); save()
elif cmd == "wafv2 tag-resource":
    for t in a[a.index("--tags") + 1:]:
        if not t.startswith("Key="): break
        k, v = t[4:].split(",Value="); S["acl"]["tags"][k] = v
    save()
elif cmd == "wafv2 list-tags-for-resource":
    key = q.split("Key=='")[1].split("'")[0]; out(S["acl"]["tags"].get(key))
elif cmd == "wafv2 put-logging-configuration": pass
elif cmd == "logs create-log-group":
    if arg("--log-group-name") in S["groups"]: fail("ResourceAlreadyExistsException")
    S["groups"].append(arg("--log-group-name")); save()
elif cmd in ("logs put-retention-policy", "logs put-delivery-source"): pass
elif cmd == "logs describe-log-groups": out("arn:aws:logs:us-east-1:1:log-group:" + arg("--log-group-name-prefix") + ":*")
elif cmd == "logs put-delivery-destination": out("arn:dest")
elif cmd == "logs describe-deliveries": out("d1" if S["delivery"] else None)
elif cmd == "logs create-delivery": S["delivery"] = True; save()
elif cmd == "cloudfront list-distributions":
    d = S["dist"]; out(d["id"], d["arn"], d["domain"], "Deployed") if d else out(None)
elif cmd == "cloudfront get-distribution-config": out(S["dist"]["ref"] if "CallerReference" in q else "E-TAG")
elif cmd == "cloudfront create-distribution":
    c = jfile("--distribution-config")
    if os.environ.get("FAKE_ORIGIN") == "broken": c["broken"] = True
    S["dist"] = {"id": "E1", "arn": "arn:dist", "domain": "d111.cloudfront.net", "ref": c["CallerReference"], "tags": {},
                 "config": c}; save()
    out("E1", "arn:dist", "d111.cloudfront.net")
elif cmd == "cloudfront update-distribution": S["dist"]["config"] = jfile("--distribution-config"); save()
elif cmd == "cloudfront tag-resource":
    item = arg("--tags")[len("Items=[{"):-2]; k, v = item[4:].split(",Value="); S["dist"]["tags"][k] = v; save()
elif cmd == "cloudfront list-tags-for-resource":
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
elif cmd == "elbv2 modify-listener":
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
    if "--ip-permissions" in a: S["sg"]["pl443"] = on
    else: S["sg"]["world" + arg("--port")] = on
    save()
elif cmd == "pricing-plan-manager list-subscriptions":
    p = S["plan"]
    print(json.dumps({"subscriptionSummaries": [{"arn": p["arn"], "status": p["status"], "eTag": "e1",
                                                 "resourceArns": p["resources"]}] if p else []}))
elif cmd == "pricing-plan-manager create-subscription":
    S["plan"] = {"arn": "arn:plan", "status": "PENDING_APPROVAL", "resources": a[a.index("--resource-arns") + 1:][:2],
                 "tier": arg("--plan-tier")}; save()
elif cmd == "pricing-plan-manager approve-paid-subscription": S["plan"]["status"] = "ACTIVE"; save()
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
if not (via_cloudfront and (not S["dist"] or S["dist"]["config"].get("broken"))):
    if S["default"] == "deny" and headers.get("x-testrobin-origin") != S.get("header_value"): code, body = 403, "denied"
    elif path == "/health": code, body = 200, '{"status": "ok"}'
    elif path == "/.well-known/agent-card.json": code, body = 200, "{}"
    elif path in ("/a2a", "/traces"): code, body = 401, ""
    elif path == "/ws": code, body = (101 if headers.get("upgrade") == "websocket" else 400), ""
    else: code, body = 200, "APP"
if arg("-D"):
    open(arg("-D"), "w").write(f"HTTP/2 {code}\r\n" + ("via: 1.1 x.cloudfront.net (CloudFront)\r\n" if via_cloudfront else ""))
if arg("-o") == "/dev/null": sys.stdout.write(str(code) if arg("-w") else "")
else: sys.stdout.write(body)
'''

_FAKE_DIG = r'''#!/usr/bin/env python3
import sys
name = sys.argv[-1]
print({"d111.cloudfront.net": "203.0.113.10", "testrobin-alb-1.us-east-2.elb.amazonaws.com": "198.51.100.20"}.get(name, ""))
'''


def _world(tmp_path):
    d = tmp_path / "fake"
    (d / "bin").mkdir(parents=True)
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL), ("dig", _FAKE_DIG),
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
    e = {"PATH": f"{d / 'bin'}:/usr/bin:/bin", "FAKE_DIR": str(d), "EDGE_TRIES": "2", "EDGE_PAUSE": "0", **env}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e)


def _calls(d):
    return [json.loads(line) for line in (d / "calls.jsonl").read_text().splitlines()] if (d / "calls.jsonl").exists() else []


def _state(d):
    return json.loads((d / "state.json").read_text())


MUTATING = {"change-resource-record-sets", "create-rule", "modify-listener", "delete-rule", "authorize-security-group-ingress",
            "revoke-security-group-ingress", "request-certificate", "put-parameter", "create-web-acl", "update-web-acl",
            "tag-resource", "put-logging-configuration", "create-log-group", "put-retention-policy", "put-delivery-source",
            "put-delivery-destination", "create-delivery", "create-distribution", "update-distribution",
            "create-subscription", "approve-paid-subscription"}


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
