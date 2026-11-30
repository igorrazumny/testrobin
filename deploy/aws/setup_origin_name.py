#!/usr/bin/env python3
"""REQ-594 clause 6, phase 2 step 2 (the origin name plan, sections 2 and 3; certificate
plan section 7): make setup-origin-name. The origin name's routing record, and nothing else.

  (no argument)  creates the TXT record at origin.app.testrobin.ai when nothing of any type is at that name: one batch
                 with one CREATE, which Route 53 refuses over an existing record set. Then it waits until Route 53 says
                 the change is in sync, reads the name back and asks the zone's own name servers. Safe to repeat: a
                 setup record already there, alone, is nothing to do. Anything else at the name is refused and nothing
                 is changed, because once the reconciler owns the name this script must never write it.
  --status       only reads: the hand-over mark, the zone, what is at the name, what the zone's name servers answer.
  --remove       deletes the setup record it read (value and TTL), and only when nothing else is at the name.

Before the hand-over only. The cutover writes the mark /testrobin/origin/handed-over before the reconciler's first DNS
change (plan section 3a). With the mark there, or unreadable, this script creates and removes nothing: a name that is
missing after the hand-over is an incident, never a fresh install, and the routing revision is never reset to 0.
Every created record carries a token of its own (owner=setup-<16 hex>), so a record made again after a removal is
another value, and a batch prepared against the earlier one is refused by Route 53.
The mark is no lock across two services: it is read first and once more just before a change, and a run already past
that second reading can still change the name. That window is the cutover's to close (plan section 3a): it publishes
its own record against the exact value it read, so a setup change in between makes its batch fail, never the reverse.

Three things are kept apart, and DONE needs all of them: the record reads in Route 53's own listing (which shows
pending changes too); Route 53 said the change is INSYNC, when the change's id is known; and every one of the zone's
name servers gave the value itself, as an authoritative answer. A server that could not be asked, or answered with
a failure, is not agreement.

What an answer of AWS settles: nothing by itself. The AWS CLI retries a failed request and shows its last attempt, so
a refused CREATE can follow an attempt that made the record, and a lost answer says nothing either. After every change
call the name is read back, and only that reading decides. A read that fails is unreadable, never absent. No traffic
depends on this record: CloudFront keeps the load balancer as its origin until the cutover (build plan, step 6).
"""
import importlib.util
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("cutover_barrier", HERE / "cutover_barrier.py")
aws_ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(aws_)                      # its aws(), asked(), code_of(), first_line()
Refused = aws_.Refused

ZONE = "testrobin.ai."                              # the public zone that holds app.testrobin.ai
NAME = "origin.app.testrobin.ai."                   # as Route 53 writes a name: lower case, with the final dot
TTL = 60
MARK = "/testrobin/origin/handed-over"              # written by the cutover; its presence ends this script's writing
# Plan section 2: one canonical string, the fields in this order, inside the double quotes Route 53 keeps a TXT value in.
BOOT = re.compile(r'"v=1 rev=0 owner=setup-[0-9a-f]{16} mode=parked target=none"')     # what this script creates
FORM = re.compile(r'"v=1 rev=(0|[1-9][0-9]*) owner=(setup-[0-9a-f]{16}|[0-9a-f]{32,}) '
                  r'mode=(?:(parked) target=(none|[0-9]{1,3}(?:\.[0-9]{1,3}){3})|(live) target=([0-9]{1,3}(?:\.[0-9]{1,3}){3}))"')
PAGE, PAGES = 100, 5                                # record sets asked for at once, and how often at most
SYNC_SECONDS, SYNC_PAUSE = 180.0, 5.0               # Route 53 says a change reaches its servers within 60 seconds
SETTLE, SETTLE_PAUSE = 4, 3.0                       # readings of the name after a change call whose answer settles nothing
ZONE_ID = re.compile(r"/hostedzone/(Z[A-Z0-9]+)")
CHANGE_ID = re.compile(r"/change/[A-Z0-9]+")


def say(text):
    print(text, flush=True)


def zone_id():
    """The id of the one zone named testrobin.ai, which must be public. Two zones can carry one name (a private one
    beside the public one), and the listing's order is no choice between them."""
    answer = aws_.asked("the hosted zones", "route53", "list-hosted-zones")
    zones = answer.get("HostedZones")
    if not isinstance(zones, list) or answer.get("IsTruncated") or answer.get("NextToken") or answer.get("NextMarker"):
        raise Refused("the hosted zones did not read as one whole list")
    named = [z for z in zones if isinstance(z, dict) and z.get("Name") == ZONE]
    if len(named) != 1:
        raise Refused(f"{len(named)} hosted zones are named {ZONE}; exactly one is expected")
    found = ZONE_ID.fullmatch(str(named[0].get("Id", "")))
    if not found or (named[0].get("Config") or {}).get("PrivateZone") is not False:
        raise Refused(f"the zone {ZONE} did not read as a public zone with an id")
    return found.group(1)


