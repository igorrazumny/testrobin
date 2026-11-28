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
        self.revoke_by_id = self.revoke_by_cidr = "ok"   # ok | denied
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
            return 0, json.dumps({"Return": True, "SecurityGroupRules": [{"SecurityGroupRuleId": rid}] if self.authorize == "ok" else []}), ""
        if cmd == "ec2 revoke-security-group-ingress":
            if "--security-group-rule-ids" in args:
                if self.revoke_by_id == "denied":
                    return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
                gone = self.rules.pop(after("--security-group-rule-ids"), None)
                return (0, json.dumps({"Return": True}), "") if gone else said("InvalidSecurityGroupRuleId.NotFound", "RevokeSecurityGroupIngress")
            if self.revoke_by_cidr == "denied":
                return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
            match = [rid for rid, r in self.rules.items() if r["CidrIpv4"] == after("--cidr") and r["FromPort"] == int(after("--port")) == r["ToPort"]]
            for rid in match:
                del self.rules[rid]
            return (0, json.dumps({"Return": True}), "") if match else said("InvalidPermission.NotFound", "RevokeSecurityGroupIngress")
        raise AssertionError(f"unexpected call: {args}")

    def connect(self, address, seconds):
        self.connects += 1
        assert address == TASK_IP and 0 < seconds <= 10
        assert any(r["CidrIpv4"] == f"{ME}/32" and r["Description"] == served.MARK for r in self.rules.values())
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
    assert f"STILL OPEN or not shown closed in sg-0task: {ME}/32 (its making was not confirmed, and no removal of it was confirmed either)" in out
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
