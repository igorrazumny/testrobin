"""JSON helper for setup-edge.sh (REQ-574 phase A: the app behind CloudFront and AWS WAF). Standard library only.

Prints what the AWS CLI takes, or plain text. The origin secret is always read from a file, never
taken as an argument, so it stays out of every process list.
  rules MODE                     the web ACL's seven rules; MODE is count (logged only) or block
  bodies                         the web ACL's custom response bodies
  protection                     the web ACL's data protection: credentials replaced in its logs and samples
  logging LOG ACL                the WAF log's configuration: credentials redacted, only requests a rule matched
  cf-fields                      the CloudFront access log's fields: none that can carry a credential
  distribution REF ALB CERT ACL SECRET_FILE [WAKE_HOST OAC_ID]   the distribution's config; with the wake function's
                                 URL host and its origin access control, the /_wake* route too (REQ-594 step 3)
  holds WANT_FILE LIVE_FILE      exit 0 when the live config holds everything WANT asks for; else the paths that
                                 differ, never a value (a config carries the origin secret)
  managed LIVE_FILE              exit 0 when the live config is exactly what the template builds for its own values,
                                 but for order and AWS's own additions with their defaults (AWS_ADDS); else the
                                 paths of what this script does not manage, so a build never overwrites a
                                 configuration made elsewhere
  conditions SECRET_FILE         the listener rule's condition: the origin header with the secret
  forward TG                     a listener action that forwards to target group TG
  deny                           the listener's default action once locked: a plain 403
  lock LISTENER_RULES DEFAULT_ACTIONS SECURITY_GROUP PREFIX_LIST
                                 the load balancer's state: "open", "locked" or "mixed <why>"
  mode ACL                       the web ACL's mode as get-web-acl prints it: count or block; exit 1 when unclear
  digest FILE                    a short hash of a JSON file's content, for the config tags
"""
import hashlib
import json
import re
import sys

DOMAIN = "app.testrobin.ai"
HEADER = "X-TestRobin-Origin"
ORIGIN_ID = "testrobin-alb"
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # AWS managed cache policy
ALL_VIEWER = "216adef6-5c7f-47e4-b989-5492eafa07d3"        # AWS managed origin request policy: every header, cookie, query
# The wake function (REQ-594 step 3, the wake plan section 4): a Lambda function URL behind
# an origin access control of type lambda; its own Host, so every viewer header except Host.
WAKE_ORIGIN_ID = "testrobin-wake"
WAKE_PATH = "/_wake*"
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"  # AWS managed origin request policy
WAKE_HOST = re.compile(r"[a-z0-9]+\.lambda-url\.[a-z0-9-]+\.on\.aws")
METHODS = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]   # CloudFront allows POST only with all seven
# A test start answers within 30 s (REQ-063/064); live run streams send a keep-alive every 30 s.
ORIGIN_READ_TIMEOUT = 60
WINDOW = 300  # rate limits count requests per IP address over 5 minutes
# AWS managed rule groups, each with the rules that only count even in block mode, and why.
MANAGED = [
    ("AWSManagedRulesCommonRuleSet", ["SizeRestrictions_BODY"]),  # document uploads (REQ-406) are up to 5 MB
    ("AWSManagedRulesKnownBadInputsRuleSet", []),
    ("AWSManagedRulesSQLiRuleSet", []),
    ("AWSManagedRulesAmazonIpReputationList", []),
]
RATES = [  # name, requests per 5 minutes per IP address, the paths it counts (None: every request)
    ("rate-app", 2000, None),
    ("rate-login", 30, ["/auth/login"]),
    ("rate-agents", 300, ["/mcp/", "/a2a"]),
]
TOO_MANY = "too-many"
DENY_TEXT = "TestRobin answers only through app.testrobin.ai."


# Credentials must never reach a log or a sample (REQ-063/064: no secret in TestRobin's logs). The MCP
# secret is part of its address (/mcp/<secret>), and logins and the A2A key travel in Authorization.
# WAF can redact the URI path in its log but not in its request samples, so sampling is off.
# x-testrobin-control: the lifecycle controller's credential, which its reconciler sends through the distribution
# (REQ-594 step 3b): a request of it that a rule counted or blocked must not log it.
CREDENTIAL_HEADERS = ["authorization", "cookie", "referer", "x-testrobin-control"]
SAFE_LOG_FIELDS = [  # CloudFront's access log: no URI, no query, no cookie, no referer
    "timestamp", "DistributionId", "date", "time", "x-edge-location", "sc-bytes", "c-ip", "cs-method", "cs(Host)",
    "sc-status", "cs(User-Agent)", "x-edge-result-type", "x-edge-request-id", "x-host-header", "cs-protocol",
    "cs-bytes", "time-taken", "ssl-protocol", "ssl-cipher", "x-edge-response-result-type", "cs-protocol-version",
    "c-port", "time-to-first-byte", "x-edge-detailed-result-type", "sc-content-type", "sc-content-len", "c-country",
    "asn"]


