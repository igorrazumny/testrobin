"""REQ-594 clause 6 (certificate plan section 9 item 4): make setup-cert ARGS=--check-served.

deploy/aws/check_served_cert.py is loaded as it is; the aws command is a world that answers as the CLI prints
(a security group with its rules, one service task with its interface, the certificate function's record), and
the TLS connection and this machine's address are given to check() as functions.
"""
import datetime
import importlib.util
import json
import ssl
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "123456789012"
TASK = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/testrobin/{'9c' * 16}"
END = datetime.datetime(2027, 2, 18, 12, 52, 36, tzinfo=datetime.timezone.utc)
SERIAL = 0x6A1F7C22B85F594E0CE1901BDDA77DED4E2
ME, TASK_IP = "203.0.113.7".replace("203.0.113", "8.8.4"), "18.117.5.9"


def load():
    spec = importlib.util.spec_from_file_location("check_served_cert", ROOT / "deploy" / "aws" / "check_served_cert.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


served = load()


def said(code, operation):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: refused\n"


class World:
    def __init__(self):
        self.rules, self.calls, self.fail, self.next_rule = {}, [], {}, 1          # rule id -> rule
        self.tasks = [TASK]
        self.last, self.public = "RUNNING", TASK_IP
        self.record = {"production": {"serial": format(SERIAL, "x"), "not_after": END.isoformat()}}
        self.lose_authorize = self.keep_rules = False
        self.connects, self.answer = 0, (SERIAL, END, "403")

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
            return answer.pop(0) if isinstance(answer, list) and answer else (answer if not isinstance(answer, list) else self._real(cmd, args, after))
        return self._real(cmd, args, after)

    def _real(self, cmd, args, after):
        if cmd == "sts get-caller-identity":
            return 0, json.dumps({"Account": ACCOUNT}), ""
        if cmd == "ec2 describe-security-groups":
            return 0, json.dumps({"SecurityGroups": [{"GroupId": "sg-0task"}]}), ""
        if cmd == "ec2 describe-security-group-rules":
            return 0, json.dumps({"SecurityGroupRules": list(self.rules.values())}), ""
        if cmd == "ecs list-tasks":
            assert after("--service-name") == "testrobin" and after("--desired-status") == "RUNNING"
            return 0, json.dumps({"taskArns": self.tasks}), ""
        if cmd == "ecs describe-tasks":
            return 0, json.dumps({"tasks": [{"taskArn": TASK, "lastStatus": self.last, "attachments": [
                {"type": "ElasticNetworkInterface", "details": [{"name": "subnetId", "value": "subnet-a"}, {"name": "networkInterfaceId", "value": "eni-0abc"}]}]}],
                "failures": []}), ""
        if cmd == "ec2 describe-network-interfaces":
            return 0, json.dumps({"NetworkInterfaces": [{"Association": {"PublicIp": self.public} if self.public else {}}]}), ""
        if cmd == "dynamodb get-item":
            return 0, (json.dumps({"Item": {"record": {"S": json.dumps(self.record)}}}) if self.record is not None else ""), ""
        if cmd == "ec2 authorize-security-group-ingress":
            perm = json.loads(after("--ip-permissions"))[0]
            rid = self.rule(perm["IpRanges"][0]["Description"], perm["IpRanges"][0]["CidrIp"], perm["FromPort"], perm["ToPort"])
            return (1, "", "TimeoutExpired") if self.lose_authorize else (0, json.dumps({"Return": True, "SecurityGroupRules": [{"SecurityGroupRuleId": rid}]}), "")
        if cmd == "ec2 revoke-security-group-ingress":
            if self.keep_rules:
                return said("UnauthorizedOperation", "RevokeSecurityGroupIngress")
            self.rules.pop(after("--security-group-rule-ids"), None)
            return 0, json.dumps({"Return": True}), ""
        raise AssertionError(f"unexpected call: {args}")

    def connect(self, address):
        self.connects += 1
        assert address == TASK_IP and any(r["CidrIpv4"] == f"{ME}/32" and r["Description"] == served.MARK for r in self.rules.values())
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def go(self, capsys, mine=lambda: ME):
        try:
            code = served.check(connect=self.connect, mine=mine, pause=lambda s: None)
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


def test_the_served_certificate_is_checked_and_the_rule_is_gone_again(world, capsys):
    code, out = world.go(capsys)
    assert code == 0 and "CHECKED: the task serves the stored certificate" in out and world.rules == {}
    made = [c for c in world.calls if c[:2] == ["ec2", "authorize-security-group-ingress"]]
    perm = json.loads(made[0][made[0].index("--ip-permissions") + 1])
    assert len(made) == 1 and perm == [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": f"{ME}/32", "Description": served.MARK}]}]
    order = [" ".join(c[:2]) for c in world.calls]
    first_change = order.index("ec2 authorize-security-group-ingress")     # every read comes before the first change
    assert {"ec2 describe-security-group-rules", "ecs describe-tasks", "ec2 describe-network-interfaces", "dynamodb get-item"} <= set(order[:first_change])
    assert order[-1] == "ec2 describe-security-group-rules" and "the rule is removed again (read back" in out
    assert not [c for c in world.calls if "--with-decryption" in c or c[:2] == ["ssm", "get-parameter"]]     # the stored key is never read


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.rule("someone else's"), "by a rule this check did not make"),
    (lambda w: w.rule(None, low=0, high=65535), "by a rule this check did not make"),
    (lambda w: w.rule("all protocols", protocol="-1", low=-1, high=-1), "by a rule this check did not make"),
    (lambda w: w.tasks.clear(), "does not show exactly one running task (0)"),
    (lambda w: w.tasks.append(TASK.replace("9c", "8b")), "does not show exactly one running task (2)"),
    (lambda w: setattr(w, "last", "PENDING"), "the service's task is not running (last status PENDING)"),
    (lambda w: setattr(w, "public", None), "the task's public address did not read as one"),
    (lambda w: setattr(w, "public", "10.0.0.5"), "the task's public address did not read as one"),
    (lambda w: setattr(w, "record", None), "no readable record of a stored production certificate"),
    (lambda w: setattr(w, "record", {"staging": {}}), "no readable record of a stored production certificate"),
    (lambda w: w.fail.update({"ec2 describe-security-group-rules": said("UnauthorizedOperation", "DescribeSecurityGroupRules")}), "the security group's rules could not be read"),
    (lambda w: w.fail.update({"ec2 describe-security-group-rules": (0, json.dumps({"SecurityGroupRules": [], "NextToken": "more"}), "")}), "the security group's rules are not whole"),
    (lambda w: w.fail.update({"dynamodb get-item": said("AccessDeniedException", "GetItem")}), "the certificate function's record could not be read"),
])
def test_whatever_cannot_be_read_or_is_not_as_expected_changes_nothing(world, capsys, bend, why):
    bend(world)
    before = dict(world.rules)
    code, out = world.go(capsys)
    assert code == 1 and why in out and world.changes() == [] and world.rules == before and world.connects == 0


