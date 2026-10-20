"""REQ-592 "The switch": guards for deploy/aws/switch-website-domain.sh.

The real script runs against stand-ins for aws, curl and dig that keep a small world in files:
the Route 53 zone, Amplify's domain and the app's redirect rules. The aws stand-in behaves the
way Amplify was measured to behave on preview.testrobin.ai (OPERATIONS.md §1d): it writes a
name's record once when the name is added, overwrites a record of the type it wants (the apex A),
is blocked by any other type, and on disconnect deletes only the records it wrote. Route 53
change batches are applied atomically and refused like AWS refuses them. Nothing reaches AWS.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "deploy" / "aws" / "switch-website-domain.sh"
_ALB = "fake-alb.us-east-2.elb.amazonaws.com"
_DIST = "dfake.cloudfront.net"
_NAMES = ["testrobin.ai", "www.testrobin.ai", "architecture.testrobin.ai"]

_FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2])
def rd(n, default=None):
    p = os.path.join(D, n); return json.load(open(p)) if os.path.exists(p) else default
def wr(n, v): json.dump(v, open(os.path.join(D, n), "w"))
def arg(flag): return a[a.index(flag) + 1]
def file_arg(flag): return json.load(open(arg(flag)[len("file://"):]))
with open(os.path.join(D, "log"), "a") as log:
    log.write("AWS " + " ".join(x if not x.startswith("file://") else open(x[7:]).read() for x in a) + "\n")
recs, dom, rules = rd("records.json"), rd("domain.json"), rd("rules.json", [])
key = lambda r: (r["Name"], r["Type"])
def apply(changes):
    cur = {key(r): r for r in recs}
    for c in changes:
        r, k = c["ResourceRecordSet"], key(c["ResourceRecordSet"])
        if c["Action"] == "DELETE":
            if cur.get(k) != r: sys.exit("InvalidChangeBatch: no such record " + str(k))
            del cur[k]
        elif c["Action"] == "CREATE" and k in cur: sys.exit("InvalidChangeBatch: exists " + str(k))
        else: cur[k] = r
    names = {}
    for n, t in cur: names.setdefault(n, set()).add(t)
    if any("CNAME" in ts and len(ts) > 1 for ts in names.values()): sys.exit("InvalidChangeBatch: CNAME clash")
    wr("records.json", list(cur.values()))
def amplify_writes(prefixes):  # once, when a name is added: overwrite its own type, blocked by any other
    wrote = rd("wrote.json", [])
    for p in prefixes:
        n = (p + "." if p else "") + "testrobin.ai."
        types = {r["Type"] for r in recs if r["Name"] == n}
        if p == "" and os.environ.get("FAKE_APEX") != "wait":
            r = {"Name": n, "Type": "A", "AliasTarget": {"HostedZoneId": "Z2FDTNDATAQYW2", "DNSName": "%s." % DIST, "EvaluateTargetHealth": False}}
        elif p and not types - {"CNAME"}:
            r = {"Name": n, "Type": "CNAME", "TTL": 500, "ResourceRecords": [{"Value": DIST}]}
        else:
            continue
        apply([{"Action": "UPSERT", "ResourceRecordSet": r}]); wrote.append(r)
        recs[:] = rd("records.json")
    wr("wrote.json", wrote)
def domain(settings):
    return {"domainName": "testrobin.ai", "domainStatus": os.environ.get("FAKE_STATUS", "AWAITING_APP_CNAME"),
            "subDomains": [{"subDomainSetting": s, "dnsRecord": "%s CNAME %s" % (s["prefix"], DIST)} for s in settings]}
DIST = "dfake.cloudfront.net"
if cmd == "route53 list-hosted-zones-by-name": print("/hostedzone/ZTEST")
elif cmd == "elbv2 describe-load-balancers": print("fake-alb.us-east-2.elb.amazonaws.com\tZALB")
elif cmd == "amplify list-apps": print("appx")
elif cmd == "amplify get-app" and "--query" in a: print("appx.amplifyapp.com")
elif cmd == "amplify get-app": print(json.dumps({"app": {"appId": "appx", "customRules": rules}}))
elif cmd == "amplify update-app": wr("rules.json", file_arg("--custom-rules"))
elif cmd == "amplify list-domain-associations": print(json.dumps(dom))
elif cmd in ("amplify create-domain-association", "amplify update-domain-association"):
    settings = file_arg("--sub-domain-settings"); old = [s["subDomainSetting"]["prefix"] for s in (dom or {}).get("subDomains", [])]
    wr("domain.json", domain(settings)); amplify_writes([s["prefix"] for s in settings if s["prefix"] not in old])
elif cmd == "amplify delete-domain-association":
    os.remove(os.path.join(D, "domain.json"))
    if os.environ.get("FAKE_DISCONNECT") == "greedy":  # deletes by name, whatever the record holds
        wr("records.json", [r for r in recs if key(r) != ("testrobin.ai.", "A")])
    else:  # deletes exactly the records it wrote, as measured
        wr("records.json", [r for r in recs if r not in rd("wrote.json", [])])
elif cmd == "route53 list-resource-record-sets": print(json.dumps({"ResourceRecordSets": recs}))
elif cmd == "route53 change-resource-record-sets": apply(file_arg("--change-batch")["Changes"]); print("/change/C1")
elif cmd == "route53 wait": pass
else: sys.exit("UNEXPECTED aws " + " ".join(a))
'''

_FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]
open(os.path.join(D, "log"), "a").write("CURL " + " ".join(a) + "\n")
url = [x for x in a if x.startswith("http")][-1]; scheme, rest = url.split("://"); host, _, path = rest.partition("/"); path = "/" + path
recs = json.load(open(os.path.join(D, "records.json")))
rules = json.load(open(os.path.join(D, "rules.json"))) if os.path.exists(os.path.join(D, "rules.json")) else []
dom = json.load(open(os.path.join(D, "domain.json"))) if os.path.exists(os.path.join(D, "domain.json")) else None
def lands():
    if "--connect-to" in a: return "amplify" if "cloudfront" in a[a.index("--connect-to") + 1] else "?"
    for r in recs:
        if r["Name"] == host + "." and r["Type"] in ("A", "CNAME"):
            t = (r.get("AliasTarget") or {}).get("DNSName") or r["ResourceRecords"][0]["Value"]
            return "alb" if "elb" in t else "amplify"
    return "?"
def answer():
    if host.startswith("prod.appx"): return (200, "SITE") if os.environ.get("FAKE_SITE") != "down" else (404, "")
    if host == "app.testrobin.ai": return (200, '{"status": "ok"}' if path == "/health" else "APP") if os.environ.get("FAKE_APP") != "down" else None
    where = lands()
    if where == "alb":
        if host == "www.testrobin.ai": return None  # no certificate on the load balancer covers www
        if scheme == "http": return (301, "", "https://%s/" % host)
        return (200, '{"status": "ok"}' if path == "/health" else "APP")
    prefixes = [s["subDomainSetting"]["prefix"] for s in (dom or {}).get("subDomains", [])]
    if where != "amplify" or (host.split(".")[0] if host != "testrobin.ai" else "") not in prefixes: return None
    if os.environ.get("FAKE_HOSTING") == "never": return None
    if host == "testrobin.ai" and "--connect-to" not in a:
        n = int(open(os.path.join(D, "gap")).read()) if os.path.exists(os.path.join(D, "gap")) else int(os.environ.get("FAKE_GAP", "0"))
        open(os.path.join(D, "gap"), "w").write(str(max(n - 1, 0)))
        if n > 0: return None
    for r in rules:
        src = r["source"].replace("<*>", "")
        if ("%s://%s%s" % (scheme, host, path)).startswith(src): return (int(r["status"]), "", r["target"].replace("<*>", path[1:]))
    if scheme == "http": return (301, "", "https://%s/" % host)
    return (200, "SITE")
res = answer()
code, body, loc = (0, "", "") if res is None else (res + ("",))[:3]
if "-o" in a and a[a.index("-o") + 1] != "/dev/null": open(a[a.index("-o") + 1], "w").write(body)
elif "-o" not in a: sys.stdout.write(body)
if "-w" in a: sys.stdout.write(a[a.index("-w") + 1].replace("%{http_code}", "%03d" % code).replace("%{redirect_url}", loc))
sys.exit(35 if res is None else 22 if code >= 400 and any(x.startswith("-f") for x in a) else 0)
'''

_FAKE_DIG = '#!/usr/bin/env bash\n[ "${FAKE_V6:-no}" = yes ] && echo "2600:9000::1"\nexit 0\n'


def _alb(name, rtype):
    return {"Name": name + ".", "Type": rtype, "AliasTarget": {
        "HostedZoneId": "ZALB", "DNSName": _ALB + ".", "EvaluateTargetHealth": False}}


def _zone(**override):
    recs = [_alb(n, t) for n in _NAMES for t in ("A", "AAAA")]
    recs.append({"Name": "testrobin.ai.", "Type": "TXT", "TTL": 3600, "ResourceRecords": [{"Value": '"x"'}]})
    for name, rr in override.items():
        recs = [r for r in recs if r["Name"] != name + "."] + rr
    return recs


def _world(tmp_path, records=None, domain=None, rules=None):
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL), ("dig", _FAKE_DIG)):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "records.json").write_text(json.dumps(records if records is not None else _zone()))
    if domain is not None:
        (tmp_path / "domain.json").write_text(json.dumps(domain))
    (tmp_path / "rules.json").write_text(json.dumps(rules or []))
    (tmp_path / "log").write_text("")


def _run(tmp_path, *args, **fake):
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", FAKE_DIR=str(tmp_path),
               SWITCH_TRIES=fake.pop("tries", "6"), SWITCH_PAUSE="0", **fake)
    return subprocess.run(["bash", str(_SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120)


def _log(tmp_path):
    return (tmp_path / "log").read_text().splitlines()


def _states(tmp_path):
    recs = json.loads((tmp_path / "records.json").read_text())
    return {(r["Name"], r["Type"]): ((r.get("AliasTarget") or {}).get("DNSName")
                                     or r["ResourceRecords"][0]["Value"]) for r in recs}


def _index(lines, needle):
    return next(i for i, line in enumerate(lines) if needle in line)


_MUTATING = ("update-app", "create-domain-association", "update-domain-association",
             "delete-domain-association", "change-resource-record-sets")


def _mutations(tmp_path):
    return [line for line in _log(tmp_path) if line.startswith("AWS") and any(m in line for m in _MUTATING)]


def test_the_switch_moves_www_and_architecture_first_and_the_apex_last(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    s = _states(tmp_path)
    assert s[("www.testrobin.ai.", "CNAME")] == _DIST and s[("architecture.testrobin.ai.", "CNAME")] == _DIST
    assert s[("testrobin.ai.", "A")] == _DIST + "."
    assert ("testrobin.ai.", "AAAA") not in s  # the new hosting has no IPv6 address
    assert not any(k[0] != "testrobin.ai." and k[1] in ("A", "AAAA") for k in s)
    log = _log(tmp_path)
    rules, create = _index(log, "update-app"), _index(log, "create-domain-association")
    move, apex = _index(log, '"Type": "CNAME"'), _index(log, "update-domain-association")
    assert rules < create < move < apex
    assert '"prefix": ""' not in log[create]  # the apex is not added with the first two names
    assert "gap on testrobin.ai: 0 s" in r.stdout


def test_www_and_architecture_move_only_once_the_new_hosting_answers(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_HOSTING="never")
    assert r.returncode == 1 and "no name was moved" in r.stderr
    assert not any("change-resource-record-sets" in line for line in _mutations(tmp_path))
    assert ("www.testrobin.ai.", "A") in _states(tmp_path)


def test_the_apex_gap_is_waited_out_and_reported(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("testrobin.ai answered 000") == 3 and "gap on testrobin.ai:" in r.stdout


def test_a_gap_longer_than_the_limit_stops_with_the_way_back(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="99", tries="4")
    assert r.returncode == 1 and "does not serve the website" in r.stderr and "ARGS=--back" in r.stderr


def test_ipv6_follows_the_new_hosting(tmp_path):
    _world(tmp_path)
    assert _run(tmp_path, FAKE_V6="yes").returncode == 0
    assert _states(tmp_path)[("testrobin.ai.", "AAAA")] == _DIST + "."


def test_when_amplify_waits_for_the_apex_the_script_moves_it_once_the_hosting_answers(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_APEX="wait")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "moved testrobin.ai" in r.stdout and _states(tmp_path)[("testrobin.ai.", "A")] == _DIST + "."


@pytest.mark.parametrize("case", ["site", "app", "record", "domain", "rule"])
def test_a_failed_precondition_changes_nothing(tmp_path, case):
    fake, records, domain, rules = {}, None, None, None
    if case == "site":
        fake["FAKE_SITE"] = "down"
    elif case == "app":
        fake["FAKE_APP"] = "down"
    elif case == "record":  # www no longer points at the load balancer, and not at Amplify either
        records = _zone(**{"www.testrobin.ai": [{"Name": "www.testrobin.ai.", "Type": "CNAME", "TTL": 300,
                                                 "ResourceRecords": [{"Value": "elsewhere.example."}]}]})
    elif case == "domain":
        domain = {"domainName": "testrobin.ai", "domainStatus": "AVAILABLE", "subDomains": [
            {"subDomainSetting": {"prefix": "shop", "branchName": "prod"}, "dnsRecord": "shop CNAME " + _DIST}]}
    else:
        rules = [{"source": "https://www.testrobin.ai/<*>", "target": "https://elsewhere.example/", "status": "302"}]
    _world(tmp_path, records=records, domain=domain, rules=rules)
    r = _run(tmp_path, **fake)
    assert r.returncode == 1, r.stdout
    assert _mutations(tmp_path) == []


def test_a_second_run_continues_where_the_first_stopped(tmp_path):
    _world(tmp_path)
    assert _run(tmp_path, FAKE_GAP="99", tries="4").returncode == 1
    (tmp_path / "gap").write_text("0")
    (tmp_path / "log").write_text("")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any(m in line for line in _mutations(tmp_path)
                   for m in ("create-domain-association", "update-domain-association", '"Type": "CNAME"'))


def test_the_way_back_restores_the_load_balancer_before_disconnecting(tmp_path):
    other = {"source": "/<*>", "target": "/404.html", "status": "404"}
    _world(tmp_path, rules=[other])
    assert _run(tmp_path).returncode == 0
    (tmp_path / "log").write_text("")
    r = _run(tmp_path, "--back")
    assert r.returncode == 0, r.stdout + r.stderr
    log = _log(tmp_path)
    assert _index(log, "change-resource-record-sets") < _index(log, "delete-domain-association")
    s = _states(tmp_path)
    assert all(s[(n + ".", t)] == _ALB + "." for n in _NAMES for t in ("A", "AAAA"))
    assert not any(t == "CNAME" for _, t in s) and not (tmp_path / "domain.json").exists()
    assert json.loads((tmp_path / "rules.json").read_text()) == [other]


def test_the_way_back_restores_a_record_the_disconnect_removed(tmp_path):
    _world(tmp_path)
    assert _run(tmp_path).returncode == 0
    r = _run(tmp_path, "--back", FAKE_DISCONNECT="greedy")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "lost its record" in r.stdout and _states(tmp_path)[("testrobin.ai.", "A")] == _ALB + "."


def test_status_only_reads(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, "--status")
    assert r.returncode == 0 and "testrobin.ai alb -" in r.stdout and _mutations(tmp_path) == []


def test_unknown_arguments_are_refused(tmp_path):
    _world(tmp_path)
    assert _run(tmp_path, "--now").returncode == 1 and _mutations(tmp_path) == []


def test_make_target_runs_the_script_with_args():
    makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "switch-website-domain:\n\tbash deploy/aws/switch-website-domain.sh $(ARGS)" in makefile
