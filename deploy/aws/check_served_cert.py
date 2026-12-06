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
- A rule for the port that is not this check's stops it before anything changes. One exception: the origin door, the
  one rule setup_origin_door.py makes (its mark, CloudFront's address list read live, the port alone). It is left as it
  is, never revoked here, and not counted as open when the check closes. A rule with the door's mark that is not exactly
  the door is foreign like any other.
- What was seen or made is never forgotten: every rule id the check saw with its mark or got from its own
  create stays known to the end and is revoked by id, whatever later listings show, until AWS's answer names the rule
  as removed: an exit status of 0 is not that, and neither is "no such rule" for a rule seen or made a moment ago. A
  create that was not positively refused before anything could be made (a lost answer, no id, a duplicate) leaves a
  rule that may exist without a known id: it is revoked by its address and port, and only an answer that names a
  removed rule settles it. A listing that shows nothing proves nothing by itself. Whatever stays unsettled after the bounded tries ends with STILL OPEN, every id and
  command, and a failure.
- The connection has one deadline (CONNECT_SECONDS) for all its tries and for every step inside a try: connecting,
  the handshake, the request and each read get only what is left of it, and an answer that arrives after it is not
  taken. The removal has its own bounded looks.
- The app refuses every request without the origin header, so the open time exposes nothing new; the check shows
  that too (the 403, read as a whole status line), and fails when the answer is anything else.
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import datetime
import importlib.util
import ipaddress
import hashlib
import json
import os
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
DOOR_MARK = "REQ-594 the origin door: CloudFront to the task on 8443"      # setup_origin_door.py makes that one rule
PREFIX_LIST = "com.amazonaws.global.cloudfront.origin-facing"
CONNECT_SECONDS, PAUSE = 60.0, 5.0                  # one deadline for every try to connect; a new rule takes a few seconds
RECONCILE, RECONCILE_PAUSE = 4, 5.0                 # looks at the group's rules while the removal is settled
# The create is one request (authorize_once). When that one request failed with one of these, it was refused before
# anything could be made. Any other failure (a duplicate, a limit on requests, an internal error, no answer at all)
# leaves it open whether a rule exists.
REFUSED_BEFORE = ("UnauthorizedOperation", "AuthFailure", "InvalidGroup.NotFound", "InvalidGroupId.Malformed",
                  "InvalidParameterValue", "MissingParameter", "RulesPerSecurityGroupLimitExceeded")
LEAF = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


def authorize_once(*args):
    """The create, as exactly one request: (exit status, out, err). The AWS CLI retries a failed request by itself and
    shows only its last attempt, so a refusal could follow an attempt that had made the rule. With one attempt, what the call answers is what happened to that one request.
    It goes through aws_.aws like every other aws call of this file, so that a test which replaces that one function
    has replaced the create too; the retries are off for this call only, and the environment is put back afterwards."""
    kept = {key: os.environ.get(key) for key in ("AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE")}
    os.environ.update(AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
    try:
        return aws_.aws(*args)
    finally:
        for key, value in kept.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def say(text):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%SZ} {text}", flush=True)


def group_id():
    found = aws_.asked("the task's security group", "ec2", "describe-security-groups", "--filters",
                       f"Name=group-name,Values={GROUP}").get("SecurityGroups")
    if not isinstance(found, list) or len(found) != 1 or not str(found[0].get("GroupId", "")).startswith("sg-"):
        raise Refused("the task's security group did not read as exactly one group")
    return found[0]["GroupId"]


def prefix_list():
    """The id of CloudFront's origin-facing address list in this region: exactly one, AWS's own, complete."""
    found = aws_.asked("CloudFront's origin-facing address list", "ec2", "describe-managed-prefix-lists", "--filters",
                       f"Name=prefix-list-name,Values={PREFIX_LIST}").get("PrefixLists")
    one = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
    if (one.get("PrefixListName") != PREFIX_LIST or one.get("OwnerId") != "AWS" or one.get("State") != "create-complete"
            or not str(one.get("PrefixListId", "")).startswith("pl-")):
        raise Refused("CloudFront's origin-facing address list did not read as exactly one complete list of AWS's own")
    return one["PrefixListId"]


def is_door(rule, prefix):
    """Whether a rule, as describe-security-group-rules gives it, is exactly the origin door: inbound, tcp, the TLS port
    alone, from that address list alone, with the door's mark."""
    return (rule.get("IsEgress") is False and rule.get("IpProtocol") == "tcp" and rule.get("FromPort") == PORT
            and rule.get("ToPort") == PORT and rule.get("PrefixListId") == prefix and rule.get("Description") == DOOR_MARK
            and not (rule.get("CidrIpv4") or rule.get("CidrIpv6") or rule.get("ReferencedGroupInfo")))


def inbound(group):
    """The group's inbound rules that reach the TLS port, each as AWS gives it; a listing that is not whole is refused."""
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
            found.append(rule)
    return found


def port_rules(group, door=(frozenset(), None), rules=None):
    """[(rule id, description, source)] of the group's inbound rules that reach the TLS port, without the origin door.
    `door` is (the door's rule ids, the address list) as door_ids() read them before the check changed anything. A rule
    is left out only while it has one of those ids AND is still exactly the door in THIS listing: a rule id can be
    modified in place, and a door that changed is listed like any other rule.
    `rules` is a listing already taken by inbound()."""
    ids, prefix = door
    found = []
    for rule in inbound(group) if rules is None else rules:
        source = rule.get("CidrIpv4") or rule.get("CidrIpv6") or rule.get("PrefixListId") or (rule.get("ReferencedGroupInfo") or {}).get("GroupId")
        if not (rule["SecurityGroupRuleId"] in ids and is_door(rule, prefix)):
            found.append((rule["SecurityGroupRuleId"], rule.get("Description"), str(source)))
    return found


def door_ids(rules, guard=None):
    """(the ids of the rules, in one listing by inbound(), that are exactly the origin door; the address list they were
    judged against). The address list is read only when a rule carries the door's mark; a marked rule that is not exactly
    the door stays foreign to the check. `guard`: check()'s."""
    marked = [rule for rule in rules if rule.get("Description") == DOOR_MARK]
    if not marked:
        return frozenset(), None
    (guard or (lambda: None))()
    prefix = prefix_list()
    return frozenset(rule["SecurityGroupRuleId"] for rule in marked if is_door(rule, prefix)), prefix


def task_address(account, guard=None):
    """The public address of the service's one running task. `guard`: check()'s, before each of its three reads."""
    guard = guard or (lambda: None)
    guard()
    listed = aws_.asked("the service's tasks", "ecs", "list-tasks", "--cluster", PROJECT, "--service-name", PROJECT,
                        "--desired-status", "RUNNING").get("taskArns")
    if not isinstance(listed, list) or len(listed) != 1 or not aws_.task_form(account).fullmatch(str(listed[0])):
        raise Refused(f"the service does not show exactly one running task ({len(listed) if isinstance(listed, list) else 'unreadable'}); "
                      "run this when a deployment has completed")
    guard()
    tasks, failures = aws_.described(listed)
    task = tasks.get(listed[0]) or {}
    if failures or task.get("lastStatus") != "RUNNING":
        raise Refused(f"the service's task is not running (last status {task.get('lastStatus')})")
    interfaces = [d.get("value") for a in task.get("attachments") or [] if isinstance(a, dict)
                  for d in a.get("details") or [] if isinstance(d, dict) and d.get("name") == "networkInterfaceId"]
    if len(interfaces) != 1 or not str(interfaces[0]).startswith("eni-"):
        raise Refused("the task's network interface did not read as one")
    guard()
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


def served(address, left):
    """(SHA-256 of the served certificate's DER, its end, the status of a request without the origin header) from the
    task itself. The handshake verifies the chain, the name and the dates; a failure of it is raised. `left()` is the
    time that remains of the check's one deadline: every blocking step (connect, handshake, send, each read) gets no
    more than that, and a step that would start with none left raises TimeoutError."""
    def budget():
        seconds = left()
        if seconds <= 0:
            raise TimeoutError("the check's deadline has passed")
        return min(10.0, seconds)

    context = ssl.create_default_context()
    with socket.create_connection((address, PORT), timeout=budget()) as raw:
        raw.settimeout(budget())
        with context.wrap_socket(raw, server_hostname=NAME) as tls:
            der, cert = tls.getpeercert(binary_form=True), tls.getpeercert()
            tls.settimeout(budget())
            tls.sendall(f"GET /health HTTP/1.1\r\nHost: {NAME}\r\nConnection: close\r\n\r\n".encode("ascii"))

            def read(n):
                tls.settimeout(budget())
                return tls.recv(n)
            status = status_line(read)
    end = datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), datetime.timezone.utc)
    return hashlib.sha256(der).hexdigest(), end, status