@pytest.mark.parametrize("mine", [lambda: "not an address", lambda: "10.1.2.3", lambda: "2001:db8::1", lambda: (_ for _ in ()).throw(OSError("offline"))])
def test_an_address_of_this_machine_that_is_not_a_public_ipv4_changes_nothing(world, capsys, mine):
    code, out = world.go(capsys, mine=mine)
    assert code == 1 and "this machine's public address could not be read as one; nothing was changed" in out and world.changes() == []


def test_a_rule_an_interrupted_check_left_is_removed_first(world, capsys):
    left = world.rule(served.MARK, "198.51.100.77/32")
    code, out = world.go(capsys)
    assert code == 0 and f"a rule of an earlier, interrupted check is there ({left}); it is removed first" in out and world.rules == {}


@pytest.mark.parametrize("answer, why", [
    (ssl.SSLCertVerificationError("certificate verify failed: Hostname mismatch"), "the served certificate does not verify for app.testrobin.ai"),
    (ConnectionRefusedError(), "the task's TLS port did not answer (ConnectionRefusedError)"),
    ((SERIAL + 1, END, "403"), "the served certificate is not the stored one"),
    ((SERIAL, END + datetime.timedelta(days=1), "403"), "the served certificate is not the stored one"),
    ((SERIAL, END, "200"), "was answered 200, not 403: the app's origin check does not hold on this port"),
    ((SERIAL, END, "502"), "was answered 502, not 403"),
])
def test_a_certificate_or_an_answer_that_is_not_as_it_must_be_fails_and_the_rule_is_gone(world, capsys, answer, why):
    world.answer = answer
    code, out = world.go(capsys)
    assert code == 1 and why in out and "Z CHECKED:" not in out
    assert world.rules == {} and "the rule is removed again (read back" in out
    assert world.connects == (served.TRIES if isinstance(answer, ConnectionRefusedError) else 1)


def test_a_rule_whose_making_was_not_confirmed_is_found_by_its_mark_and_removed(world, capsys):
    world.lose_authorize = True
    code, out = world.go(capsys)
    assert code == 1 and "the rule for this machine could not be made" in out and world.connects == 0
    assert world.rules == {} and "the rule is removed again (read back" in out


def test_a_rule_that_cannot_be_removed_is_said_with_its_command_and_fails(world, capsys):
    world.keep_rules = True
    code, out = world.go(capsys)
    assert code == 1 and "Z CHECKED:" not in out and len(world.rules) == 1
    assert f"STILL OPEN or not shown closed: the rule for {ME}/32 on 8443 in sg-0task. Remove it: aws ec2 revoke-security-group-ingress" in out
    assert "the check's rule was not shown removed" in out


def test_a_removal_that_cannot_be_read_back_is_not_called_removed(world, capsys):
    ok = lambda: (0, json.dumps({"SecurityGroupRules": list(world.rules.values())}), "")   # noqa: E731
    world.fail["ec2 describe-security-group-rules"] = [ok(), (0, json.dumps({"SecurityGroupRules": []}), ""),
                                                       said("RequestLimitExceeded", "DescribeSecurityGroupRules"), said("RequestLimitExceeded", "DescribeSecurityGroupRules")]
    code, out = world.go(capsys)
    assert code == 1 and "STILL OPEN or not shown closed" in out and "Z CHECKED:" not in out


def test_the_rule_is_removed_when_the_check_is_cut_off(world, capsys):
    world.answer = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        served.check(connect=world.connect, mine=lambda: ME, pause=lambda s: None)
    assert world.rules == {} and "the rule is removed again" in capsys.readouterr().out


def test_the_setup_script_hands_the_check_its_own_argument():
    script = (ROOT / "deploy/aws/setup-cert.sh").read_text()
    assert 'exec python3 -I "$(cd "$(dirname "$0")" && pwd)/check_served_cert.py" ;;' in script and "--check-served" in script.split("usage=")[1].splitlines()[0]
    assert served.main(["extra"]) == 1
