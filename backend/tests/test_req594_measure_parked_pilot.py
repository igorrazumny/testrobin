"""REQ-594 clause 6 (the parked measurement plan, revision 4, section 12): the pilot's
bucket and distribution, make measure-parked ARGS=--pilot, and their removal before the run's DNS.

deploy/aws/measure_parked.py is loaded as it is and loads measure_parked_pilot.py itself. The aws command is the DNS
suite's account with S3 buckets and CloudFront distributions added, answering as the services do (shapes read live,
read-only, on 2026-11-30: head-bucket's 404; list-distributions without a caller reference in its items;
get-distribution-config with its ETag; NoSuchDistribution). The website endpoint's answer and its address are functions.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ME, OTHER = "123456789012", "111122223333"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dns_suite = load("dns_suite", ROOT / "backend" / "tests" / "test_req594_measure_parked_dns.py")
mp = load("measure_parked", ROOT / "deploy" / "aws" / "measure_parked.py")
pilot = mp.pilot_part()
said, PARENT_ID = dns_suite.said, dns_suite.PARENT_ID


class Cloud(dns_suite.Account):
    def __init__(self):
        super().__init__()
        self.buckets, self.dists, self.next_dist = {}, {}, 1
        self.create_bucket = self.create_dist = self.delete_bucket = "ok"     # ok | lost-made | lost | denied
        self.deploying = 0          # how many more reads a changed distribution says InProgress

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd = " ".join(args[:2])
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if not cmd.startswith(("s3api", "cloudfront", "sts")):
            return super().aws(*args)
        self.calls.append(list(args))
        self.before(cmd, args)
        if cmd in self.fail:
            return self.fail[cmd]
        if cmd == "sts get-caller-identity":
            return 0, json.dumps({"Account": ME}), ""
        if cmd.startswith("s3api"):
            name, b = after("--bucket"), self.buckets.get(after("--bucket"))
            op = "".join(w.capitalize() for w in args[1].split("-"))
            if cmd == "s3api create-bucket":
                assert after("--region") == "us-east-2" and after("--create-bucket-configuration") == "LocationConstraint=us-east-2"
                assert after("--object-ownership") == "BucketOwnerEnforced"
                if self.create_bucket == "denied":
                    return said("AccessDenied", op)
                if self.create_bucket == "lost":
                    return 1, "", "TimeoutExpired"
                if b:
                    return said("BucketAlreadyOwnedByYou", op)
                self.buckets[name] = {"owner": ME, "block": None}
                return (1, "", "TimeoutExpired") if self.create_bucket == "lost-made" else (0, json.dumps({"Location": f"http://{name}.s3.amazonaws.com/"}), "")
            assert after("--expected-bucket-owner") == ME
            if b is None:
                return said("404" if cmd == "s3api head-bucket" else "NoSuchBucket", op, "Not Found")
            if b["owner"] != ME:
                return said("403" if cmd == "s3api head-bucket" else "AccessDenied", op, "Forbidden")
            if cmd == "s3api head-bucket":
                return 0, json.dumps({"BucketRegion": "us-east-2"}), ""
            if cmd == "s3api put-public-access-block":
                b["block"] = {k: v == "true" for k, v in (p.split("=") for p in after("--public-access-block-configuration").split(","))}
                return 0, "", ""
            if cmd == "s3api get-public-access-block":
                return 0, json.dumps({"PublicAccessBlockConfiguration": b["block"]}), ""
            if cmd == "s3api get-bucket-location":
                return 0, json.dumps({"LocationConstraint": "us-east-2"}), ""
            if cmd == "s3api delete-bucket":
                if self.delete_bucket == "denied":
                    return said("AccessDenied", op)
                del self.buckets[name]
                return (1, "", "TimeoutExpired") if self.delete_bucket == "lost-made" else (0, "", "")
        if cmd == "cloudfront list-distributions":
            items = [{"Id": i, "Comment": d["config"]["Comment"], "DomainName": d["domain"], "Status": "Deployed", "Enabled": d["config"]["Enabled"]}
                     for i, d in self.dists.items()]
            return 0, json.dumps({"DistributionList": {"Items": items} if items else {}}), ""
        if cmd == "cloudfront create-distribution":
            config = json.loads(after("--distribution-config"))
            if self.create_dist == "lost":
                return 1, "", "TimeoutExpired"
            if any(d["config"]["CallerReference"] == config["CallerReference"] for d in self.dists.values()):
                return said("DistributionAlreadyExists", "CreateDistribution")
            dist = f"E{self.next_dist:013d}"
            self.next_dist += 1
            methods = config["DefaultCacheBehavior"]["AllowedMethods"]      # as CloudFront does (seen live, 2026-12-01): HEAD before GET,
            methods["Items"] = sorted(methods["Items"], reverse=True)       # whatever order was sent
            methods["CachedMethods"]["Items"] = sorted(methods["CachedMethods"]["Items"], reverse=True)
            self.dists[dist] = {"config": config, "etag": "E1", "domain": f"d{dist.lower()}.cloudfront.net", "left": self.deploying}
            return (1, "", "TimeoutExpired") if self.create_dist == "lost-made" else (0, json.dumps({"Distribution": {"Id": dist}, "ETag": "E1"}), "")
        d = self.dists.get(after("--id"))
        op = "".join(w.capitalize() for w in args[1].split("-"))
        if d is None:
            return said("NoSuchDistribution", op)
        if cmd == "cloudfront get-distribution-config":
            return 0, json.dumps({"ETag": d["etag"], "DistributionConfig": d["config"]}), ""
        if cmd == "cloudfront get-distribution":
            d["left"] -= 1
            return 0, json.dumps({"ETag": d["etag"], "Distribution": {"Id": after("--id"), "Status": "InProgress" if d["left"] >= 0 else "Deployed",
                                                                      "DistributionConfig": d["config"]}}), ""
        if after("--if-match") != d["etag"]:
            return said("PreconditionFailed", op)
        if cmd == "cloudfront update-distribution":
            d["config"], d["etag"], d["left"] = json.loads(after("--distribution-config")), d["etag"] + "x", self.deploying
            return 0, json.dumps({"ETag": d["etag"]}), ""
        if cmd == "cloudfront delete-distribution":
            if getattr(self, "delete_dist", "ok") == "denied":
                return said("AccessDenied", op)
            if d["config"]["Enabled"] or d["left"] >= 0:
                return said("DistributionNotDisabled", op)
            del self.dists[after("--id")]
            return 0, "", ""
        raise AssertionError(f"a call the stand-in does not know: {cmd}")

    def fetch(self, address, host, path):
        """S3's website endpoint: it answers by the Host it is given."""
        code = "NoSuchWebsiteConfiguration" if host in self.buckets else "NoSuchBucket"
        return 404, "AmazonS3", f"<html><ul>\n<li>Code: {code}</li>\n<li>BucketName: {host}</li>\n<li>RequestId: X</li></ul></html>"


@pytest.fixture
def world(monkeypatch, tmp_path):
    cloud, clock = Cloud(), dns_suite.Clock()
    monkeypatch.setattr(mp.aws_, "aws", cloud.aws)
    monkeypatch.setattr(mp, "aws_once", cloud.aws)
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "run.json"))
    cloud.path, cloud.wall, cloud.addresses = tmp_path / "run.json", 1_800_000_000.0, ["3.5.133.114", "3.5.128.222"]
    cloud.state = lambda: json.loads(cloud.path.read_text())
    cloud.dns = lambda: mp.dns(clock.pause, clock, lambda *a: cloud.ask(*a), lambda *a: cloud.look(*a), lambda: cloud.wall)
    cloud.pilot = lambda: pilot.pilot(clock.pause, clock, lambda: cloud.wall, lambda name: list(cloud.addresses), lambda *a: cloud.fetch(*a))
    cloud.remove = lambda: mp.remove(clock.pause, clock, lambda *a: cloud.ask(*a), lambda: cloud.wall)
    cloud.name = lambda: cloud.state()["routing"]["name"].rstrip(".")
    return cloud


