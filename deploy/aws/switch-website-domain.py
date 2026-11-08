"""JSON helper for switch-website-domain.sh (REQ-592, "The switch"). Standard library only.

It reads what the AWS CLI printed (as files) and prints plain text, or JSON for the next AWS call:
  state RECORDS ALB DIST     one line per name: "<name> <alb|alb4|moving|moved|other> <CloudFront name or ->";
                             DIST is the CloudFront name of this app's own testrobin.ai domain ("-" if none)
  domain ASSOC               "<status> <CloudFront name or -> <prefixes>"; FOREIGN when it manages other names
  settings PREFIX...         the sub-domain settings for the prod branch ("@" is testrobin.ai itself)
  rules APP add|remove       the app's rules with ours (the redirects first, the not-found page last) added or
                             removed; exit 3 on a clash; a rule with a condition is never ours; the not-found
                             rule an earlier run added (EARLIER) is ours too: replaced by add, removed by remove
  move RECORDS DIST NAME...  www/architecture: their A and AAAA records as stored -> one CNAME to DIST
  noalb6 RECORDS ALB         testrobin.ai's AAAA record removed while it leads to the load balancer
  apex4 DIST                 testrobin.ai's A record -> DIST
  apex6 RECORDS DIST yes|no  testrobin.ai's AAAA record -> DIST (yes) or removed (no)
  back RECORDS ALB ZONE      the three names -> A + AAAA alias to the load balancer; empty when nothing to do
Each change command prints nothing at all when there is nothing to change.
"""
import json
import sys

APEX = "testrobin.ai"
NAMES = [APEX, "www." + APEX, "architecture." + APEX]
PREFIXES = {"@": "", "www": "www", "architecture": "architecture"}
BRANCH = "prod"
CF_ZONE = "Z2FDTNDATAQYW2"  # the hosted zone of every CloudFront distribution
# Domain rules carry no path: Amplify appends the request's path and query to the target, and it
# ignores a domain rule whose source has a path, without an error (AWS docs; measured 2026-11-05).
RULES = [
    {"source": "https://www.testrobin.ai", "target": "https://testrobin.ai", "status": "301"},
    {"source": "https://architecture.testrobin.ai", "target": "https://testrobin.ai/architecture/",
     "status": "301"},
]
# An address the site does not have gets the site's own not-found page with status 404, at the address the visitor
# typed (REQ-592, 2026-11-06). That is Amplify's status 404-200, the 404 rewrite; its status 404 is a 404 *redirect*
# (302 to the target), measured live on 2026-11-06. Amplify applies such a rule only when no file matches, and
# applies rules top-down, so it goes after the redirects.
NOT_FOUND = {"source": "/<*>", "target": "/404.html", "status": "404-200"}
# The live demo at the website's own address (REQ-593, 2026-11-08, second): /demo, /demo/ and anything below it lead
# to the app's demo with a temporary redirect, as glasshood.ai/demo does. Path rules, so they go after the domain
# rules and before the not-found rule; www.testrobin.ai/demo reaches them through the www domain rule.
DEMO = [
    {"source": "/demo", "target": "https://app.testrobin.ai/demo", "status": "302"},
    {"source": "/demo/<*>", "target": "https://app.testrobin.ai/demo", "status": "302"},
]
# The not-found rule an earlier run added (2026-11-06, the redirect). It is ours: add replaces it, remove removes it.
EARLIER = [{"source": "/<*>", "target": "/404.html", "status": "404"}]


def host(name):
    name = (name or "").lower().rstrip(".")
    return name[len("dualstack."):] if name.startswith("dualstack.") else name


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def by_name(records):
    """{name: {type: record}} for the three names; "mixed" marks routing policies or duplicates."""
    out = {n: {} for n in NAMES}
    for r in records.get("ResourceRecordSets") or []:
        n, t = host(r.get("Name")), r.get("Type")
        if n in out and t in ("A", "AAAA", "CNAME"):
            if t in out[n] or r.get("SetIdentifier"):
                out[n]["mixed"] = True
            out[n][t] = r
    return out


def target(r):
    if r is None:
        return None
    if r.get("AliasTarget"):
        return host(r["AliasTarget"].get("DNSName"))
    values = r.get("ResourceRecords") or []
    return host(values[0].get("Value")) if len(values) == 1 else None


def cloudfront(name):
    return bool(name) and name.endswith(".cloudfront.net")


def classify(name, s, alb, dist):
    """Where a name points. "moved" and "moving" count only this app's own distribution (dist):
    a CloudFront name we can't tie to this app's testrobin.ai domain is someone else's, so "other"."""
    a, aaaa, cname = s.get("A"), s.get("AAAA"), s.get("CNAME")
    alias = lambda r: r is not None and bool(r.get("AliasTarget"))
    ours = lambda r: dist != "-" and target(r) == dist
    if s.get("mixed"):
        return "other", "-"
    if cname is None and alias(a) and target(a) == alb:
        if alias(aaaa) and target(aaaa) == alb:
            return "alb", "-"
        if name == APEX and aaaa is None:
            return "alb4", "-"  # still on the load balancer over IPv4; the run removed its IPv6 record
        return "other", "-"
    if name != APEX:
        if a is None and aaaa is None and ours(cname):
            return "moved", dist
        return "other", "-"
    if cname is None and alias(a) and ours(a):
        if aaaa is None or (alias(aaaa) and ours(aaaa)):
            return "moved", dist
        if alias(aaaa) and target(aaaa) == alb:
            return "moving", dist  # the A record moved; AAAA still leads to the load balancer
    return "other", "-"


