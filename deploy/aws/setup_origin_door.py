"""REQ-594 clause 6, step 6 part 1 (b) (the step 6 plan, section 3): the origin door.

make setup-origin-door makes the one rule that lets CloudFront reach the app's task on its TLS port: in the task's
security group, inbound, tcp, port 8443 alone, from CloudFront's origin-facing address list alone, with a fixed mark.
It changes nothing users reach: CloudFront does not use the port before the cutover, and the app refuses every request
on it that does not carry the origin header.

The rules it keeps:
- Nothing is changed before everything was read: the one group, the one address list of AWS's own, every inbound rule
  that reaches the port.
- It only creates. With the exact door there it says so and changes nothing. With anything else for the port (another
  source, a wider range, the mark on a rule that is not exactly the door, a rule of an interrupted --check-served,
  two doors) it refuses and changes nothing.
- The create is one request with one attempt. Its id comes from AWS's answer, and it is done only when the group's
  own listing shows exactly that rule. A create that AWS neither answered with an id nor refused before anything could
  be made ends UNKNOWN and is not sent again by that run; the next run reads what is there.
- --remove takes away the exact door by its id and counts it removed only when AWS's answer names exactly that rule; an
  exit status of 0 is not that. It refuses unless the distribution of app.testrobin.ai is Deployed and none of its
  origins is at the origin name: traffic may depend on the door, also while a change back is still on its way to the
  edge locations. That read is no lock: never remove the door while an origin switch is being run.
- --status only reads.
What stays as it is, said plainly: a rule has no idempotency token, so a create whose outcome stayed unknown could land
after a later look found nothing. That rule would be the door itself; --status shows it and --remove takes it away.
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("check_served_cert", HERE / "check_served_cert.py")
served_ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(served_)                  # its group_id(), prefix_list(), inbound(), is_door(), authorize_once(), revoke()
aws_, Refused = served_.aws_, served_.Refused
REGION, PORT, MARK = served_.REGION, served_.PORT, served_.DOOR_MARK
DOMAIN, ORIGIN_NAME = "app.testrobin.ai", "origin.app.testrobin.ai"
LOOKS, LOOK_PAUSE = 6, 5.0                         # looks at the group's listing after a change: EC2 shows it a little later
USAGE = "usage: setup_origin_door.py [--status|--remove]   (make setup-origin-door ARGS=...)"


def say(text):
    print(text, flush=True)


def described(rule):
    source = rule.get("CidrIpv4") or rule.get("CidrIpv6") or rule.get("PrefixListId") or (rule.get("ReferencedGroupInfo") or {}).get("GroupId")
    return (f"{rule['SecurityGroupRuleId']} ({rule.get('IpProtocol')} {rule.get('FromPort')} to {rule.get('ToPort')} from {source}, "
            f"description {rule.get('Description')!r})")


def door(group, prefix):
    """The exact door's rule id, or None when no inbound rule reaches the port. Anything else there is refused."""
    rules = served_.inbound(group)
    if not rules:
        return None
    if len(rules) == 1 and served_.is_door(rules[0], prefix):
        return rules[0]["SecurityGroupRuleId"]
    raise Refused(f"the task's security group {group} holds for port {PORT} something that is not exactly the one door: "
                  + "; ".join(described(rule) for rule in rules))


def shown(group, prefix, want):
    """Look until the listing gives `want` (a rule id, or None for no rule); what it gave last. A listing with anything
    that is not the door is refused at once."""
    got = door(group, prefix)
    for _ in range(LOOKS - 1):
        if got == want:
            break
        time.sleep(LOOK_PAUSE)
        got = door(group, prefix)
    return got


def create():
    group, prefix = served_.group_id(), served_.prefix_list()
    there = door(group, prefix)
    if there:
        say(f"the door is there already: {there} in {group} (tcp {PORT} from {prefix}). Nothing was changed")
        return 0
    rc, out, err = served_.authorize_once("ec2", "authorize-security-group-ingress", "--group-id", group, "--ip-permissions", json.dumps([{
        "IpProtocol": "tcp", "FromPort": PORT, "ToPort": PORT, "PrefixListIds": [{"PrefixListId": prefix, "Description": MARK}]}]),
        "--output", "json")
    made = None
    if rc == 0:
        try:
            rules = json.loads(out)["SecurityGroupRules"]
            if len(rules) == 1 and str(rules[0]["SecurityGroupRuleId"]).startswith("sgr-"):
                made = rules[0]["SecurityGroupRuleId"]
        except (ValueError, KeyError, IndexError, TypeError):
            pass
    else:
        code = aws_.code_of(err, "AuthorizeSecurityGroupIngress")
        if code in served_.REFUSED_BEFORE:
            raise Refused(f"AWS refused the rule before anything was made ({aws_.first_line(err)}). Nothing was changed")
        if code != "InvalidPermission.Duplicate":
            raise Refused(f"UNKNOWN whether the door was made: the one request was neither answered with a rule nor refused "
                          f"beforehand ({aws_.first_line(err)}). It is not sent again; read with --status, then run this again")
    got = shown(group, prefix, made) if made else shown_any(group, prefix)
    if not got or (made and got != made):
        raise Refused(f"the door's making is not shown by the group's own listing after {LOOKS} looks "
                      f"(AWS's answer named {made or 'no rule'}; the listing shows {got or 'no rule'}); read with --status")
    say(f"the door is made: {got} in {group}, tcp {PORT} from {prefix} ({served_.PREFIX_LIST}); the listing shows exactly that "
        f"rule for the port. The way back: make setup-origin-door ARGS=--remove")
    return 0


