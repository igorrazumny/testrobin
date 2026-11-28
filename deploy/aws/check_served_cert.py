"""REQ-594 clause 6, the certificate plan's section 9 item 4 (the step 2 cert plan):
make setup-cert ARGS=--check-served reads the certificate the app's task really serves on its TLS port.

It admits this machine's own address on 8443 in the task's security group, connects to the task's public address
with the name app.testrobin.ai, lets Python's TLS verify the chain, the name and the dates against the trust store
of the interpreter that runs it (named in its output), compares the served certificate, byte for byte, with the
first certificate of the pair that is stored now, expects the app's 403 for a request without the origin header,
and removes the rule again.

The rules it keeps:
- Nothing is changed before everything that can be read has been read: the security group, its rules for the port,
  the one running task and its address, the stored pair's revision and its certificate, this machine's address.
- The reference is the stored pair itself, not a record about it: the pair is read once, in this process's memory,
  only its first certificate is kept (as a SHA-256 of its DER form), and the key is never printed, written or
  kept. The pair's revision is read before and after the check; a pair that changed meanwhile fails the check.
  (The certificate function can store a new pair and fail to write its record.)
- A rule for the port that is not this check's stops it before anything changes.
- What was seen or made is never forgotten: every rule id the check saw with its mark or got from its own
  create stays known to the end and is revoked by id, whatever later listings show, and each revoke's own answer is
  read. A create whose answer was lost or gave no id leaves a rule that may exist without a known id: it is revoked
  by its address and port, and only AWS's answer that it removed a rule settles it. A listing that shows nothing
  proves nothing by itself. Whatever stays unsettled after the bounded tries ends with STILL OPEN, every id and
  command, and a failure.
- The connection has one deadline (CONNECT_SECONDS) for all its tries; the removal has its own bounded tries.
- The app refuses every request without the origin header, so the open time exposes nothing new; the check shows
  that too (the 403, read as a whole status line), and fails when the answer is anything else.
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import datetime
import importlib.util
import ipaddress
import hashlib
import json
import re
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
PAIR = f"/{PROJECT}/ORIGIN_TLS_PAIR"
MARK = "REQ-594 make setup-cert --check-served: this machine, during the check"
CONNECT_SECONDS, PAUSE = 60.0, 5.0                  # one deadline for every try to connect; a new rule takes a few seconds
RECONCILE, RECONCILE_PAUSE = 4, 5.0                 # looks at the group's rules while the removal is settled
LEAF = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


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


def pair_revision():
    """The stored pair's revision, without its value: (version, modified)."""
    found = aws_.asked("the stored pair's metadata", "ssm", "describe-parameters", "--parameter-filters",
                       f"Key=Name,Option=Equals,Values={PAIR}")
    entries = found.get("Parameters")
    if not isinstance(entries, list) or found.get("NextToken") or len(entries) != 1 or not isinstance(entries[0], dict):
        raise Refused("the stored TLS pair's metadata did not read as exactly one parameter")
    one = entries[0]
    version = one.get("Version")
    if one.get("Name") != PAIR or one.get("Type") != "SecureString" or isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise Refused("the stored TLS pair's metadata is not that of the pair")
    return version, json.dumps(one.get("LastModifiedDate"))


def stored_leaf():
    """The SHA-256 of the stored pair's first certificate (DER). The pair is read into this process only; nothing of
    it but that hash leaves this function, and no error names any part of it."""
    rc, out, err = aws_.aws("ssm", "get-parameter", "--name", PAIR, "--with-decryption", "--query", "Parameter.Value", "--output", "text")
    if rc != 0:
        raise Refused(f"the stored TLS pair could not be read ({aws_.first_line(err)})")
    found = LEAF.search(out)
    del out
    try:
        der = ssl.PEM_cert_to_DER_cert(found.group(0))
    except Exception:
        raise Refused("the stored TLS pair holds no readable certificate") from None
    if len(der) < 64:
        raise Refused("the stored TLS pair holds no readable certificate")
    return hashlib.sha256(der).hexdigest()


def my_address():
    """This machine's public IPv4 address, as AWS's own echo service sees it."""
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as answer:
        return answer.read(64).decode("ascii", "replace").strip()


