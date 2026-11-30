#!/usr/bin/env python3
"""REQ-594 clause 6 (the parked measurement plan, revision 3): make measure-parked.
The measurement of what "parked" should mean at the cutover, on disposable resources only. This file is its first
part, the DNS of section 2, items 1 and 2:

  --dns      a public hosted zone of this run's own, m<run id>.testrobin.ai; its delegation, one NS record set in the
             zone testrobin.ai (the one change to the production zone); and in the new zone the measurement name
             origin.m<run id>.testrobin.ai with a routing record in the origin name's form. Then it checks that the
             new zone's own name servers give the record and that a public resolver finds it through the delegation.
             Safe to repeat: every step first reads what is there.
  --status   only reads: the run's state file and, for what it names, what AWS holds now.
  --remove   everything this run made, in the plan's order for this part: the records in the run's own zone, the
             delegation (only as the unchanged record this run made), then the zone. Can be repeated.

Never touched: app.testrobin.ai, its distribution, the real origin name, any other record of the zone testrobin.ai,
that zone's SOA. A run needs approval for the plan's resource list.

Receipts before creation (plan section 2). The run's state file is written before every create with the reference or
the exact value about to be sent, and after it with what was made. A lost answer is settled by finding the resource by
that saved reference and comparing it; a repeated create with the same reference answering "already exists" is
evidence; a new reference is never made because an answer was lost. The state file is the run: one run at a time, and
a new run begins only when no state file is there.
"""
import datetime
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("setup_origin_name", HERE / "setup_origin_name.py")
origin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(origin)        # its zone_id(), at_name(), in_sync(), dig(), described(), new_value(), FORM
aws_, Refused = origin.aws_, origin.Refused

PARENT = "testrobin.ai."                # the production zone: this script adds and removes one NS record set there
TTL = 60
RESOLVER = "1.1.1.1"                    # a public resolver, to see the delegation work from outside
ZONE_ID = re.compile(r"/hostedzone/(Z[A-Z0-9]+)")
RUN = re.compile(r"[0-9a-f]{12}")
SERVER = re.compile(r"[a-z0-9.-]+")
KEEP = ("NS", "SOA")                    # what Route 53 itself puts at a zone's apex; never created or deleted here


def state_path():
    return Path(os.environ.get("MEASURE_PARKED_STATE") or Path.home() / ".testrobin" / "measure-parked.json")


def say(text):
    print(text, flush=True)


def load():
    """The run's state, or None when no run exists. A state file that cannot be read stops everything: it may hold
    the only record of what was made."""
    path = state_path()
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"the state file {path} could not be read ({type(exc).__name__}); nothing was changed")
    if not isinstance(state, dict) or state.get("v") != 1 or not RUN.fullmatch(str(state.get("run", ""))):
        raise Refused(f"the state file {path} is not a run's state; nothing was changed")
    return state


def save(state):
    """The state written whole and durably before the caller goes on: a new file, synced, then moved over the old."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def begin():
    run = secrets.token_hex(6)          # cannot be guessed: the delegated name is not one somebody could prepare
    state = {"v": 1, "run": run, "began": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "zone": {"name": f"m{run}.{PARENT}", "reference": f"testrobin-measure-parked-{run}"}}
    save(state)
    return state


# --- the run's own zone ------------------------------------------------------------------------------------------------
def find_zone(name, reference):
    """The id of the zone of that name made with this run's reference, or None when no zone of that name is there.
    A zone of that name with another reference is not ours and stops the run."""
    answer = aws_.asked("the hosted zones of that name", "route53", "list-hosted-zones-by-name", "--dns-name", name,
                        "--max-items", "100")
    zones = answer.get("HostedZones")
    if not isinstance(zones, list) or not isinstance(answer.get("IsTruncated"), bool):
        raise Refused("the hosted zones did not read as a list that says whether it is whole")
    named = [z for z in zones if isinstance(z, dict) and z.get("Name") == name]
    if len(named) == len(zones) and answer["IsTruncated"]:
        raise Refused(f"more zones are named {name} than one answer gives")
    if not named:
        return None
    found = ZONE_ID.fullmatch(str(named[0].get("Id", "")))
    if len(named) != 1 or named[0].get("CallerReference") != reference or not found \
            or (named[0].get("Config") or {}).get("PrivateZone") is not False:
        raise Refused(f"a zone named {name} is there that this run did not make (another reference, a private zone, or "
                      "more than one); nothing was changed")
    return found.group(1)


def zone_servers(zone, name, reference):
    """The zone's own name servers, after checking that the id is the zone this run made."""
    answer = aws_.asked("the run's zone", "route53", "get-hosted-zone", "--id", zone)
    held = answer.get("HostedZone") or {}
    servers = (answer.get("DelegationSet") or {}).get("NameServers")
    if held.get("Id") != f"/hostedzone/{zone}" or held.get("Name") != name or held.get("CallerReference") != reference:
        raise Refused(f"the zone {zone} does not read as this run's zone {name}; nothing was changed")
    if not isinstance(servers, list) or len(servers) < 2 or not all(isinstance(s, str) and SERVER.fullmatch(s) for s in servers):
        raise Refused("the run's zone did not give its name servers")
    return sorted(servers)