def revoke(group, *spec, only=None):
    """One removal, by what AWS's answer says was done, not by the call's exit status: "removed" only when the answer
    names a rule it revoked and no permission it did not know; otherwise why not. In a default VPC a revoke of a rule
    that is not there exits 0 and lists it as unknown. With `only`, a removal asked
    for by id, the answer must name exactly that id and no other."""
    rc, out, err = aws_.aws("ec2", "revoke-security-group-ingress", "--group-id", group, *spec, "--output", "json")
    if rc != 0:
        code = aws_.code_of(err, "RevokeSecurityGroupIngress")
        return ("AWS says there is no such rule" if code in ("InvalidPermission.NotFound", "InvalidSecurityGroupRuleId.NotFound")
                else aws_.first_line(err))
    try:
        answer = json.loads(out)
        revoked = [r.get("SecurityGroupRuleId") for r in answer.get("RevokedSecurityGroupRules") or [] if isinstance(r, dict)]
        unknown = answer.get("UnknownIpPermissions") or []
    except (ValueError, AttributeError, TypeError):
        return "AWS's answer to the removal could not be read"
    if answer.get("Return") is not True or unknown or not revoked or not all(isinstance(r, str) and r.startswith("sgr-") for r in revoked):
        return "AWS answered without naming a rule it removed"
    if only is not None and revoked != [only]:
        return f"AWS's answer names {', '.join(revoked)}, not the rule asked for"
    return "removed"


