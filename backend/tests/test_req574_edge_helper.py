"""REQ-574 phase A: deploy/aws/setup-edge.py, the JSON helper of setup-edge.sh.

What the edge is made of: the web ACL's seven rules (count and block mode), the distribution's
config, the load balancer's lock condition and the state it reports.
"""
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "deploy" / "aws" / "setup-edge.py"
SECRET = "5ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7e75ec7"  # a made-up origin secret
ALB = "testrobin-alb-1.us-east-2.elb.amazonaws.com"


def helper(*args):
    out = subprocess.run(["python3", "-I", str(HELPER), *args], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout


def secret_file(tmp_path, value=SECRET):
    p = tmp_path / "secret"
    p.write_text(value + "\n")
    return str(p)


# --- the helper ---------------------------------------------------------------------------------------

def test_seven_rules_in_count_mode():
    rules = json.loads(helper("rules", "count"))
    assert [r["Name"] for r in rules] == [
        "aws-CommonRuleSet", "aws-KnownBadInputsRuleSet", "aws-SQLiRuleSet", "aws-AmazonIpReputationList",
        "rate-app", "rate-login", "rate-agents"]
    assert [r["Priority"] for r in rules] == list(range(7)) and len(rules) <= 25  # the Pro plan's limit
    for r in rules[:4]:
        assert r["OverrideAction"] == {"Count": {}} and r["Statement"]["ManagedRuleGroupStatement"]["VendorName"] == "AWS"
        assert "RuleActionOverrides" not in r["Statement"]["ManagedRuleGroupStatement"]
    for r in rules[4:]:
        assert r["Action"] == {"Count": {}}  # clause 3: counted, not blocked, until the logs are reviewed


def test_rate_limits_per_address_over_five_minutes():
    rules = {r["Name"]: r["Statement"]["RateBasedStatement"] for r in json.loads(helper("rules", "count"))[4:]}
    assert {n: (s["Limit"], s["EvaluationWindowSec"], s["AggregateKeyType"]) for n, s in rules.items()} == {
        "rate-app": (2000, 300, "IP"), "rate-login": (30, 300, "IP"), "rate-agents": (300, 300, "IP")}
    assert "ScopeDownStatement" not in rules["rate-app"]
    login = rules["rate-login"]["ScopeDownStatement"]["ByteMatchStatement"]
    assert (login["SearchString"], login["PositionalConstraint"], login["FieldToMatch"]) == ("/auth/login", "STARTS_WITH", {"UriPath": {}})
    agents = rules["rate-agents"]["ScopeDownStatement"]["OrStatement"]["Statements"]
    assert [s["ByteMatchStatement"]["SearchString"] for s in agents] == ["/mcp/", "/a2a"]


def test_block_mode_blocks_with_a_plain_answer_but_lets_document_uploads_through():
    rules = json.loads(helper("rules", "block"))
    bodies = json.loads(helper("bodies"))
    for r in rules[:4]:
        assert r["OverrideAction"] == {"None": {}}
    common = rules[0]["Statement"]["ManagedRuleGroupStatement"]
    assert common["RuleActionOverrides"] == [{"Name": "SizeRestrictions_BODY", "ActionToUse": {"Count": {}}}]  # uploads up to 5 MB
    for r in rules[4:]:
        response = r["Action"]["Block"]["CustomResponse"]
        assert response["ResponseCode"] == 429 and bodies[response["CustomResponseBodyKey"]]["ContentType"] == "TEXT_PLAIN"


def test_the_distribution_caches_nothing_and_passes_every_request_through(tmp_path):
    c = json.loads(helper("distribution", "ref-1", ALB, "arn:cert", "arn:acl", secret_file(tmp_path)))
    assert c["CallerReference"] == "ref-1" and c["Aliases"] == {"Quantity": 1, "Items": ["app.testrobin.ai"]}
    origin = c["Origins"]["Items"][0]
    assert origin["DomainName"] == ALB and origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only"
    assert origin["CustomOriginConfig"]["OriginSslProtocols"]["Items"] == ["TLSv1.2"]
    assert origin["CustomOriginConfig"]["OriginReadTimeout"] >= 60  # a start answers within 30 s; streams ping every 30 s
    assert origin["CustomHeaders"]["Items"] == [{"HeaderName": "X-TestRobin-Origin", "HeaderValue": SECRET}]
    b = c["DefaultCacheBehavior"]
    assert b["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"  # CachingDisabled
    assert b["OriginRequestPolicyId"] == "216adef6-5c7f-47e4-b989-5492eafa07d3"  # AllViewer
    assert sorted(b["AllowedMethods"]["Items"]) == sorted(["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"])
    assert b["ViewerProtocolPolicy"] == "redirect-to-https" and b["Compress"] is False
    assert c["ViewerCertificate"]["ACMCertificateArn"] == "arn:cert" and c["ViewerCertificate"]["SSLSupportMethod"] == "sni-only"
    assert c["WebACLId"] == "arn:acl" and c["IsIPV6Enabled"] is True and c["CacheBehaviors"] == {"Quantity": 0}


@pytest.mark.parametrize("bad", ["short", "Z" * 64, ""])
def test_the_origin_secret_must_be_long_and_hex(tmp_path, bad):
    out = subprocess.run(["python3", "-I", str(HELPER), "conditions", secret_file(tmp_path, bad)],
                         capture_output=True, text=True)
    assert out.returncode != 0 and out.stdout == ""  # refused, and nothing (no secret) printed


def test_the_digest_ignores_the_caller_reference(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"CallerReference": "1", "x": 1}))
    b.write_text(json.dumps({"CallerReference": "2", "x": 1}))
    assert helper("digest", str(a)) == helper("digest", str(b))
    b.write_text(json.dumps({"CallerReference": "2", "x": 2}))
    assert helper("digest", str(a)) != helper("digest", str(b))