def test_the_pilot_needs_the_runs_dns_first(world):
    with pytest.raises(mp.Refused, match="the run's DNS is not there yet: make measure-parked ARGS=--dns first"):
        world.pilot()
    assert world.calls == []


def test_the_pilot_makes_the_bucket_and_the_distribution_each_after_its_receipt(world, capsys):
    world.dns()
    seen = {}

    def before(cmd, args):
        if cmd in ("s3api create-bucket", "cloudfront create-distribution"):
            seen[cmd] = world.state()
    world.before = before
    world.pilot()
    state, name = world.state(), world.name()
    assert name == f"origin.m{state['run']}.testrobin.ai" and list(world.buckets) == [name]
    assert seen["s3api create-bucket"]["bucket"] == {"name": name, "region": "us-east-2", "owner": ME, "delete": None,
                                                    "creates": [{"sent_at": world.wall, "change": None, "synced": False, "seen": False}]}
    assert state["bucket"]["creates"][0]["seen"] is True and world.buckets[name]["block"] == pilot.PUBLIC_BLOCK
    assert state["endpoint"] == {"name": "s3-website.us-east-2.amazonaws.com", "address": "3.5.128.222"}
    assert state["bucket"]["answer"] == {"status": 404, "code": "NoSuchWebsiteConfiguration", "server": "AmazonS3", "bucket": name}
    frozen = seen["cloudfront create-distribution"]["distribution"]
    assert frozen["create"] == {"sent_at": world.wall, "change": None, "synced": False} and "id" not in frozen
    (dist,) = world.dists
    config = world.dists[dist]["config"]
    (call,) = world.by("cloudfront create-distribution")
    sent = json.loads(call[call.index("--distribution-config") + 1])
    assert sent == frozen["config"] == state["distribution"]["config"], "what was sent is what was written down first"
    assert pilot.drift(config, state["distribution"]["config"], True) == [], "and what CloudFront holds is that, with the methods in its own order"
    assert config["CallerReference"] == f"testrobin-measure-parked-{state['run']}" and config["Aliases"] == {"Quantity": 0}
    (origin_,) = config["Origins"]["Items"]
    assert origin_["DomainName"] == name and origin_["CustomOriginConfig"]["OriginProtocolPolicy"] == "http-only"
    assert origin_["CustomOriginConfig"]["HTTPPort"] == 80 and (origin_["ConnectionAttempts"], origin_["ConnectionTimeout"]) == (1, 2)
    assert config["DefaultCacheBehavior"]["CachePolicyId"] == pilot.CACHING_DISABLED and config["Logging"]["Enabled"] is False
    assert [(e["ErrorCode"], e["ErrorCachingMinTTL"], e["ResponsePagePath"]) for e in config["CustomErrorResponses"]["Items"]] == [
        (404, 10, ""), (502, 10, ""), (503, 10, ""), (504, 10, "")]
    assert state["distribution"]["id"] == dist and "DONE: the pilot's bucket and distribution are there" in capsys.readouterr().out
    calls = len(world.calls)
    world.addresses = ["198.51.100.1"]                              # the endpoint resolves elsewhere later: the run keeps its address
    world.pilot()
    assert world.state()["endpoint"]["address"] == "3.5.128.222"
    assert not any(c[1] in ("create-bucket", "create-distribution", "update-distribution") for c in world.calls[calls:])


def test_a_bucket_create_with_an_unknown_outcome_is_not_sent_again_and_needs_an_attestation(world):
    world.dns()
    world.create_bucket = "lost-made"
    world.pilot()
    assert world.state()["bucket"]["creates"][0]["seen"] is True and len(world.by("s3api create-bucket")) == 1
    again = Cloud()
    world.zones, world.buckets, world.dists, world.calls = again.zones, {}, {}, []
    world.path.unlink()
    world.dns()
    world.create_bucket = "lost"
    with pytest.raises(mp.Refused, match="after the create the bucket .* is not there; whether the request still takes effect is not known"):
        world.pilot()
    world.create_bucket, world.wall = "ok", world.wall + 30 * 24 * 3600
    with pytest.raises(mp.Refused, match="UNRESOLVED: a create of the bucket .* was sent 2592000 s ago and the bucket is not there"):
        world.pilot()
    assert len(world.by("s3api create-bucket")) == 1 and world.dists == {}
    with pytest.raises(mp.Refused, match="a bucket's create has no change id"):
        mp.resolve_create("bucket", "/change/C1", who="igor")
    mp.resolve_create("bucket", reason="the client's debug log shows the request was never written", evidence="scratch/debug.log", who="igor",
                      wall=lambda: world.wall)
    attested = world.state()["bucket"]["creates"][0]["attested"]
    assert attested["bucket"] == world.name() and attested["region"] == "us-east-2" and attested["by"] == "igor"
    world.pilot()
    assert len(world.by("s3api create-bucket")) == 2 and len(world.state()["bucket"]["creates"]) == 2


def test_a_bucket_this_run_sent_no_create_for_is_neither_adopted_nor_deleted(world):
    world.dns()
    world.buckets[world.name()] = {"owner": ME, "block": None}
    with pytest.raises(mp.Refused, match="is this account's and this run's state holds no create for it; it is not adopted"):
        world.pilot()
    assert world.by("s3api create-bucket") == [] and world.dists == {}
    with pytest.raises(mp.Refused, match="this run sent no create for it, so it was left(.|\n)*The run's DNS was not touched"):
        world.remove()
    assert world.name() in world.buckets and world.by("s3api delete-bucket") == [] and world.child() is not None


def test_a_bucket_of_another_account_or_an_unreadable_one_is_neither_ours_nor_absent(world):
    world.dns()
    world.buckets[world.name()] = {"owner": OTHER, "block": None}
    with pytest.raises(mp.Refused, match="could not be read as this account's or as absent \\(403\\); what the state holds about it stands"):
        world.pilot()
    del world.buckets[world.name()]
    world.fail["s3api head-bucket"] = (1, "", "TimeoutExpired")
    with pytest.raises(mp.Refused, match="could not be read as this account's or as absent"):
        world.pilot()
    assert world.by("s3api create-bucket") == []


def test_an_endpoint_that_does_not_give_the_expected_answer_stops_before_the_distribution(world):
    world.dns()
    world.fetch = lambda address, host, path: (404, "AmazonS3", "<li>Code: NoSuchBucket</li><li>BucketName: %s</li>" % host)
    with pytest.raises(mp.Refused, match="the endpoint does not give the answer the plan expects for this bucket"):
        world.pilot()
    world.fetch = lambda address, host, path: (None, None, "TimeoutError")
    with pytest.raises(mp.Refused, match="does not give the answer"):
        world.pilot()
    world.fetch = lambda address, host, path: (200, "nginx", "hello")
    with pytest.raises(mp.Refused, match="does not give the answer"):
        world.pilot()
    assert world.dists == {} and "answer" not in world.state()["bucket"]
    world.addresses = []
    del world.fetch
    state = world.state()
    del state["endpoint"]
    world.path.write_text(json.dumps(state))
    with pytest.raises(mp.Refused, match="did not resolve to an address"):
        world.pilot()