def visibility(name):
    return {"SampledRequestsEnabled": False, "CloudWatchMetricsEnabled": True, "MetricName": name}


def starts_with(path):
    return {"ByteMatchStatement": {"FieldToMatch": {"UriPath": {}}, "PositionalConstraint": "STARTS_WITH",
                                   "SearchString": path, "TextTransformations": [{"Priority": 0, "Type": "NONE"}]}}


def rules(mode):
    if mode not in ("count", "block"):
        sys.exit("mode must be count or block")
    out = []
    for name, keep_counting in MANAGED:
        group = {"VendorName": "AWS", "Name": name}
        if mode == "block" and keep_counting:
            group["RuleActionOverrides"] = [{"Name": r, "ActionToUse": {"Count": {}}} for r in keep_counting]
        short = "aws-" + name[len("AWSManagedRules"):]
        out.append({"Name": short, "Priority": len(out), "Statement": {"ManagedRuleGroupStatement": group},
                    "OverrideAction": {"Count": {}} if mode == "count" else {"None": {}},
                    "VisibilityConfig": visibility(short)})
    for name, limit, paths in RATES:
        statement = {"Limit": limit, "EvaluationWindowSec": WINDOW, "AggregateKeyType": "IP"}
        if paths:
            parts = [starts_with(p) for p in paths]
            statement["ScopeDownStatement"] = parts[0] if len(parts) == 1 else {"OrStatement": {"Statements": parts}}
        action = ({"Count": {}} if mode == "count" else
                  {"Block": {"CustomResponse": {"ResponseCode": 429, "CustomResponseBodyKey": TOO_MANY}}})
        out.append({"Name": name, "Priority": len(out), "Statement": {"RateBasedStatement": statement},
                    "Action": action, "VisibilityConfig": visibility(name)})
    return out


def bodies():
    return {TOO_MANY: {"ContentType": "TEXT_PLAIN",
                       "Content": "Too many requests from your address. Try again in a few minutes."}}


def protection():
    keep = {"Action": "SUBSTITUTION", "ExcludeRuleMatchDetails": False, "ExcludeRateBasedDetails": False}
    return {"DataProtections": [
        dict(keep, Field={"FieldType": "SINGLE_HEADER", "FieldKeys": CREDENTIAL_HEADERS}),
        dict(keep, Field={"FieldType": "QUERY_STRING"})]}


def logging(log_arn, acl_arn):
    """Only requests a rule matched are logged (what the count-mode review needs), and every part of a
    request that can carry a credential is redacted."""
    return {"ResourceArn": acl_arn, "LogDestinationConfigs": [log_arn],
            "RedactedFields": [{"UriPath": {}}, {"QueryString": {}}] + [{"SingleHeader": {"Name": h}}
                                                                      for h in CREDENTIAL_HEADERS],
            "LoggingFilter": {"DefaultBehavior": "DROP", "Filters": [{
                "Behavior": "KEEP", "Requirement": "MEETS_ANY",
                "Conditions": [{"ActionCondition": {"Action": a}} for a in ("COUNT", "BLOCK", "EXCLUDED_AS_COUNT")]}]}}


def secret(path):
    with open(path, encoding="utf-8") as f:
        value = f.read().strip()
    if len(value) < 32 or not all(c in "0123456789abcdef" for c in value):
        sys.exit("the origin secret must be at least 32 lowercase hex characters")
    return value