def _lock_files(tmp_path, header, default, world443, world80, prefix):
    rules = {"Rules": [{"Priority": "default", "Conditions": []}] + (
        [{"Priority": "1", "Conditions": [{"Field": "http-header",
                                           "HttpHeaderConfig": {"HttpHeaderName": "X-TestRobin-Origin", "Values": ["x"]}}]}]
        if header else [])}
    perms = []
    if world443 or prefix:
        perms.append({"FromPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}] if world443 else [],
                      "PrefixListIds": [{"PrefixListId": "pl-cf"}] if prefix else []})
    if world80:
        perms.append({"FromPort": 80, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]})
    files = []
    for name, data in (("rules", rules), ("default", [{"Type": default}]),
                       ("sg", {"SecurityGroups": [{"IpPermissions": perms}]})):
        (tmp_path / name).write_text(json.dumps(data))
        files.append(str(tmp_path / name))
    return files


def _acl_file(tmp_path, rules):
    p = tmp_path / "acl.json"
    p.write_text(json.dumps({"WebACL": {"Name": "testrobin-app-edge", "Rules": rules}, "LockToken": "t"}))
    return str(p)


def test_the_mode_is_read_from_the_rules_and_never_guessed(tmp_path):
    # A build keeps the mode the rules have now; anything unclear stops it.
    count, block = json.loads(helper("rules", "count")), json.loads(helper("rules", "block"))
    assert helper("mode", _acl_file(tmp_path, count)).strip() == "count"
    assert helper("mode", _acl_file(tmp_path, block)).strip() == "block"
    for unclear in (count[:4] + block[4:], [], [dict(count[4], Action={"Allow": {}})]):
        out = subprocess.run(["python3", "-I", str(HELPER), "mode", _acl_file(tmp_path, unclear)],
                             capture_output=True, text=True)
        assert out.returncode != 0 and out.stdout == ""


def test_the_load_balancer_state(tmp_path):
    assert helper("lock", *_lock_files(tmp_path, False, "forward", True, True, False), "pl-cf").strip() == "open"
    assert helper("lock", *_lock_files(tmp_path, True, "fixed-response", False, False, True), "pl-cf").strip() == "locked"
    mixed = helper("lock", *_lock_files(tmp_path, True, "fixed-response", True, False, True), "pl-cf")
    assert mixed.startswith("mixed") and "443 open to the internet" in mixed


# --- no credential reaches a log or a sample (REQ-063/064) ---------------------
# A sentinel request: POST /mcp/<SENTINEL> (the MCP secret is in its address) with "Authorization: Bearer
# <SENTINEL>" (logins and the A2A key). Every place WAF or CloudFront could write it down must lose it.

def test_waf_never_samples_requests():
    for r in json.loads(helper("rules", "count")) + json.loads(helper("rules", "block")):
        assert r["VisibilityConfig"]["SampledRequestsEnabled"] is False  # samples would show the URI path
    assert "SampledRequestsEnabled=false" in (ROOT / "deploy" / "aws" / "setup-edge.sh").read_text()


def test_the_web_acls_data_protection_replaces_credential_headers_and_the_query():
    p = json.loads(helper("protection"))["DataProtections"]
    headers = next(x for x in p if x["Field"]["FieldType"] == "SINGLE_HEADER")
    assert set(headers["Field"]["FieldKeys"]) >= {"authorization", "cookie", "referer", "x-testrobin-control"}
    assert any(x["Field"]["FieldType"] == "QUERY_STRING" for x in p)
    for x in p:  # applies to logs, samples, rule match details and rate-based details alike
        assert x["Action"] == "SUBSTITUTION" and x["ExcludeRuleMatchDetails"] is False and x["ExcludeRateBasedDetails"] is False


def test_the_waf_log_redacts_the_address_and_credentials_and_keeps_only_matched_requests():
    c = json.loads(helper("logging", "arn:log", "arn:acl"))
    assert c["ResourceArn"] == "arn:acl" and c["LogDestinationConfigs"] == ["arn:log"]
    redacted = c["RedactedFields"]
    assert {"UriPath": {}} in redacted and {"QueryString": {}} in redacted  # /mcp/<SENTINEL> is redacted
    assert {"SingleHeader": {"Name": "authorization"}} in redacted          # Bearer <SENTINEL> is redacted
    assert {"SingleHeader": {"Name": "x-testrobin-control"}} in redacted    # the controller's credential (REQ-594 3b)
    f = c["LoggingFilter"]
    assert f["DefaultBehavior"] == "DROP"
    assert {x["ActionCondition"]["Action"] for x in f["Filters"][0]["Conditions"]} == {"COUNT", "BLOCK", "EXCLUDED_AS_COUNT"}


def test_the_cloudfront_log_has_no_field_that_can_carry_a_credential():
    fields = helper("cf-fields").strip().split(",")
    assert not {"cs-uri-stem", "cs-uri-query", "cs(Cookie)", "cs(Referer)", "viewer-request-log-data"} & set(fields)
    assert {"date", "time", "c-ip", "cs-method", "sc-status", "x-edge-request-id"} <= set(fields)
