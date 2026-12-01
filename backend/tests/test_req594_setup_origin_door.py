"""REQ-594 clause 6, step 6 part 1 (b): make setup-origin-door (deploy/aws/setup_origin_door.py), TC-REQ-594-70.

The module is loaded as it is; the aws command is a world that answers in the shapes read live on 2026-12-01
(describe-security-group-rules for a rule from a prefix list, describe-managed-prefix-lists, list-distributions
--no-paginate). `hidden` are rule ids that exist and that a listing does not show yet (EC2 is eventually consistent).
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GROUP, PL, ALB = "sg-0123456789abcdef0", "pl-b6a144df", "testrobin-alb-0000000000.us-east-2.elb.amazonaws.com"


def load():
    spec = importlib.util.spec_from_file_location("setup_origin_door", ROOT / "deploy" / "aws" / "setup_origin_door.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


door = load()
MARK = door.MARK


def said(code, operation):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: refused\n"


class World:
    def __init__(self):
        self.rules, self.hidden, self.calls, self.next_rule, self.slept = {}, set(), [], 1, 0.0
        self.rule(8080, group="sg-0123456789abcdef1", description=None)           # what the group holds today
        self.lists = [{"PrefixListId": PL, "AddressFamily": "IPv4", "State": "create-complete", "PrefixListName": door.served_.PREFIX_LIST, "Tags": [], "OwnerId": "AWS"}]
        self.authorize = "ok"      # ok | noid (made, no id) | duplicate (there, told so) | lost (made, no answer) | limited (made, throttled) | refused | full
        self.show_after = 0        # how many listings pass before a rule made by authorize is shown
        self.revoke = "ok"         # ok | denied | unknown (exit 0, nothing named)
        self.gone_after = 0        # how many listings still show a rule after its revoke
        self.origins, self.truncated, self.aliases = [ALB, "x.lambda-url.us-east-2.on.aws"], False, ["app.testrobin.ai"]
        self.ghosts = {}           # rule id -> listings that still show it after removal
        self.status, self.bend_one = "Deployed", lambda one: one

    def rule(self, low, high=None, prefix=None, cidr=None, group=None, description=MARK, egress=False, protocol="tcp"):
        rid = f"sgr-{self.next_rule:017x}"
        self.next_rule += 1
        one = {"SecurityGroupRuleId": rid, "GroupId": GROUP, "IsEgress": egress, "IpProtocol": protocol, "FromPort": low,
               "ToPort": low if high is None else high, "Tags": []}
        if description is not None:
            one["Description"] = description
        if prefix:
            one["PrefixListId"] = prefix
        if cidr:
            one["CidrIpv4"] = cidr
        if group:
            one["ReferencedGroupInfo"] = {"GroupId": group, "UserId": "123456789012"}
        self.rules[rid] = one
        return rid

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd == "ec2 describe-security-groups":
            assert after("--filters") == "Name=group-name,Values=testrobin-task-sg"
            return 0, json.dumps({"SecurityGroups": [{"GroupId": GROUP}]}), ""
        if cmd == "ec2 describe-managed-prefix-lists":
            assert after("--filters") == f"Name=prefix-list-name,Values={door.served_.PREFIX_LIST}"
            return 0, json.dumps({"PrefixLists": self.lists}), ""
        if cmd == "ec2 describe-security-group-rules":
            assert after("--filters") == f"Name=group-id,Values={GROUP}"
            shown = [r for rid, r in self.rules.items() if rid not in self.hidden]
            for rid in list(self.ghosts):
                shown.append(self.ghosts[rid][0])
                self.ghosts[rid][1] -= 1
                if self.ghosts[rid][1] <= 0:
                    del self.ghosts[rid]
            if self.show_after > 0:
                self.show_after -= 1
            else:
                self.hidden.clear()
            return 0, json.dumps({"SecurityGroupRules": shown}), ""
        if cmd == "ec2 authorize-security-group-ingress":
            if self.authorize in ("refused", "full"):
                return said({"refused": "UnauthorizedOperation", "full": "RulesPerSecurityGroupLimitExceeded"}[self.authorize], "AuthorizeSecurityGroupIngress")
            assert after("--group-id") == GROUP
            perm = json.loads(after("--ip-permissions"))
            assert perm == [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "PrefixListIds": [{"PrefixListId": PL, "Description": MARK}]}]
            if self.authorize == "duplicate":
                return said("InvalidPermission.Duplicate", "AuthorizeSecurityGroupIngress")
            rid = self.rule(8443, prefix=PL)
            if self.show_after:
                self.hidden.add(rid)
            if self.authorize == "lost":
                return 1, "", "TimeoutExpired"
            if self.authorize == "limited":
                return said("RequestLimitExceeded", "AuthorizeSecurityGroupIngress")
            return 0, json.dumps({"Return": True, "SecurityGroupRules": [{"SecurityGroupRuleId": rid, "GroupId": GROUP, "PrefixListId": PL}] if self.authorize == "ok" else []}), ""
        if cmd == "ec2 revoke-security-group-ingress":
            rid = after("--security-group-rule-ids")
            if self.revoke == "denied":
                return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
            if self.revoke == "other":
                return 0, json.dumps({"Return": True, "RevokedSecurityGroupRules": [{"SecurityGroupRuleId": "sgr-0another"}]}), ""
            if self.revoke == "unknown":
                return 0, json.dumps({"Return": True, "UnknownIpPermissions": [{"IpProtocol": "tcp"}]}), ""
            gone = self.rules.pop(rid, None)
            if not gone:
                return said("InvalidSecurityGroupRuleId.NotFound", "RevokeSecurityGroupIngress")
            if self.gone_after:
                self.ghosts[rid] = [gone, self.gone_after]
            return 0, json.dumps({"Return": True, "RevokedSecurityGroupRules": [{"SecurityGroupRuleId": rid}]}), ""
        if cmd == "cloudfront list-distributions":
            assert "--no-paginate" in args
            listing = {"Marker": "", "MaxItems": 100, "Quantity": 1, "Items": [{
                "Id": "EXAMPLEDIST001", "Status": "Deployed", "Aliases": {"Quantity": len(self.aliases), "Items": self.aliases},
                "Origins": {"Quantity": len(self.origins), "Items": [{"Id": f"o{i}", "DomainName": name} for i, name in enumerate(self.origins)]}}]}
            if self.truncated is not None:
                listing["IsTruncated"] = self.truncated
            return 0, json.dumps({"DistributionList": listing}), ""
        if cmd == "cloudfront get-distribution":
            assert after("--id") == "EXAMPLEDIST001"
            return 0, json.dumps({"ETag": "E1", "Distribution": self.bend_one({"Id": "EXAMPLEDIST001", "Status": self.status, "DistributionConfig": {
                "Aliases": {"Quantity": 1, "Items": self.aliases},
                "Origins": {"Quantity": len(self.origins), "Items": [{"Id": f"o{i}", "DomainName": name} for i, name in enumerate(self.origins)]}}})}), ""
        raise AssertionError(f"unexpected call: {args}")

    def sleep(self, seconds):
        self.slept += seconds

    def changes(self):
        return [c for c in self.calls if c[:2] in (["ec2", "authorize-security-group-ingress"], ["ec2", "revoke-security-group-ingress"])]

    def doors(self):
        return [rid for rid, r in self.rules.items() if r.get("PrefixListId") == PL and r["FromPort"] == 8443]

    def run(self, capsys, *argv):
        code = door.main(list(argv))
        return code, capsys.readouterr().out


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(door.aws_, "aws", w.aws)
    monkeypatch.setattr(door.served_, "authorize_once", w.aws)
    monkeypatch.setattr(door.time, "sleep", w.sleep)
    return w


def test_the_door_is_made_once_and_only_after_every_read(world, capsys):
    code, out = world.run(capsys)
    made = world.doors()
    assert code == 0 and len(made) == 1 and f"the door is made: {made[0]} in {GROUP}, tcp 8443 from {PL}" in out
    assert world.rules[made[0]] == {"SecurityGroupRuleId": made[0], "GroupId": GROUP, "IsEgress": False, "IpProtocol": "tcp", "FromPort": 8443,
                                    "ToPort": 8443, "Tags": [], "Description": MARK, "PrefixListId": PL}
    order = [" ".join(c[:2]) for c in world.calls]
    first = order.index("ec2 authorize-security-group-ingress")
    assert {"ec2 describe-security-groups", "ec2 describe-managed-prefix-lists", "ec2 describe-security-group-rules"} <= set(order[:first])
    assert len(world.changes()) == 1 and "ec2 describe-security-group-rules" in order[first:]      # read back after the change


def test_a_second_run_changes_nothing(world, capsys):
    world.run(capsys)
    before = len(world.changes())
    code, out = world.run(capsys)
    assert code == 0 and "the door is there already" in out and "Nothing was changed" in out and len(world.changes()) == before


@pytest.mark.parametrize("bend, names", [
    (lambda w: w.rule(8443, cidr="0.0.0.0/0", description=None), "from 0.0.0.0/0"),
    (lambda w: w.rule(8443, cidr="8.8.4.7/32", description="REQ-594 make setup-cert --check-served: this machine, during the check"), "from 8.8.4.7/32"),
    (lambda w: w.rule(8000, 9000, prefix=PL), "tcp 8000 to 9000"),
    (lambda w: w.rule(8443, 9000, prefix=PL), "tcp 8443 to 9000"),
    (lambda w: w.rule(8000, 8443, prefix=PL), "tcp 8000 to 8443"),
    (lambda w: w.rule(-1, prefix=PL, protocol="-1"), "-1 -1 to -1"),
    (lambda w: w.rule(8443, prefix="pl-0another"), "from pl-0another"),
    (lambda w: w.rule(8443, prefix=PL, description="somebody's"), "description \"somebody's\""),
    (lambda w: w.rule(8443, prefix=PL, description=None), "description None"),
    (lambda w: w.rule(8443, prefix=PL, cidr="10.0.0.0/8"), "from 10.0.0.0/8"),
    (lambda w: (w.rule(8443, prefix=PL), w.rule(8443, prefix=PL)), "; sgr-"),
])
@pytest.mark.parametrize("mode", [(), ("--status",), ("--remove",)])
def test_anything_else_on_the_port_is_refused_and_nothing_changes(world, capsys, bend, names, mode):
    bend(world)
    before = json.dumps(world.rules, sort_keys=True)
    code, out = world.run(capsys, *mode)
    assert code == 1 and "NOT DONE: " in out and "something that is not exactly the one door" in out and names in out
    assert world.changes() == [] and json.dumps(world.rules, sort_keys=True) == before


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.lists.clear(), "address list did not read as exactly one"),
    (lambda w: w.lists.append(dict(w.lists[0], PrefixListId="pl-2")), "address list did not read as exactly one"),
    (lambda w: w.lists[0].update(OwnerId="123456789012"), "address list did not read as exactly one"),
    (lambda w: w.lists[0].update(State="modify-in-progress"), "address list did not read as exactly one"),
    (lambda w: w.lists[0].update(PrefixListName="com.amazonaws.us-east-2.s3"), "address list did not read as exactly one"),
])
def test_an_address_list_that_is_not_the_one_of_aws_stops_it(world, capsys, bend, why):
    bend(world)
    code, out = world.run(capsys)
    assert code == 1 and why in out and world.changes() == []


def test_a_listing_that_is_not_whole_or_holds_an_unreadable_entry_stops_it(world, capsys, monkeypatch):
    real = world.aws

    def cut(*args):
        rc, out, err = real(*args)
        if list(args[:2]) == ["ec2", "describe-security-group-rules"]:
            out = json.dumps(dict(json.loads(out), NextToken="more"))
        return rc, out, err
    monkeypatch.setattr(door.aws_, "aws", cut)
    code, out = world.run(capsys)
    assert code == 1 and "the security group's rules are not whole" in out and world.changes() == []
    monkeypatch.setattr(door.aws_, "aws", real)
    world.rules["x"] = {"SecurityGroupRuleId": "nothing", "IsEgress": False}
    code, out = world.run(capsys)
    assert code == 1 and "hold an entry that cannot be read" in out and world.changes() == []


@pytest.mark.parametrize("how", ["refused", "full"])
def test_a_refusal_before_anything_was_made_says_so(world, capsys, how):
    world.authorize = how
    code, out = world.run(capsys)
    assert code == 1 and "AWS refused the rule before anything was made" in out and "Nothing was changed" in out and world.doors() == []


@pytest.mark.parametrize("how", ["lost", "limited"])
def test_an_unclear_create_is_unknown_and_is_not_sent_again(world, capsys, how):
    world.authorize = how
    code, out = world.run(capsys)
    assert code == 1 and "UNKNOWN whether the door was made" in out and "It is not sent again" in out and len(world.changes()) == 1
    world.authorize = "ok"
    code, out = world.run(capsys)                      # the next run reads: the rule that did get made is the door
    assert code == 0 and "the door is there already" in out and len(world.changes()) == 1 and len(world.doors()) == 1


def test_an_answer_without_an_id_is_settled_by_the_listing(world, capsys):
    world.authorize = "noid"
    code, out = world.run(capsys)
    assert code == 0 and f"the door is made: {world.doors()[0]}" in out and len(world.changes()) == 1


def test_a_duplicate_answer_means_read_and_judge(world, capsys):
    rid = world.rule(8443, prefix=PL)
    world.hidden.add(rid)
    world.show_after = 2                               # the first listings do not show it; the create is told it exists
    world.authorize = "duplicate"
    code, out = world.run(capsys)
    assert code == 0 and f"the door is made: {rid}" in out and world.doors() == [rid]


def test_a_duplicate_answer_with_nothing_ever_listed_is_not_done(world, capsys):
    world.authorize = "duplicate"
    code, out = world.run(capsys)
    assert code == 1 and "is not shown by the group's own listing after 6 looks" in out and world.slept == 25.0


def test_a_rule_the_listing_shows_late_is_waited_for(world, capsys):
    world.show_after = 3
    code, out = world.run(capsys)
    assert code == 0 and "the door is made" in out and world.slept == 15.0      # three looks did not show it


def test_a_made_rule_that_is_never_listed_is_not_done(world, capsys):
    world.show_after = 99
    code, out = world.run(capsys)
    assert code == 1 and "is not shown by the group's own listing after 6 looks" in out and "the listing shows no rule" in out
    assert len(world.changes()) == 1 and world.slept == 25.0


def test_status_only_reads(world, capsys):
    code, out = world.run(capsys, "--status")
    assert code == 0 and "the door: not there (no inbound rule reaches port 8443)" in out and world.changes() == []
    rid = world.rule(8443, prefix=PL)
    code, out = world.run(capsys, "--status")
    assert code == 0 and f"the door: {rid} (tcp 8443 from that list, alone on the port)" in out and world.changes() == []


def test_remove_takes_the_exact_door_away_by_its_id(world, capsys):
    rid = world.rule(8443, prefix=PL)
    code, out = world.run(capsys, "--remove")
    assert code == 0 and f"the door {rid} is removed from {GROUP}" in out and world.doors() == []
    assert [c[c.index("--security-group-rule-ids") + 1] for c in world.changes()] == [rid]
    assert [r["FromPort"] for r in world.rules.values()] == [8080]                # the rule for the load balancer is untouched
    code, out = world.run(capsys, "--remove")
    assert code == 0 and "is listed in sg-0123456789abcdef0 now: nothing to remove, nothing was changed" in out and len(world.changes()) == 1


@pytest.mark.parametrize("name", ["origin.app.testrobin.ai", "Origin.App.TestRobin.ai."])
def test_remove_is_refused_while_the_edge_has_an_origin_at_the_origin_name(world, capsys, name):
    rid = world.rule(8443, prefix=PL)
    world.origins.append(name)
    code, out = world.run(capsys, "--remove")
    assert code == 1 and "traffic may depend on the door" in out and "Nothing was changed" in out and world.doors() == [rid] and world.changes() == []


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "truncated", True), "the listing of distributions is not whole"),
    (lambda w: setattr(w, "truncated", None), "the listing of distributions is not whole"),
    (lambda w: setattr(w, "aliases", ["other.example"]), "0 distributions carry app.testrobin.ai"),
    (lambda w: setattr(w, "origins", []), "the status and the origins of app.testrobin.ai's distribution could not be read"),
    (lambda w: setattr(w, "status", "InProgress"), "is InProgress, not Deployed"),
    (lambda w: setattr(w, "bend_one", lambda one: {k: v for k, v in one.items() if k != "Status"}), "the status and the origins of app.testrobin.ai's distribution could not be read"),
    (lambda w: setattr(w, "bend_one", lambda one: dict(one, Id="EOTHER")), "the status and the origins of app.testrobin.ai's distribution could not be read"),
    (lambda w: setattr(w, "bend_one", lambda one: dict(one, DistributionConfig={"Origins": {"Quantity": 3, "Items": one["DistributionConfig"]["Origins"]["Items"]}})), "the status and the origins of app.testrobin.ai's distribution could not be read"),
])
def test_remove_is_refused_when_the_edge_cannot_be_read_whole(world, capsys, bend, why):
    rid = world.rule(8443, prefix=PL)
    bend(world)
    code, out = world.run(capsys, "--remove")
    assert code == 1 and why in out and world.doors() == [rid] and world.changes() == []


@pytest.mark.parametrize("how, why", [("denied", "is not shown removed (aws: [ERROR]"), ("unknown", "is not shown removed (AWS answered without naming a rule it removed)"),
                                      ("other", "is not shown removed (AWS's answer names sgr-0another, not the rule asked for)")])
def test_a_removal_aws_does_not_name_is_not_a_removal(world, capsys, how, why):
    rid = world.rule(8443, prefix=PL)
    world.revoke = how
    code, out = world.run(capsys, "--remove")
    assert code == 1 and why in out and world.doors() == [rid]


def test_a_removed_rule_that_stays_listed_is_waited_for_and_then_said(world, capsys):
    world.rule(8443, prefix=PL)
    world.gone_after = 2
    code, out = world.run(capsys, "--remove")
    assert code == 0 and "is removed from" in out and world.slept == 10.0
    rid = world.rule(8443, prefix=PL)
    world.gone_after = 99
    code, out = world.run(capsys, "--remove")
    assert code == 1 and f"AWS answered that {rid} was removed, and the listing still shows {rid} after 6 looks" in out


@pytest.mark.parametrize("argv", [["--live"], ["--status", "--remove"], ["status"]])
def test_other_arguments_change_nothing(world, capsys, argv):
    assert door.main(argv) == 1 and "usage: setup_origin_door.py" in capsys.readouterr().err and world.calls == []


def test_the_makefile_runs_it_isolated():
    text = (ROOT / "Makefile").read_text()
    assert "setup-origin-door:\n\tpython3 -I deploy/aws/setup_origin_door.py $(ARGS)\n" in text
