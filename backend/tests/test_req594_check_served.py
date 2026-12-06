"""REQ-594 clause 6 (certificate plan section 9 item 4): make setup-cert ARGS=--check-served.

deploy/aws/check_served_cert.py is loaded as it is; the aws command is a world that answers as the CLI prints
(a security group with its rules, one service task with its interface, the stored pair), and
the TLS connection and this machine's address are given to check() as functions.
"""
import base64
import datetime
import hashlib
import importlib.util
import json
import ssl
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "123456789012"
TASK = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/{'9c' * 16}"
END = datetime.datetime(2027, 2, 18, 12, 52, 36, tzinfo=datetime.timezone.utc)
ME, TASK_IP = "8.8.4.7", "18.117.5.9"
PAIR = "/testrobin/ORIGIN_TLS_PAIR"


def pem(what, kind="CERTIFICATE"):
    body = base64.b64encode((what * 12).encode()).decode()
    return f"-----BEGIN {kind}-----\n{body}\n-----END {kind}-----\n"


def sha(what):
    return hashlib.sha256((what * 12).encode()).hexdigest()


KEY = pem("the-private-key-", "PRIVATE KEY")


def load():
    spec = importlib.util.spec_from_file_location("check_served_cert", ROOT / "deploy" / "aws" / "check_served_cert.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


served = load()


def said(code, operation):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: refused\n"


class World:
    """A task security group with its rules, the service's one task, and the stored pair (key, then leaf A, then an
    intermediate). `hidden` are rule ids that exist and that listings do not show (EC2 is eventually consistent)."""

    def __init__(self):
        self.rules, self.hidden, self.calls, self.fail, self.next_rule = {}, set(), [], {}, 1
        self.tasks, self.last, self.public = [TASK], "RUNNING", TASK_IP
        self.pair, self.version = KEY + pem("leaf-A") + pem("intermediate"), 1
        self.authorize = "ok"          # ok | lost (made, the answer never arrives) | noid (made, no id in the answer) | refused
        #                                | duplicate (an earlier try made it; this one is told it exists) | limited (made, then throttled)
        self.revoke_by_id = self.revoke_by_cidr = "ok"   # ok | denied
        self.unknown_yet = {}          # rule id -> how many more revokes by id EC2 answers "no such rule" although it exists
        self.connects, self.answer, self.now = 0, (sha("leaf-A"), END, "403"), 0.0
        self.during = lambda: None     # what happens while the check is connected

    def rule(self, description, cidr="198.51.100.9/32", low=8443, high=8443, egress=False, protocol="tcp"):
        rid = f"sgr-{self.next_rule:017x}"
        self.next_rule += 1
        self.rules[rid] = {"SecurityGroupRuleId": rid, "IsEgress": egress, "IpProtocol": protocol, "FromPort": low, "ToPort": high,
                           "CidrIpv4": cidr, "Description": description}
        return rid

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail:
            answer = self.fail[cmd]
            if not isinstance(answer, list):
                return answer
            if answer:
                return answer.pop(0)
        if cmd == "sts get-caller-identity":
            return 0, json.dumps({"Account": ACCOUNT}), ""
        if cmd == "ec2 describe-security-groups":
            return 0, json.dumps({"SecurityGroups": [{"GroupId": "sg-0task"}]}), ""
        if cmd == "ec2 describe-managed-prefix-lists":
            return 0, json.dumps({"PrefixLists": [{"PrefixListId": "pl-b6a144df", "State": "create-complete", "OwnerId": "AWS",
                                                   "PrefixListName": "com.amazonaws.global.cloudfront.origin-facing"}]}), ""
        if cmd == "ec2 describe-security-group-rules":
            return 0, json.dumps({"SecurityGroupRules": [r for rid, r in self.rules.items() if rid not in self.hidden]}), ""
        if cmd == "ecs list-tasks":
            assert after("--service-name") == "testrobin" and after("--desired-status") == "RUNNING"
            return 0, json.dumps({"taskArns": self.tasks}), ""
        if cmd == "ecs describe-tasks":
            return 0, json.dumps({"tasks": [{"taskArn": TASK, "lastStatus": self.last, "attachments": [
                {"type": "ElasticNetworkInterface", "details": [{"name": "subnetId", "value": "subnet-a"}, {"name": "networkInterfaceId", "value": "eni-0abc"}]}]}],
                "failures": []}), ""
        if cmd == "ec2 describe-network-interfaces":
            return 0, json.dumps({"NetworkInterfaces": [{"Association": {"PublicIp": self.public} if self.public else {}}]}), ""
        if cmd == "ssm describe-parameters":
            assert after("--parameter-filters") == f"Key=Name,Option=Equals,Values={PAIR}"
            one = {"Name": PAIR, "Type": "SecureString", "Version": self.version, "LastModifiedDate": "2026-11-20T13:53:36.325000+00:00"}
            return 0, json.dumps({"Parameters": [one] if self.pair is not None else []}), ""
        if cmd == "ssm get-parameter":
            assert after("--name") == PAIR and "--with-decryption" in args and after("--query") == "Parameter.Value"
            return (0, self.pair, "") if self.pair is not None else said("ParameterNotFound", "GetParameter")
        if cmd == "ec2 authorize-security-group-ingress":
            if self.authorize == "refused":
                return said("UnauthorizedOperation", "AuthorizeSecurityGroupIngress")
            perm = json.loads(after("--ip-permissions"))[0]
            rid = self.rule(perm["IpRanges"][0]["Description"], perm["IpRanges"][0]["CidrIp"], perm["FromPort"], perm["ToPort"])
            if self.authorize == "lost":
                return 1, "", "TimeoutExpired"
            if self.authorize in ("duplicate", "limited"):
                return said({"duplicate": "InvalidPermission.Duplicate", "limited": "RequestLimitExceeded"}[self.authorize], "AuthorizeSecurityGroupIngress")
            return 0, json.dumps({"Return": True, "SecurityGroupRules": [{"SecurityGroupRuleId": rid}] if self.authorize == "ok" else []}), ""
        if cmd == "ec2 revoke-security-group-ingress":
            done = lambda ids: (0, json.dumps({"Return": True, "RevokedSecurityGroupRules": [{"SecurityGroupRuleId": i} for i in ids]}), "")   # noqa: E731
            if "--security-group-rule-ids" in args:
                rid = after("--security-group-rule-ids")
                if self.revoke_by_id == "denied":
                    return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
                if self.unknown_yet.get(rid, 0) > 0:
                    self.unknown_yet[rid] -= 1
                    return said("InvalidSecurityGroupRuleId.NotFound", "RevokeSecurityGroupIngress")
                return done([rid]) if self.rules.pop(rid, None) else said("InvalidSecurityGroupRuleId.NotFound", "RevokeSecurityGroupIngress")
            if self.revoke_by_cidr == "denied":
                return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
            match = [rid for rid, r in self.rules.items() if r.get("CidrIpv4") == after("--cidr") and r["FromPort"] == int(after("--port")) == r["ToPort"]
                     and self.revoke_by_cidr != "unknown"]
            for rid in match:
                del self.rules[rid]
            # the task's group is in the default VPC: a tuple that matches no rule is answered with exit 0 and listed as unknown
            return done(match) if match else (0, json.dumps({"Return": True, "UnknownIpPermissions": [
                {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": after("--cidr")}]}]}), "")
        raise AssertionError(f"unexpected call: {args}")

    def door(self, low=8443, high=8443, prefix="pl-b6a144df", **more):
        """The origin door as describe-security-group-rules gives a rule from a prefix list (read live 2026-12-01)."""
        rid = self.rule(served.DOOR_MARK, low=low, high=high)
        del self.rules[rid]["CidrIpv4"]
        self.rules[rid].update({"PrefixListId": prefix, **more})
        return rid

    def connect(self, address, left):
        self.connects += 1
        seconds = min(10.0, left())
        assert address == TASK_IP and 0 < seconds <= 10
        assert any(r.get("CidrIpv4") == f"{ME}/32" and r["Description"] == served.MARK for r in self.rules.values())
        self.during()
        if isinstance(self.answer, BaseException):
            self.now += seconds if isinstance(self.answer, OSError) else 0
            raise self.answer
        return self.answer

    def sleep(self, seconds):
        self.now += seconds

    def go(self, capsys, mine=lambda: ME):
        try:
            code = served.check(connect=self.connect, mine=mine, pause=self.sleep, clock=lambda: self.now)
        except served.Refused as refused:
            served.say(f"NOT CHECKED: {refused}")
            code = 1
        return code, capsys.readouterr().out

    def changes(self):
        return [c for c in self.calls if c[:2] in (["ec2", "authorize-security-group-ingress"], ["ec2", "revoke-security-group-ingress"])]


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(served.aws_, "aws", w.aws)
    monkeypatch.setattr(served, "authorize_once", w.aws)
    return w


REMOVED = "the rule is removed again (each removal answered by AWS; no rule for the port is listed)"


def test_the_served_certificate_is_checked_and_the_rule_is_gone_again(world, capsys):
    code, out = world.go(capsys)
    assert code == 0 and "Z CHECKED: the task serves the certificate of the pair stored now" in out and world.rules == {}
    made = [c for c in world.calls if c[:2] == ["ec2", "authorize-security-group-ingress"]]
    perm = json.loads(made[0][made[0].index("--ip-permissions") + 1])
    assert len(made) == 1 and perm == [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": f"{ME}/32", "Description": served.MARK}]}]
    order = [" ".join(c[:2]) for c in world.calls]
    first_change = order.index("ec2 authorize-security-group-ingress")     # every read comes before the first change
    assert {"ec2 describe-security-group-rules", "ecs describe-tasks", "ec2 describe-network-interfaces", "ssm describe-parameters", "ssm get-parameter"} <= set(order[:first_change])
    assert REMOVED in out and "trust store: " in out and "the stored pair is version 1" in out
    # the key and the pair never reach the output; of the stored certificate only the end of its hash does
    assert "PRIVATE KEY" not in out and base64.b64encode(b"the-private-key-" * 12).decode()[:24] not in out and sha("leaf-A")[-12:] in out
    assert len([c for c in world.calls if c[:2] == ["ssm", "get-parameter"]]) == 1 and len([c for c in world.calls if c[:2] == ["ssm", "describe-parameters"]]) == 2


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.rule("someone else's"), "by a rule this check did not make"),
    (lambda w: w.rule(None, low=0, high=65535), "by a rule this check did not make"),
    (lambda w: w.rule("all protocols", protocol="-1", low=-1, high=-1), "by a rule this check did not make"),
    (lambda w: w.tasks.clear(), "does not show exactly one running task (0)"),
    (lambda w: w.tasks.append(TASK.replace("9c", "8b")), "does not show exactly one running task (2)"),
    (lambda w: setattr(w, "last", "PENDING"), "the service's task is not running (last status PENDING)"),
    (lambda w: setattr(w, "public", None), "the task's public address did not read as one"),
    (lambda w: setattr(w, "public", "10.0.0.5"), "the task's public address did not read as one"),
    (lambda w: setattr(w, "pair", None), "the stored TLS pair's metadata did not read as exactly one parameter"),
    (lambda w: setattr(w, "pair", KEY), "the stored TLS pair holds no readable certificate"),
    (lambda w: setattr(w, "pair", KEY + "-----BEGIN CERTIFICATE-----\nnot base64 at all!\n-----END CERTIFICATE-----\n"), "the stored TLS pair holds no readable certificate"),
    (lambda w: setattr(w, "version", 0), "the stored TLS pair's metadata is not that of the pair"),
    (lambda w: w.fail.update({"ssm get-parameter": said("AccessDeniedException", "GetParameter")}), "the stored TLS pair could not be read"),
    (lambda w: w.fail.update({"ec2 describe-security-group-rules": said("UnauthorizedOperation", "DescribeSecurityGroupRules")}), "the security group's rules could not be read"),
    (lambda w: w.fail.update({"ec2 describe-security-group-rules": (0, json.dumps({"SecurityGroupRules": [], "NextToken": "more"}), "")}), "the security group's rules are not whole"),
])
def test_whatever_cannot_be_read_or_is_not_as_expected_changes_nothing(world, capsys, bend, why):
    bend(world)
    before = dict(world.rules)
    code, out = world.go(capsys)
    assert code == 1 and why in out and world.changes() == [] and world.rules == before and world.connects == 0
    assert "PRIVATE KEY" not in out and "the-private-key" not in out


@pytest.mark.parametrize("mine", [lambda: "not an address", lambda: "10.1.2.3", lambda: "2001:db8::1", lambda: (_ for _ in ()).throw(OSError("offline"))])
def test_an_address_of_this_machine_that_is_not_a_public_ipv4_changes_nothing(world, capsys, mine):
    code, out = world.go(capsys, mine=mine)
    assert code == 1 and "this machine's public address could not be read as one; nothing was changed" in out and world.changes() == []


@pytest.mark.parametrize("answer, why", [
    (ssl.SSLCertVerificationError("certificate verify failed: Hostname mismatch"), "the served certificate does not verify for app.testrobin.ai"),
    ((sha("leaf-B"), END, "403"), "the served certificate is not the stored pair's"),
    ((sha("intermediate"), END, "403"), "the served certificate is not the stored pair's"),
    ((sha("leaf-A"), END, "200"), "was answered 200, not 403: the app's origin check does not hold on this port"),
    ((sha("leaf-A"), END, "no status line ('HTTP/1.1 4')"), "not 403"),
])
def test_a_certificate_or_an_answer_that_is_not_as_it_must_be_fails_and_the_rule_is_gone(world, capsys, answer, why):
    world.answer = answer
    code, out = world.go(capsys)
    assert code == 1 and why in out and "Z CHECKED:" not in out and world.rules == {} and REMOVED in out and world.connects == 1


def test_the_reference_is_the_pair_stored_now_not_a_record_about_it(world, capsys):
    """The function stored a new pair B and failed to write its record; the task still
    serves A. The check reads the stored pair itself, so it says the served certificate is not the stored one."""
    world.pair, world.version = KEY + pem("leaf-B") + pem("intermediate"), 2
    code, out = world.go(capsys)
    assert code == 1 and "the served certificate is not the stored pair's" in out and "Z CHECKED:" not in out
    assert not [c for c in world.calls if c[:2] == ["dynamodb", "get-item"]]


def test_a_pair_renewed_while_the_check_runs_fails_it(world, capsys):
    world.during = lambda: setattr(world, "version", 2)
    code, out = world.go(capsys)
    assert code == 1 and "the stored TLS pair changed during the check; run this again" in out and world.rules == {}


def test_all_tries_to_connect_share_one_deadline(world, capsys):
    world.answer = ConnectionRefusedError()
    code, out = world.go(capsys)
    assert code == 1 and "the task's TLS port did not answer within 60 s (ConnectionRefusedError)" in out and world.rules == {}
    assert 0 < world.connects <= 6 and world.now <= served.CONNECT_SECONDS + 10 + served.RECONCILE * served.RECONCILE_PAUSE


# --- the rule: what was seen or made is never forgotten ---------------------------------------
def test_a_rule_an_interrupted_check_left_is_removed_first(world, capsys):
    left = world.rule(served.MARK, "198.51.100.77/32")
    code, out = world.go(capsys)
    assert code == 0 and f"a rule of an earlier, interrupted check is there ({left}); it is removed first" in out and world.rules == {}


def test_a_create_whose_answer_was_lost_and_that_no_listing_shows_is_revoked_by_its_address(world, capsys):
    """Its first reproduction: the rule exists, the reply was lost, the listings do not show it yet."""
    world.authorize = "lost"
    real = world.rule

    def and_hidden(*a, **k):
        rid = real(*a, **k)
        world.hidden.add(rid)
        return rid
    world.rule = and_hidden
    code, out = world.go(capsys)
    assert code == 1 and "its making was not confirmed" in out and world.connects == 0
    assert world.rules == {} and REMOVED in out                      # AWS answered the removal by address: settled
    assert [c for c in world.changes() if "--cidr" in c and c[c.index("--cidr") + 1] == f"{ME}/32"]


def test_a_create_whose_answer_was_lost_and_whose_removal_is_not_confirmed_stays_open(world, capsys):
    """The same, and the removal by address is refused: empty listings do not make it removed."""
    world.authorize, world.revoke_by_cidr = "lost", "denied"
    real = world.rule
    world.rule = lambda *a, **k: world.hidden.add(rid := real(*a, **k)) or rid
    code, out = world.go(capsys)
    assert code == 1 and len(world.rules) == 1 and REMOVED not in out
    assert f"STILL OPEN or not shown closed in sg-0task: {ME}/32 (its making was not ruled out, and no removal of it was confirmed)" in out
    assert f"--protocol tcp --port 8443 --cidr {ME}/32" in out


def test_a_create_that_gave_no_id_is_settled_by_its_mark_or_its_address(world, capsys):
    world.authorize = "noid"
    code, out = world.go(capsys)
    assert code == 0 and world.rules == {} and REMOVED in out


def test_a_create_aws_itself_refused_leaves_nothing_to_remove(world, capsys):
    world.authorize = "refused"
    code, out = world.go(capsys)
    assert code == 1 and "could not be made, or its making was not confirmed" in out and world.rules == {} and "STILL OPEN" not in out
    assert not [c for c in world.changes() if "--cidr" in c]


def hide_what_is_made(world):
    real = world.rule
    world.rule = lambda *a, **k: world.hidden.add(rid := real(*a, **k)) or rid


def test_a_removal_by_address_that_exits_0_without_removing_anything_settles_nothing(world, capsys):
    """Its residual (a) on 90351f7: in a default VPC a revoke of a tuple that matches nothing exits 0 and lists the
    permission as unknown. The create's answer was lost, the rule is there and no listing shows it."""
    world.authorize, world.revoke_by_cidr = "lost", "unknown"
    hide_what_is_made(world)
    code, out = world.go(capsys)
    assert code == 1 and len(world.rules) == 1 and REMOVED not in out
    assert f"STILL OPEN or not shown closed in sg-0task: {ME}/32 (its making was not ruled out, and no removal of it was confirmed)" in out


@pytest.mark.parametrize("times, settled", [(1, True), (2, True), (99, False)])
def test_no_such_rule_for_a_rule_just_made_is_not_a_removal(world, capsys, times, settled):
    """Its residual (b): the id is known from the create, EC2 answers "no such rule" for it and the listings show
    nothing. The id is asked again at every look; only an answer that names it as removed settles it."""
    real = world.rule

    def made_and_not_known_yet(*a, **k):
        rid = real(*a, **k)
        world.hidden.add(rid)
        world.unknown_yet[rid] = times
        return rid
    world.rule = made_and_not_known_yet
    code, out = world.go(capsys)
    if settled:
        assert code == 0 and world.rules == {} and REMOVED in out
    else:
        rid = next(iter(world.rules))
        assert code == 1 and "Z CHECKED:" not in out and f"{rid} (AWS says there is no such rule)" in out and "STILL OPEN" in out


@pytest.mark.parametrize("how", ["duplicate", "limited"])
def test_a_create_that_failed_after_it_may_have_been_applied_stays_uncertain(world, capsys, how):
    """Its residual (c): a duplicate says a matching rule IS there; a throttled answer says nothing. Neither rules a
    rule out, so it is removed by its address, and only that removal's own answer settles it."""
    world.authorize = how
    hide_what_is_made(world)
    code, out = world.go(capsys)
    assert code == 1 and "could not be made, or its making was not confirmed" in out and world.rules == {} and REMOVED in out
    world.authorize, world.revoke_by_cidr = how, "unknown"
    code, out = world.go(capsys)
    assert code == 1 and len(world.rules) == 1 and "STILL OPEN" in out


@pytest.mark.parametrize("how, code", [("lost", 1), ("noid", 1)])
def test_an_earlier_removal_at_the_same_address_does_not_settle_a_new_create(world, capsys, how, code):
    """Its residual (a) on d39399a: a leftover rule A of this machine is removed first; the new rule B is made, its
    answer lost or without an id, and no listing shows B; the next listing is stale and shows A again. A's removal
    predates B: B stays uncertain, and with the removal by address not answering, the check ends STILL OPEN."""
    old = world.rule(served.MARK, f"{ME}/32")
    stale = dict(world.rules[old])
    world.authorize, world.revoke_by_cidr = how, "unknown"
    hide_what_is_made(world)
    real, state = world.aws, {"made": False, "shown": False}

    def stale_once(*args):
        if args[:2] == ("ec2", "authorize-security-group-ingress"):
            state["made"] = True
        if args[:2] == ("ec2", "describe-security-group-rules") and state["made"] and not state["shown"]:
            state["shown"] = True
            real(*args)
            return 0, json.dumps({"SecurityGroupRules": [stale]}), ""
        return real(*args)
    served.aws_.aws = served.authorize_once = stale_once
    out_code, out = world.go(capsys)
    assert out_code == code and "Z CHECKED:" not in out and len(world.rules) == 1 and old not in world.rules
    assert f"{ME}/32 (its making was not ruled out, and no removal of it was confirmed)" in out and REMOVED not in out and "STILL OPEN" in out


def test_the_create_is_one_request_so_its_answer_is_about_that_request(monkeypatch):
    """Its residual (b): the CLI retries by itself and shows its last attempt. The create is run with one attempt,
    and through the ONE function every aws call of the file uses: with only aws_.aws replaced and every way to start
    a process forbidden, the create reaches the stand-in (on 2026-12-01 a path of its own for changes, in another
    tool, let ten real requests through an older stand-in)."""
    import os
    import subprocess
    seen = {}

    def forbidden(*args, **kwargs):
        raise AssertionError(f"a process was started: {args[:1]}")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "4")
    monkeypatch.delenv("AWS_RETRY_MODE", raising=False)

    def one(*args):
        seen.update(args=args, attempts=os.environ.get("AWS_MAX_ATTEMPTS"), mode=os.environ.get("AWS_RETRY_MODE"))
        return 0, "{}", ""
    monkeypatch.setattr(served.aws_, "aws", one)
    assert served.authorize_once("ec2", "authorize-security-group-ingress") == (0, "{}", "")
    assert (seen["attempts"], seen["mode"]) == ("1", "standard") and seen["args"] == ("ec2", "authorize-security-group-ingress")
    assert os.environ.get("AWS_MAX_ATTEMPTS") == "4" and "AWS_RETRY_MODE" not in os.environ          # as it was, afterwards
    check_source = (ROOT / "deploy/aws/check_served_cert.py").read_text()
    assert check_source.count('authorize_once("ec2", "authorize-security-group-ingress"') == 1 and 'aws_.aws("ec2", "authorize-security-group-ingress"' not in check_source
    assert "subprocess" not in check_source and "Popen" not in check_source and "os.system" not in check_source


def test_a_revoke_that_is_denied_is_not_called_removed_when_listings_are_empty(world, capsys):
    """Its second reproduction: the id is known, the revoke is denied, the listings afterwards show nothing."""
    world.revoke_by_id = "denied"
    world.during = lambda: world.hidden.update(world.rules)
    code, out = world.go(capsys)
    assert code == 1 and "Z CHECKED:" not in out and len(world.rules) == 1 and REMOVED not in out
    rid = next(iter(world.rules))
    assert f"STILL OPEN or not shown closed in sg-0task: {rid} (aws: [ERROR]: An error occurred (UnauthorizedOperation)" in out
    assert len([c for c in world.changes() if "--security-group-rule-ids" in c]) == served.RECONCILE      # tried at every look


def test_an_earlier_rule_seen_once_is_revoked_although_later_listings_omit_it(world, capsys):
    """Its third reproduction: an old marked rule is in the first listing and in no later one."""
    old = world.rule(served.MARK, "198.51.100.77/32")
    listings = {"n": 0}
    real = world.aws

    def first_listing_only(*args):
        if args[:2] == ("ec2", "describe-security-group-rules"):
            listings["n"] += 1
            if listings["n"] > 1:
                world.hidden.add(old)
        return real(*args)
    served.aws_.aws = first_listing_only
    code, out = world.go(capsys)
    assert code == 0 and old not in world.rules and world.rules == {}
    assert [c for c in world.changes() if "--security-group-rule-ids" in c and old in c]


def test_a_rule_still_listed_or_rules_that_cannot_be_read_afterwards_are_not_closed(world, capsys):
    ok = lambda: (0, json.dumps({"SecurityGroupRules": []}), "")   # noqa: E731
    world.fail["ec2 describe-security-group-rules"] = [ok()] + [said("RequestLimitExceeded", "DescribeSecurityGroupRules")] * 8
    code, out = world.go(capsys)
    assert code == 1 and "the group's rules (could not be read after the removal)" in out and "Z CHECKED:" not in out


def test_the_rule_is_removed_when_the_check_is_cut_off(world, capsys):
    world.answer = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        served.check(connect=world.connect, mine=lambda: ME, pause=world.sleep, clock=lambda: world.now)
    assert world.rules == {} and REMOVED in capsys.readouterr().out


def test_an_answer_that_arrives_after_the_deadline_is_not_taken(world, capsys):
    """The connection's work is inside the deadline, not only its start."""
    world.during = lambda: setattr(world, "now", world.now + served.CONNECT_SECONDS + 1)
    code, out = world.go(capsys)
    assert code == 1 and "did not answer within 60 s (TimeoutError)" in out and "Z CHECKED:" not in out and world.rules == {}


def test_every_blocking_step_of_the_connection_gets_only_what_is_left(monkeypatch):
    """The real served(): connect, handshake, send and each read are given the remaining time, never more than 10 s,
    and a read that would start with none left raises instead of waiting. Bytes that keep trickling in do not extend it."""
    clock, given = {"left": 7.0}, []

    class Tls:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def settimeout(self, seconds): given.append(seconds)
        def getpeercert(self, binary_form=False): return b"der" * 30 if binary_form else {"notAfter": "Feb 18 12:52:36 2027 GMT"}
        def sendall(self, data): pass

        def recv(self, n):                 # one byte per read, each costing two seconds
            clock["left"] -= 2.0
            return b"H"

    class Context:
        def wrap_socket(self, raw, server_hostname): return Tls()

    def create_connection(where, timeout):
        given.append(timeout)
        return Tls()
    monkeypatch.setattr(served.socket, "create_connection", create_connection)
    monkeypatch.setattr(served.ssl, "create_default_context", lambda: Context())
    with pytest.raises(TimeoutError):
        served.served(TASK_IP, lambda: clock["left"])
    assert given and max(given) <= 7.0 and given[-1] <= 1.0 and len(given) <= 8


# --- the answer's first line ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("chunks, status", [
    ([b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\n\r\n"], "403"),
    ([b"HTTP/1.1 4", b"03 Forbidden\r\n", b"x: y\r\n"], "403"),
    ([b"H", b"T", b"TP/1.1 200 OK\r", b"\n"], "200"),
    ([b"HTTP/1.1 403 Forbidden"], "no status line ('HTTP/1.1 403 Forbidd')"),          # the connection ended before the line did
    ([], "no status line ('')"),
    ([b"SSH-2.0-OpenSSH\r\n"], "no status line ('SSH-2.0-OpenSSH')"),
    ([b"x" * 5000], "no status line ('xxxxxxxxxxxxxxxxxxxx')"),
])
def test_the_status_is_read_from_a_whole_first_line_however_it_arrives(chunks, status):
    left = list(chunks)
    assert served.status_line(lambda n: left.pop(0) if left else b"") == status


def test_the_setup_script_hands_the_check_its_own_argument():
    script = (ROOT / "deploy/aws/setup-cert.sh").read_text()
    assert 'exec python3 -I "$(cd "$(dirname "$0")" && pwd)/check_served_cert.py" ;;' in script and "--check-served" in script.split("usage=")[1].splitlines()[0]
    assert served.main(["extra"]) == 1


def test_the_origin_door_is_left_alone_and_does_not_stop_or_fail_the_check(world, capsys):
    """Step 6 part 1 (b): once setup_origin_door.py's rule is there, the check still runs, never revokes it, and does not
    count it as left open."""
    door = world.door()
    kept = dict(world.rules[door])
    code, out = world.go(capsys)
    assert code == 0 and "Z CHECKED:" in out and world.rules == {door: kept}
    assert "no rule for the port is listed but the origin door, which stays)" in out
    assert all(door not in c for c in world.changes()) and len(world.changes()) == 2      # its own rule made and removed
    # with an interrupted check's rule beside the door: that one is removed first, the door stays
    old = world.rule(served.MARK, "198.51.100.77/32")
    code, out = world.go(capsys)
    assert code == 0 and f"a rule of an earlier, interrupted check is there ({old})" in out and world.rules == {door: kept}


@pytest.mark.parametrize("bend", [
    lambda w: w.door(low=8000, high=9000),                       # the mark on a wider range
    lambda w: w.door(high=9000),                                 # the mark on a range that starts at the port
    lambda w: w.door(low=8000),                                  # and on one that ends at it
    lambda w: w.door(prefix="pl-0another"),                      # the mark on another list
    lambda w: w.door(CidrIpv4="0.0.0.0/0"),                      # the mark on a rule that also names addresses
    lambda w: w.door(IsEgress=True) and w.rule("someone else's"),
])
def test_a_rule_with_the_doors_mark_that_is_not_exactly_the_door_is_foreign(world, capsys, bend):
    bend(world)
    code, out = world.go(capsys)
    assert code == 1 and "by a rule this check did not make" in out and "nothing was changed" in out and world.changes() == []


def test_a_door_that_appears_during_the_check_is_reported_and_not_removed(world, capsys):
    made = {}
    world.during = lambda: made.setdefault("door", world.door())
    code, out = world.go(capsys)
    assert code == 1 and "STILL OPEN or not shown closed" in out and f"{made['door']} (still listed for the port)" in out
    assert made["door"] in world.rules and all(made["door"] not in c for c in world.changes())


@pytest.mark.parametrize("drift, clean", [
    (lambda r: r.update(FromPort=8000, ToPort=9000), False),             # the same rule id, modified in place: wider ports
    (lambda r: (r.pop("PrefixListId"), r.update(CidrIpv4="0.0.0.0/0")), False),   # its source replaced by everyone
    (lambda r: r.update(Description=served.MARK), False),                # its description changed to the check's own mark
    (lambda r: r.update(Tags=[{"Key": "note", "Value": "x"}]), True),    # something that is no part of the door
    (lambda r: None, True),
])
def test_a_door_modified_in_place_during_the_check_is_reported_and_never_revoked(world, capsys, drift, clean):
    """The door is left out of a listing only while that listing still shows the exact door."""
    door = world.door()
    world.during = lambda: drift(world.rules[door])
    code, out = world.go(capsys)
    assert door in world.rules and all(door not in c for c in world.changes())          # never revoked, whatever it became
    if clean:
        assert code == 0 and "Z CHECKED:" in out
    else:
        assert code == 1 and "Z CHECKED:" not in out and f"{door} (still listed for the port)" in out and "STILL OPEN or not shown closed" in out


def test_a_door_that_became_this_machines_address_is_not_taken_away_by_a_removal_by_address(world, capsys):
    """The door is read, then modified in place to this machine's /32; the check's create
    is answered "duplicate" and made nothing. No removal by address is sent: it would remove the door."""
    door = world.door()
    real = world.aws

    def modified_before_the_create(*args):
        if list(args[:2]) == ["ec2", "authorize-security-group-ingress"]:
            world.rules[door].pop("PrefixListId", None)
            world.rules[door]["CidrIpv4"] = f"{ME}/32"
            return said("InvalidPermission.Duplicate", "AuthorizeSecurityGroupIngress")
        return real(*args)
    served.authorize_once = modified_before_the_create
    code, out = world.go(capsys)
    assert code == 1 and door in world.rules and world.changes() == []                 # nothing was revoked, by id or by address
    assert "STILL OPEN or not shown closed" in out and f"{door} (still listed for the port)" in out and "NOT by address: the origin door" in out


@pytest.mark.parametrize("how", ["lost", "noid", "limited"])
def test_with_the_door_there_an_unclear_create_is_settled_by_its_own_marked_rule_or_stays_open(world, capsys, how):
    door = world.door()
    world.authorize = how
    code, out = world.go(capsys)                       # the made rule is listed with the check's mark: removed by its id
    assert door in world.rules and len(world.rules) == 1 and all("--cidr" not in c for c in world.changes())
    hidden = World()
    hidden.authorize, d2 = how, hidden.door()
    served.aws_.aws, real = hidden.aws, hidden.aws

    def never_listed(*args):
        answer = real(*args)
        if list(args[:2]) == ["ec2", "authorize-security-group-ingress"]:
            hidden.hidden.update(r for r in hidden.rules if r != d2)
        return answer
    served.authorize_once = never_listed
    code, out = hidden.go(capsys)                      # never listed: no removal by address, so it says STILL OPEN
    assert code == 1 and "its making was not ruled out, and no removal of it was confirmed" in out and "NOT by address" in out
    assert d2 in hidden.rules and all("--cidr" not in c for c in hidden.changes())


# --- a caller's bound (REQ-594 part 5, the edge contract v .5) -------------------------------------------------
class Stop(Exception):
    """What a caller's guard raises past its bound."""


def test_a_callers_guard_comes_before_every_read_and_request_but_never_before_the_rules_removal(world, monkeypatch):
    state, unguarded, real = {"fresh": False, "admitted": False}, [], world.aws

    def aws(*args):
        cmd = " ".join(args[:2])
        removal = state["admitted"] and cmd in ("ec2 revoke-security-group-ingress", "ec2 describe-security-group-rules")
        if not state["fresh"] and not removal:
            unguarded.append(cmd)
        state["fresh"], state["admitted"] = False, state["admitted"] or cmd == "ec2 authorize-security-group-ingress"
        return real(*args)

    def step(fn):
        def guarded(*args):
            if not state["fresh"]:
                unguarded.append(getattr(fn, "__name__", "a step"))
            state["fresh"] = False
            return fn(*args)
        return guarded
    monkeypatch.setattr(served.aws_, "aws", aws)
    monkeypatch.setattr(served, "authorize_once", aws)
    code = served.check(connect=step(world.connect), mine=step(lambda: ME), pause=world.sleep, clock=lambda: world.now,
                        guard=lambda: state.update(fresh=True))
    assert code == 0 and unguarded == [] and world.rules == {}


@pytest.mark.parametrize("revoke, said_", [("ok", REMOVED), ("denied", "STILL OPEN")])
def test_a_guard_that_stops_after_the_admission_still_removes_the_rule_or_says_it_is_still_open(world, capsys, revoke, said_):
    world.revoke_by_id = revoke

    def guard():
        if any(c[:2] == ["ec2", "authorize-security-group-ingress"] for c in world.calls):
            raise Stop("the bound passed")
    with pytest.raises(Stop):
        served.check(connect=world.connect, mine=lambda: ME, pause=world.sleep, clock=lambda: world.now, guard=guard)
    assert world.connects == 0 and said_ in capsys.readouterr().out and (world.rules == {}) == (revoke == "ok")


def test_a_guard_that_stops_before_the_admission_changes_nothing(world):
    def guard():
        if any(c[:2] == ["ecs", "describe-tasks"] for c in world.calls):
            raise Stop("the bound passed")
    with pytest.raises(Stop):
        served.check(connect=world.connect, mine=lambda: ME, pause=world.sleep, clock=lambda: world.now, guard=guard)
    assert world.changes() == [] and world.connects == 0 and world.calls[-1][:2] == ["ecs", "describe-tasks"]