def close(group, known, cidr, pause=time.sleep, removed=None, door=(frozenset(), None)):
    """Settle the check's rules; {what is not settled: why}, empty when all is. `known` is the set of rule ids the
    check saw with its mark or made: it only grows, and every id in it is revoked by id, at every look, until its own
    revoke answers "removed". Nothing else settles an id: "no such rule" for a rule the check saw or made a moment
    ago can be EC2 not showing it yet. `cidr` is the address of a rule that may exist without a
    known id (a create that was not positively refused), or None: only a revoke by address that answers "removed",
    or a marked rule from that address found and removed by id in this very call, settles that. A removal confirmed
    before the create (an earlier pass's leftover, which a stale listing may still show) does not: it is another rule
. Listings are looked at to find more
    of the check's rules, never to prove there are none. `removed` is the set of ids a revoke has already answered
    "removed" for, kept by the caller across calls: a confirmed removal is not asked for again, and stays apart from
    a rule that is new or uncertain. `door` is door_ids()'s reading from before the check changed anything: those
    ids are never the check's and are never revoked by it, whatever they have become; they do not count as left open
    only while they still are exactly the door, and are reported as still listed when they are not."""
    removed = set() if removed is None else removed
    earlier = set(removed)                            # removals from before this call: they say nothing about `cidr`
    answers, uncertain, listed = {rid: "removed" for rid in known & removed}, cidr is not None, None
    for look in range(RECONCILE):
        for rid in sorted(known):
            if answers.get(rid) != "removed":
                answers[rid] = revoke(group, "--security-group-rule-ids", rid, only=rid)
        try:
            listed = port_rules(group, door)
        except Refused:
            listed = None
        for rid, description, source in listed or []:
            if description == MARK and rid not in known and rid not in door[0]:
                known.add(rid)
                answers[rid] = revoke(group, "--security-group-rule-ids", rid, only=rid)
            if description == MARK and source == cidr and answers.get(rid) == "removed" and rid not in earlier:
                uncertain = False                     # removed now, after the create: not a rule an earlier pass removed
        # A removal by address names no rule: it takes whatever rule has that address now, and a rule id can be modified
        # in place. With an origin door read at the start it is therefore never sent (the door could have become that
        # address, and a duplicate answer would then be about the door). The uncertain
        # rule is then settled only by an id of the check's own, found with its mark and removed by id; else STILL OPEN.
        if uncertain and not door[0] and revoke(group, "--protocol", "tcp", "--port", str(PORT), "--cidr", cidr) == "removed":
            uncertain = False
        if not (uncertain or listed is None or listed or any(a != "removed" for a in answers.values())):
            break
        if look < RECONCILE - 1:
            pause(RECONCILE_PAUSE)
    removed.update(rid for rid, answer in answers.items() if answer == "removed")
    open_ = {rid: answer for rid, answer in answers.items() if answer != "removed"}
    if uncertain:
        open_[cidr] = "its making was not ruled out, and no removal of it was confirmed"
    if listed is None:
        open_["the group's rules"] = "could not be read after the removal"
    elif listed:
        open_.update({rid: "still listed for the port" for rid, _, _ in listed if rid not in open_})
    return open_


def still_open(group, me, open_, door=(frozenset(), None)):
    by_address = (f"by address: aws ec2 revoke-security-group-ingress --group-id {group} --protocol tcp --port {PORT} --cidr {me}/32 --region {REGION}; "
                  if not door[0] else
                  f"NOT by address: the origin door ({', '.join(sorted(door[0]))}) was there when the check began and may be what is listed; "
                  f"read it first (make setup-origin-door ARGS=--status) and remove only a rule that is this check's; ")
    return (f"STILL OPEN or not shown closed in {group}: " + "; ".join(f"{what} ({why})" for what, why in sorted(open_.items()))
            + f". Remove by id: aws ec2 revoke-security-group-ingress --group-id {group} --security-group-rule-ids <id> --region {REGION}; "
            + by_address + "then run this again")