def test_the_distribution_is_recovered_by_its_reference_and_never_made_twice(world):
    world.dns()
    world.create_dist = "lost-made"
    world.pilot()
    assert len(world.dists) == 1 and world.state()["distribution"]["id"] in world.dists
    again = Cloud()
    world.zones, world.buckets, world.dists, world.calls = again.zones, {}, {}, []
    world.path.unlink()
    world.dns()
    world.create_dist = "lost"
    with pytest.raises(mp.Refused, match="the distribution is not there after the create"):
        world.pilot()
    first = world.state()["distribution"]["create"]
    world.create_dist, world.wall = "ok", world.wall + 60
    world.pilot()                                                    # the same reference again
    sent = [json.loads(c[c.index("--distribution-config") + 1])["CallerReference"] for c in world.by("cloudfront create-distribution")]
    assert len(sent) == 2 and len(set(sent)) == 1 and len(world.dists) == 1
    create = world.state()["distribution"]["create"]
    assert create["sent_at"] == first["sent_at"] and create["sent_again_at"] == [first["sent_at"] + 60]


def test_a_distribution_with_the_runs_comment_and_another_reference_stops_the_run(world):
    world.dns()
    config = pilot.distribution_config(world.state())
    world.dists["E0000000000099"] = {"config": {**config, "CallerReference": "somebody-else"}, "etag": "E1", "domain": "dx.cloudfront.net", "left": -1}
    with pytest.raises(mp.Refused, match="carries this run's comment and not its reference and origin; nothing was changed"):
        world.pilot()
    assert world.by("cloudfront create-distribution") == []


def test_a_distribution_that_is_not_deployed_yet_is_not_confirmed(world, capsys):
    world.dns()
    capsys.readouterr()
    world.deploying = 10 ** 6
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the distribution E0000000000001 does not read Deployed yet"):
        world.pilot()
    assert "DONE" not in capsys.readouterr().out
    world.dists["E0000000000001"]["left"] = -1
    world.pilot()
    assert len(world.by("cloudfront create-distribution")) == 1


def test_removal_takes_the_distribution_then_the_bucket_then_the_dns(world, capsys):
    world.dns()
    world.pilot()
    name, dist = world.name(), world.state()["distribution"]["id"]
    world.deploying = 2
    world.remove()
    assert world.dists == {} and world.buckets == {} and world.child() is None and world.state()["removed"]
    order = [" ".join(c[:2]) for c in world.calls if c[1] in ("update-distribution", "delete-distribution", "delete-bucket", "delete-hosted-zone")]
    assert order == ["cloudfront update-distribution", "cloudfront delete-distribution", "s3api delete-bucket", "route53 delete-hosted-zone"]
    update, delete = world.by("cloudfront update-distribution")[0], world.by("cloudfront delete-distribution")[0]
    assert json.loads(update[update.index("--distribution-config") + 1])["Enabled"] is False and update[update.index("--if-match") + 1] == "E1"
    assert delete[delete.index("--if-match") + 1] == "E1x", "the delete carries the ETag of the disabled configuration"
    deletes = [i for i, c in enumerate(world.calls) if c[:2] == ["route53", "change-resource-record-sets"] and '"DELETE"' in c[c.index("--change-batch") + 1]]
    assert deletes and min(deletes) > world.calls.index(world.by("s3api delete-bucket")[0]), "no DNS of the run goes before the bucket"
    out = capsys.readouterr().out
    assert f"the distribution {dist} answers NoSuchDistribution" in out and f"deleting the bucket {name}" in out
    state = world.state()
    assert state["bucket"]["delete"]["acknowledged"] is True and state["distribution"]["delete"] and state["distribution"]["disable"]


def test_the_dns_stays_while_the_distribution_is_not_confirmed_disabled_and_gone(world):
    world.dns()
    world.pilot()
    world.deploying = 10 ** 6
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the distribution E0000000000001 does not read disabled and Deployed yet(.|\n)*"
                                         "The run's DNS was not touched"):
        world.remove()
    assert world.child() is not None and world.by("s3api delete-bucket") == [] and world.by("cloudfront delete-distribution") == []
    assert not any('"DELETE"' in c[c.index("--change-batch") + 1] for c in world.changes()) and "removed" not in world.state()
    with pytest.raises(mp.Refused, match="NOT CONFIRMED"):
        world.remove()
    assert len(world.by("cloudfront update-distribution")) == 1, "it is already disabled: no second update"
    with pytest.raises(mp.Refused, match="is removed or being removed"):
        world.pilot()
    world.dists["E0000000000001"]["left"] = -1
    world.remove()
    assert world.dists == {} and world.buckets == {} and world.state()["removed"]


def test_a_distribution_that_could_not_be_deleted_keeps_the_bucket_and_the_dns(world):
    world.dns()
    world.pilot()
    world.delete_dist = "denied"
    with pytest.raises(mp.Refused, match="the distribution E0000000000001 is still there; again: make measure-parked ARGS=--remove(.|\n)*"
                                         "The run's DNS was not touched"):
        world.remove()
    assert list(world.dists) == ["E0000000000001"] and world.by("s3api delete-bucket") == [] and world.child() is not None
    assert "removed" not in world.state()
    world.delete_dist = "ok"
    world.remove()
    assert world.dists == {} and world.buckets == {} and world.state()["removed"]


def test_a_bucket_that_could_not_be_deleted_keeps_the_dns(world):
    world.dns()
    world.pilot()
    world.delete_bucket = "denied"
    with pytest.raises(mp.Refused, match="the bucket .*'s delete is not acknowledged \\(AccessDenied\\)(.|\n)*The run's DNS was not touched"):
        world.remove()
    assert world.dists == {} and world.child() is not None and "removed" not in world.state()
    world.delete_bucket = "ok"
    world.remove()
    assert world.buckets == {} and world.state()["removed"]


def test_removal_settles_an_unknown_distribution_create_by_its_reference(world):
    world.dns()
    world.create_dist = "lost"
    with pytest.raises(mp.Refused):
        world.pilot()
    with pytest.raises(mp.Refused, match="UNRESOLVED: the distribution's create was sent and no distribution is there, also after sending the "
                                         "same reference again"):
        world.remove()
    world.create_dist = "ok"
    world.remove()
    sent = {json.loads(c[c.index("--distribution-config") + 1])["CallerReference"] for c in world.by("cloudfront create-distribution")}
    assert len(sent) == 1 and world.dists == {} and world.buckets == {} and world.state()["removed"]


def test_status_names_the_pilots_things_and_only_reads(world, capsys):
    world.dns()
    world.pilot()
    calls = len(world.calls)
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))
    out = capsys.readouterr().out
    assert f"the bucket {world.name()}: ours (1 create(s) sent)" in out and "the origin's recorded answer: 404 NoSuchWebsiteConfiguration at 3.5.128.222" in out
    assert "the distribution: E0000000000001 at de0000000000001.cloudfront.net: there, Enabled True" in out
    assert {c[1] for c in world.calls[calls:]} <= {"list-hosted-zones", "list-hosted-zones-by-name", "list-resource-record-sets", "get-hosted-zone",
                                                   "head-bucket", "get-distribution-config"}