def at_name(zone, name=None):
    """Every record set at the origin name (or at `name`, for the parked measurement's own names), of any type. A listing that starts at a name answers with the next names
    in Route 53's own order when nothing is there, so each set's name is compared, and the reading is whole only when
    the listing went past the name or ended."""
    name = NAME if name is None else name
    sets, start = [], ["--start-record-name", name]
    for _ in range(PAGES):
        answer = aws_.asked("the record sets at the origin name", "route53", "list-resource-record-sets",
                            "--hosted-zone-id", zone, *start, "--max-items", str(PAGE))
        page = answer.get("ResourceRecordSets")
        if not isinstance(page, list) or not all(isinstance(s, dict) and isinstance(s.get("Name"), str) for s in page):
            raise Refused("the record sets at the origin name did not read as a list of record sets")
        here = [s for s in page if s["Name"] == name]
        if here != page[:len(here)]:
            raise Refused("the listing gave the origin name's record sets out of order")
        sets += here
        truncated = answer.get("IsTruncated")
        if not isinstance(truncated, bool):
            raise Refused("the listing does not say whether it is whole")
        if len(here) < len(page) or not truncated:
            return sets
        if answer.get("NextRecordName") != name:
            return sets
        start = ["--start-record-name", name, "--start-record-type", str(answer.get("NextRecordType"))]
        if answer.get("NextRecordIdentifier") is not None:
            start += ["--start-record-identifier", str(answer["NextRecordIdentifier"])]
    raise Refused(f"more than {PAGE * PAGES} record sets are at the origin name")


def record(value):
    return {"Name": NAME, "Type": "TXT", "TTL": TTL, "ResourceRecords": [{"Value": value}]}


def new_value():
    return f'"v=1 rev=0 owner=setup-{secrets.token_hex(8)} mode=parked target=none"'


def state(sets):
    """'nothing', 'ours' (one setup record of plan section 2, whole and alone at the name) or 'other'."""
    if not sets:
        return "nothing"
    if len(sets) != 1 or not isinstance(sets[0].get("ResourceRecords"), list) or len(sets[0]["ResourceRecords"]) != 1:
        return "other"
    value = sets[0]["ResourceRecords"][0].get("Value") if isinstance(sets[0]["ResourceRecords"][0], dict) else None
    return "ours" if isinstance(value, str) and BOOT.fullmatch(value) and sets == [record(value)] else "other"


def handed_over():
    """Whether the cutover's mark is there. Only SSM's own ParameterNotFound for this read means it is not; a read
    that fails any other way is a refusal, never 'not handed over'."""
    rc, _, err = aws_.aws("ssm", "get-parameter", "--name", MARK, "--query", "Parameter.Name", "--output", "json")
    if rc == 0:
        return True
    if aws_.code_of(err, "GetParameter") == "ParameterNotFound":
        return False
    raise Refused(f"the hand-over mark {MARK} could not be read ({aws_.first_line(err)}), so nothing was changed")


def before_handover(doing):
    if handed_over():
        raise Refused(f"the origin name was handed over to the reconciler ({MARK} is there), so this script {doing} "
                      "nothing: a name that is missing or wrong now is an incident, not a fresh install")


def described(sets):
    """What is at the name, for a person: each set's type, TTL and values; a routing value in the plan's form is named."""
    lines = []
    for s in sets:
        values = [r.get("Value") for r in s.get("ResourceRecords") or [] if isinstance(r, dict)]
        extra = sorted(set(s) - {"Name", "Type", "TTL", "ResourceRecords"})
        line = f"  {s.get('Type')} TTL {s.get('TTL')}: {', '.join(map(str, values)) or 'no plain values'}"
        if extra:
            line += f" (also: {', '.join(extra)})"
        if s.get("Type") == "TXT" and len(values) == 1 and isinstance(values[0], str) and FORM.fullmatch(values[0]):
            rev, owner, parked, where, live, address = FORM.fullmatch(values[0]).groups()
            line += f"  [routing revision {rev}, owner {owner}, {parked or live}, target {where or address}]"
        lines.append(line)
    return "\n".join(lines)