def check(connect=served, mine=my_address, pause=time.sleep, clock=time.monotonic, seen=None, guard=None):
    """The check (above). `guard`, a caller's bound (the edge tool's route.bounded, REQ-594 part 5's contract v .5), is
    called before each read and each request of the check, its admission and every TLS probe included, and never before
    the removal of its own rule: past the bound it raises, nothing new begins, and a rule already admitted is still
    removed by the bounded looks of close() (or said STILL OPEN)."""
    guard = guard or (lambda: None)
    guard()
    account = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    guard()
    group = group_id()
    guard()
    listing = inbound(group)                          # one listing for both: what is the door, and what else is there
    door = door_ids(listing, guard)
    before = port_rules(group, door, listing)
    foreign = [(rid, source) for rid, description, source in before if description != MARK]
    if foreign:
        raise Refused(f"the task's security group already admits the TLS port by a rule this check did not make "
                      f"({', '.join(f'{rid} from {source}' for rid, source in foreign)}); nothing was changed")
    task, address = task_address(account, guard)
    if seen is not None:                              # for a caller that must know which task and address were checked
        seen.update(task=task, address=address)
    guard()
    revision = pair_revision()
    guard()
    leaf = stored_leaf()
    guard()
    try:
        me = str(ipaddress.IPv4Address(mine()))
        if not ipaddress.IPv4Address(me).is_global:
            raise ValueError
    except Exception:
        raise Refused("this machine's public address could not be read as one; nothing was changed") from None
    known = {rid for rid, _, _ in before}             # every rule of this check ever seen or made; it only grows
    removed = set()                                   # the ids AWS has answered "removed" for
    if known:
        say(f"a rule of an earlier, interrupted check is there ({', '.join(sorted(known))}); it is removed first")
        guard()                                       # an earlier check's rule: its removal begins only within the bound
        left = close(group, known, None, pause, removed, door)
        if left:
            raise Refused(still_open(group, me, left, door) + ". Nothing else was changed")
    paths = ssl.get_default_verify_paths()
    say(f"the task {task.rsplit('/', 1)[1]} at {address}; the stored pair is version {revision[0]}, modified {revision[1]}; its certificate's "
        f"SHA-256 ends in ...{leaf[-12:]}; trust store: {paths.cafile or paths.capath or 'the interpreter default'}")
    cidr, problem, result = None, None, None
    guard()                                           # no admission past the bound; nothing is made yet, so nothing to remove
    try:
        rc, out, err = authorize_once("ec2", "authorize-security-group-ingress", "--group-id", group, "--ip-permissions", json.dumps([{
            "IpProtocol": "tcp", "FromPort": PORT, "ToPort": PORT, "IpRanges": [{"CidrIp": f"{me}/32", "Description": MARK}]}]),
            "--output", "json")
        try:
            known.add(json.loads(out)["SecurityGroupRules"][0]["SecurityGroupRuleId"])
        except (ValueError, KeyError, IndexError, TypeError):
            # no id: unless AWS refused the create before it could make anything, a rule may exist that is known only by
            # its address. A duplicate says a matching rule IS there.
            cidr = None if rc != 0 and aws_.code_of(err, "AuthorizeSecurityGroupIngress") in REFUSED_BEFORE else f"{me}/32"
        if rc != 0:
            raise Refused(f"the rule for this machine could not be made, or its making was not confirmed ({aws_.first_line(err)})")
        say(f"admitted {me}/32 on {PORT} for this check")
        last, deadline = None, clock() + CONNECT_SECONDS
        while result is None and clock() < deadline:
            guard()                                   # no TLS probe past the bound: what it raises reaches the finally, which removes the rule
            try:
                answer = connect(address, lambda: deadline - clock())
                if clock() > deadline:                # an answer that arrived after the deadline is not taken
                    raise TimeoutError("the answer arrived after the check's deadline")
                result = answer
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
        left = close(group, known, cidr, pause, removed, door)
        say(("the rule is removed again (each removal answered by AWS; no rule for the port is listed"
             + (" but the origin door, which stays)" if door[0] else ")")) if not left else still_open(group, me, left, door))
    if problem is not None:
        raise problem
    if left:
        raise Refused("the check's rule was not shown removed")
    got, got_end, status = result
    say(f"served: verified for {NAME} (chain, name and dates); its SHA-256 ends in ...{got[-12:]}, valid to {got_end:%Y-%m-%d}; "
        f"a request without the origin header was answered {status}")
    guard()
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