def test_the_pilot_file_sends_each_kind_of_change_from_one_place():
    source = (ROOT / "deploy" / "aws" / "measure_parked_pilot.py").read_text()
    assert source.count('mp.aws_once("s3api", "create-bucket"') == 1 and 'aws_.aws("s3api", "create-bucket"' not in source
    for call in ('"cloudfront", "create-distribution"', '"cloudfront", "update-distribution"', '"cloudfront", "delete-distribution"',
                 '"s3api", "delete-bucket"'):
        assert source.count(call) == 1, call
    assert "put-bucket-policy" not in source and "put-object" not in source and "website" not in source.replace("s3-website", "").replace(
        "website endpoint", "").replace("no website", "").replace("NoSuchWebsiteConfiguration", "")


# --- more cases ----------------------------------------------------------------------------------

DRIFTS = {
    "another error-caching time": lambda c: c["CustomErrorResponses"]["Items"][1].update(ErrorCachingMinTTL=600),
    "https to the origin": lambda c: c["Origins"]["Items"][0]["CustomOriginConfig"].update(OriginProtocolPolicy="https-only"),
    "good answers cached": lambda c: c["DefaultCacheBehavior"].update(CachePolicyId="658327ea-f89d-4fab-a63d-7e88639e58f6"),
    "an alternate name": lambda c: c.update(Aliases={"Quantity": 1, "Items": ["app.testrobin.ai"]}),
    "one error code fewer": lambda c: c["CustomErrorResponses"].update(Quantity=3, Items=c["CustomErrorResponses"]["Items"][:3]),
    "logging on": lambda c: c["Logging"].update(Enabled=True, Bucket="x.s3.amazonaws.com"),
}


@pytest.mark.parametrize("what", sorted(DRIFTS))
def test_the_actual_configuration_is_compared_with_the_frozen_intent_at_every_boundary(world, what):
    """A repeated --pilot said DONE over a distribution whose configuration was no longer the one written down."""
    world.dns()
    world.pilot()
    dist = world.state()["distribution"]["id"]
    DRIFTS[what](world.dists[dist]["config"])
    with pytest.raises(mp.Refused, match=f"the distribution {dist} is not configured as this run wrote down \\(differs at: config\\."):
        world.pilot()
    with pytest.raises(mp.Refused, match="is not configured as this run wrote down"):
        world.remove()
    assert world.by("cloudfront update-distribution") == [] and world.by("cloudfront delete-distribution") == []
    assert world.buckets and world.child() is not None and "removed" not in world.state()


def test_only_named_harmless_additions_are_no_difference_and_enabled_changes_only_in_removal(world):
    world.dns()
    world.pilot()
    dist = world.state()["distribution"]["id"]
    config = world.dists[dist]["config"]
    config["Aliases"]["Items"] = []                                  # an empty list beside a Quantity of 0
    config["CacheBehaviors"]["Items"] = []
    config["ViewerCertificate"].update(CertificateSource="cloudfront", SSLSupportMethod="vip", MinimumProtocolVersion="TLSv1")
    world.pilot()                                                    # still the intent
    config["Enabled"] = False                                        # somebody disabled it: not what a pilot that is DONE has
    with pytest.raises(mp.Refused, match="does not read Deployed yet|is not configured as this run wrote down"):
        world.pilot()
    assert pilot.drift({"Enabled": 1, "Comment": "x"}, {"Enabled": True, "Comment": "x"}, True) == ["config.Enabled"], "1 is not True"
    world.remove()                                                   # removal accepts it disabled and goes on
    assert world.dists == {} and world.state()["removed"]


ACTIVE = {
    "an origin request policy attached": (lambda c: c["DefaultCacheBehavior"].update(OriginRequestPolicyId="216adef6-5c7f-47e4-b989-5492eafa07d3"),
                                          "config.DefaultCacheBehavior.OriginRequestPolicyId \\(not in the intent\\)"),
    "Origin Shield switched on": (lambda c: c["Origins"]["Items"][0].update(OriginShield={"Enabled": True, "OriginShieldRegion": "us-east-2"}),
                                  "config.Origins.Items\\[0\\].OriginShield"),
    "a second cache behaviour": (lambda c: c.update(CacheBehaviors={"Quantity": 1, "Items": [{"PathPattern": "/probe/*", "TargetOriginId": "measure",
                                                                                              "CachePolicyId": "658327ea-f89d-4fab-a63d-7e88639e58f6"}]}),
                                 "config.CacheBehaviors"),
    "a function on the default behaviour": (lambda c: c["DefaultCacheBehavior"].update(FunctionAssociations={"Quantity": 1, "Items": [{"EventType": "viewer-request"}]}),
                                            "config.DefaultCacheBehavior.FunctionAssociations"),
    "a response headers policy": (lambda c: c["DefaultCacheBehavior"].update(ResponseHeadersPolicyId="67f7725c-6f97-4210-82d7-5512b31e9d03"),
                                  "ResponseHeadersPolicyId \\(not in the intent\\)"),
    "a key nobody has heard of yet": (lambda c: c.update(SomeFutureFeature={"Enabled": False}), "config.SomeFutureFeature \\(not in the intent\\)"),
    "a custom certificate": (lambda c: c["ViewerCertificate"].update(ACMCertificateArn="arn:aws:acm:us-east-1:1:certificate/x"), "ACMCertificateArn"),
    "a harmless key at another value": (lambda c: c["ViewerCertificate"].update(CertificateSource="acm"), "config.ViewerCertificate.CertificateSource"),
    "a firewall attached": (lambda c: c.update(WebACLId="arn:aws:wafv2:us-east-1:1:global/webacl/x/y"), "config.WebACLId"),
    "a non-empty list beside a Quantity of 0": (lambda c: c["Aliases"].update(Items=["app.testrobin.ai"]), "config.Aliases.Items \\(not in the intent\\)"),
}


@pytest.mark.parametrize("what", sorted(ACTIVE))
def test_a_feature_the_intent_does_not_have_is_a_difference_at_any_value(world, what):
    """Additions were ignored at any value."""
    change, where = ACTIVE[what]
    world.dns()
    world.pilot()
    dist = world.state()["distribution"]["id"]
    change(world.dists[dist]["config"])
    with pytest.raises(mp.Refused, match=f"is not configured as this run wrote down \\(differs at: .*{where}"):
        world.pilot()
    with pytest.raises(mp.Refused, match="is not configured as this run wrote down"):
        world.remove()
    assert world.by("cloudfront update-distribution") == [] and world.by("cloudfront delete-distribution") == [] and dist in world.dists


def test_the_buckets_delete_needs_its_acknowledgement_on_every_later_command_too(world):
    """A second --remove took a 404 for gone although no delete had ever been acknowledged."""
    world.dns()
    world.pilot()
    world.delete_bucket = "lost-made"                                # the delete applied; its answer never came
    with pytest.raises(mp.Refused, match="'s delete is not acknowledged \\(TimeoutExpired\\)(.|\n)*The run's DNS was not touched"):
        world.remove()
    assert world.buckets == {} and world.child() is not None and "acknowledged" not in world.state()["bucket"]["delete"]
    world.delete_bucket = "ok"
    world.remove()                                                   # the delete again: S3's own NoSuchBucket acknowledges it
    assert len(world.by("s3api delete-bucket")) == 2 and world.state()["bucket"]["delete"]["acknowledged"] is True
    assert world.child() is None and world.state()["removed"]