def batch(action, value):
    return json.dumps({"Comment": f"REQ-594 make setup-origin-name: {action} the origin name's routing record",
                       "Changes": [{"Action": action, "ResourceRecordSet": record(value)}]})


def in_sync(change, pause=time.sleep, clock=time.monotonic):
    """True once Route 53 says the change is INSYNC; False when it did not say so in time or could not be asked."""
    end = clock() + SYNC_SECONDS
    while True:
        rc, out, _ = aws_.aws("route53", "get-change", "--id", change, "--output", "json")
        try:
            status = json.loads(out)["ChangeInfo"]["Status"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            status = None
        if status == "INSYNC":
            return True
        if clock() >= end:
            return False
        pause(SYNC_PAUSE)


def change(zone, action, value, pause=time.sleep, clock=time.monotonic):
    """One batch with one change of the record with `value`, then the reading that decides. Returns the sets read last;
    raises Refused when the name does not read as wanted: that record alone after a CREATE, nothing after a DELETE.
    A record another writer added beside it meanwhile is reported and left alone."""
    wanted = [record(value)] if action == "CREATE" else []
    before_handover("creates" if action == "CREATE" else "removes")   # read once more, as late as a reading can be
    operation = "ChangeResourceRecordSets"
    rc, out, err = aws_.aws("route53", "change-resource-record-sets", "--hosted-zone-id", zone,
                            "--change-batch", batch(action, value), "--output", "json")
    accepted, synced = None, None
    if rc == 0:
        try:
            accepted = json.loads(out)["ChangeInfo"]["Id"]
        except (ValueError, KeyError, TypeError):
            accepted = None
        if not isinstance(accepted, str) or not CHANGE_ID.fullmatch(accepted):
            accepted = None
    if accepted:
        say(f"Route 53 accepted the batch ({accepted}); waiting until it says the change is in sync")
        synced = in_sync(accepted, pause, clock)
        if not synced:
            say(f"Route 53 did not say INSYNC within {SYNC_SECONDS:.0f} s; the name is read all the same")
    else:
        why = aws_.code_of(err, operation) or aws_.first_line(err) if rc != 0 else "an answer without a change id"
        say(f"the batch's answer settles nothing ({why}); the name is read to see what holds")
    sets = at_name(zone)
    for _ in range(SETTLE - 1):
        if sets == wanted:
            break
        if accepted:        # accepted and in sync, or timed out: one reading after the wait is what holds
            break
        pause(SETTLE_PAUSE)
        sets = at_name(zone)
    if sets != wanted:
        known = f"Route 53 accepted the batch as {accepted}" if accepted else \
            "whether the batch was applied is not known: a request without an answer can still take effect"
        raise Refused(f"after the {action} the origin name reads as:\n{described(sets) or '  nothing'}\n{known}; "
                      "nothing was repaired or removed; run --status before anything else")
    return sets, synced


def name_servers(zone):
    answer = aws_.asked("the zone", "route53", "get-hosted-zone", "--id", zone)
    servers = (answer.get("DelegationSet") or {}).get("NameServers")
    if not isinstance(servers, list) or not servers or not all(isinstance(s, str) and re.fullmatch(r"[a-z0-9.-]+", s) for s in servers):
        raise Refused("the zone's name servers could not be read")
    return servers


HEADER = re.compile(r";; ->>HEADER<<- opcode: QUERY, status: ([A-Z]+), id: [0-9]+")
FLAGS = re.compile(r";; flags:([a-z ]*); QUERY: 1, ANSWER: ([0-9]+), ")


def dig(server, name=None, kind="TXT"):
    """The TXT values one name server gives for the origin name (or the values of `kind` at `name`), without recursion: a list, or None when that server
    gave no authoritative answer. Only NOERROR or NXDOMAIN with the authoritative flag is an answer; a failure code
    (SERVFAIL and REFUSED come with exit status 0 and no answer lines), a referral, a time-out or an answer whose
    lines do not fit its own count is None. An empty list is that server's own 'no TXT record at this name'."""
    name = NAME if name is None else name
    try:
        r = subprocess.run(["dig", "+norecurse", "+noall", "+comments", "+answer", "+time=5", "+tries=2", kind, name,
                            f"@{server}"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = r.stdout.splitlines()
    status = [m.group(1) for m in map(HEADER.fullmatch, lines) if m]
    flags = [m for m in map(FLAGS.match, lines) if m]
    if r.returncode != 0 or len(status) != 1 or len(flags) != 1 or status[0] not in ("NOERROR", "NXDOMAIN"):
        return None
    if "aa" not in flags[0].group(1).split() or "tc" in flags[0].group(1).split():
        return None
    # name, TTL, class, type, then the value whole: dig versions separate the columns by tabs or by spaces
    answers = [line.split(None, 4) for line in lines if line.strip() and not line.startswith(";")]
    if len(answers) != int(flags[0].group(2)) or (status[0] == "NXDOMAIN" and answers):
        return None
    values = []
    for fields in answers:
        if len(fields) != 5 or fields[0] != name or not fields[1].isdigit() or fields[2:4] != ["IN", kind]:
            return None
        values.append(fields[4])
    return values


def served(zone, wanted, ask=dig):
    """Whether every one of the zone's own name servers gives exactly `wanted` (a list of values; empty for no TXT
    record): (yes, lines). A server that gave no authoritative answer makes it no."""
    lines, right = [], True
    for server in name_servers(zone):
        got = ask(server)
        right = right and got == wanted
        lines.append(f"  {server}: " + ("no authoritative answer" if got is None else ", ".join(got) or "no TXT record"))
    return right, lines


def confirmed(zone, wanted, synced, what, ask):
    """The completion gate after the name read as wanted in Route 53's listing: Refused unless Route 53 said INSYNC
    (when the change's id is known) and every name server gives `wanted`."""
    ok, lines = served(zone, wanted, ask)
    say("the zone's name servers answer:\n" + "\n".join(lines))
    if synced is False or not ok:
        missing = ["Route 53 did not say the change is INSYNC"] * (synced is False) + \
                  ["not every name server gives it as an authoritative answer"] * (not ok)
        raise Refused(f"NOT CONFIRMED: {what} in Route 53's listing, which also shows pending changes, but "
                      f"{' and '.join(missing)}. Nothing is wrong yet and nothing was undone; run the same command "
                      "again in a minute: it changes nothing and checks the name servers again")


def setup(pause=time.sleep, clock=time.monotonic, ask=dig):
    before_handover("creates")
    zone = zone_id()
    sets = at_name(zone)
    now = state(sets)
    say(f"the zone {ZONE} is {zone}")
    if now == "other":
        raise Refused(f"something else is at {NAME}, so nothing was changed:\n{described(sets)}")
    if now == "ours":
        say(f"a setup record is already there, alone; nothing to do:\n{described(sets)}")
    else:
        say(f"nothing is at {NAME}; creating the routing record")
        sets, synced = change(zone, "CREATE", new_value(), pause, clock)
        say(f"CREATED, as Route 53's listing reads:\n{described(sets)}")
    confirmed(zone, [sets[0]["ResourceRecords"][0]["Value"]], synced if now == "nothing" else None, "the record is there", ask)
    say("DONE: the origin name has its routing record (revision 0, parked) and no address")


def status(ask=dig):
    say(f"the hand-over mark {MARK} is {'THERE: the reconciler owns the name' if handed_over() else 'not there'}")
    zone = zone_id()
    sets = at_name(zone)
    say(f"the zone {ZONE} is {zone}")
    now = state(sets)
    if now == "nothing":
        say(f"nothing is at {NAME}")
    elif now == "ours":
        say(f"a setup record is at {NAME}, alone:\n{described(sets)}")
    else:
        say(f"at {NAME}, not a setup record alone:\n{described(sets)}")
    _, lines = served(zone, [], ask)
    say("the zone's name servers answer:\n" + "\n".join(lines))


def remove(pause=time.sleep, clock=time.monotonic, ask=dig):
    before_handover("removes")
    zone = zone_id()
    sets = at_name(zone)
    now = state(sets)
    synced = None
    if now == "nothing":
        say(f"nothing is at {NAME} in Route 53's listing; nothing to remove")
    if now == "other":
        raise Refused(f"what is at {NAME} is not a setup record alone, so nothing was removed:\n{described(sets)}")
    if now == "ours":
        _, synced = change(zone, "DELETE", sets[0]["ResourceRecords"][0]["Value"], pause, clock)
    confirmed(zone, [], synced, "the record is gone", ask)
    say(f"{'REMOVED' if now == 'ours' else 'CONFIRMED'}: nothing is at {NAME}, and every name server says so")


def main(argv):
    modes = {(): setup, ("--status",): status, ("--remove",): remove}
    run = modes.get(tuple(argv))
    if run is None:
        print("usage: setup_origin_name.py [--status|--remove]", file=sys.stderr)
        return 2
    try:
        run()
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
