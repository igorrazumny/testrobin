"""REQ-594 clause 6, step 6 part 3: make edge-check (deploy/aws/edge_check.py), TC-REQ-594-73.

The command is loaded as it is. The aws command is a stand-in whose distribution has the shape read live on 2026-12-01
(get-distribution: ETag, Status, the configuration with AWS's own fields) and that applies an update only against the
ETag it holds, as CloudFront does. The origin header's value is a sentinel that must never appear in output or record.
setup-edge.py's own "managed" reading runs for real on the stand-in's configuration.
"""
import copy
import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DIST, SENTINEL = "EXAMPLEDIST001", "s3cr3t-" + "0f" * 28 + "x"
ALB, WAKE = "testrobin-alb-0000000000.us-east-2.elb.amazonaws.com", "examplefunctionurl00000000000000.lambda-url.us-east-2.on.aws"
METHODS = {"Quantity": 7, "Items": ["HEAD", "DELETE", "POST", "GET", "OPTIONS", "PUT", "PATCH"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}}


def load():
    spec = importlib.util.spec_from_file_location("edge_check", ROOT / "deploy" / "aws" / "edge_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


edge = load()


def said(code, operation):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: refused\n"


def behaviour(target, policy, **more):
    return {"TargetOriginId": target, "ViewerProtocolPolicy": "redirect-to-https", "AllowedMethods": copy.deepcopy(METHODS),
            "CachePolicyId": "4135ea2d-6df8-44a3-9df3-4b5a84be39ad", "OriginRequestPolicyId": policy, "Compress": False,
            "SmoothStreaming": False, "FieldLevelEncryptionId": "", "LambdaFunctionAssociations": {"Quantity": 0},
            "FunctionAssociations": {"Quantity": 0}, "GrpcConfig": {"Enabled": False},
            "TrustedKeyGroups": {"Enabled": False, "Quantity": 0}, "TrustedSigners": {"Enabled": False, "Quantity": 0}, **more}


def origin(ident, domain, headers, read, oac=""):
    return {"Id": ident, "DomainName": domain, "OriginPath": "", "CustomHeaders": headers,
            "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                   "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]}, "OriginReadTimeout": read, "OriginKeepaliveTimeout": 5},
            "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False}, "OriginAccessControlId": oac}