def test_a_stale_not_found_after_a_refused_delete_does_not_release_the_dns(world):
    world.dns()
    world.pilot()
    world.delete_bucket = "denied"
    with pytest.raises(mp.Refused, match="is not acknowledged"):
        world.remove()
    world.fail["s3api head-bucket"] = said("404", "HeadBucket", "Not Found")      # a read that says gone while the bucket is there
    for _ in range(2):
        with pytest.raises(mp.Refused, match="'s delete is not acknowledged \\(AccessDenied\\)"):
            world.remove()
    assert world.buckets and world.child() is not None and "removed" not in world.state()
    del world.fail["s3api head-bucket"]
    world.delete_bucket = "ok"
    world.remove()
    assert world.buckets == {} and world.state()["removed"]


def test_a_create_s3_said_it_made_is_kept_and_cannot_be_attested_away(world):
    """The positive answer to the create was dropped when the read after it failed."""
    world.dns()
    real = world.aws
    heads = {"n": 0}

    def aws(*args):
        if args[:2] == ("s3api", "head-bucket"):
            heads["n"] += 1
            if heads["n"] == 2:                                      # the read right after the create
                return 1, "", "TimeoutExpired"
        return real(*args)
    mp.aws_.aws = aws
    with pytest.raises(mp.Refused, match="could not be read as this account's or as absent \\(TimeoutExpired\\); what the state holds about it stands"):
        world.pilot()
    mp.aws_.aws = real
    attempt = world.state()["bucket"]["creates"][0]
    assert attempt["accepted"] is True and attempt["seen"] is False
    with pytest.raises(mp.Refused, match="this change was accepted or has read as applied; an attestation that the request cannot take effect is not taken"):
        mp.resolve_create("bucket", reason="a reason", evidence="its evidence", who="igor")
    assert "attested" not in world.state()["bucket"]["creates"][0]
    world.pilot()
    assert world.state()["bucket"]["creates"][0]["seen"] is True and len(world.by("s3api create-bucket")) == 1


def test_a_difference_is_refused_whenever_it_is_read_not_only_at_the_first_look(world):
    world.dns()
    world.pilot()
    dist = world.state()["distribution"]["id"]
    config = world.dists[dist]["config"]
    # disabled by somebody and changed: named as a difference at once, not waited for as "not Deployed yet"
    config["Enabled"] = False
    DRIFTS["another error-caching time"](config)
    with pytest.raises(mp.Refused, match="is not configured as this run wrote down \\(differs at: .*config.Enabled"):
        world.pilot()
    config["Enabled"] = True
    config["CustomErrorResponses"]["Items"][1]["ErrorCachingMinTTL"] = 10
    # a change that appears while the command waits for Deployed
    world.dists[dist]["left"] = 2
    world.before = lambda cmd, args: DRIFTS["https to the origin"](config) if cmd == "cloudfront get-distribution" else None
    with pytest.raises(mp.Refused, match="differs at: config.Origins"):
        world.pilot()
    config["Origins"]["Items"][0]["CustomOriginConfig"]["OriginProtocolPolicy"] = "http-only"
    # a change that appears between the disabled distribution's last check and its delete
    reads = {"n": 0}

    def before(cmd, args):
        if cmd == "cloudfront get-distribution-config":
            reads["n"] += 1
            if reads["n"] == 3:                                      # the read whose ETag the delete would carry
                DRIFTS["logging on"](world.dists[dist]["config"])
    world.before = before
    with pytest.raises(mp.Refused, match="differs at: config.Logging"):
        world.remove()
    assert world.by("cloudfront delete-distribution") == [] and dist in world.dists and world.child() is not None


def test_the_intent_names_every_optional_feature_cloudfront_returns_in_its_inactive_form(world):
    """Read from a real distribution's configuration on 2026-11-30: a new distribution comes back with these keys, so
    the intent must hold them, or the complete comparison would call CloudFront's own defaults differences."""
    world.dns()
    config = pilot.distribution_config(world.state())
    assert (config["CacheBehaviors"], config["OriginGroups"], config["ContinuousDeploymentPolicyId"], config["Staging"]) == (
        {"Quantity": 0}, {"Quantity": 0}, "", False)
    (origin_,) = config["Origins"]["Items"]
    assert origin_["OriginShield"] == {"Enabled": False} and origin_["OriginAccessControlId"] == ""
    behaviour = config["DefaultCacheBehavior"]
    assert behaviour["TrustedSigners"] == behaviour["TrustedKeyGroups"] == {"Enabled": False, "Quantity": 0}
    assert behaviour["LambdaFunctionAssociations"] == behaviour["FunctionAssociations"] == {"Quantity": 0}
    assert (behaviour["SmoothStreaming"], behaviour["FieldLevelEncryptionId"], behaviour["GrpcConfig"]) == (False, "", {"Enabled": False})
    assert "OriginRequestPolicyId" not in behaviour and "ResponseHeadersPolicyId" not in behaviour
    real_keys = {"Aliases", "CacheBehaviors", "CallerReference", "Comment", "ContinuousDeploymentPolicyId", "CustomErrorResponses",
                 "DefaultCacheBehavior", "DefaultRootObject", "Enabled", "HttpVersion", "IsIPV6Enabled", "Logging", "OriginGroups", "Origins",
                 "PriceClass", "Restrictions", "Staging", "ViewerCertificate", "WebACLId"}
    assert set(config) == real_keys, "every top-level key a real configuration has, and no other"
    assert pilot.drift({**config, "Enabled": "false"}, config, None) == ["config.Enabled"], "in a removal Enabled may be either, as a truth value"
    assert pilot.drift({**config, "Enabled": False}, config, None) == [] and pilot.drift({**config, "Enabled": False}, config, True) == ["config.Enabled"]


# --- the lock, and the address of the trials (plan section 13) -----------------------------------------------------------

def test_one_changing_command_at_a_time_and_status_reads_all_the_same(world, capsys):
    import fcntl
    world.dns()
    lock = world.path.with_name(world.path.name + ".lock")
    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)                             # another command is running
        calls = len(world.calls)
        for argv in (["--dns"], ["--pilot"], ["--remove"], ["--resolve", "bucket", "--attest", "r", "e"]):
            assert mp.main(argv) == 1 and "another measure-parked command is running" in capsys.readouterr().err
        assert world.calls[calls:] == [] and "removing" not in world.state()
        monkey = mp.status
        mp.status = lambda: monkey(lambda *a: world.ask(*a), lambda *a: world.look(*a))
        try:
            assert mp.main(["--status"]) == 0
        finally:
            mp.status = monkey
    assert mp.main(["--resolve", "bucket", "--attest", "r", "e"]) == 1 and "no create of the bucket record is unresolved" in capsys.readouterr().err


def ready(world):
    world.dns()
    world.pilot()
    return world.state()


def reload(world):
    return mp.load()


def test_the_address_is_sent_and_journalled_first_and_settled_later(world):
    ready(world)
    state, seen = reload(world), {}
    world.before = lambda cmd, args: seen.setdefault("at_send", world.state()) if cmd == "route53 change-resource-record-sets" else None
    world.insync = False
    op = pilot.send_address(state, "CREATE", "t-wake-1", lambda: world.wall)
    entry = seen["at_send"]["sets"]["address"]
    name, address = state["routing"]["name"], "3.5.128.222"
    assert entry["set"] == dns_suite.rr(name, "A", [address]) and entry["deletes"] == [] and len(entry["creates"]) == 1
    sent = entry["creates"][0]
    assert sent["trial"] == "t-wake-1" and sent["seen"] is False and sent["change"] is None and "create address" in sent["marker"]
    assert op["change"] in world.state()["pending"] and op["seen"] is False, "sent, accepted, not waited for"
    assert pilot.address_state(state) == "present"
    clock = dns_suite.Clock()
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is False, "it reads as applied and is still pending"
    world.insync = True
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is True
    saved = world.state()["sets"]["address"]["creates"][0]
    assert saved["seen"] is True and saved["synced"] is True and world.state()["pending"] == {}
    (change,) = [c for c in world.changes(state["zone"]["id"]) if '"A"' in c[c.index("--change-batch") + 1]]
    batch = json.loads(change[change.index("--change-batch") + 1])
    assert batch["Comment"] == saved["marker"] and batch["Changes"][0]["Action"] == "CREATE"


