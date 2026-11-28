"""REQ-594 clause 6, the certificate plan's section 9 item 4 (the step 2 cert plan):
make setup-cert ARGS=--check-served reads the certificate the app's task really serves on its TLS port.

For about a minute it admits this machine's own address on 8443 in the task's security group, connects to the
task's public address with the name app.testrobin.ai, lets Python's TLS verify the chain, the name and the dates
against this machine's trust store, compares the served certificate with the one the certificate function
recorded as stored (its serial and its end; the stored key is never read), expects the app's 403 for a request
without the origin header, and removes the rule again.

The rules it keeps:
- Nothing is changed before everything that can be read has been read: the security group, its rules for the port,
  the one running task and its address, the function's record, this machine's address.
- The rule this check makes carries its own description. A rule for the port that is not this check's stops it
  before anything changes; one of its own from an interrupted run is removed first.
- The rule is removed whatever happens, by its own id and then by looking: after the removal the group's rules
  are read again, and only "no rule for the port is left" counts as removed. A removal that cannot be shown ends
  with STILL OPEN, the exact command, and a failure.
- The app refuses every request without the origin header, so the open minute exposes nothing new; the check
  shows that too (the 403), and fails when the answer is anything else.
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import datetime
import importlib.util
import ipaddress
import json
import socket
import ssl
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("cutover_barrier", HERE / "cutover_barrier.py")
aws_ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(aws_)                      # its aws(), asked(), code_of(), first_line(), described()
Refused = aws_.Refused
REGION, PROJECT = aws_.REGION, aws_.PROJECT
NAME = "app.testrobin.ai"
PORT = 8443
GROUP = f"{PROJECT}-task-sg"
TABLE = f"{PROJECT}-lifecycle"
MARK = "REQ-594 make setup-cert --check-served: this machine, for one minute"
TRIES, PAUSE = 12, 5.0                              # a new rule takes a few seconds to take effect


def say(text):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%SZ} {text}", flush=True)


def group_id():
    found = aws_.asked("the task's security group", "ec2", "describe-security-groups", "--filters",
                       f"Name=group-name,Values={GROUP}").get("SecurityGroups")
    if not isinstance(found, list) or len(found) != 1 or not str(found[0].get("GroupId", "")).startswith("sg-"):
        raise Refused("the task's security group did not read as exactly one group")
    return found[0]["GroupId"]


def port_rules(group):
    """[(rule id, description, source)] of the group's inbound rules that reach the TLS port."""
    answer = aws_.asked("the security group's rules", "ec2", "describe-security-group-rules", "--filters",
                        f"Name=group-id,Values={group}")
    rules = answer.get("SecurityGroupRules")
    if not isinstance(rules, list) or answer.get("NextToken"):
        raise Refused("the security group's rules are not whole")
    found = []
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("IsEgress"), bool) or not str(rule.get("SecurityGroupRuleId", "")).startswith("sgr-"):
            raise Refused("the security group's rules hold an entry that cannot be read")
        low, high = rule.get("FromPort"), rule.get("ToPort")
        covers = rule.get("IpProtocol") == "-1" or (isinstance(low, int) and isinstance(high, int) and low <= PORT <= high)
        if not rule["IsEgress"] and covers:
            source = rule.get("CidrIpv4") or rule.get("CidrIpv6") or rule.get("PrefixListId") or (rule.get("ReferencedGroupInfo") or {}).get("GroupId")
            found.append((rule["SecurityGroupRuleId"], rule.get("Description"), str(source)))
    return found


def task_address(account):
    """The public address of the service's one running task."""
    listed = aws_.asked("the service's tasks", "ecs", "list-tasks", "--cluster", PROJECT, "--service-name", PROJECT,
                        "--desired-status", "RUNNING").get("taskArns")
    if not isinstance(listed, list) or len(listed) != 1 or not aws_.task_form(account).fullmatch(str(listed[0])):
        raise Refused(f"the service does not show exactly one running task ({len(listed) if isinstance(listed, list) else 'unreadable'}); "
                      "run this when a deployment has completed")
    tasks, failures = aws_.described(listed)
    task = tasks.get(listed[0]) or {}
    if failures or task.get("lastStatus") != "RUNNING":
        raise Refused(f"the service's task is not running (last status {task.get('lastStatus')})")
    interfaces = [d.get("value") for a in task.get("attachments") or [] if isinstance(a, dict)
                  for d in a.get("details") or [] if isinstance(d, dict) and d.get("name") == "networkInterfaceId"]
    if len(interfaces) != 1 or not str(interfaces[0]).startswith("eni-"):
        raise Refused("the task's network interface did not read as one")
    found = aws_.asked("the task's network interface", "ec2", "describe-network-interfaces", "--network-interface-ids",
                       interfaces[0]).get("NetworkInterfaces")
    address = ((found[0].get("Association") or {}).get("PublicIp") if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else None)
    try:
        if not ipaddress.IPv4Address(address).is_global:
            raise ValueError
    except (ValueError, TypeError):
        raise Refused("the task's public address did not read as one") from None
    return listed[0], address


def stored_record():
    """What the certificate function recorded of the stored production certificate: its serial and its end."""
    rc, out, err = aws_.aws("dynamodb", "get-item", "--table-name", TABLE, "--key", '{"pk": {"S": "cert"}}', "--consistent-read",
                            "--projection-expression", "#r", "--expression-attribute-names", '{"#r": "record"}', "--output", "json")
    if rc != 0:
        raise Refused(f"the certificate function's record could not be read ({aws_.first_line(err)})")
    try:
        record = json.loads(json.loads(out)["Item"]["record"]["S"])["production"]
        serial, end = int(record["serial"], 16), datetime.datetime.fromisoformat(record["not_after"].replace("Z", "+00:00"))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Refused("the certificate function has no readable record of a stored production certificate") from None
    if end.tzinfo is None:
        raise Refused("the recorded end of the stored certificate names no time zone")
    return serial, end