def wake_route(host, oac_id):
    """The wake function's origin and its /_wake* behaviour: caching disabled, every method, every viewer header
    but Host, signed by the origin access control (REQ-594 step 3)."""
    if not WAKE_HOST.fullmatch(host) or not re.fullmatch(r"[A-Z0-9]+", oac_id or ""):
        sys.exit("the wake route needs a function URL's host and its origin access control's id")
    origin = {"Id": WAKE_ORIGIN_ID, "DomainName": host, "OriginPath": "", "CustomHeaders": {"Quantity": 0},
              "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                     "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                                     "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5},
              "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False},
              "OriginAccessControlId": oac_id}
    behaviour = {"PathPattern": WAKE_PATH, "TargetOriginId": WAKE_ORIGIN_ID, "ViewerProtocolPolicy": "redirect-to-https",
                 "AllowedMethods": {"Quantity": len(METHODS), "Items": METHODS,
                                    "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}},
                 "CachePolicyId": CACHING_DISABLED, "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST, "Compress": False,
                 "SmoothStreaming": False, "FieldLevelEncryptionId": "",
                 "LambdaFunctionAssociations": {"Quantity": 0}, "FunctionAssociations": {"Quantity": 0}}
    return origin, behaviour


def distribution(ref, alb, cert, acl, secret_file, wake_host=None, oac_id=None):
    return template(ref, alb, cert, acl, secret(secret_file), wake_host, oac_id)


def template(ref, alb, cert, acl, origin_value, wake_host=None, oac_id=None):
    """The distribution's whole configuration; the origin header's value is given, already checked."""
    methods = METHODS
    config = {
        "CallerReference": ref,
        "Comment": "TestRobin app edge (REQ-574 phase A)",
        "Enabled": True,
        "Aliases": {"Quantity": 1, "Items": [DOMAIN]},
        "Origins": {"Quantity": 1, "Items": [{
            "Id": ORIGIN_ID, "DomainName": alb, "OriginPath": "",
            "CustomHeaders": {"Quantity": 1, "Items": [{"HeaderName": HEADER, "HeaderValue": origin_value}]},
            "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                   "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                                   "OriginReadTimeout": ORIGIN_READ_TIMEOUT, "OriginKeepaliveTimeout": 5},
            "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False}}]},
        "DefaultCacheBehavior": {
            "TargetOriginId": ORIGIN_ID, "ViewerProtocolPolicy": "redirect-to-https",
            "AllowedMethods": {"Quantity": len(methods), "Items": methods,
                               "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}},
            # Nothing is cached and every request reaches the app as sent (REQ-574 phase A, clause 2).
            "CachePolicyId": CACHING_DISABLED, "OriginRequestPolicyId": ALL_VIEWER, "Compress": False,
            "SmoothStreaming": False, "FieldLevelEncryptionId": "",
            "LambdaFunctionAssociations": {"Quantity": 0}, "FunctionAssociations": {"Quantity": 0}},
        "CacheBehaviors": {"Quantity": 0},
        "CustomErrorResponses": {"Quantity": 0},
        "ViewerCertificate": {"ACMCertificateArn": cert, "SSLSupportMethod": "sni-only",
                              "MinimumProtocolVersion": "TLSv1.2_2021", "CloudFrontDefaultCertificate": False},
        "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}},
        "WebACLId": acl,
        "HttpVersion": "http2and3",
        "IsIPV6Enabled": True,
        "PriceClass": "PriceClass_All",
        "DefaultRootObject": "",
        "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""},
    }
    if wake_host:   # everything above stays as it is; the wake function's origin and behaviour are added
        origin, behaviour = wake_route(wake_host, oac_id)
        config["Origins"] = {"Quantity": 2, "Items": config["Origins"]["Items"] + [origin]}
        config["CacheBehaviors"] = {"Quantity": 1, "Items": [behaviour]}
    return config


def differences(want, live, path="config"):
    """The paths where `live` does not hold what `want` asks for. A mapping holds another's keys and values, AWS's own
    extra keys allowed; a list of plain values holds them in any order; a list of mappings holds each wanted one in
    some element. Only paths are reported, never a value."""
    if isinstance(want, dict):
        if not isinstance(live, dict):
            return [path]
        return [d for k, v in want.items() for d in (differences(v, live[k], f"{path}.{k}") if k in live else [f"{path}.{k}"])]
    if isinstance(want, list):
        if not isinstance(live, list):
            return [path]
        if all(not isinstance(x, (dict, list)) for x in want):
            return [] if set(map(json.dumps, want)) <= set(map(json.dumps, live)) else [path]
        return [f"{path}[{i}]" for i, w in enumerate(want) if not any(not differences(w, x) for x in live)]
    return [] if want == live else [path]


# What AWS itself adds to a configuration this script builds, with the only value accepted for each, by where it
# occurs (read from distribution EXAMPLEDIST001 on 2026-11-10). Anything else the template does not set, or one of
# these with another value, is configuration made elsewhere: TrustedKeyGroups turned on, for example, makes CloudFront
# check signed URLs. A field AWS adds later stops every build until it is listed here.
AWS_ADDS = {
    "config": {"OriginGroups": {"Quantity": 0}, "ContinuousDeploymentPolicyId": "", "Staging": False},
    "certificate": {"CertificateSource": "acm"},   # and Certificate, equal to ACMCertificateArn
    "behaviour": {"TrustedSigners": {"Enabled": False, "Quantity": 0}, "TrustedKeyGroups": {"Enabled": False, "Quantity": 0},
                  "GrpcConfig": {"Enabled": False}, "ResponseHeadersPolicyId": "", "RealtimeLogConfigArn": ""},
    "origin": {"OriginAccessControlId": ""},
}
_INSIDE = {("config", "DefaultCacheBehavior"): "behaviour", ("config", "ViewerCertificate"): "certificate",
           ("config", "Origins"): "origins", ("config", "CacheBehaviors"): "behaviours",
           ("origins", "Items"): "origin", ("behaviours", "Items"): "behaviour"}   # a list's kind is its items' kind
_IDENTITY = ("Id", "PathPattern", "HeaderName")   # how an item of a list is matched with the template's


def made_elsewhere(want, live, path="config", kind="config"):
    """The paths of what `live` holds beyond `want` and AWS's own additions, wherever it occurs; with differences(),
    which finds what `want` misses, the two configurations must be the same but for AWS_ADDS and order."""
    found = []
    if isinstance(want, dict) and isinstance(live, dict):
        adds = dict(AWS_ADDS.get(kind, {}))
        if kind == "certificate":
            adds["Certificate"] = want.get("ACMCertificateArn")
        for key, value in live.items():
            if key in want:
                found += made_elsewhere(want[key], value, f"{path}.{key}", _INSIDE.get((kind, key), "other"))
            elif key not in adds or value != adds[key]:
                found.append(f"{path}.{key}")
    elif isinstance(want, list) and isinstance(live, list):
        for i, item in enumerate(live):
            if not isinstance(item, dict):
                continue   # a plain value: differences() compares the lists
            ident = next((k for k in _IDENTITY if k in item), None)
            match = next((w for w in want if isinstance(w, dict) and ident and w.get(ident) == item.get(ident)), None)
            if match is None:
                found.append(f"{path}[{i}]")
            else:
                found += made_elsewhere(match, item, f"{path}[{i}]", kind)
    return found


def managed_problems(live):
    """The paths of what a configuration holds beyond what the template builds for its own values (its load balancer,
    certificate, web ACL, origin header and, when present, its wake route), but for AWS's own additions; empty when it
    holds only what this script manages. Pure, and total: a configuration of another form is the path "config"
    (REQ-594 part 5: the edge tool's alb shape is exactly this). Paths only, never a value."""
    try:
        origins = {o.get("Id"): o for o in (live.get("Origins") or {}).get("Items") or []}
        alb, wake = origins.get(ORIGIN_ID) or {}, origins.get(WAKE_ORIGIN_ID)
        headers = {h.get("HeaderName"): h.get("HeaderValue") for h in (alb.get("CustomHeaders") or {}).get("Items") or []}
        found = []
        if wake is not None and not (WAKE_HOST.fullmatch(wake.get("DomainName") or "")
                                     and re.fullmatch(r"[A-Z0-9]+", wake.get("OriginAccessControlId") or "")):
            found.append(f"config.Origins[{WAKE_ORIGIN_ID}]")
            wake = None
        want = template("", alb.get("DomainName") or "", (live.get("ViewerCertificate") or {}).get("ACMCertificateArn") or "",
                        live.get("WebACLId") or "", headers.get(HEADER) or "",
                        wake.get("DomainName") if wake else None, wake.get("OriginAccessControlId") if wake else None)
        want.pop("CallerReference", None)
        live = dict(live)
        live.pop("CallerReference", None)
        return found + differences(want, live) + made_elsewhere(want, live)
    except (AttributeError, TypeError, KeyError):
        return ["config"]


def managed(live_file):
    """Before a build changes anything: the live config must be what the template builds for the live config's own
    values, but for AWS's own additions, or the build would overwrite something made elsewhere (managed_problems)."""
    found = managed_problems(load(live_file))
    if found:
        sys.exit("the distribution holds configuration this script does not manage: " + ", ".join(found[:8]))
    return "the distribution holds only what this script manages"


def holds(want_file, live_file):
    want, live = load(want_file), load(live_file)
    want.pop("CallerReference", None)
    missing = differences(want, live)
    if missing:   # said also when nothing was updated: the build compares what it builds with what AWS holds
        sys.exit("the distribution does not hold the configuration this script builds: " + ", ".join(missing[:8]))
    return "the distribution holds the configuration this script builds"


def conditions(secret_file):
    return [{"Field": "http-header", "HttpHeaderConfig": {"HttpHeaderName": HEADER, "Values": [secret(secret_file)]}}]


def forward(tg):
    return [{"Type": "forward", "TargetGroupArn": tg}]


def deny():
    return [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "403", "ContentType": "text/plain",
                                                               "MessageBody": DENY_TEXT}}]


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def lock(rules_file, default_file, sg_file, prefix_list):
    """The load balancer's state: open (as before the edge), locked (only our header, only CloudFront),
    or mixed, with what is half-done. Reads describe-rules, the listener's default actions and the
    security group as the AWS CLI prints them."""
    header_rules = [r for r in load(rules_file).get("Rules") or []
                    if any(c.get("Field") == "http-header" and (c.get("HttpHeaderConfig") or {}).get("HttpHeaderName")
                           == HEADER for c in r.get("Conditions") or [])]
    default = load(default_file)
    denied = len(default) == 1 and default[0].get("Type") == "fixed-response"
    perms = (load(sg_file).get("SecurityGroups") or [{}])[0].get("IpPermissions") or []

    def world(port):
        return any(p.get("FromPort") == port and any(r.get("CidrIp") == "0.0.0.0/0" for r in p.get("IpRanges") or [])
                   for p in perms)
    via_cloudfront = any(p.get("FromPort") == 443 and any(x.get("PrefixListId") == prefix_list
                                                           for x in p.get("PrefixListIds") or []) for p in perms)
    if not header_rules and not denied and world(443) and not via_cloudfront:
        return "open"
    if len(header_rules) == 1 and denied and via_cloudfront and not world(443) and not world(80):
        return "locked"
    why = [f"header rules {len(header_rules)}", "default 403" if denied else "default forward",
           "443 open to the internet" if world(443) else "443 closed to the internet",
           "80 open" if world(80) else "80 closed", "CloudFront list allowed" if via_cloudfront else "no CloudFront list"]
    return "mixed " + ", ".join(why)


def mode(acl_file):
    """The web ACL's mode, read from its rules as get-web-acl prints them: count when every rule only counts
    (Count overrides and actions), block when every rule acts (no override, Block actions). Anything else,
    mixed, another action or no rules, is unclear: exit 1, so a build never guesses a mode."""
    seen = set()
    for r in (load(acl_file).get("WebACL") or {}).get("Rules") or []:
        action = sorted(r.get("OverrideAction") or r.get("Action") or {})
        seen.add("count" if action == ["Count"] else "block" if action in (["None"], ["Block"]) else "unclear")
    if len(seen) != 1 or "unclear" in seen:
        sys.exit("the web ACL's rules do not all count or all block: %s" % (", ".join(sorted(seen)) or "no rules"))
    return seen.pop()


def digest(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.pop("CallerReference", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def main(cmd, *args):
    if cmd == "rules":
        print(json.dumps(rules(*args)))
    elif cmd == "bodies":
        print(json.dumps(bodies()))
    elif cmd == "protection":
        print(json.dumps(protection()))
    elif cmd == "logging":
        print(json.dumps(logging(*args)))
    elif cmd == "cf-fields":
        print(",".join(SAFE_LOG_FIELDS))
    elif cmd == "distribution":
        print(json.dumps(distribution(*args)))
    elif cmd == "conditions":
        print(json.dumps(conditions(*args)))
    elif cmd == "forward":
        print(json.dumps(forward(*args)))
    elif cmd == "deny":
        print(json.dumps(deny()))
    elif cmd == "lock":
        print(lock(*args))
    elif cmd == "mode":
        print(mode(*args))
    elif cmd == "digest":
        print(digest(*args))
    elif cmd == "holds":
        print(holds(*args))
    elif cmd == "managed":
        print(managed(*args))
    else:
        sys.exit("unknown command: %s" % cmd)


if __name__ == "__main__":
    main(*sys.argv[1:])