def ensure_zone(state):
    z = state["zone"]
    if not z.get("id"):
        found = find_zone(z["name"], z["reference"])
        if not found:
            say(f"creating the run's zone {z['name']} (reference {z['reference']})")
            rc, _, err = aws_.aws("route53", "create-hosted-zone", "--name", z["name"], "--caller-reference", z["reference"],
                                  "--hosted-zone-config", "Comment=REQ-594 make measure-parked: disposable,PrivateZone=false",
                                  "--output", "json")
            if rc != 0:      # refused, lost, or made by an earlier try of the same reference: only a reading tells
                say(f"the create's answer settles nothing ({aws_.code_of(err, 'CreateHostedZone') or aws_.first_line(err)}); "
                    "looking for the zone by its reference")
            found = find_zone(z["name"], z["reference"])
            if not found:
                raise Refused("the run's zone is not there after the create; whether a request still takes effect is not "
                              "known. Run the same command again: it uses the same reference, never a new one")
        z["id"] = found
        save(state)
    z["servers"] = zone_servers(z["id"], z["name"], z["reference"])
    save(state)
    say(f"the run's zone {z['name']} is {z['id']}, served by {', '.join(z['servers'])}")


# --- record sets, created and deleted exactly ----------------------------------------------------------------------------
def rrset(name, kind, values):
    return {"Name": name, "Type": kind, "TTL": TTL, "ResourceRecords": [{"Value": v} for v in values]}


def change_exact(zone, action, wanted_set, pause=time.sleep, clock=time.monotonic):
    """One batch with one CREATE or DELETE of exactly that record set, then the reading of its name that decides: after
    a CREATE the name must hold that set alone, after a DELETE no set of that type (a trial's address may stand beside
    a routing record while one of the two is removed). Returns whether Route 53 said INSYNC (None when the change's id
    is not known)."""
    name = wanted_set["Name"]

    def holds(sets):
        return sets == [wanted_set] if action == "CREATE" else not any(s.get("Type") == wanted_set["Type"] for s in sets)
    batch = json.dumps({"Comment": "REQ-594 make measure-parked", "Changes": [{"Action": action, "ResourceRecordSet": wanted_set}]})
    rc, out, err = aws_.aws("route53", "change-resource-record-sets", "--hosted-zone-id", zone, "--change-batch", batch,
                            "--output", "json")
    accepted, synced = None, None
    if rc == 0:
        try:
            accepted = json.loads(out)["ChangeInfo"]["Id"]
        except (ValueError, KeyError, TypeError):
            accepted = None
        accepted = accepted if isinstance(accepted, str) and origin.CHANGE_ID.fullmatch(accepted) else None
    if accepted:
        synced = origin.in_sync(accepted, pause, clock)
    else:
        say(f"the batch's answer settles nothing ({aws_.code_of(err, 'ChangeResourceRecordSets') or aws_.first_line(err) or 'no change id'}); "
            f"{name} is read to see what holds")
    sets = origin.at_name(zone, name)
    for _ in range(origin.SETTLE - 1):
        if holds(sets) or accepted:
            break
        pause(origin.SETTLE_PAUSE)
        sets = origin.at_name(zone, name)
    if not holds(sets):
        raise Refused(f"after the {action}, {name} reads as:\n{origin.described(sets) or '  nothing'}\nnothing was repaired "
                      "or removed; run --status before anything else")
    return synced


