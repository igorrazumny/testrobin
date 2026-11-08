"""REQ-592 "The switch": guards for deploy/aws/switch-website-domain.sh.

The real script runs against stand-ins for aws, curl and dig that keep a small world in files:
the Route 53 zone, Amplify's domain and the app's redirect rules. The aws stand-in behaves the
way Amplify was measured to behave on preview.testrobin.ai (OPERATIONS.md §1d): it writes a
name's record once when the name is added, overwrites a record of the type it wants (the apex A),
is blocked by any other type, and on disconnect deletes only the records it wrote. Its domain is
AVAILABLE once every connected name points at its hosting (FAKE_AVAILABLE_AFTER seconds later), and
it refuses to update the domain before that (seen live 2026-11-05). Redirect rules work as Amplify
documents them: a domain rule has no path and gets the request's path and query appended; a domain
rule with a path is ignored without an error. A not-found rule works as measured live on 2026-11-06:
status 404 redirects (302) to its target, 404-200 serves it with status 404 at the address asked for.
Route 53 change batches are applied atomically and
refused like AWS refuses them. Nothing reaches AWS.
Time is a stand-in clock in a file: `date +%s` reads it, `sleep` advances it, and with FAKE_SLOW
a failed request takes its whole -m limit. The curl stand-in can be an IPv6-first client
(FAKE_PREFER_V6): without -4 it follows a name's AAAA record before its A record.
"""
import json
import os
import re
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
# Slow AWS on the stand-in clock (FAKE_AWS_SLOW: seconds per command), in the apex window only: the
# apex update itself and every call after it. A call longer than the limit the stand-in timeout gave
# it is still running when it is killed: the clock moves to the limit, and nothing is done.
clock = os.path.join(D, "clock"); now = int(open(clock).read())
with open(os.path.join(D, "calls"), "a") as calls:
    calls.write(f"{now} {cmd}\n")
slow = json.loads(os.environ.get("FAKE_AWS_SLOW", "{}"))
if cmd in slow and (cmd == "amplify update-domain-association" or os.path.exists(os.path.join(D, "t_apex"))):
    took, limit = int(slow[cmd]), os.environ.get("FAKE_LIMIT")
    if limit is not None and took > int(limit):
        open(clock, "w").write(str(now + int(limit))); sys.exit(124)
    open(clock, "w").write(str(now + took))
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
def status():  # FAKE_STATUS, or as seen live: AVAILABLE once every connected name points at the hosting
    if os.environ.get("FAKE_STATUS") or not dom: return os.environ.get("FAKE_STATUS")
    at = lambda r: ((r.get("AliasTarget") or {}).get("DNSName") or r["ResourceRecords"][0]["Value"]).rstrip(".")
    for p in (s["subDomainSetting"]["prefix"] for s in dom["subDomains"]):
        if not any(r["Name"] == (p + "." if p else "") + "testrobin.ai." and r["Type"] in ("A", "CNAME") and at(r) == DIST for r in recs):
            return "AWAITING_APP_CNAME"
    ready = os.path.join(D, "ready_at")
    if not os.path.exists(ready): open(ready, "w").write(str(now))
    return "AVAILABLE" if now >= int(open(ready).read()) + int(os.environ.get("FAKE_AVAILABLE_AFTER", "0")) else "PENDING_DEPLOYMENT"