def config():
    return {"CallerReference": "ref", "Comment": "TestRobin app edge (REQ-574 phase A)", "Enabled": True,
            "Aliases": {"Quantity": 1, "Items": ["app.testrobin.ai"]},
            "Origins": {"Quantity": 2, "Items": [
                origin("testrobin-alb", ALB, {"Quantity": 1, "Items": [{"HeaderName": "X-TestRobin-Origin", "HeaderValue": SENTINEL}]}, 60),
                origin("testrobin-wake", WAKE, {"Quantity": 0}, 30, "EXAMPLEOAC0001")]},
            "DefaultCacheBehavior": behaviour("testrobin-alb", "216adef6-5c7f-47e4-b989-5492eafa07d3"),
            "CacheBehaviors": {"Quantity": 1, "Items": [behaviour("testrobin-wake", "b689b0a8-53d0-40ab-baf2-68738e2966ac", PathPattern="/_wake*")]},
            "CustomErrorResponses": {"Quantity": 0}, "OriginGroups": {"Quantity": 0}, "ContinuousDeploymentPolicyId": "", "Staging": False,
            "ViewerCertificate": {"ACMCertificateArn": "arn:aws:acm:us-east-1:123456789012:certificate/x", "SSLSupportMethod": "sni-only",
                                  "MinimumProtocolVersion": "TLSv1.2_2021", "CloudFrontDefaultCertificate": False},
            "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}}, "WebACLId": "arn:aws:wafv2:us-east-1:123456789012:global/webacl/a/b",
            "HttpVersion": "http2and3", "IsIPV6Enabled": True, "PriceClass": "PriceClass_All", "DefaultRootObject": "",
            "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""}}


class Aws:
    def __init__(self):
        self.config, self.etag, self.status, self.calls, self.fail = config(), "E1", "Deployed", [], {}
        self.update = "ok"          # ok | lost-applied | lost | late (applied by self.land())
        self.journal = {"published": {"mode": "live", "address": "18.117.5.9", "rev": 1, "txt": "t"}, "open": None}
        self.files, self.pending, self.deploy_after, self.clock = [], None, 0, 0.0

    def apply(self, etag, new):
        if etag != self.etag:
            return False
        self.config, self.etag, self.status = new, f"E{int(self.etag[1:]) + 1}", "InProgress" if self.deploy_after else "Deployed"
        return True

    def land(self):
        return self.apply(*self.pending)

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail and self.fail[cmd]:
            answer = self.fail[cmd].pop(0)
            if answer is not None:
                return answer
        if cmd == "cloudfront list-distributions":
            assert "--no-paginate" in args
            return 0, json.dumps({"DistributionList": {"IsTruncated": False, "Quantity": 1, "Items": [
                {"Id": DIST, "Status": self.status, "Aliases": {"Quantity": 1, "Items": ["app.testrobin.ai"]}}]}}), ""
        if cmd == "cloudfront get-distribution":
            if self.status == "InProgress":
                self.deploy_after -= 1
                if self.deploy_after <= 0:
                    self.status = "Deployed"
            return 0, json.dumps({"ETag": self.etag, "Distribution": {"Id": DIST, "Status": self.status, "DistributionConfig": self.config}}), ""
        if cmd == "cloudfront update-distribution":
            assert after("--id") == DIST and after("--query") == "ETag"
            path = Path(after("--distribution-config").removeprefix("file://"))
            self.files.append((stat.S_IMODE(path.stat().st_mode), stat.S_IMODE(path.parent.stat().st_mode), path))
            assert SENTINEL not in " ".join(args)
            new = json.loads(path.read_text())
            if self.update == "late":
                self.pending = (after("--if-match"), new)
                return 1, "", "TimeoutExpired"
            if self.update == "lost":
                return 1, "", "TimeoutExpired"
            if not self.apply(after("--if-match"), new):
                return said("PreconditionFailed", "UpdateDistribution")
            return (1, "", "TimeoutExpired") if self.update == "lost-applied" else (0, json.dumps(self.etag), "")
        if cmd == "route53 list-hosted-zones":
            return 0, json.dumps({"HostedZones": [{"Id": "/hostedzone/Z0123456789EXAMPLE001", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}], "IsTruncated": False}), ""
        if cmd == "dynamodb get-item":
            return 0, json.dumps({"Item": {"pk": {"S": "app"}, "origin_version": {"N": "4"}, "origin_journal": {"S": json.dumps(self.journal)}}}), ""
        raise AssertionError(f"unexpected call: {args}")

    def updates(self):
        return [c for c in self.calls if c[:2] == ["cloudfront", "update-distribution"]]

    def sleep(self, seconds):
        self.clock += seconds


class HeldStandIn:
    """The edge tool's held forms as edge-check calls them (REQ-594 part 5; their own suite is
    test_req594_edge_route_held.py): every call kept; the update sent as before, as one request."""

    def __init__(self):
        self.calls = []

    def hold(self):
        self.calls.append(("hold",))
        return "h" * 32

    def update(self, ident, distribution, etag, config):
        self.calls.append(("update", ident, etag))
        return edge.update(distribution, etag, config)

    def release(self, ident):
        self.calls.append(("release", ident))


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = Aws()
    w.held = HeldStandIn()
    monkeypatch.setattr(edge, "HELD", w.held)
    monkeypatch.setattr(edge, "EDGE_LOCK", tmp_path / "edge_routes" / ".executor.lock")
    monkeypatch.setattr(edge.aws_, "aws", w.aws)
    monkeypatch.setattr(edge.origin_, "once", w.aws)
    monkeypatch.setattr(edge.time, "sleep", w.sleep)
    monkeypatch.setattr(edge.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(edge, "STATE", tmp_path / "edge-check.json")
    w.state = tmp_path / "edge-check.json"
    return w


def go(world, capsys, *argv):
    code = edge.main(list(argv))
    out = capsys.readouterr().out
    record = world.state.read_text() if world.state.exists() else ""
    assert SENTINEL not in out and SENTINEL not in record        # the origin secret is never printed and never recorded
    return code, out


def test_add_puts_exactly_one_origin_and_one_behaviour_and_everything_else_stays(world, capsys):
    before = config()
    code, out = go(world, capsys, "--add")
    assert code == 0 and "DONE: the distribution EXAMPLEDIST001 is Deployed with one more origin" in out and len(world.updates()) == 1
    new = world.config
    made, path = new["Origins"]["Items"][2], new["CacheBehaviors"]["Items"][1]
    assert new["Origins"]["Quantity"] == 3 and new["Origins"]["Items"][:2] == before["Origins"]["Items"]
    assert new["CacheBehaviors"]["Quantity"] == 2 and new["CacheBehaviors"]["Items"][0] == before["CacheBehaviors"]["Items"][0]   # order kept, ours last
    assert {k: v for k, v in new.items() if k not in ("Origins", "CacheBehaviors")} == {k: v for k, v in before.items() if k not in ("Origins", "CacheBehaviors")}
    alb = before["Origins"]["Items"][0]
    assert made == dict(alb, Id="testrobin-origin-check", DomainName="origin.app.testrobin.ai", ConnectionAttempts=1, ConnectionTimeout=2,
                        CustomOriginConfig=dict(alb["CustomOriginConfig"], HTTPSPort=8443))
    assert path == dict(before["DefaultCacheBehavior"], PathPattern="/assets/icon-32.png", TargetOriginId="testrobin-origin-check",
                        AllowedMethods={"Quantity": 2, "Items": ["HEAD", "GET"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}})
    args = world.updates()[0]
    assert args[args.index("--if-match") + 1] == "E1"
    mode, folder, path_ = world.files[0]
    assert mode == 0o600 and folder == 0o700 and not path_.exists() and not path_.parent.exists()     # this user's alone, and removed
    record = json.loads(world.state.read_text())
    assert record["open"] is None and set(record["added"]) == {"fingerprint", "at"}
    assert record["done"][-1]["result"] == "the version moved from E1 to E2; what is read now: added"
    assert record["done"][-1]["attempts"][0]["outcome"] == "accepted" and record["done"][-1]["attempts"][0]["detail"] == "E2"


def test_remove_takes_exactly_those_two_away_and_a_second_run_of_either_changes_nothing(world, capsys):
    before = config()
    go(world, capsys, "--add")
    code, out = go(world, capsys, "--add")
    assert code == 0 and "nothing to add" in out and len(world.updates()) == 1
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "without the check's origin and behaviour" in out and world.config == before and len(world.updates()) == 2
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "nothing to remove" in out and len(world.updates()) == 2
    assert json.loads(world.state.read_text())["added"] is None


def test_status_writes_nothing(world, capsys):
    code, out = go(world, capsys, "--status")
    assert code == 0 and "nothing of it is there" in out and not world.state.exists() and world.updates() == []
    go(world, capsys, "--add")
    before = world.state.read_text()
    code, out = go(world, capsys, "--status")
    assert code == 0 and "its origin and behaviour are there, as recorded" in out and "testrobin-origin-check" in out and world.state.read_text() == before


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "status", "InProgress") or setattr(w, "deploy_after", 99), "is InProgress, not Deployed"),
    (lambda w: w.config["CustomErrorResponses"].update(Quantity=1, Items=[{"ErrorCode": 502}]), "does not hold exactly what setup-edge.py manages"),
    (lambda w: w.config["DefaultCacheBehavior"].update(Compress=True), "does not hold exactly what setup-edge.py manages"),
    (lambda w: w.journal.update(published=dict(w.journal["published"], mode="parked")), "the origin name is not live with no open change"),
    (lambda w: w.journal.update(open={"seq": 2}), "the origin name is not live with no open change"),
    (lambda w: w.journal.update(published=None), "the origin name is not live with no open change"),
    (lambda w: w.config["Origins"]["Items"].append(origin("somebody", "origin.app.testrobin.ai", {"Quantity": 0}, 30)) or w.config["Origins"].update(Quantity=3), "holds part of the check"),
    (lambda w: w.config["Aliases"].update(Items=["other.example"]), "0 distributions carry app.testrobin.ai") if False else
    (lambda w: w.fail.update({"cloudfront get-distribution": [(0, json.dumps({"ETag": "E1", "Distribution": {"Id": "EOTHER", "Status": "Deployed", "DistributionConfig": config()}}), "")]}),
     "did not read as one distribution of app.testrobin.ai"),
])
def test_add_changes_nothing_when_its_conditions_do_not_hold(world, capsys, bend, why):
    bend(world)
    code, out = go(world, capsys, "--add")
    assert code == 1 and why in out and world.updates() == []