def status_line(read):
    """The whole first line of an HTTP answer from `read(n)`, however it arrives; at most 4 KB."""
    got = b""
    while b"\r\n" not in got and len(got) < 4096:
        more = read(1024)
        if not more:
            break
        got += more
    line = got.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = line.split(" ")
    return parts[1] if b"\r\n" in got and line.startswith("HTTP/") and len(parts) >= 2 else f"no status line ({line[:20]!r})"


def served(address, seconds=10.0):
    """(SHA-256 of the served certificate's DER, its end, the status of a request without the origin header) from the
    task itself. The handshake verifies the chain, the name and the dates; a failure of it is raised."""
    context = ssl.create_default_context()
    with socket.create_connection((address, PORT), timeout=seconds) as raw, context.wrap_socket(raw, server_hostname=NAME) as tls:
        der, cert = tls.getpeercert(binary_form=True), tls.getpeercert()
        tls.sendall(f"GET /health HTTP/1.1\r\nHost: {NAME}\r\nConnection: close\r\n\r\n".encode("ascii"))
        status = status_line(tls.recv)
    end = datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), datetime.timezone.utc)
    return hashlib.sha256(der).hexdigest(), end, status


def revoke(group, *spec):
    """One removal, by its own answer: "removed", "absent" (AWS says there is no such rule) or the failure's line."""
    rc, _, err = aws_.aws("ec2", "revoke-security-group-ingress", "--group-id", group, *spec)
    if rc == 0:
        return "removed"
    code = aws_.code_of(err, "RevokeSecurityGroupIngress")
    return "absent" if code in ("InvalidPermission.NotFound", "InvalidSecurityGroupRuleId.NotFound") else aws_.first_line(err)


def close(group, known, cidr, pause=time.sleep):
    """Settle the check's rules; {what is not settled: why}, empty when all is. `known` is the set of rule ids the
    check saw with its mark or made: it only grows, and every id in it is revoked by id until its own revoke says
    removed or absent. `cidr` is the address of a rule that may exist without a known id (a create that was not
    confirmed), or None: only a revoke by address that answers "removed", or a marked rule for it found and revoked
    by id, settles that. Listings are looked at to find more of the check's rules, never to prove there are none."""
    answers, uncertain, listed = {}, cidr is not None, None
    for look in range(RECONCILE):
        for rid in sorted(known):
            if answers.get(rid) not in ("removed", "absent"):
                answers[rid] = revoke(group, "--security-group-rule-ids", rid)
        try:
            listed = port_rules(group)
        except Refused:
            listed = None
        for rid, description, source in listed or []:
            if description == MARK and rid not in known:
                known.add(rid)
                answers[rid] = revoke(group, "--security-group-rule-ids", rid)
                if source == cidr and answers[rid] == "removed":
                    uncertain = False
        if uncertain and revoke(group, "--protocol", "tcp", "--port", str(PORT), "--cidr", cidr) == "removed":
            uncertain = False
        if look < RECONCILE - 1 and (uncertain or listed is None or listed or any(a not in ("removed", "absent") for a in answers.values())):
            pause(RECONCILE_PAUSE)
        elif not (uncertain or listed is None or listed):
            break
    open_ = {rid: answer for rid, answer in answers.items() if answer not in ("removed", "absent")}
    if uncertain:
        open_[cidr] = "its making was not confirmed, and no removal of it was confirmed either"
    if listed is None:
        open_["the group's rules"] = "could not be read after the removal"
    elif listed:
        open_.update({rid: "still listed for the port" for rid, _, _ in listed if rid not in open_})
    return open_


def still_open(group, me, open_):
    return (f"STILL OPEN or not shown closed in {group}: " + "; ".join(f"{what} ({why})" for what, why in sorted(open_.items()))
            + f". Remove by id: aws ec2 revoke-security-group-ingress --group-id {group} --security-group-rule-ids <id> --region {REGION}; "
              f"by address: aws ec2 revoke-security-group-ingress --group-id {group} --protocol tcp --port {PORT} --cidr {me}/32 --region {REGION}; "
              "then run this again")


