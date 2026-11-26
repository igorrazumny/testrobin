"""REQ-594 phase 2, step 3: the /_wake* route in setup-edge.py and setup-edge.sh (wake plan revision 3, section 4).

The helper's template with the route is the one without it plus one origin and one behaviour; the route follows what
each build finds: the URL found, it is in; "not found", it is out and the run says so; any other
answer stops the run before it changes anything. --without-wake takes it out and deletes its origin access control;
after every deployment the configuration read back must hold everything the template asked for. The script runs
against the stand-ins of test_req574_edge_script.py.
"""
import copy
import json
import subprocess

import pytest

from backend.tests.test_req574_edge_helper import ALB, HELPER, SECRET, helper, secret_file
from backend.tests.test_req574_edge_script import _calls, _changes, _run, _state, _world

HOST = "abc123def456.lambda-url.us-east-2.on.aws"
METHODS = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]


def configs(tmp_path):
    base = ("distribution", "ref-1", ALB, "arn:cert", "arn:acl", secret_file(tmp_path))
    return json.loads(helper(*base)), json.loads(helper(*base, HOST, "E2OAC1"))


def test_the_route_adds_one_origin_and_one_behaviour_and_changes_nothing_else(tmp_path):
    without, routed = configs(tmp_path)
    origin, behaviour = routed["Origins"]["Items"][1], routed["CacheBehaviors"]["Items"][0]
    assert dict(routed, Origins=without["Origins"], CacheBehaviors=without["CacheBehaviors"]) == without
    assert routed["Origins"]["Items"][0] == without["Origins"]["Items"][0] and routed["Origins"]["Quantity"] == 2
    assert origin["DomainName"] == HOST and origin["OriginAccessControlId"] == "E2OAC1"
    assert origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only" and origin["CustomHeaders"] == {"Quantity": 0}
    assert SECRET not in json.dumps(origin) and SECRET not in json.dumps(behaviour)   # the origin secret stays with the app
    assert behaviour["PathPattern"] == "/_wake*" and behaviour["TargetOriginId"] == origin["Id"]
    assert behaviour["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"            # CachingDisabled
    assert behaviour["OriginRequestPolicyId"] == "b689b0a8-53d0-40ab-baf2-68738e2966ac"    # AllViewerExceptHostHeader
    assert sorted(behaviour["AllowedMethods"]["Items"]) == sorted(METHODS)


@pytest.mark.parametrize("host, oac", [("evil.example.com", "E2OAC1"), (HOST + ".example.com", "E2OAC1"),
                                       (HOST, ""), (HOST, "E2 OAC")])
def test_the_route_needs_a_function_url_host_and_its_access_control(tmp_path, host, oac):
    out = subprocess.run(["python3", "-I", str(HELPER), "distribution", "ref-1", ALB, "arn:cert", "arn:acl",
                          secret_file(tmp_path), host, oac], capture_output=True, text=True)
    assert out.returncode != 0 and out.stdout == ""


def holds(tmp_path, want, live):
    (tmp_path / "want.json").write_text(json.dumps(want))
    (tmp_path / "live.json").write_text(json.dumps(live))
    return subprocess.run(["python3", "-I", str(HELPER), "holds", str(tmp_path / "want.json"), str(tmp_path / "live.json")],
                          capture_output=True, text=True)


def test_the_read_back_allows_awss_additions_and_order_but_not_a_missing_or_changed_part(tmp_path):
    _, want = configs(tmp_path)
    live = copy.deepcopy(want)
    live["CallerReference"] = "set-by-aws"
    live["DefaultCacheBehavior"]["AllowedMethods"]["Items"].reverse()
    live["DefaultCacheBehavior"]["TrustedSigners"] = {"Enabled": False, "Quantity": 0}
    live["ViewerCertificate"]["CertificateSource"] = "acm"
    live["Origins"]["Items"].reverse()
    assert holds(tmp_path, want, live).returncode == 0
    for change in (lambda c: c.update(CacheBehaviors={"Quantity": 0}),
                   lambda c: c["Origins"]["Items"][0]["CustomHeaders"]["Items"][0].update(HeaderValue="f" * 64),
                   lambda c: c["DefaultCacheBehavior"].pop("OriginRequestPolicyId"),
                   lambda c: c["Aliases"].update(Items=["other.example.com"])):   # a plain list, its Quantity kept
        changed = copy.deepcopy(want)
        change(changed)
        out = holds(tmp_path, want, changed)
        assert out.returncode != 0 and "does not hold the configuration this script builds: config." in out.stderr
        assert SECRET not in out.stdout + out.stderr and "f" * 64 not in out.stdout + out.stderr


def with_wake(tmp_path):
    d = _world(tmp_path)
    s = _state(d)
    s["wake_url"] = f"https://{HOST}/"
    (d / "state.json").write_text(json.dumps(s))
    return d


def behaviours(d):
    return _state(d)["dist"]["config"]["CacheBehaviors"]


def test_the_route_is_in_when_the_wake_functions_url_is_found(tmp_path):
    d = with_wake(tmp_path)
    r = _run(d)
    assert r.returncode == 0, r.stderr
    origins = _state(d)["dist"]["config"]["Origins"]["Items"]
    assert [o["Id"] for o in origins] == ["testrobin-alb", "testrobin-wake"] and origins[1]["DomainName"] == HOST
    assert behaviours(d)["Items"][0]["PathPattern"] == "/_wake*"
    oac = _state(d)["oac"]["config"]
    for part in ("OriginAccessControlOriginType=lambda", "SigningBehavior=always", "SigningProtocol=sigv4"):
        assert part in oac
    assert "the /_wake* route is in" in r.stdout and "the wake route answers through d111.cloudfront.net" in r.stdout
    read_back = [c for c in _calls(d) if c[:3] == ["aws", "cloudfront", "get-distribution-config"] and "DistributionConfig" in c]
    assert read_back, "the configuration is read back after the deployment"


def test_not_found_leaves_the_route_out_and_says_so(tmp_path):
    d = _world(tmp_path)
    r = _run(d)
    assert r.returncode == 0, r.stderr
    assert behaviours(d) == {"Quantity": 0} and _state(d).get("oac") is None
    assert "no wake function: the /_wake* route is out" in r.stdout


def test_any_other_answer_stops_before_anything_changes_and_keeps_a_route_in(tmp_path):
    d = _world(tmp_path)
    r = _run(d, FAKE_WAKE="fail")
    assert r.returncode != 0 and "could not tell whether the wake function's URL exists; nothing was changed" in r.stderr
    assert _changes(d) == []
    d = with_wake(tmp_path / "routed")
    assert _run(d).returncode == 0
    before = len(_changes(d))
    r = _run(d, FAKE_WAKE="fail")                     # a later run for another reason, while the URL cannot be read
    assert r.returncode != 0 and _changes(d)[before:] == []
    assert behaviours(d)["Items"][0]["PathPattern"] == "/_wake*"


def test_without_wake_takes_the_route_out_then_deletes_its_access_control(tmp_path):
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    before = len(_changes(d))
    r = _run(d, "--without-wake")
    assert r.returncode == 0, r.stderr
    assert behaviours(d) == {"Quantity": 0} and len(_state(d)["dist"]["config"]["Origins"]["Items"]) == 1
    assert _state(d)["oac"] is None and "the /_wake* route is left out (--without-wake)" in r.stdout
    order = [c[2] for c in _changes(d)[before:]]
    assert order.index("update-distribution") < order.index("delete-origin-access-control")


def test_a_distribution_that_does_not_hold_what_was_set_stops_the_run(tmp_path):
    d = with_wake(tmp_path)
    r = _run(d, FAKE_DROP="route")
    assert r.returncode != 0 and "does not hold the configuration this script builds: config.CacheBehaviors" in r.stderr
    assert SECRET not in r.stdout + r.stderr


def test_a_route_that_does_not_answer_through_the_distribution_stops_the_run(tmp_path):
    """A route Lambda refuses (a missing permission, a wrong signature) is never
    reported as answering."""
    d = with_wake(tmp_path)
    r = _run(d, FAKE_WAKE_STATUS="refused")
    assert r.returncode != 0 and "GET /_wake/status does not answer through d111.cloudfront.net" in r.stderr
    assert "the wake route answers" not in r.stdout


def test_the_switch_follows_the_wake_function_too(tmp_path):
    """--switch rebuilds the whole configuration as well, so a route that is in stays in,
    and an unreadable URL stops the switch before anything changes (A2: also when it runs for another reason)."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    r = _run(d, "--switch")
    assert r.returncode == 0, r.stderr
    assert behaviours(d)["Items"][0]["PathPattern"] == "/_wake*" and "the /_wake* route is in" in r.stdout
    d = with_wake(tmp_path / "unreadable")
    assert _run(d).returncode == 0
    before = len(_changes(d))
    r = _run(d, "--switch", FAKE_WAKE="fail")
    assert r.returncode != 0 and _changes(d)[before:] == []
    assert behaviours(d)["Items"][0]["PathPattern"] == "/_wake*"


def test_a_url_that_lambda_would_serve_unsigned_is_never_routed(tmp_path):
    """A URL set to AuthType NONE by hand is reachable directly; the build stops
    before any change and names the fix."""
    d = with_wake(tmp_path)
    s = _state(d)
    s["wake_auth"] = "NONE"
    (d / "state.json").write_text(json.dumps(s))
    r = _run(d)
    assert r.returncode != 0 and "is AuthType NONE, not AWS_IAM: make setup-wake corrects it" in r.stderr
    assert _changes(d) == []


def test_a_route_whose_function_is_gone_goes_out_with_its_access_control(tmp_path):
    """When a build takes out a route that was in, its access control goes too, once
    the distribution is deployed without it, and the run says the route is out."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0 and _state(d)["oac"] is not None
    s = _state(d)
    del s["wake_url"]
    (d / "state.json").write_text(json.dumps(s))
    before = len(_changes(d))
    r = _run(d)
    assert r.returncode == 0, r.stderr
    assert behaviours(d) == {"Quantity": 0} and _state(d)["oac"] is None
    assert "no wake function: the /_wake* route is out" in r.stdout
    order = [c[2] for c in _changes(d)[before:]]
    assert order.index("update-distribution") < order.index("delete-origin-access-control")


def test_status_shows_the_route(tmp_path):
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    before = len(_changes(d))
    r = _run(d, "--status")
    assert r.returncode == 0 and "wake route: testrobin-wake" in r.stdout and len(_changes(d)) == before


# --- a build never overwrites configuration made elsewhere ---------------------------

def _root_object(c):
    c["DefaultRootObject"] = "existing.html"


def _assets_route(c):
    c["Origins"]["Items"].append({"Id": "assets", "DomainName": "assets.example.com", "OriginPath": ""})
    c["Origins"]["Quantity"] = len(c["Origins"]["Items"])
    c["CacheBehaviors"] = {"Quantity": 1, "Items": [{"PathPattern": "/assets/*", "TargetOriginId": "assets"}]}


def _headers_policy(c):
    c["DefaultCacheBehavior"]["ResponseHeadersPolicyId"] = "rhp-made-elsewhere"


def _comment(c):   # A comment changed in the console
    c["Comment"] = "changed in the console"


def _key_groups(c):   # Signed URLs turned on, a setting the template never sends
    c["DefaultCacheBehavior"]["TrustedKeyGroups"] = {"Enabled": True, "Quantity": 1, "Items": ["kg-made-elsewhere"]}


def _grpc(c):
    c["DefaultCacheBehavior"]["GrpcConfig"] = {"Enabled": True}


def _unknown_field(c):
    c["AnycastIpListId"] = "ip-list-made-elsewhere"


def _other_certificate(c):
    c["ViewerCertificate"]["Certificate"] = "arn:other-certificate"


def _realtime_log(c):   # Each optional setting, not only the response headers policy
    c["DefaultCacheBehavior"]["RealtimeLogConfigArn"] = "arn:aws:cloudfront::1:realtime-log-config/made-elsewhere"


def _continuous_deployment(c):
    c["ContinuousDeploymentPolicyId"] = "cdp-made-elsewhere"


def _staging(c):
    c["Staging"] = True


def _origin_groups(c):
    c["OriginGroups"] = {"Quantity": 1, "Items": [{"Id": "group-made-elsewhere"}]}


def _trusted_signers(c):   # The older form of signed URLs
    c["DefaultCacheBehavior"]["TrustedSigners"] = {"Enabled": True, "Quantity": 1, "Items": ["self"]}


def _certificate_source(c):
    c["ViewerCertificate"]["CertificateSource"] = "iam"


def _alb_access_control(c):
    c["Origins"]["Items"][0]["OriginAccessControlId"] = "E2ELSEWHERE"


@pytest.mark.parametrize("change", [_root_object, _assets_route, _headers_policy, _comment, _key_groups, _grpc,
                                    _unknown_field, _other_certificate, _realtime_log, _continuous_deployment,
                                    _staging, _origin_groups, _alb_access_control, _trusted_signers,
                                    _certificate_source])
@pytest.mark.parametrize("routed", [False, True])
def test_a_build_never_overwrites_configuration_made_elsewhere(tmp_path, change, routed):
    d = with_wake(tmp_path) if routed else _world(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    change(s["dist"]["config"])
    (d / "state.json").write_text(json.dumps(s))
    before, config = len(_changes(d)), copy.deepcopy(s["dist"]["config"])
    r = _run(d)
    assert r.returncode != 0 and "does not manage" in r.stderr and "nothing was changed" in r.stderr
    assert _changes(d)[before:] == [] and _state(d)["dist"]["config"] == config
    assert SECRET not in r.stdout + r.stderr


def aws_adds(config):
    """What AWS added to the live distribution on 2026-11-10, everywhere it adds it (setup-edge.py's AWS_ADDS)."""
    live = copy.deepcopy(config)
    off = {"TrustedSigners": {"Enabled": False, "Quantity": 0}, "TrustedKeyGroups": {"Enabled": False, "Quantity": 0},
           "GrpcConfig": {"Enabled": False}}
    for behaviour in [live["DefaultCacheBehavior"]] + live["CacheBehaviors"].get("Items", []):
        behaviour.update(copy.deepcopy(off))
        behaviour["AllowedMethods"]["Items"].reverse()
    live["Origins"]["Items"][0]["OriginAccessControlId"] = ""
    live["ViewerCertificate"].update(Certificate=live["ViewerCertificate"]["ACMCertificateArn"], CertificateSource="acm")
    live.update(OriginGroups={"Quantity": 0}, ContinuousDeploymentPolicyId="", Staging=False)
    return live


def test_what_the_template_builds_is_managed_with_awss_additions_and_without_or_with_the_route(tmp_path):
    for config in configs(tmp_path):
        live = aws_adds(config)
        live["DefaultCacheBehavior"]["ResponseHeadersPolicyId"] = ""
        (tmp_path / "live.json").write_text(json.dumps(live))
        assert helper("managed", str(tmp_path / "live.json")).strip() == "the distribution holds only what this script manages"


def test_a_setting_made_elsewhere_in_the_wake_behaviour_stops_the_build(tmp_path):
    """AWS's additions are accepted only with their default, in every cache behaviour."""
    _, routed = configs(tmp_path)
    live = aws_adds(routed)
    live["CacheBehaviors"]["Items"][0]["TrustedKeyGroups"] = {"Enabled": True, "Quantity": 1, "Items": ["kg-1"]}
    (tmp_path / "live.json").write_text(json.dumps(live))
    out = subprocess.run(["python3", "-I", str(HELPER), "managed", str(tmp_path / "live.json")], capture_output=True,
                         text=True)
    assert out.returncode != 0 and "config.CacheBehaviors.Items[0].TrustedKeyGroups" in out.stderr


@pytest.mark.parametrize("args", [(), ("--switch",), ("--without-wake",)])
def test_a_failed_listing_of_distributions_is_never_taken_for_none(tmp_path, args):
    """The listing throttled once, then answering, used to let a build skip the check and
    reset a root object made elsewhere. A failed listing stops the run before any change, in every mode that builds."""
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    s["dist"]["config"]["DefaultRootObject"] = "existing.html"
    s["wake_url"] = f"https://{HOST}/"
    (d / "state.json").write_text(json.dumps(s))
    before = len(_changes(d))
    r = _run(d, *args, FAKE_FAIL_ONCE="cloudfront list-distributions")
    assert r.returncode != 0 and "could not read the CloudFront distributions; nothing was changed" in r.stderr
    assert _changes(d)[before:] == [] and _state(d)["dist"]["config"]["DefaultRootObject"] == "existing.html"


def test_a_change_made_after_the_check_is_never_overwritten(tmp_path):
    """The update carries the ETag of the configuration checked, so a change made in
    between makes CloudFront refuse it, and the change stays."""
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    s["wake_url"] = f"https://{HOST}/"   # the route goes in, so the build updates the distribution
    (d / "state.json").write_text(json.dumps(s))
    r = _run(d, FAKE_CONCURRENT="1")
    assert r.returncode != 0 and "it changed after it was checked" in r.stderr
    assert _state(d)["dist"]["config"]["DefaultRootObject"] == "concurrent.html"


@pytest.mark.parametrize("change", [_root_object, _key_groups])
def test_the_switch_checks_before_any_change_too(tmp_path, change):
    """--switch rebuilds the configuration as well, so it stops on configuration made
    elsewhere before it changes anything."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    change(s["dist"]["config"])
    (d / "state.json").write_text(json.dumps(s))
    before, config = len(_changes(d)), copy.deepcopy(s["dist"]["config"])
    r = _run(d, "--switch")
    assert r.returncode != 0 and "does not manage" in r.stderr
    assert _changes(d)[before:] == [] and _state(d)["dist"]["config"] == config


def test_status_says_unreadable_when_the_listing_fails(tmp_path):
    """A listing that fails is never "none" in --status either."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    r = _run(d, "--status", FAKE_FAIL_ONCE="cloudfront list-distributions")
    assert r.returncode == 0 and "distribution: unreadable" in r.stdout
    assert "distribution: none" not in r.stdout and "wake route" not in r.stdout


@pytest.mark.parametrize("args", [(), ("--switch",), ("--without-wake",)])
def test_an_empty_listing_of_distributions_is_never_taken_for_none(tmp_path, args):
    """A listing that answers nothing at all stops
    the run before any change."""
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    before = len(_changes(d))
    r = _run(d, *args, FAKE_EMPTY_LISTING="1")
    assert r.returncode != 0 and "the CloudFront distributions' answer was empty; nothing was changed" in r.stderr
    assert _changes(d)[before:] == []


def test_the_update_works_on_the_distribution_the_check_read(tmp_path):
    """The update uses what the check read, never a second listing."""
    d = _world(tmp_path)
    assert _run(d).returncode == 0
    s = _state(d)
    s["wake_url"] = f"https://{HOST}/"
    s["listings"] = 0
    (d / "state.json").write_text(json.dumps(s))
    before = len(_calls(d))
    r = _run(d, FAKE_OTHER_LATER="1")
    assert r.returncode == 0, r.stderr   # the run reaches its update
    updates = [c for c in _calls(d)[before:] if c[1:3] == ["cloudfront", "update-distribution"]]
    assert len(updates) == 1 and updates[0][updates[0].index("--id") + 1] == s["dist"]["id"], updates
    assert "E-OTHER" not in json.dumps(_calls(d)[before:])


@pytest.mark.parametrize("env, said", [(dict(FAKE_SSM_DENIED="1"), "origin secret: unreadable (An error occurred (AccessDeniedException)"),
                                       (dict(FAKE_FAIL_ONCE="wafv2 list-web-acls"), "web ACL: unreadable (An error occurred (ThrottlingException)")])
def test_status_says_unreadable_for_a_denied_secret_or_web_acl_read(tmp_path, env, said):
    """--status never says "none" for a read that failed."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    r = _run(d, "--status", **env)
    assert r.returncode == 0 and said in r.stdout, r.stdout
    assert "origin secret: none" not in r.stdout and "web ACL: none" not in r.stdout


def test_not_found_said_of_another_operation_does_not_take_the_wake_route_out(tmp_path):
    """REQ-594: the code counts for the operation that was asked (the rule of setup-cert.sh)."""
    d = with_wake(tmp_path)
    assert _run(d).returncode == 0
    r = _run(d, FAKE_WAKE="other")
    assert r.returncode != 0 and "could not tell whether the wake function's URL exists; nothing was changed" in r.stderr
    assert "no wake function" not in r.stdout