def alias_rr(name, rtype, dns, zone):
    return {"Name": name + ".", "Type": rtype,
            "AliasTarget": {"HostedZoneId": zone, "DNSName": dns + ".", "EvaluateTargetHealth": False}}


def batch(changes):  # prints nothing at all when there is nothing to change
    if changes:
        print(json.dumps({"Changes": changes}))


def main(cmd, *args):
    if cmd == "state":
        sets, dist = by_name(load(args[0])), host(args[2]) if args[2] != "-" else "-"
        for n in NAMES:
            print(n, *classify(n, sets[n], host(args[1]), dist))
    elif cmd == "domain":
        d = load(args[0])
        if not d:
            print("NONE - -")
            return
        dists, prefixes, foreign = set(), [], False
        for sd in d.get("subDomains") or []:
            st = sd.get("subDomainSetting") or {}
            prefixes.append(st.get("prefix") or "@")
            foreign |= prefixes[-1] not in PREFIXES or st.get("branchName") != BRANCH
            rec = (sd.get("dnsRecord") or "").split()
            if rec and cloudfront(host(rec[-1])):
                dists.add(host(rec[-1]))
        status = "FOREIGN" if foreign or len(dists) > 1 or d.get("domainName") != APEX else d.get("domainStatus")
        print(status or "UNKNOWN", dists.pop() if len(dists) == 1 else "-", ",".join(sorted(prefixes)) or "-")
    elif cmd == "settings":
        print(json.dumps([{"prefix": PREFIXES[p], "branchName": BRANCH} for p in args]))
    elif cmd == "rules":
        app = load(args[0])
        current = list((app.get("app") or app).get("customRules") or [])
        # A rule's condition (Amplify's country codes) is part of it: a rule with one applies only to some
        # visitors, so it is someone else's even with our source, target and status (REQ-592).
        # Missing, null and "" all mean no condition; Amplify leaves the field out.
        same = lambda a, b: (all(a.get(k) == b.get(k) for k in ("source", "target", "status"))
                             and (a.get("condition") or "") == (b.get("condition") or ""))
        ours = RULES + DEMO + [NOT_FOUND] + EARLIER
        if args[1] == "add":
            # Every rule on an address we need must be ours (an earlier run's included). A different one, also one
            # for some visitors only, stops the run before any change, whether or not ours is there too: ours from
            # an earlier run must not hide it.
            if any(c.get("source") == r["source"] and not any(same(c, o) for o in ours)
                   for r in RULES + DEMO + [NOT_FOUND] for c in current):
                sys.exit(3)
            current = [c for c in current if not any(same(c, e) for e in EARLIER)]  # replaced by NOT_FOUND below
            for r in reversed(RULES):
                if not any(same(c, r) for c in current):
                    current.insert(0, dict(r))
            # the demo's path rules right after the last domain rule, also when the domain rules were there already
            at = 1 + max(i for i, c in enumerate(current) if any(same(c, r) for r in RULES))
            for r in reversed(DEMO):
                if not any(same(c, r) for c in current):
                    current.insert(at, dict(r))
            if not any(same(c, NOT_FOUND) for c in current):
                current.append(dict(NOT_FOUND))
        else:
            current = [c for c in current if not any(same(c, r) for r in ours)]
        print(json.dumps(current))
    elif cmd == "move":
        sets, dist = by_name(load(args[0])), host(args[1])
        changes = []
        for n in args[2:]:
            changes += [{"Action": "DELETE", "ResourceRecordSet": sets[n][t]} for t in ("A", "AAAA")]
            changes.append({"Action": "CREATE", "ResourceRecordSet": {
                "Name": n + ".", "Type": "CNAME", "TTL": 300, "ResourceRecords": [{"Value": dist}]}})
        batch(changes)
    elif cmd == "noalb6":
        aaaa = by_name(load(args[0]))[APEX].get("AAAA")
        if aaaa and aaaa.get("AliasTarget") and target(aaaa) == host(args[1]):
            batch([{"Action": "DELETE", "ResourceRecordSet": aaaa}])
    elif cmd == "apex4":
        batch([{"Action": "UPSERT", "ResourceRecordSet": alias_rr(APEX, "A", host(args[0]), CF_ZONE)}])
    elif cmd == "apex6":
        aaaa, dist = by_name(load(args[0]))[APEX].get("AAAA"), host(args[1])
        if args[2] == "yes":
            if not (aaaa and aaaa.get("AliasTarget") and target(aaaa) == dist):
                batch([{"Action": "UPSERT", "ResourceRecordSet": alias_rr(APEX, "AAAA", dist, CF_ZONE)}])
        elif aaaa:
            batch([{"Action": "DELETE", "ResourceRecordSet": aaaa}])
    elif cmd == "back":
        sets, alb, zone = by_name(load(args[0])), host(args[1]), args[2]
        changes = []
        for n in NAMES:
            if classify(n, sets[n], alb, "-")[0] == "alb":
                continue
            if sets[n].get("CNAME"):
                changes.append({"Action": "DELETE", "ResourceRecordSet": sets[n]["CNAME"]})
            changes += [{"Action": "UPSERT", "ResourceRecordSet": alias_rr(n, t, alb, zone)} for t in ("A", "AAAA")]
        batch(changes)
    else:
        sys.exit("unknown command: %s" % cmd)


if __name__ == "__main__":
    main(*sys.argv[1:])