def test_every_create_and_delete_of_the_address_is_kept_for_good(world):
    ready(world)
    state, clock = reload(world), dns_suite.Clock()
    for n, action in enumerate(("CREATE", "DELETE", "CREATE", "DELETE")):
        op = pilot.send_address(state, action, f"t{n}", lambda: world.wall)
        assert pilot.settle_address(state, op, action, clock.pause, clock, lambda *a: world.ask(*a)) is True
    entry = world.state()["sets"]["address"]
    assert [a["trial"] for a in entry["creates"]] == ["t0", "t2"] and [a["trial"] for a in entry["deletes"]] == ["t1", "t3"]
    assert len({a["marker"] for a in entry["creates"] + entry["deletes"]}) == 4 and pilot.address_state(state) == "absent"


def test_no_change_of_the_address_from_the_wrong_state_or_over_an_unknown_one(world):
    ready(world)
    state, clock = reload(world), dns_suite.Clock()
    with pytest.raises(mp.Refused, match="the address is not present, so a DELETE of it is not sent"):
        pilot.send_address(state, "DELETE", "t", lambda: world.wall)
    world.change = "lost"                                            # the create's answer never comes and nothing is applied yet
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    world.change = "ok"
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is False
    for action in ("CREATE", "DELETE"):
        with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address .* does not read as applied; no other change of it is sent"):
            pilot.send_address(state, action, "t2", lambda: world.wall)
    assert len([c for c in world.changes(state["zone"]["id"]) if '"A"' in c[c.index("--change-batch") + 1]]) == 1
    mp.resolve_create("address", reason="the debug log shows nothing was written", evidence="scratch/debug.log", who="igor",
                      wall=lambda: world.wall)
    attested = world.state()["sets"]["address"]["creates"][0]["attested"]
    assert attested["action"] == "CREATE" and attested["set"]["Type"] == "A"
    state = reload(world)
    op = pilot.send_address(state, "CREATE", "t3", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is True
    with pytest.raises(mp.Refused, match="the address is not absent, so a CREATE of it is not sent"):
        pilot.send_address(state, "CREATE", "t4", lambda: world.wall)
    world.insync = False
    op = pilot.send_address(state, "DELETE", "t5", lambda: world.wall)
    with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address"):       # sent, and not yet read as applied
        pilot.send_address(state, "CREATE", "t6", lambda: world.wall)
    assert pilot.settle_address(state, op, "DELETE", clock.pause, clock, lambda *a: world.ask(*a)) is False     # it reads as applied; Route 53 has not said INSYNC
    with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address .* read as applied, and its propagation is not confirmed; no other change"):
        pilot.send_address(state, "CREATE", "t6", lambda: world.wall)
    world.insync = True
    assert pilot.settle_address(state, op, "DELETE", clock.pause, clock, lambda *a: world.ask(*a)) is True
    state["pending"]["/change/C0OTHER"] = "another change of this run"
    with pytest.raises(mp.Refused, match="a change of this run is still pending \\(/change/C0OTHER\\); no change of the address is sent"):
        pilot.send_address(state, "CREATE", "t6", lambda: world.wall)


@pytest.mark.parametrize("extra", [dns_suite.rr("x", "AAAA", ["2001:db8::7"]), dns_suite.rr("x", "A", ["203.0.113.7"]),
                                   {"Name": "x", "Type": "A", "AliasTarget": {"DNSName": "d1.cloudfront.net."}}])
def test_anything_else_at_the_measurement_name_is_neither_absent_nor_present(world, extra):
    ready(world)
    state = reload(world)
    world.zones[state["zone"]["id"]]["sets"].append({**extra, "Name": state["routing"]["name"]})
    with pytest.raises(mp.Refused, match="does not hold exactly its routing record, with or without the recorded address"):
        pilot.address_state(state)
    with pytest.raises(mp.Refused, match="does not hold exactly"):
        pilot.send_address(state, "CREATE", "t", lambda: world.wall)
    assert not any('"203.0.113' not in c[c.index("--change-batch") + 1] and '"A"' in c[c.index("--change-batch") + 1]
                   for c in world.changes(state["zone"]["id"]))


def test_removal_takes_the_address_as_its_own_stage_between_the_distribution_and_the_bucket(world):
    ready(world)
    state, clock = reload(world), dns_suite.Clock()
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is True
    world.remove()
    kinds = []
    for c in world.calls:
        if c[1] == "delete-distribution":
            kinds.append("distribution")
        elif c[1] == "delete-bucket":
            kinds.append("bucket")
        elif c[1] == "delete-hosted-zone":
            kinds.append("zone")
        elif c[:2] == ["route53", "change-resource-record-sets"] and '"DELETE"' in c[c.index("--change-batch") + 1]:
            kinds.append(json.loads(c[c.index("--change-batch") + 1])["Changes"][0]["ResourceRecordSet"]["Type"])
    assert kinds == ["distribution", "A", "bucket", "TXT", "NS", "zone"], kinds
    entry = world.state()["sets"]["address"]
    assert entry["deletes"][0]["trial"] == "removal" and entry["deletes"][0]["seen"] is True and world.state()["removed"]


def test_the_bucket_and_the_dns_stay_while_a_change_of_the_address_is_unknown_or_pending(world):
    ready(world)
    state = reload(world)
    world.change = "lost"
    pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    world.change = "ok"
    with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address .* the bucket and the run's DNS are kept(.|\n)*The run's DNS was not touched"):
        world.remove()
    assert world.dists == {} and world.buckets and world.child() is not None and "removed" not in world.state()
    world.apply(*world.delayed)                                      # the lost create takes effect after all
    world.insync = False
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the address's delete is not confirmed"):
        world.remove()
    assert world.buckets and world.child() is not None
    assert world.state()["sets"]["address"]["creates"][0]["seen"] is True, "the reading settled the one outstanding create"
    world.insync = True
    world.remove()
    assert world.buckets == {} and world.child() is None and world.state()["removed"]
    assert len(world.state()["sets"]["address"]["deletes"]) == 1, "the delete was sent once"


def test_an_address_this_run_has_no_applied_create_for_is_not_deleted(world):
    ready(world)
    state = reload(world)
    pilot.address_entry(state)
    world.zones[state["zone"]["id"]]["sets"].append(dns_suite.rr(state["routing"]["name"], "A", ["3.5.128.222"]))
    with pytest.raises(mp.Refused, match="this run's latest change of it is not a create that applied; it is not deleted"):
        world.remove()
    assert world.buckets and world.child() is not None and "removed" not in world.state()


# --- applied is not propagated ------------------------------------------------------

def lagging(world, a_answer):
    """The run's name servers still give `a_answer` for the address, whatever Route 53's listing shows; returns the
    switch that ends the lag."""
    real, lag = world.ask, {"on": True}
    world.ask = lambda server, name, kind: a_answer if lag["on"] and kind == "A" and server in dns_suite.CHILD_SERVERS else real(server, name, kind)
    return lag


def address_changes(world, state):
    return [c for c in world.changes(state["zone"]["id"]) if '"A"' in c[c.index("--change-batch") + 1]]


def test_a_create_whose_answer_was_lost_stays_open_until_every_name_server_gives_the_address(world):
    """The listing shows the address, no change id is known, and the name servers do not give it yet."""
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    lag = lagging(world, [])
    world.change = "lost-made"
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    world.change = "ok"
    assert op["change"] is None and pilot.address_state(state) == "present"
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False
    saved = world.state()["sets"]["address"]["creates"][0]
    assert saved["seen"] is True and saved["confirmed"] is False and "confirmed_by" not in saved
    state = reload(world)                                            # the next command: the change is still the open one
    for action in ("DELETE", "CREATE"):
        with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address .* read as applied, and its propagation is not confirmed"):
            pilot.send_address(state, action, "t2", lambda: world.wall)
    assert len(address_changes(world, state)) == 1
    with pytest.raises(mp.Refused, match="this change was accepted or has read as applied; an attestation that the request cannot take effect is not taken"):
        mp.resolve_create("address", reason="a reason", evidence="its evidence", who="igor", wall=lambda: world.wall)
    state = reload(world)
    op = state["sets"]["address"]["creates"][0]
    assert "attested" not in op
    lag["on"] = False
    real = world.ask
    world.ask = lambda server, name, kind: None if server == dns_suite.CHILD_SERVERS[2] else real(server, name, kind)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False, "a server that does not answer is not agreement"
    world.ask = real
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is True
    saved = world.state()["sets"]["address"]["creates"][0]
    assert saved["confirmed"] is True and saved["confirmed_by"] == "every name server of the run's zone" and saved["change"] is None
    op = pilot.send_address(state, "DELETE", "t3", lambda: world.wall)      # confirmed: the next change may go
    assert pilot.settle_address(state, op, "DELETE", clock.pause, clock, ask) is True


def test_a_recovered_change_id_binds_to_a_change_that_read_as_applied_and_insync_confirms_it(world):
    """Recovering the id stays possible for a change that is seen and not confirmed; a known id that is still
    PENDING is not outvoted by the name servers."""
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    lag = lagging(world, [])
    world.change = "lost-made"
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    world.change = "ok"
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False
    (found,) = [i for i, comment in world.comments.items() if comment == op["marker"]]
    world.insync = False
    mp.resolve_create("address", change=found, who="igor", wall=lambda: world.wall)
    state = reload(world)
    op = state["sets"]["address"]["creates"][0]
    assert op["change"] == found and found in state["pending"] and state["journal"][-1]["outcome"].startswith("bound to the attempt by its marker")
    lag["on"] = False                                                # every name server gives it; Route 53 says PENDING
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False
    assert world.state()["sets"]["address"]["creates"][0]["confirmed"] is False
    world.insync = True
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is True
    saved = world.state()["sets"]["address"]["creates"][0]
    assert saved["confirmed_by"] == "INSYNC" and saved["synced"] is True and world.state()["pending"] == {}


def test_the_bucket_stays_while_a_delete_whose_answer_was_lost_is_not_given_as_gone_by_the_name_servers(world):
    """The removal: the listing has lost the address, the delete's answer was lost, the name servers still give it."""
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is True
    address = state["endpoint"]["address"]
    lag = lagging(world, [address])
    lost = {"n": 0}

    def change(zone, action):
        lost["n"] += action == "DELETE"
        return "lost-made" if action == "DELETE" and lost["n"] == 1 else "ok"
    world.change = change
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the address's delete is not confirmed(.|\n)*The run's DNS was not touched"):
        world.remove()
    assert world.buckets and world.by("s3api delete-bucket") == [] and world.child() is not None
    assert pilot.address_state(reload(world)) == "absent", "Route 53's listing no longer shows it"
    with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address .* read as applied, and its propagation is not confirmed; "
                                         "the bucket and the run's DNS are kept"):
        world.remove()
    assert world.buckets and world.by("s3api delete-bucket") == [] and "removed" not in world.state()
    lag["on"] = False
    world.remove()
    entry = world.state()["sets"]["address"]
    assert world.buckets == {} and world.child() is None and world.state()["removed"]
    assert len(entry["deletes"]) == 1 and entry["deletes"][0]["confirmed_by"] == "every name server of the run's zone"
    assert len(address_changes(world, state)) == 2, "one create and one delete, each sent once"