def check(connect=served, mine=my_address, pause=time.sleep, clock=time.monotonic):
    account = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    group = group_id()
    before = port_rules(group)
    foreign = [(rid, source) for rid, description, source in before if description != MARK]
    if foreign:
        raise Refused(f"the task's security group already admits the TLS port by a rule this check did not make "
                      f"({', '.join(f'{rid} from {source}' for rid, source in foreign)}); nothing was changed")
    task, address = task_address(account)
    revision = pair_revision()
    leaf = stored_leaf()
    try:
        me = str(ipaddress.IPv4Address(mine()))
        if not ipaddress.IPv4Address(me).is_global:
            raise ValueError
    except Exception:
        raise Refused("this machine's public address could not be read as one; nothing was changed") from None
    known = {rid for rid, _, _ in before}             # every rule of this check ever seen or made; it only grows
    if known:
        say(f"a rule of an earlier, interrupted check is there ({', '.join(sorted(known))}); it is removed first")
        left = close(group, known, None, pause)
        if left:
            raise Refused(still_open(group, me, left) + ". Nothing else was changed")
    paths = ssl.get_default_verify_paths()
    say(f"the task {task.rsplit('/', 1)[1]} at {address}; the stored pair is version {revision[0]}, modified {revision[1]}; its certificate's "
        f"SHA-256 ends in ...{leaf[-12:]}; trust store: {paths.cafile or paths.capath or 'the interpreter default'}")
    cidr, problem, result = None, None, None
    try:
        rc, out, err = aws_.aws("ec2", "authorize-security-group-ingress", "--group-id", group, "--ip-permissions", json.dumps([{
            "IpProtocol": "tcp", "FromPort": PORT, "ToPort": PORT, "IpRanges": [{"CidrIp": f"{me}/32", "Description": MARK}]}]),
            "--output", "json")
        try:
            known.add(json.loads(out)["SecurityGroupRules"][0]["SecurityGroupRuleId"])
        except (ValueError, KeyError, IndexError, TypeError):
            # no id: unless AWS itself refused the create by a code of its own, a rule may exist that is known only by its address
            cidr = None if rc != 0 and aws_.code_of(err, "AuthorizeSecurityGroupIngress") else f"{me}/32"
        if rc != 0:
            raise Refused(f"the rule for this machine could not be made, or its making was not confirmed ({aws_.first_line(err)})")
        say(f"admitted {me}/32 on {PORT} for this check")
        last, deadline = None, clock() + CONNECT_SECONDS
        while result is None and clock() < deadline:
            try:
                result = connect(address, max(1.0, min(10.0, deadline - clock())))
            except ssl.SSLError as refused:           # the certificate itself: no retry makes it better
                raise Refused(f"the served certificate does not verify for {NAME} against this machine's trust store ({type(refused).__name__}: {getattr(refused, 'verify_message', None) or getattr(refused, 'reason', None) or refused})") from None
            except OSError as slow:
                last = slow
                pause(min(PAUSE, max(0.0, deadline - clock())))
        if result is None:
            raise Refused(f"the task's TLS port did not answer within {CONNECT_SECONDS:.0f} s ({type(last).__name__})")
    except Refused as refused:
        problem = refused
    finally:
        left = close(group, known, cidr, pause)
        say("the rule is removed again (each removal answered by AWS; no rule for the port is listed)" if not left else still_open(group, me, left))
    if problem is not None:
        raise problem
    if left:
        raise Refused("the check's rule was not shown removed")
    got, got_end, status = result
    say(f"served: verified for {NAME} (chain, name and dates); its SHA-256 ends in ...{got[-12:]}, valid to {got_end:%Y-%m-%d}; "
        f"a request without the origin header was answered {status}")
    if pair_revision() != revision:
        raise Refused("the stored TLS pair changed during the check; run this again")
    if got != leaf:
        raise Refused("the served certificate is not the stored pair's: the task started before the stored pair was renewed, or serves "
                      "another; a new task reads the stored pair")
    if status != "403":
        raise Refused(f"a request without the origin header was answered {status}, not 403: the app's origin check does not hold on this port")
    say("CHECKED: the task serves the certificate of the pair stored now, it verifies for the name, and the port refuses a request without the origin header")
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