def my_address():
    """This machine's public IPv4 address, as AWS's own echo service sees it."""
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as answer:
        return answer.read(64).decode("ascii", "replace").strip()


def served(address):
    """(serial, end, the status of a request without the origin header) from the task itself. The handshake verifies
    the chain, the name and the dates against this machine's trust store; a failure of it is raised."""
    context = ssl.create_default_context()
    with socket.create_connection((address, PORT), timeout=10) as raw, context.wrap_socket(raw, server_hostname=NAME) as tls:
        cert = tls.getpeercert()
        tls.sendall(f"GET /health HTTP/1.1\r\nHost: {NAME}\r\nConnection: close\r\n\r\n".encode("ascii"))
        head = tls.recv(64).decode("ascii", "replace")
    status = head.split(" ")[1] if head.startswith("HTTP/") and len(head.split(" ")) > 2 else head[:20]
    end = datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), datetime.timezone.utc)
    return int(cert["serialNumber"], 16), end, status


def close(group, rule_id):
    """The check's rule, gone: by its id when known, then every rule of the port that carries the check's mark; then
    the group's rules are read again. True only when that reading shows no rule for the port."""
    try:
        marked = [rid for rid, description, _ in port_rules(group) if description == MARK]
    except Refused:
        marked = []
    for rid in sorted(set(marked) | ({rule_id} if rule_id else set())):
        aws_.aws("ec2", "revoke-security-group-ingress", "--group-id", group, "--security-group-rule-ids", rid)
    try:
        return port_rules(group) == []
    except Refused:
        return False


def check(connect=served, mine=my_address, pause=time.sleep):
    account = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    group = group_id()
    before = port_rules(group)
    foreign = [(rid, source) for rid, description, source in before if description != MARK]
    if foreign:
        raise Refused(f"the task's security group already admits the TLS port by a rule this check did not make "
                      f"({', '.join(f'{rid} from {source}' for rid, source in foreign)}); nothing was changed")
    task, address = task_address(account)
    serial, end = stored_record()
    try:
        me = str(ipaddress.IPv4Address(mine()))
        if not ipaddress.IPv4Address(me).is_global:
            raise ValueError
    except Exception:
        raise Refused("this machine's public address could not be read as one; nothing was changed") from None
    if before:
        say(f"a rule of an earlier, interrupted check is there ({', '.join(rid for rid, _, _ in before)}); it is removed first")
        if not close(group, None):
            raise Refused("the earlier check's rule could not be shown removed; nothing else was changed")
    say(f"the task {task.rsplit('/', 1)[1]} at {address}; the stored certificate's serial ends in ...{format(serial, 'x')[-8:]}, valid to {end:%Y-%m-%d}")
    rule_id, problem, result = None, None, None
    try:
        rc, out, err = aws_.aws("ec2", "authorize-security-group-ingress", "--group-id", group, "--ip-permissions", json.dumps([{
            "IpProtocol": "tcp", "FromPort": PORT, "ToPort": PORT, "IpRanges": [{"CidrIp": f"{me}/32", "Description": MARK}]}]),
            "--output", "json")
        if rc != 0:
            raise Refused(f"the rule for this machine could not be made ({aws_.first_line(err)})")
        try:
            rule_id = json.loads(out)["SecurityGroupRules"][0]["SecurityGroupRuleId"]
        except (ValueError, KeyError, IndexError, TypeError):
            rule_id = None                           # made, its id not read: the mark finds it
        say(f"admitted {me}/32 on {PORT} for this check")
        last = None
        for _ in range(TRIES):
            try:
                result = connect(address)
                break
            except ssl.SSLError as refused:           # the certificate itself: no retry makes it better
                raise Refused(f"the served certificate does not verify for {NAME} against this machine's trust store ({type(refused).__name__}: {getattr(refused, 'verify_message', None) or getattr(refused, 'reason', None) or refused})") from None
            except OSError as slow:
                last = slow
                pause(PAUSE)
        if result is None:
            raise Refused(f"the task's TLS port did not answer ({type(last).__name__})")
    except Refused as refused:
        problem = refused
    finally:
        closed = close(group, rule_id)
        say("the rule is removed again (read back: no rule for the port is left)" if closed else
            f"STILL OPEN or not shown closed: the rule for {me}/32 on {PORT} in {group}. Remove it: aws ec2 revoke-security-group-ingress "
            f"--group-id {group} --protocol tcp --port {PORT} --cidr {me}/32 --region {REGION}; then run this again")
    if problem is not None:
        raise problem
    if not closed:
        raise Refused("the check's rule was not shown removed")
    got_serial, got_end, status = result
    say(f"served: verified for {NAME} (chain, name and dates); serial ...{format(got_serial, 'x')[-8:]}, valid to {got_end:%Y-%m-%d}; "
        f"a request without the origin header was answered {status}")
    if got_serial != serial or got_end != end:
        raise Refused("the served certificate is not the stored one (another serial or end): the task started before the stored "
                      "pair was renewed, or another pair was served; a new task reads the stored pair")
    if status != "403":
        raise Refused(f"a request without the origin header was answered {status}, not 403: the app's origin check does not hold on this port")
    say("CHECKED: the task serves the stored certificate, it verifies for the name, and the port refuses a request without the origin header")
    return 0


def main(argv):
    if argv:
        print("usage: check_served_cert.py   (make setup-cert ARGS=--check-served)", file=sys.stderr)
        return 1
    try:
        return check()
    except Refused as refused:
        say(f"NOT CHECKED: {refused}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