def test_an_earlier_reading_that_held_is_no_answer_about_the_name_now(world):
    """Seen at the first settlement, an AAAA beside it at the second, and INSYNC in between."""
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    world.insync = False
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False
    assert world.state()["sets"]["address"]["creates"][0]["seen"] is True
    extra = dns_suite.rr(state["routing"]["name"], "AAAA", ["2001:db8::7"])
    world.zones[state["zone"]["id"]]["sets"].append(extra)
    world.insync = True
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is False, "INSYNC, and the name does not hold now"
    saved = world.state()["sets"]["address"]["creates"][0]
    assert saved["seen"] is True and saved["synced"] is True and saved["confirmed"] is False, "what was seen stays written down"
    with pytest.raises(mp.Refused, match="UNRESOLVED: a change of the address"):
        pilot.send_address(state, "DELETE", "t2", lambda: world.wall)
    world.zones[state["zone"]["id"]]["sets"].remove(extra)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is True
    assert world.state()["sets"]["address"]["creates"][0]["confirmed_by"] == "INSYNC"


def test_no_address_entry_is_no_proof_that_no_address_is_at_the_name(world):
    """A finished pilot that never sent an address change, and an A record at the measurement name."""
    ready(world)
    state = reload(world)
    assert "address" not in state["sets"]
    world.zones[state["zone"]["id"]]["sets"].append(dns_suite.rr(state["routing"]["name"], "A", [state["endpoint"]["address"]]))
    for _ in range(2):
        with pytest.raises(mp.Refused, match="holds more than its routing record and this run sent no change of an address, so it was left "
                                             "and the bucket is kept(.|\n)*The run's DNS was not touched"):
            world.remove()
        assert world.buckets and world.by("s3api delete-bucket") == [] and world.child() is not None
        assert "pilot_removed" not in world.state() and "address" not in world.state()["sets"] and "removed" not in world.state()
    assert address_changes(world, state) == [], "it was neither adopted nor deleted"


def test_the_pilots_removal_is_written_down_once_the_bucket_is_gone_and_the_deleted_zone_is_not_read_again(world):
    ready(world)
    state, clock = reload(world), dns_suite.Clock()
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, lambda *a: world.ask(*a)) is True
    world.remove()
    assert world.state()["pilot_removed"] is True and world.child() is None
    calls = len(world.calls)
    world.remove()                                                   # again: the deleted zone's records are not asked for
    assert not any(c[:2] == ["route53", "list-resource-record-sets"] and state["zone"]["id"] in c for c in world.calls[calls:])
    assert world.state()["removed"]