def shown_any(group, prefix):
    """Look until the listing gives a door whose id AWS's answer did not name (a duplicate, or an answer without an id)."""
    got = door(group, prefix)
    for _ in range(LOOKS - 1):
        if got:
            break
        time.sleep(LOOK_PAUSE)
        got = door(group, prefix)
    return got


def origins():
    """(id, status, origin domain names) of the one distribution that carries app.testrobin.ai: found in one whole
    listing, then read as one answer that holds its status and its configuration together."""
    answer = aws_.asked("the distributions", "cloudfront", "list-distributions", "--no-paginate").get("DistributionList")
    items = answer.get("Items", []) if isinstance(answer, dict) else None
    if not isinstance(items, list) or answer.get("IsTruncated") is not False:
        raise Refused("the listing of distributions is not whole")
    try:
        ours = [d for d in items if DOMAIN in (d["Aliases"].get("Items") or [])]
        if len(ours) != 1:
            raise Refused(f"{len(ours)} distributions carry {DOMAIN}, not exactly one")
        one = aws_.asked("the distribution", "cloudfront", "get-distribution", "--id", ours[0]["Id"])["Distribution"]
        listed = one["DistributionConfig"]["Origins"]
        names = [o["DomainName"] for o in listed["Items"]]
        if (one["Id"] != ours[0]["Id"] or not isinstance(one["Status"], str) or not names or listed["Quantity"] != len(names)
                or not all(isinstance(n, str) and n for n in names)):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Refused(f"the status and the origins of {DOMAIN}'s distribution could not be read") from None
    return one["Id"], one["Status"], names


def remove():
    group, prefix = served_.group_id(), served_.prefix_list()
    there = door(group, prefix)
    if not there:
        say(f"no rule for port {PORT} is listed in {group} now: nothing to remove, nothing was changed "
            "(a listing is what AWS shows now; after an UNKNOWN create, read again with --status)")
        return 0
    distribution, state, names = origins()
    if state != "Deployed":
        raise Refused(f"the distribution {distribution} of {DOMAIN} is {state}, not Deployed: a change of the edge is still "
                      "on its way, and edge locations may still use the door. Wait for Deployed and run this again. Nothing was changed")
    if any(name.rstrip(".").lower() == ORIGIN_NAME for name in names):
        raise Refused(f"the distribution {distribution} of {DOMAIN} has an origin at {ORIGIN_NAME}: traffic may depend on the "
                      "door. Move the edge back first (make setup-edge ARGS=--back). Nothing was changed")
    answer = served_.revoke(group, "--security-group-rule-ids", there, only=there)
    if answer != "removed":
        raise Refused(f"the door {there} is not shown removed ({answer}); read with --status")
    left = shown(group, prefix, None)
    if left:
        raise Refused(f"AWS answered that {there} was removed, and the listing still shows {left} after {LOOKS} looks; read with --status")
    say(f"the door {there} is removed from {group} (AWS's answer names it; no rule for port {PORT} is listed)")
    return 0


def status():
    group, prefix = served_.group_id(), served_.prefix_list()
    there = door(group, prefix)
    say(f"the task's security group {group}; CloudFront's address list {prefix} ({served_.PREFIX_LIST})")
    say(f"the door: {there} (tcp {PORT} from that list, alone on the port)" if there else f"the door: not there (no inbound rule reaches port {PORT})")
    return 0


def main(argv):
    if len(argv) > 1 or (argv and argv[0] not in ("--status", "--remove")):
        print(USAGE, file=sys.stderr)
        return 1
    try:
        return {"--status": status, "--remove": remove}[argv[0]]() if argv else create()
    except Refused as refused:
        say(f"NOT DONE: {refused}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