def test_a_configuration_changed_by_somebody_since_the_reading_is_never_overwritten(world, capsys):
    real = world.aws

    def changed_meanwhile(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            world.config["Comment"], world.etag = "changed by somebody", "E7"
        return real(*args)
    edge.origin_.once = changed_meanwhile
    code, out = go(world, capsys, "--add")
    assert code == 1 and "CloudFront refused the change (PreconditionFailed)" in out and world.config["Comment"] == "changed by somebody"
    record = json.loads(world.state.read_text())
    assert world.config["Origins"]["Quantity"] == 2 and record["added"] is None and record["open"] is None
    assert record["done"][-1]["result"] == "the version moved from E1 to E7; what is read now: none" and record["done"][-1]["attempts"][0]["outcome"] == "refused"


def test_an_answer_lost_after_applying_is_settled_by_the_wanted_state_read_back(world, capsys):
    world.update = "lost-applied"
    code, out = go(world, capsys, "--add")
    assert code == 0 and "gave no answer that settles the change" in out and "what is read now: added" in out and len(world.updates()) == 1


def test_an_unanswered_change_on_the_old_state_and_etag_stays_open_and_is_safe_to_repeat(world, capsys):
    world.update = "late"
    code, out = go(world, capsys, "--add")
    assert code == 1 and "UNRESOLVED" in out and "can still apply" in out and json.loads(world.state.read_text())["open"]["attempts"][0]["outcome"] == "unknown"
    code, out = go(world, capsys, "--remove")          # nothing is there to remove, and the add may still land: only waits
    assert code == 1 and "UNRESOLVED" in out and "There is nothing to remove now that would replace it" in out and len(world.updates()) == 1
    world.update = "ok"
    code, out = go(world, capsys, "--add")             # the same change again, against the same ETag: one of the two applies
    assert code == 0 and len(world.updates()) == 2 and world.config["Origins"]["Quantity"] == 3
    assert world.land() is False                       # the first request arrives now: its ETag is gone, CloudFront refuses it
    record = json.loads(world.state.read_text())
    assert [a["outcome"] for a in record["done"][-1]["attempts"]] == ["unknown", "accepted"] and record["done"][-1]["etag"] == "E1"
    assert record["done"][-1]["result"] == "the version moved from E1 to E2; what is read now: added" and record["open"] is None


def test_the_late_request_that_lands_first_makes_the_repeat_a_refusal_and_the_state_is_read(world, capsys):
    world.update = "late"
    go(world, capsys, "--add")
    assert world.land() is True                        # it applied after all
    world.update = "ok"
    code, out = go(world, capsys, "--add")
    assert code == 0 and "what is read now: added" in out and "nothing to add" in out and len(world.updates()) == 1


def test_remove_works_beside_unrelated_drift_and_refuses_altered_entries_or_another_user_of_the_origin(world, capsys):
    go(world, capsys, "--add")
    world.config["CustomErrorResponses"] = {"Quantity": 1, "Items": [{"ErrorCode": 502}]}     # somebody's own edit
    world.etag = "E9"
    code, out = go(world, capsys, "--remove")
    assert code == 0 and world.config["CustomErrorResponses"]["Quantity"] == 1 and world.config["Origins"]["Quantity"] == 2
    w2 = world
    w2.config, w2.etag = config(), "E1"
    w2.state.unlink()
    go(w2, capsys, "--add")
    w2.config["Origins"]["Items"][2]["ConnectionTimeout"] = 10
    code, out = go(w2, capsys, "--remove")
    assert code == 1 and "are not the ones this command recorded" in out and len(w2.config["Origins"]["Items"]) == 3
    w2.config["Origins"]["Items"][2]["ConnectionTimeout"] = 2
    w2.config["CacheBehaviors"]["Items"].append(behaviour("testrobin-origin-check", "x", PathPattern="/other*"))
    w2.config["CacheBehaviors"]["Quantity"] = 3
    code, out = go(w2, capsys, "--remove")
    assert code == 1 and "another user of its origin: /other*" in out and len(w2.config["Origins"]["Items"]) == 3


def test_done_waits_for_deployed_and_says_so_when_it_does_not_come(world, capsys):
    world.deploy_after = 3
    code, out = go(world, capsys, "--add")
    assert code == 0 and world.clock >= 15
    world.deploy_after = 10 ** 6
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "not Deployed, after 900 s" in out and world.config["Origins"]["Quantity"] == 2


@pytest.mark.parametrize("answer", [said("Throttling", "UpdateDistribution"), said("PreconditionFailed", "GetDistribution"), (0, json.dumps("E1"), ""), (0, "{}", "")])
def test_what_is_not_cloudfronts_own_refusal_is_not_known(world, capsys, answer):
    world.fail["cloudfront update-distribution"] = [answer]
    code, out = go(world, capsys, "--add")
    assert code == 1 and "gave no answer that settles the change" in out and "UNRESOLVED" in out


def test_two_commands_at_once_and_other_arguments(world, capsys):
    import fcntl
    edge.EDGE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(edge.EDGE_LOCK, "a") as held:                       # the machine's one edge lock (REQ-594 part 5)
        fcntl.flock(held, fcntl.LOCK_EX)
        code, out = go(world, capsys, "--add")
    assert code == 1 and "another edge operation runs on this machine" in out and world.updates() == [] and world.held.calls == []
    for argv in ([], ["--check"], ["--add", "--remove"]):
        assert edge.main(argv) == 1 and "usage: edge_check.py" in capsys.readouterr().err
    assert "edge-check:\n\tpython3 -I deploy/aws/edge_check.py $(ARGS)\n" in (ROOT / "Makefile").read_text()


def test_the_operation_is_in_the_record_before_its_one_request(world, capsys):
    real, seen = world.aws, []

    def at_the_request(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            seen.append(json.loads(world.state.read_text())["open"])
        return real(*args)
    edge.origin_.once = at_the_request
    go(world, capsys, "--add")
    (attempt,) = seen[0]["attempts"]
    assert len(seen) == 1 and seen[0]["etag"] == "E1" and attempt["action"] == "add" and attempt["outcome"] == "sending" and len(attempt["fingerprint"]) == 64


@pytest.mark.parametrize("action, other", [("--add", "--remove"), ("--remove", "--add")])
@pytest.mark.parametrize("retry", [said("AccessDenied", "UpdateDistribution"), said("Throttling", "UpdateDistribution")])
def test_a_refused_repeat_does_not_retire_an_earlier_request_that_can_still_apply(world, capsys, action, other, retry):
    """A is unanswered and still on its way; B, against the same ETag, is
    refused. The group stays open, the opposite command only waits, and A arriving later is seen as what it is."""
    if action == "--remove":
        go(world, capsys, "--add")
    etag = world.etag
    world.update = "late"
    assert go(world, capsys, action)[0] == 1
    world.update = "ok"
    world.fail["cloudfront update-distribution"] = [retry]
    code, out = go(world, capsys, action)
    record = json.loads(world.state.read_text())
    assert code == 1 and "UNRESOLVED" in out and record["open"]["etag"] == etag and len(record["open"]["attempts"]) == 2
    code, out = go(world, capsys, other)               # the state already is what the opposite command wants: it must not say done
    assert code == 1 and "UNRESOLVED" in out and "would replace it" in out
    assert world.land() is True                        # A arrives and applies
    code, out = go(world, capsys, other)               # now the version moved: the group closes, and the opposite command acts
    assert code == 0 and ("what is read now: added" in out if action == "--add" else "what is read now: none" in out)
    assert (world.config["Origins"]["Quantity"] == 2) == (other == "--remove")


def test_a_group_whose_every_attempt_cloudfront_refused_is_closed_without_a_new_version(world, capsys):
    world.fail["cloudfront update-distribution"] = [said("AccessDenied", "UpdateDistribution")]
    code, out = go(world, capsys, "--add")
    record = json.loads(world.state.read_text())
    assert code == 1 and "CloudFront refused the change: AccessDenied" in out and record["open"] is None
    assert record["done"][-1]["result"] == "every attempt was refused by CloudFront; the version did not move" and world.etag == "E1"


@pytest.mark.parametrize("action", ["--add", "--remove"])
def test_nothing_to_do_is_said_only_for_the_reading_that_is_deployed(world, capsys, action):
    """The first reading holds the wanted state; while this command waits for Deployed another writer changes it."""
    if action == "--add":
        go(world, capsys, "--add")
    world.status, world.deploy_after = "InProgress", 2
    real = world.aws
    base, added = config(), copy.deepcopy(world.config)

    def another_writer(*args):
        if list(args[:2]) == ["cloudfront", "get-distribution"] and world.deploy_after == 1:
            if action == "--add":
                world.config = base
            else:
                o, b = edge.entries(base)
                world.config = edge.with_entries(base, dict(o, ConnectionTimeout=9), b)
            world.etag = "E5"
        return real(*args)
    edge.aws_.aws = another_writer
    code, out = go(world, capsys, action)
    assert code == 1 and "nothing to" not in out and ("changed while this command waited" in out or "NOT DONE" in out)


def test_cloudfronts_own_order_of_the_method_lists_does_not_make_the_pair_foreign(world, capsys):
    """The two method lists come back in CloudFront's order."""
    go(world, capsys, "--add")
    ours = world.config["CacheBehaviors"]["Items"][1]
    ours["AllowedMethods"]["Items"].reverse()
    ours["AllowedMethods"]["CachedMethods"]["Items"].reverse()
    assert "as recorded" in go(world, capsys, "--status")[1]
    ours["AllowedMethods"]["Items"].append("POST")     # another member is another pair
    assert "are not the ones this command recorded" in go(world, capsys, "--status")[1]
    ours["AllowedMethods"]["Items"].remove("POST")
    world.config["CacheBehaviors"]["Items"].reverse()  # the behaviours' own order is CloudFront's precedence: it still is our pair
    code, out = go(world, capsys, "--remove")
    assert code == 0 and world.config["CacheBehaviors"]["Quantity"] == 1


def test_edge_route_is_held_for_the_whole_command_and_released_only_when_it_is_done(world, capsys):
    assert go(world, capsys, "--add")[0] == 0 and [c[0] for c in world.held.calls] == ["hold", "update", "release"]
    world.held.calls.clear()
    assert go(world, capsys, "--add")[0] == 0 and [c[0] for c in world.held.calls] == ["hold", "release"]      # nothing to add
    world.held.calls.clear()
    world.update = "lost"                                          # its outcome not known: NOT DONE, and the hold stays
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "UNRESOLVED" in out and [c[0] for c in world.held.calls] == ["hold", "update"]


def test_nothing_is_read_or_sent_while_edge_route_cannot_be_held(world, capsys, monkeypatch):
    def refused():
        raise edge.Refused("edge#route could not be held for edge-check (see above); nothing was changed")
    monkeypatch.setattr(world.held, "hold", refused)
    code, out = go(world, capsys, "--add")
    assert code == 1 and "could not be held" in out and world.updates() == [] and not world.state.exists()


def test_the_held_forms_run_as_the_edge_tool_with_this_commands_edge_lock_as_their_fd_9(tmp_path, monkeypatch):
    import os
    tool = tmp_path / "tool"
    tool.mkdir()
    (tool / "edge_commands.py").write_text("import fcntl, os, sys\nlock, here = os.stat(sys.argv[2]), os.fstat(9)\n"
                                           "fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                                           "print((here.st_dev, here.st_ino) == (lock.st_dev, lock.st_ino), sys.argv[1])\n")
    monkeypatch.setattr(edge, "HERE", tool)
    monkeypatch.setattr(edge, "EDGE_LOCK", tmp_path / "edge_routes" / ".executor.lock")
    edge.edge_lock()
    try:
        assert edge.Held().run("--hold", str(edge.EDGE_LOCK)) == (0, ["True", "--hold"])
    finally:
        os.close(edge.LOCK["fd"])
        edge.LOCK["fd"] = None


@pytest.mark.parametrize("said, rc, want", [(["accepted"], 0, "accepted"), (["refused"], 2, "refused"), (["replayed"], 2, "unknown"),
                                            (["pending"], 2, "unknown"), ([], 1, "unknown")])
def test_what_the_edge_tool_said_of_an_update_is_this_attempts_outcome_only_when_it_is_its_own(monkeypatch, said, rc, want):
    monkeypatch.setattr(edge.Held, "run", lambda self, *args: (rc, list(said)))
    assert edge.Held().update("h" * 32, "EXAMPLEDIST001", "E1", {"a": 1})[0] == want


@pytest.mark.parametrize("answer", [(1, ["h" * 32]), (0, []), (0, ["a", "b"])])
def test_a_hold_that_does_not_name_exactly_one_record_refuses(monkeypatch, answer):
    monkeypatch.setattr(edge.Held, "run", lambda self, *args: answer)
    with pytest.raises(edge.Refused, match="could not be held"):
        edge.Held().hold()