@pytest.mark.parametrize("sent", [False, True])
def test_the_address_stage_is_read_again_on_every_command_that_may_release_the_bucket(world, sent):
    """The stage passed, the bucket's delete was refused, and an A record is at the name
    before the next command. Having passed once is an earlier reading."""
    ready(world)
    state, clock = reload(world), dns_suite.Clock()
    if sent:                                                         # with this run's own create and delete, both confirmed
        for action in ("CREATE", "DELETE"):
            op = pilot.send_address(state, action, "t", lambda: world.wall)
            assert pilot.settle_address(state, op, action, clock.pause, clock, lambda *a: world.ask(*a)) is True
    world.delete_bucket = "denied"
    with pytest.raises(mp.Refused, match="the bucket .* delete is not acknowledged \\(AccessDenied\\)"):
        world.remove()
    assert world.buckets and world.child() is not None and "pilot_removed" not in world.state()
    world.delete_bucket = "ok"
    extra = dns_suite.rr(state["routing"]["name"], "A", [state["endpoint"]["address"]])
    world.zones[state["zone"]["id"]]["sets"].append(extra)
    deletes = len(world.by("s3api delete-bucket"))
    wanted = ("this run's latest change of it is not a create that applied; it is not deleted" if sent
              else "holds more than its routing record and this run sent no change of an address")
    for _ in range(2):
        with pytest.raises(mp.Refused, match=wanted):
            world.remove()
        assert world.buckets and len(world.by("s3api delete-bucket")) == deletes and extra in world.zones[state["zone"]["id"]]["sets"]
        assert "removed" not in world.state() and "pilot_removed" not in world.state()
    world.zones[state["zone"]["id"]]["sets"].remove(extra)
    world.remove()
    assert world.buckets == {} and world.state()["pilot_removed"] is True and world.state()["removed"]


def test_an_earlier_create_is_evidence_and_no_right_to_delete_a_later_address(world):
    """Create, removed by somebody else, create again, delete, and then an address somebody
    else put there. Two creates applied and one delete was sent; the latest change is the delete."""
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    sets = world.zones[state["zone"]["id"]]["sets"]
    address = dns_suite.rr(state["routing"]["name"], "A", [state["endpoint"]["address"]])

    def change(action, trial):
        op = pilot.send_address(state, action, trial, lambda: world.wall)
        assert pilot.settle_address(state, op, action, clock.pause, clock, ask) is True
        return op
    first = change("CREATE", "t1")
    sets.remove(address)                                             # somebody else deletes it; the journal does not change
    second = change("CREATE", "t2")
    gone = change("DELETE", "t3")
    assert [first["seq"], second["seq"], gone["seq"]] == [1, 2, 3] and gone["of"] == second["marker"]
    assert len({first["sent_at"], second["sent_at"], gone["sent_at"]}) == 1, "the order is not taken from the wall time"
    sets.append(address)                                             # somebody else puts an address there
    changes = len(address_changes(world, state))
    with pytest.raises(mp.Refused, match="this run's latest change of it is not a create that applied; it is not deleted"):
        pilot.send_address(state, "DELETE", "t4", lambda: world.wall)
    for _ in range(2):
        with pytest.raises(mp.Refused, match="this run's latest change of it is not a create that applied"):
            world.remove()
        assert world.buckets and world.by("s3api delete-bucket") == [] and address in sets and "removed" not in world.state()
    assert len(address_changes(world, state)) == changes, "no delete was sent for it"
    assert len(world.state()["sets"]["address"]["creates"]) == 2, "every receipt is kept"


def test_a_delete_attested_as_never_sent_does_not_use_up_the_create(world):
    ready(world)
    state, clock, ask = reload(world), dns_suite.Clock(), lambda *a: world.ask(*a)
    op = pilot.send_address(state, "CREATE", "t1", lambda: world.wall)
    assert pilot.settle_address(state, op, "CREATE", clock.pause, clock, ask) is True
    world.change = "lost"                                            # the delete's answer never comes and nothing is applied
    lost = pilot.send_address(state, "DELETE", "t2", lambda: world.wall)
    world.change = "ok"
    assert pilot.settle_address(state, lost, "DELETE", clock.pause, clock, ask) is False
    mp.resolve_create("address", reason="the request never left this machine", evidence="scratch/debug.log", who="igor", wall=lambda: world.wall)
    assert world.state()["sets"]["address"]["deletes"][0]["attested"]["action"] == "DELETE"
    world.remove()                                                   # the create is still the latest change: its address is deleted
    entry = world.state()["sets"]["address"]
    assert world.buckets == {} and world.state()["removed"] and [d["seq"] for d in entry["deletes"]] == [2, 3]
    assert entry["deletes"][1]["of"] == entry["creates"][0]["marker"] and entry["deletes"][1]["confirmed"] is True


def test_a_run_with_dns_only_is_removed_without_reading_for_an_address(world):
    world.dns()
    zone = world.state()["zone"]["id"]
    world.remove()
    assert world.state()["pilot_removed"] is True and world.state()["removed"] and world.child() is None
    assert "bucket" not in world.state() and zone not in world.zones


def test_the_methods_are_a_set_whose_order_cloudfront_decides_and_every_other_list_keeps_its_order(world):
    """The first live run, 2026-12-01: CloudFront gave the methods back as HEAD, GET and the complete comparison refused
    a distribution that was exactly as intended. The stand-in answers like that now."""
    world.dns()
    world.pilot()                                                    # made, compared, Deployed: not refused
    state = world.state()
    live = world.dists[state["distribution"]["id"]]["config"]
    assert live["DefaultCacheBehavior"]["AllowedMethods"]["Items"] == ["HEAD", "GET"] == live["DefaultCacheBehavior"]["AllowedMethods"]["CachedMethods"]["Items"]
    assert state["distribution"]["config"]["DefaultCacheBehavior"]["AllowedMethods"]["Items"] == ["GET", "HEAD"], "the intent stays as it was written down"
    wanted = state["distribution"]["config"]
    assert pilot.drift(live, wanted, True) == []
    import copy
    for what, change, where in [
        ("another method", lambda c: c["DefaultCacheBehavior"]["AllowedMethods"]["Items"].__setitem__(0, "OPTIONS"), "config.DefaultCacheBehavior.AllowedMethods.Items"),
        ("a method twice", lambda c: c["DefaultCacheBehavior"]["AllowedMethods"]["CachedMethods"].__setitem__("Items", ["GET", "GET"]),
         "config.DefaultCacheBehavior.AllowedMethods.CachedMethods.Items"),
        ("a third method", lambda c: c["DefaultCacheBehavior"]["AllowedMethods"]["Items"].append("OPTIONS"), "config.DefaultCacheBehavior.AllowedMethods.Items"),
        ("the error responses in another order", lambda c: c["CustomErrorResponses"]["Items"].reverse(), "config.CustomErrorResponses.Items[0].ErrorCode"),
    ]:
        changed = copy.deepcopy(live)
        change(changed)
        assert where in pilot.drift(changed, wanted, True), what
    methods = pilot.UNORDERED[0]
    assert pilot.differences(["GET", "GET", "HEAD"], ["GET", "HEAD", "HEAD"], methods) == [methods], "the same members, each as often"
    assert pilot.differences(["HEAD", "GET"], ["GET", "HEAD"], methods) == []
    assert pilot.differences({"X": ["a", "b"]}, {"X": ["b", "a"]}) == ["config.X[0]", "config.X[1]"], "any other list of names keeps its order"
    world.remove()                                                   # and the removal compares the same way
    assert world.state()["removed"] and world.dists == {}


def test_a_refused_distribution_says_what_stands(world):
    ready(world)
    dist = world.state()["distribution"]["id"]
    world.dists[dist]["config"]["Logging"]["Enabled"] = True
    with pytest.raises(mp.Refused, match="nothing further was changed: what this run already made stands, see --status"):
        world.pilot()