DIST = "dfake.cloudfront.net"
if cmd == "route53 list-hosted-zones-by-name": print("/hostedzone/ZTEST")
elif cmd == "elbv2 describe-load-balancers": print("fake-alb.us-east-2.elb.amazonaws.com\tZALB")
elif cmd == "amplify list-apps": print("appx")
elif cmd == "amplify get-app" and "--query" in a: print("appx.amplifyapp.com")
elif cmd == "amplify get-app": print(json.dumps({"app": {"appId": "appx", "customRules": rules}}))
elif cmd == "amplify update-app": wr("rules.json", file_arg("--custom-rules"))
elif cmd == "amplify list-domain-associations": print(json.dumps(dict(dom, domainStatus=status()) if dom else dom))
elif cmd in ("amplify create-domain-association", "amplify update-domain-association"):
    if cmd == "amplify update-domain-association":
        if status() != "AVAILABLE": sys.exit("BadRequestException: You cannot update a domain association that is not AVAILABLE")
        open(os.path.join(D, "t_apex"), "w").write(open(os.path.join(D, "clock")).read())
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
def lands():  # IPv4 with -4; an IPv6-first client (FAKE_PREFER_V6) follows the AAAA record first
    if "--connect-to" in a: return "amplify" if "cloudfront" in a[a.index("--connect-to") + 1] else "?"
    types = ("A", "CNAME") if "-4" in a or os.environ.get("FAKE_PREFER_V6") != "1" else ("AAAA", "A", "CNAME")
    for rtype in types:
        for r in recs:
            if r["Name"] == host + "." and r["Type"] == rtype:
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
    late = os.environ.get("FAKE_REDIRECTS")  # Amplify turns redirects on only once the domain is active
    for r in rules if not (late == "never" or (late == "late" and not os.path.exists(os.path.join(D, "t_apex")))) else []:
        src_host, slash, _ = r["source"].partition("://")[2].partition("/")  # a domain rule with a path is ignored
        if r["source"].startswith("https://") and not slash and scheme == "https" and host == src_host.lower():
            return (int(r["status"]), "", r["target"].rstrip("/") + path)
    if scheme == "http": return (301, "", "https://%s/" % host)
    for r in rules if late != "never" else []:  # a path rule (REQ-593's demo): "/x" exactly, "/x/<*>" anything below
        s = r["source"]
        if s.startswith("/") and s != "/<*>" and not r.get("condition") and (
                path == s or (s.endswith("/<*>") and path.startswith(s[:-3]))):
            return (int(r["status"]), "", r["target"])
    if "no-such-page" in path:  # not on the site: Amplify's empty 404, or what its not-found rule does, as measured
        # live 2026-11-06: status 404 is a 404 redirect (302 to the target), 404-200 serves the target with 404
        rule = next((r for r in rules if r.get("source") == "/<*>" and not r.get("condition")), None)
        if rule and os.environ.get("FAKE_NOT_FOUND") != "ignored":
            if rule["status"] == "404": return (302, "", "https://%s%s" % (host, rule["target"]))
            if rule["status"] == "404-200": return (404, "NOT FOUND")
        return (404, "")
    return (200, "SITE")
res = answer()
if res is None and os.environ.get("FAKE_SLOW") == "1":  # a failed request lasts until its (last) -m limit
    m = [a[i + 1] for i, x in enumerate(a) if x == "-m"]
    clock = os.path.join(D, "clock"); t = int(open(clock).read()) + int(m[-1]); open(clock, "w").write(str(t))
