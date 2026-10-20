"""JSON helper for switch-website-domain.sh (REQ-592, "The switch"). Standard library only.

It reads what the AWS CLI printed (as files) and prints plain text, or JSON for the next AWS call:
  state RECORDS ALB          one line per name: "<name> <alb|moving|moved|other> <CloudFront name or ->"
  domain ASSOC               "<status> <CloudFront name or -> <prefixes>"; FOREIGN when it manages other names
  settings PREFIX...         the sub-domain settings for the prod branch ("@" is testrobin.ai itself)
  rules APP add|remove       the app's redirect rules with ours added or removed; exit 3 on a clash
  move RECORDS DIST NAME...  www/architecture: their A and AAAA records as stored -> one CNAME to DIST
  apex4 DIST                 testrobin.ai's A record -> DIST
  apex6 RECORDS DIST yes|no  testrobin.ai's AAAA record -> DIST (yes) or removed (no)
  back RECORDS ALB ZONE      the three names -> A + AAAA alias to the load balancer; empty when nothing to do
"""
import json
import sys

APEX = "testrobin.ai"
NAMES = [APEX, "www." + APEX, "architecture." + APEX]
PREFIXES = {"@": "", "www": "www", "architecture": "architecture"}
BRANCH = "prod"
CF_ZONE = "Z2FDTNDATAQYW2"  # the hosted zone of every CloudFront distribution
RULES = [
    {"source": "https://www.testrobin.ai/<*>", "target": "https://testrobin.ai/<*>", "status": "301"},
    {"source": "https://architecture.testrobin.ai/<*>", "target": "https://testrobin.ai/architecture/",
     "status": "301"},
]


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


def classify(name, s, alb):
    a, aaaa, cname = s.get("A"), s.get("AAAA"), s.get("CNAME")
    alias = lambda r: r is not None and bool(r.get("AliasTarget"))
    if s.get("mixed"):
        return "other", "-"
    if cname is None and alias(a) and alias(aaaa) and target(a) == alb and target(aaaa) == alb:
        return "alb", "-"
    if name != APEX:
        if a is None and aaaa is None and cloudfront(target(cname)):
            return "moved", target(cname)
        return "other", "-"
    if cname is None and alias(a) and cloudfront(target(a)):
        if aaaa is None or (alias(aaaa) and target(aaaa) == target(a)):
            return "moved", target(a)
        if alias(aaaa) and target(aaaa) == alb:
            return "moving", target(a)  # Amplify moved the A record; AAAA still leads to the load balancer
    return "other", "-"


def alias_rr(name, rtype, dns, zone):
    return {"Name": name + ".", "Type": rtype,
            "AliasTarget": {"HostedZoneId": zone, "DNSName": dns + ".", "EvaluateTargetHealth": False}}


def batch(changes):  # prints nothing at all when there is nothing to change
    if changes:
        print(json.dumps({"Changes": changes}))


def main(cmd, *args):
    if cmd == "state":
        sets = by_name(load(args[0]))
        for n in NAMES:
            print(n, *classify(n, sets[n], host(args[1])))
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
        same = lambda a, b: all(a.get(k) == b.get(k) for k in ("source", "target", "status"))
        if args[1] == "add":
            for r in reversed(RULES):
                if any(same(c, r) for c in current):
                    continue
                if any(c.get("source") == r["source"] for c in current):
                    sys.exit(3)
                current.insert(0, dict(r))
        else:
            current = [c for c in current if not any(same(c, r) for r in RULES)]
        print(json.dumps(current))
    elif cmd == "move":
        sets, dist = by_name(load(args[0])), host(args[1])
        changes = []
        for n in args[2:]:
            changes += [{"Action": "DELETE", "ResourceRecordSet": sets[n][t]} for t in ("A", "AAAA")]
            changes.append({"Action": "CREATE", "ResourceRecordSet": {
                "Name": n + ".", "Type": "CNAME", "TTL": 300, "ResourceRecords": [{"Value": dist}]}})
        batch(changes)
    elif cmd == "apex4":
        batch([{"Action": "UPSERT", "ResourceRecordSet": alias_rr(APEX, "A", host(args[0]), CF_ZONE)}])
    elif cmd == "apex6":
        aaaa = by_name(load(args[0]))[APEX]["AAAA"]
        if args[2] == "yes":
            batch([{"Action": "UPSERT", "ResourceRecordSet": alias_rr(APEX, "AAAA", host(args[1]), CF_ZONE)}])
        else:
            batch([{"Action": "DELETE", "ResourceRecordSet": aaaa}])
    elif cmd == "back":
        sets, alb, zone = by_name(load(args[0])), host(args[1]), args[2]
        changes = []
        for n in NAMES:
            if classify(n, sets[n], alb)[0] == "alb":
                continue
            if sets[n].get("CNAME"):
                changes.append({"Action": "DELETE", "ResourceRecordSet": sets[n]["CNAME"]})
            changes += [{"Action": "UPSERT", "ResourceRecordSet": alias_rr(n, t, alb, zone)} for t in ("A", "AAAA")]
        batch(changes)
    else:
        sys.exit("unknown command: %s" % cmd)


if __name__ == "__main__":
    main(*sys.argv[1:])