def ensure_set(zone, wanted_set, what, pause, clock):
    """That record set alone at its name: created when the name is empty, left when it is there, refused otherwise."""
    sets = origin.at_name(zone, wanted_set["Name"])
    if sets == [wanted_set]:
        say(f"{what} is already there, alone at its name")
        return None
    if sets:
        raise Refused(f"something else is at {wanted_set['Name']}, so nothing was changed:\n{origin.described(sets)}")
    say(f"creating {what} at {wanted_set['Name']}")
    return change_exact(zone, "CREATE", wanted_set, pause, clock)


def ensure_delegation(state, parent, pause, clock):
    """The one change to the production zone: an NS record set at the run's zone name, naming that zone's servers."""
    z = state["zone"]
    values = [f"{s}." for s in z["servers"]]
    if state.get("delegation") and state["delegation"]["values"] != values:
        raise Refused("the run's zone names other servers than the delegation this run wrote down; nothing was changed")
    state["delegation"] = {"zone": parent, "name": z["name"], "values": values}      # the receipt, before the create
    save(state)
    return ensure_set(parent, rrset(z["name"], "NS", values), "the delegation", pause, clock)


def ensure_routing(state, pause, clock):
    z = state["zone"]
    if not state.get("routing"):
        state["routing"] = {"name": f"origin.{z['name']}", "value": origin.new_value()}   # the receipt, before the create
        save(state)
    r = state["routing"]
    return ensure_set(z["id"], rrset(r["name"], "TXT", [r["value"]]), "the measurement name's routing record", pause, clock)


# --- what the name servers and a resolver say ----------------------------------------------------------------------------
HEADER = re.compile(r";; ->>HEADER<<- opcode: QUERY, status: ([A-Z]+), id: [0-9]+")