code, body, loc = (0, "", "") if res is None else (res + ("",))[:3]
if "-o" in a and a[a.index("-o") + 1] != "/dev/null": open(a[a.index("-o") + 1], "w").write(body)
elif "-o" not in a: sys.stdout.write(body)
if "-w" in a: sys.stdout.write(a[a.index("-w") + 1].replace("%{http_code}", "%03d" % code).replace("%{redirect_url}", loc))
sys.exit(35 if res is None else 22 if code >= 400 and any(x.startswith("-f") for x in a) else 0)
'''

_FAKE_DIG = '#!/usr/bin/env bash\n[ "${FAKE_V6:-no}" = yes ] && echo "2600:9000::1"\nexit 0\n'
_FAKE_DATE = '#!/usr/bin/env bash\ncase "$*" in *%s*) cat "$FAKE_DIR/clock" ;; *) echo 00:00:00Z ;; esac\n'
_FAKE_SLEEP = '#!/usr/bin/env bash\necho $(( $(cat "$FAKE_DIR/clock") + ${1%.*} )) > "$FAKE_DIR/clock"\n'
# coreutils timeout on the stand-in clock: the command learns its limit (the fake aws enforces it).
_FAKE_TIMEOUT = '#!/usr/bin/env bash\nsecs=$1; shift\nFAKE_LIMIT="$secs" exec "$@"\n'


def _alb(name, rtype):
    return {"Name": name + ".", "Type": rtype, "AliasTarget": {
        "HostedZoneId": "ZALB", "DNSName": _ALB + ".", "EvaluateTargetHealth": False}}


def _cloudfront(name, rtype, dist):
    return {"Name": name + ".", "Type": rtype, "AliasTarget": {
        "HostedZoneId": "Z2FDTNDATAQYW2", "DNSName": dist + ".", "EvaluateTargetHealth": False}}


def _zone(**override):
    recs = [_alb(n, t) for n in _NAMES for t in ("A", "AAAA")]
    recs.append({"Name": "testrobin.ai.", "Type": "TXT", "TTL": 3600, "ResourceRecords": [{"Value": '"x"'}]})
    for name, rr in override.items():
        recs = [r for r in recs if r["Name"] != name + "."] + rr
    return recs


def _world(tmp_path, records=None, domain=None, rules=None):
    for name, body in (("aws", _FAKE_AWS), ("curl", _FAKE_CURL), ("dig", _FAKE_DIG),
                       ("date", _FAKE_DATE), ("sleep", _FAKE_SLEEP), ("timeout", _FAKE_TIMEOUT)):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "records.json").write_text(json.dumps(records if records is not None else _zone()))
    if domain is not None:
        (tmp_path / "domain.json").write_text(json.dumps(domain))
    (tmp_path / "rules.json").write_text(json.dumps(rules or []))
    (tmp_path / "log").write_text("")
    (tmp_path / "clock").write_text("1000000")


def _run(tmp_path, *args, **fake):
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", FAKE_DIR=str(tmp_path),
               SWITCH_LIMIT=fake.pop("limit", "600"), SWITCH_PAUSE=fake.pop("pause", "5"), **fake)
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
    assert "gap: 0 s" in r.stdout


def test_www_and_architecture_move_only_once_the_new_hosting_answers(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_HOSTING="never", limit="20")
    assert r.returncode == 1 and "no name was moved" in r.stderr
    assert not any("change-resource-record-sets" in line for line in _mutations(tmp_path))
    assert ("www.testrobin.ai.", "A") in _states(tmp_path)


def test_the_apex_gap_is_waited_out_and_reported(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("testrobin.ai answered 000") == 3  # one 5-second pause after each
    assert "served the website 15 s after it was added; gap: 15 s" in r.stdout


def test_a_gap_longer_than_the_limit_stops_with_the_way_back(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="99", limit="20")
    assert r.returncode == 1 and "does not serve the website" in r.stderr and "ARGS=--back" in r.stderr


@pytest.mark.parametrize("limit,pause", [("600", "5"), ("60", "7")])
def test_the_limit_on_testrobin_ai_is_clock_time_with_every_request_counted(tmp_path, limit, pause):
    # 120 polls of up to 10 + 5 s ran for 1,800 s while the run said 600.
    # Here every failed request takes its whole -m. The run still stops at the limit, including when
    # the last request must be cut short (60/7), and reports the time it really took.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="999", FAKE_SLOW="1", limit=limit, pause=pause)
    assert r.returncode == 1 and "ARGS=--back" in r.stderr, r.stdout + r.stderr
    took = int((tmp_path / "clock").read_text()) - int((tmp_path / "t_apex").read_text())
    said = re.search(r"does not serve the website (\d+) s after it was added \(limit (\d+) s\)", r.stderr)
    assert said and int(said.group(1)) == took == int(limit) and said.group(2) == limit, (took, r.stderr)


def _calls_after(tmp_path, end):
    return [line for line in (tmp_path / "calls").read_text().splitlines() if int(line.split()[0]) >= end]


def test_slow_aws_reads_in_the_apex_window_are_cut_at_the_limit(tmp_path):
    # Each Route 53 read after the apex update spent 19 s (connect
    # and read just under their 10 s socket limits), so the run stopped at 603 s with a 600 s limit.
    # Every AWS call there now runs under timeout <time left>, so the run stops at the limit itself.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_GAP="999", FAKE_SLOW="1",
             FAKE_AWS_SLOW='{"route53 list-resource-record-sets": 19}')
    assert r.returncode == 1 and "ARGS=--back" in r.stderr, r.stdout + r.stderr
    start = int((tmp_path / "t_apex").read_text())
    took = int((tmp_path / "clock").read_text()) - start
    said = re.search(r"does not serve the website (\d+) s after it was added \(limit 600 s\)", r.stderr)
    assert said and int(said.group(1)) == took == 600, (took, r.stderr)
    assert _calls_after(tmp_path, start + 600) == []  # nothing was launched once the time was up


def test_an_apex_update_still_running_at_the_limit_is_cut_and_stops_the_switch(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_AWS_SLOW='{"amplify update-domain-association": 100000}')
    assert r.returncode == 1, r.stdout + r.stderr
    assert "adding testrobin.ai to Amplify did not finish within the limit (600 s of 600 s)" in r.stderr
    assert "ARGS=--back" in r.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    update = next(int(c.split()[0]) for c in calls if c.endswith("amplify update-domain-association"))
    assert int((tmp_path / "clock").read_text()) == update + 600  # killed at the limit, not after it
    assert calls[-1].endswith("amplify update-domain-association")  # and nothing ran after it


def test_an_aws_call_is_not_started_once_the_time_is_up(tmp_path):
    # The update spends the whole budget; the reads that would follow it are not launched.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_AWS_SLOW='{"amplify update-domain-association": 600}')
    assert r.returncode == 1 and "ARGS=--back" in r.stderr, r.stdout + r.stderr
    start = int((tmp_path / "t_apex").read_text()) - 600
    assert _calls_after(tmp_path, start + 600) == []


def test_an_ipv6_first_visitor_never_keeps_the_apex_on_the_load_balancer(tmp_path):
    # After Amplify moved the A record, the apex AAAA still led to the load
    # balancer, so an IPv6-first client kept getting the old app and the wait never ended. The AAAA
    # now leaves the load balancer before the apex is added, and the apex checks run over IPv4.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_PREFER_V6="1")
    assert r.returncode == 0, r.stdout + r.stderr
    log = _log(tmp_path)
    drop6 = next(i for i, line in enumerate(log)
                 if '"Action": "DELETE"' in line and '"Name": "testrobin.ai.", "Type": "AAAA"' in line)
    assert _index(log, '"Type": "CNAME"') < drop6 < _index(log, "update-domain-association")
    assert ("testrobin.ai.", "AAAA") not in _states(tmp_path)
    apex_checks = [line for line in log if line.startswith("CURL") and line.endswith(" https://testrobin.ai/")]
    assert apex_checks and all(" -4 " in line for line in apex_checks if "--connect-to" not in line)


_UNRELATED = "dunrelated.cloudfront.net"


@pytest.mark.parametrize("case", ["www, no domain", "apex, no domain", "www, this app's domain"])
def test_a_cloudfront_name_that_is_not_this_apps_stops_the_run_before_any_change(tmp_path, case):
    # Any *.cloudfront.net counted as "moved by an earlier run", so the run
    # went on and could take over another site's binding.
    www_elsewhere = [{"Name": "www.testrobin.ai.", "Type": "CNAME", "TTL": 300, "ResourceRecords": [{"Value": _UNRELATED}]}]
    domain = None
    if case == "www, no domain":
        records = _zone(**{"www.testrobin.ai": www_elsewhere})
    elif case == "apex, no domain":
        records = _zone(**{"testrobin.ai": [_cloudfront("testrobin.ai", "A", _UNRELATED), _alb("testrobin.ai", "AAAA")]})
    else:  # this app's domain exists with its own distribution; www points at another one
        records = _zone(**{"www.testrobin.ai": www_elsewhere})
        domain = {"domainName": "testrobin.ai", "domainStatus": "AVAILABLE", "subDomains": [
            {"subDomainSetting": {"prefix": p, "branchName": "prod"}, "dnsRecord": "%s CNAME %s" % (p, _DIST)}
            for p in ("www", "architecture")]}
    _world(tmp_path, records=records, domain=domain)
    r = _run(tmp_path)
    assert r.returncode == 1 and "nothing was changed" in r.stderr, r.stdout + r.stderr
    assert _mutations(tmp_path) == []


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
    else:  # another working rule for www (a domain rule has no path)
        rules = [{"source": "https://www.testrobin.ai", "target": "https://elsewhere.example/", "status": "302"}]
    _world(tmp_path, records=records, domain=domain, rules=rules)
    r = _run(tmp_path, **fake)
    assert r.returncode == 1, r.stdout
    assert _mutations(tmp_path) == []


def test_a_second_run_continues_where_the_first_stopped(tmp_path):
    _world(tmp_path)
    assert _run(tmp_path, FAKE_GAP="99", limit="20").returncode == 1
    (tmp_path / "gap").write_text("0")
    (tmp_path / "log").write_text("")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not any(m in line for line in _mutations(tmp_path)
                   for m in ("create-domain-association", "update-domain-association", '"Type": "CNAME"'))


def test_the_way_back_restores_the_load_balancer_before_disconnecting(tmp_path):
    other = {"source": "/old-page", "target": "/new-page/", "status": "301"}  # someone else's rule stays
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


def test_redirects_that_apply_late_do_not_hold_up_the_move(tmp_path):
    # Seen live 2026-11-05: the hosting answered www and architecture with the site (200), not the
    # redirect (the rules then had a path, which Amplify ignores). The names still move; the end checks.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_REDIRECTS="late")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "redirect to it" in r.stdout


def test_redirects_that_never_come_stop_with_a_clear_message(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_REDIRECTS="never", limit="30")
    assert r.returncode == 1 and "do not redirect" in r.stderr and "Nothing is broken" in r.stderr, r.stdout + r.stderr


def test_the_redirect_rules_are_domain_rules_without_a_path(tmp_path):
    # Amplify ignores a domain rule whose source has a path, without an error. Live on 2026-11-05,
    # https://www.testrobin.ai/<*> did nothing for an hour; https://www.testrobin.ai worked at once.
    app = tmp_path / "app.json"
    app.write_text(json.dumps({"app": {"customRules": []}}))
    helper = _ROOT / "deploy" / "aws" / "switch-website-domain.py"
    out = subprocess.run(["python3", "-I", str(helper), "rules", str(app), "add"],
                         capture_output=True, text=True, check=True).stdout
    redirects = [r for r in json.loads(out) if r["status"] == "301"]
    assert {r["source"] for r in redirects} == {"https://www.testrobin.ai", "https://architecture.testrobin.ai"}
    assert all(re.fullmatch(r"https://[a-z0-9.-]+", r["source"]) for r in redirects)


def _rules(tmp_path, existing, mode):
    app = tmp_path / "app.json"
    app.write_text(json.dumps({"app": {"customRules": existing}}))
    helper = _ROOT / "deploy" / "aws" / "switch-website-domain.py"
    return subprocess.run(["python3", "-I", str(helper), "rules", str(app), mode], capture_output=True, text=True)


def test_a_missing_page_gets_the_sites_not_found_page_after_the_redirects(tmp_path):
    # A mistyped testrobin.ai address answered 404 with an empty body. Amplify applies
    # a 404 rule only when no file matches, and its rules top-down, so the rule goes after the redirects.
    foreign = {"source": "/old", "target": "/new", "status": "301"}
    rules = json.loads(_rules(tmp_path, [foreign], "add").stdout)
    assert rules[-1] == {"source": "/<*>", "target": "/404.html", "status": "404-200"}  # the 404 rewrite
    assert [r["status"] for r in rules[:2]] == ["301", "301"] and foreign in rules
    assert json.loads(_rules(tmp_path, rules, "remove").stdout) == [foreign]  # the way back keeps others' rules
    assert _rules(tmp_path, [{"source": "/<*>", "target": "/index.html", "status": "200"}], "add").returncode == 3


def test_a_rule_for_some_visitors_only_is_never_taken_for_ours(tmp_path):
    # Amplify's condition (country codes) is part of a rule. A rule with our source,
    # target and status but a condition is someone else's: adding ours stops (exit 3, nothing is changed),
    # and the way back keeps it.
    for ours in ({"source": "/<*>", "target": "/404.html", "status": "404-200"},
                 {"source": "/<*>", "target": "/404.html", "status": "404"},  # the earlier run's form
                 {"source": "https://www.testrobin.ai", "target": "https://testrobin.ai", "status": "301"}):
        foreign = dict(ours, condition="<US>")
        assert _rules(tmp_path, [foreign], "add").returncode == 3
        kept = _rules(tmp_path, [foreign], "remove")
        assert kept.returncode == 0 and json.loads(kept.stdout) == [foreign]


def test_another_rule_on_one_of_our_addresses_stops_the_add_even_when_ours_is_there(tmp_path):
    # Our not-found rule from an earlier run must not hide another rule on /<*>
    # (here a redirect for some visitors only): adding stops (exit 3, nothing printed), in either order,
    # and the way back keeps the other rule. The same holds for a redirect's address.
    ours = json.loads(_rules(tmp_path, [], "add").stdout)
    foreign = {"source": "/<*>", "target": "/contact/", "status": "302", "condition": "<US>"}
    for existing in (ours + [foreign], [foreign] + ours):
        out = _rules(tmp_path, existing, "add")
        assert out.returncode == 3 and out.stdout == ""
        assert json.loads(_rules(tmp_path, existing, "remove").stdout) == [foreign]
    www = dict(next(r for r in ours if r["source"] == "https://www.testrobin.ai"), condition="<US>")
    assert _rules(tmp_path, ours + [www], "add").returncode == 3


def test_the_switch_changes_nothing_when_another_rule_shares_an_address_with_ours(tmp_path):
    # On the real script: our three rules from an earlier run plus another rule on /<*>.
    ours = json.loads(_rules(tmp_path, [], "add").stdout)
    _world(tmp_path, rules=ours + [{"source": "/<*>", "target": "/contact/", "status": "302", "condition": "<US>"}])
    r = _run(tmp_path)
    assert r.returncode == 1 and "nothing was changed" in r.stderr, r.stdout + r.stderr
    assert _mutations(tmp_path) == []


@pytest.mark.parametrize("none", ["missing", None, ""])
def test_our_rules_are_ours_however_amplify_writes_no_condition(tmp_path, none):
    # Live, Amplify's get-app leaves the field out (2026-11-06); null and "" mean the same.
    ours = json.loads(_rules(tmp_path, [], "add").stdout)
    stored = [dict(r) if none == "missing" else dict(r, condition=none) for r in ours]
    again = _rules(tmp_path, stored, "add")
    assert again.returncode == 0 and json.loads(again.stdout) == stored  # nothing added twice
    assert json.loads(_rules(tmp_path, stored, "remove").stdout) == []


_EARLIER = {"source": "/<*>", "target": "/404.html", "status": "404"}  # what an earlier run added: a 404 redirect


def test_the_not_found_rule_an_earlier_run_added_is_ours_replaced_and_removed(tmp_path):
    # Live since 2026-11-06 the app holds the earlier run's not-found rule, which redirects (302). It is the
    # switch's own rule (REQ-592): adding replaces it with the 404 rewrite in its place at the end, the way back
    # removes it, and others' rules stay where they are.
    redirects = [r for r in json.loads(_rules(tmp_path, [], "add").stdout) if r["status"] == "301"]
    foreign = {"source": "/old", "target": "/new", "status": "301"}
    out = _rules(tmp_path, redirects + [foreign, _EARLIER], "add")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == redirects + _DEMO + [foreign, {"source": "/<*>", "target": "/404.html", "status": "404-200"}]
    assert json.loads(_rules(tmp_path, redirects + [_EARLIER, foreign], "remove").stdout) == [foreign]


def test_a_later_run_replaces_the_redirecting_not_found_rule_and_its_check_passes(tmp_path):
    # The live case: testrobin.ai already switched, with the earlier run's not-found rule (a 302 to /404.html,
    # which the final check refused live). A run replaces it and ends with a missing page answering 404.
    _world(tmp_path)
    assert _run(tmp_path).returncode == 0
    rules = json.loads((tmp_path / "rules.json").read_text())
    (tmp_path / "rules.json").write_text(json.dumps(rules[:-1] + [_EARLIER]))
    r = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads((tmp_path / "rules.json").read_text())[-1]["status"] == "404-200"
    assert "redirect to it" in r.stdout


def test_the_switch_checks_the_not_found_page(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    _world(tmp_path)
    r = _run(tmp_path, FAKE_NOT_FOUND="ignored")
    assert r.returncode != 0 and "not the site's not-found page" in r.stderr and "nothing else is broken" in r.stderr


def test_testrobin_ai_is_added_only_once_amplifys_domain_is_available(tmp_path):
    # Seen live 2026-11-05 (run 2): Amplify refused to add testrobin.ai until its domain was
    # AVAILABLE, which it became some minutes after www and architecture pointed at it.
    _world(tmp_path)
    r = _run(tmp_path, FAKE_AVAILABLE_AFTER="120")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "is added once the domain is AVAILABLE" in r.stdout
    ready = int((tmp_path / "ready_at").read_text())
    calls = (tmp_path / "calls").read_text().splitlines()
    update = next(int(c.split()[0]) for c in calls if c.endswith("amplify update-domain-association"))
    assert update >= ready + 120


def test_a_domain_that_never_becomes_available_stops_before_testrobin_ai_changes(tmp_path):
    _world(tmp_path)
    r = _run(tmp_path, FAKE_AVAILABLE_AFTER="99999", limit="30")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "was not changed" in r.stderr and "ARGS=--back" in r.stderr
    assert not any("update-domain-association" in line for line in _mutations(tmp_path))
    s = _states(tmp_path)
    assert s[("testrobin.ai.", "A")] == _ALB + "." and s[("testrobin.ai.", "AAAA")] == _ALB + "."


# REQ-593, amended 2026-11-08 (second): testrobin.ai/demo leads to the app's demo, as glasshood.ai/demo does.
_DEMO = [{"source": "/demo", "target": "https://app.testrobin.ai/demo", "status": "302"},
         {"source": "/demo/<*>", "target": "https://app.testrobin.ai/demo", "status": "302"}]


def test_the_demo_rules_go_after_the_domain_rules_and_before_the_not_found_page(tmp_path):
    foreign = {"source": "/old", "target": "/new", "status": "301"}
    rules = json.loads(_rules(tmp_path, [foreign], "add").stdout)
    assert [r["status"] for r in rules[:2]] == ["301", "301"] and rules[2:4] == _DEMO
    assert rules[4] == foreign and rules[-1]["source"] == "/<*>"
    assert json.loads(_rules(tmp_path, rules, "add").stdout) == rules  # a second add changes nothing
    assert json.loads(_rules(tmp_path, rules, "remove").stdout) == [foreign]  # the way back removes them too
    other = {"source": "/demo", "target": "https://elsewhere.example/", "status": "302"}
    assert _rules(tmp_path, [other], "add").returncode == 3  # someone else's /demo rule stops the add


def _switched(tmp_path, rules_before):
    _world(tmp_path)
    assert _run(tmp_path).returncode == 0
    (tmp_path / "rules.json").write_text(json.dumps(rules_before))
    (tmp_path / "log").write_text("")
    return _states(tmp_path)


def test_rules_mode_adds_the_demo_rules_and_changes_nothing_in_dns(tmp_path):
    # The live case: testrobin.ai switched on 2026-11-05/06, its rules from then, no demo rule yet.
    before = _switched(tmp_path, [])
    _world_rules = [r for r in json.loads(_rules(tmp_path, [], "add").stdout) if r not in _DEMO]
    (tmp_path / "rules.json").write_text(json.dumps(_world_rules))
    r = _run(tmp_path, "--rules")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "https://testrobin.ai/demo leads to https://app.testrobin.ai/demo" in r.stdout
    assert all("update-app" in line for line in _mutations(tmp_path)) and len(_mutations(tmp_path)) == 1
    assert _states(tmp_path) == before
    rules = json.loads((tmp_path / "rules.json").read_text())
    assert rules[2:4] == _DEMO and rules[-1]["status"] == "404-200"


def test_rules_mode_stops_on_someone_elses_demo_rule_without_a_change(tmp_path):
    other = {"source": "/demo", "target": "https://elsewhere.example/", "status": "302"}
    _switched(tmp_path, [other])
    r = _run(tmp_path, "--rules")
    assert r.returncode == 1 and "nothing was changed" in r.stderr and _mutations(tmp_path) == []


def test_rules_mode_reports_a_demo_address_that_never_leads_to_the_demo(tmp_path):
    _switched(tmp_path, [])
    r = _run(tmp_path, "--rules", FAKE_REDIRECTS="never", limit="20")
    assert r.returncode == 1 and "does not lead to https://app.testrobin.ai/demo" in r.stderr


def test_the_demo_address_also_works_from_www_and_with_a_slash(tmp_path):
    _switched(tmp_path, [])
    assert _run(tmp_path, "--rules").returncode == 0
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", FAKE_DIR=str(tmp_path))
    def code(url):
        return subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code} %{redirect_url}", url],
                              env=env, capture_output=True, text=True).stdout
    assert code("https://testrobin.ai/demo") == "302 https://app.testrobin.ai/demo"
    assert code("https://testrobin.ai/demo/") == "302 https://app.testrobin.ai/demo"
    assert code("https://www.testrobin.ai/demo") == "301 https://testrobin.ai/demo"  # then the rule above
    assert code("https://testrobin.ai/no-such-page") == "404 "
    assert code("https://testrobin.ai/") == "200 "