def resolve(name, kind="TXT", resolver=RESOLVER):
    """The values a recursive resolver gives: a list (empty for its own NOERROR without an answer or NXDOMAIN), or None
    when it failed or could not be asked. This is what a client outside sees, through the delegation."""
    try:
        r = subprocess.run(["dig", "+noall", "+comments", "+answer", "+time=5", "+tries=2", kind, name, f"@{resolver}"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = r.stdout.splitlines()
    status = [m.group(1) for m in map(HEADER.fullmatch, lines) if m]
    if r.returncode != 0 or len(status) != 1 or status[0] not in ("NOERROR", "NXDOMAIN"):
        return None
    answers = [line.split(None, 4) for line in lines if line.strip() and not line.startswith(";")]
    return [f[4] for f in answers if len(f) == 5 and f[0] == name and f[2:4] == ["IN", kind]]


def verified(state, synced, ask=None, look=None):
    """Refused unless every change read INSYNC where its id was known, each of the run's own name servers gives the
    routing record as its authoritative answer, and the public resolver finds it through the delegation."""
    ask, look = ask or origin.dig, look or resolve
    r, lines, ok = state["routing"], [], True
    for server in state["zone"]["servers"]:
        got = ask(server, r["name"], "TXT")
        ok = ok and got == [r["value"]]
        lines.append(f"  {server}: " + ("no authoritative answer" if got is None else ", ".join(got) or "no TXT record"))
    seen = look(r["name"], "TXT")
    lines.append(f"  through the delegation ({RESOLVER}): " + ("no answer" if seen is None else ", ".join(seen) or "no TXT record"))
    say("the measurement name is answered:\n" + "\n".join(lines))
    if False in synced or not ok or seen != [r["value"]]:
        raise Refused("NOT CONFIRMED: the records are in Route 53's listings, but a change did not read INSYNC, or not every "
                      "one of the run's name servers gives the record, or the public resolver does not find it through the "
                      "delegation yet (it may hold an older 'no such name' for up to the parent zone's negative time, 900 s). "
                      "Nothing was undone; run --dns again in a few minutes: it changes nothing and checks again")


def dns(pause=time.sleep, clock=time.monotonic, ask=None, look=None):
    state = load()
    if state is None:
        parent = origin.zone_id()       # read before a run begins: no state file for a run that cannot start
        state = begin()
        say(f"a new run {state['run']} begins; its state file is {state_path()}")
    else:
        parent = origin.zone_id()
        say(f"the run {state['run']} goes on from its state file {state_path()}")
    if state.get("removed"):
        raise Refused(f"the run {state['run']} was removed; move its state file away to begin another")
    ensure_zone(state)
    synced = [ensure_delegation(state, parent, pause, clock), ensure_routing(state, pause, clock)]
    verified(state, synced, ask, look)
    say(f"DONE: the measurement name {state['routing']['name']} exists in the run's own zone, with a routing record and no address")


def status(ask=None, look=None):
    state = load()
    if state is None:
        say(f"no run: no state file at {state_path()}")
        return
    say(f"run {state['run']}, begun {state['began']}{', REMOVED' if state.get('removed') else ''}; state file {state_path()}")
    z = state["zone"]
    held = find_zone(z["name"], z["reference"])
    say(f"the run's zone {z['name']}: {held or 'not there'} (the state file names {z.get('id') or 'no id yet'})")
    if held:
        sets = [s for s in whole_zone(held) if not (s["Name"] == z["name"] and s["Type"] in KEEP)]
        say("its records beyond the apex's own:\n" + (origin.described(sets) or "  none"))
    d = state.get("delegation")
    if d:
        sets = origin.at_name(origin.zone_id(), d["name"])
        say(f"the delegation at {d['name']} in {PARENT}\n" + (origin.described(sets) or "  nothing is there"))
    if held and state.get("routing") and not state.get("removed"):
        try:
            verified(state, [], ask, look)
        except Refused as exc:
            say(str(exc).split(":")[0])


def whole_zone(zone):
    """Every record set of the run's own zone; the zone is small, and a listing that is not whole is refused."""
    answer = aws_.asked("the run's zone's records", "route53", "list-resource-record-sets", "--hosted-zone-id", zone,
                        "--max-items", "300")
    sets = answer.get("ResourceRecordSets")
    if not isinstance(sets, list) or answer.get("IsTruncated") is not False or answer.get("NextToken") \
            or not all(isinstance(s, dict) and isinstance(s.get("Name"), str) and isinstance(s.get("Type"), str) for s in sets):
        raise Refused("the run's zone's records did not read as one whole list")
    return sets


def remove(pause=time.sleep, clock=time.monotonic):
    state = load()
    if state is None:
        say(f"no run: no state file at {state_path()}; nothing to remove")
        return
    z = state["zone"]
    held = find_zone(z["name"], z["reference"])      # by name and this run's reference; None when it is gone
    left = []
    if held:
        zone_servers(held, z["name"], z["reference"])                    # it is this run's zone, by name and reference
        for s in whole_zone(held):
            if s["Name"] == z["name"] and s["Type"] in KEEP:
                continue
            say(f"removing {s['Type']} at {s['Name']} from the run's zone")
            change_exact(held, "DELETE", s, pause, clock)
    d = state.get("delegation")
    if d:
        parent = origin.zone_id()
        wanted = rrset(d["name"], "NS", d["values"])
        sets = origin.at_name(parent, d["name"])
        if sets == [wanted]:
            say(f"removing the delegation at {d['name']} from {PARENT}")
            change_exact(parent, "DELETE", wanted, pause, clock)
        elif sets:
            left.append(f"what is at {d['name']} in {PARENT} is not the delegation this run made, so it was left:\n{origin.described(sets)}")
        else:
            say(f"no delegation is at {d['name']} in {PARENT}")
    if held:
        say(f"deleting the run's zone {held}")
        rc, _, err = aws_.aws("route53", "delete-hosted-zone", "--id", held, "--output", "json")
        if find_zone(z["name"], z["reference"]) is not None:
            said = (aws_.code_of(err, "DeleteHostedZone") or aws_.first_line(err)) if rc != 0 else "the delete was accepted"
            left.append(f"the run's zone {held} is still there ({said}); again: make measure-parked ARGS=--remove")
    if left:
        raise Refused("STILL THERE:\n" + "\n".join(left))
    state["removed"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save(state)
    say(f"REMOVED: the run's records, its delegation and its zone read as gone. The state file {state_path()} stays as the "
        "run's record; move it away before another run")


def main(argv):
    modes = {("--dns",): dns, ("--status",): status, ("--remove",): remove}
    run = modes.get(tuple(argv))
    if run is None:
        print("usage: measure_parked.py --dns|--status|--remove", file=sys.stderr)
        return 2
    try:
        run()
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
