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

What an operation's state is. The state file keeps, for every create and delete,
whether it was sent and when, the change's id when Route 53 gave one, and whether that change read INSYNC. Four things
stay apart across commands: sent with an unknown outcome, read as applied, known to be still PENDING, and confirmed.
 - A change whose id is known stays in `pending` until Route 53 says INSYNC, and is asked again by every later command.
   Nothing is called removed, and the run's zone is not deleted, while a change is pending.
 - Every send of a record change is its own entry, never overwritten, and one entry is one request on the wire (the
   AWS CLI's own retries are off for it). A CREATE that was sent and does not read as applied is unresolved, not
   absent, and no passing of time settles it: nothing states how late accepted work can complete. While one is unresolved the script sends no other CREATE of that record, so a record that later reads as
   there settles exactly that one attempt; --remove keeps what the create depends on (the run's zone, while the
   delegation's create is unresolved).
 - Every record change carries a marker of its own in the batch's comment, saved with the attempt before the request.
   The ways out of unknown:
     the record reads as there;
     --resolve <record> <change id>: a change id recovered from elsewhere is bound to the attempt only when GetChange
       gives that id with this attempt's marker as its comment; then it is an accepted change like any other, pending
       until INSYNC. An id that is not this attempt's settles nothing;
     --resolve <record> --attest <reason> <evidence>: the operator's attestation that this one request cannot take
       effect, kept with who, when, the reason, the evidence and the exact intent, apart from seen and INSYNC. It is
       refused for an attempt Route 53 is already known to have accepted. Time passed, an empty listing or a missing
       CloudTrail event are no reason; without positive evidence the attempt stays unresolved.
   --resolve only reads AWS and writes the state's journal, also when it refuses; --dns or --remove act afterwards.
 - The zone's create is different: its CallerReference lets the same request be sent again without making a second
   zone. So --dns and --remove may complete that original create with the same reference, to recover the one zone
   (and, in --remove, delete it). That is the one exception to "a removal creates nothing": it never uses a fresh
   reference and never sends a record create.
 - A delete of the delegation whose change id was lost counts only when every name server of the production zone
   itself answers that the name is not delegated.
"""
import contextlib
import datetime
import fcntl
import getpass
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
SETS = ("delegation", "routing")        # the record sets this part makes, by their names in the state
VERSION = 2                             # of the state file: one entry per request, each with its marker


def aws_once(*args):
    """One aws call as exactly one request: (exit status, out, err). The AWS CLI retries a failed request by itself
    and shows its last attempt; for a change without an idempotency token every such retry would be another request
    whose outcome the state does not hold."""
    env = {**os.environ, "AWS_MAX_ATTEMPTS": "1", "AWS_RETRY_MODE": "standard"}
    try:
        r = subprocess.run(["aws", *args, "--region", aws_.REGION], capture_output=True, text=True, timeout=120, env=env,
                           pass_fds=lock_fds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", type(exc).__name__
    return r.returncode, r.stdout, r.stderr


class _Here:
    """This module as an object, whether or not it was registered under a name: its attributes are read at each use."""
    def __getattr__(self, name):
        return globals()[name]


_PILOT = None


def pilot_part():
    """deploy/aws/measure_parked_pilot.py, loaded when it is first needed and handed this module: the bucket and the
    distribution of plan section 12."""
    global _PILOT
    if _PILOT is None:
        spec = importlib.util.spec_from_file_location("measure_parked_pilot", HERE / "measure_parked_pilot.py")
        module = importlib.util.module_from_spec(spec)
        module.mp = _Here()
        spec.loader.exec_module(module)
        _PILOT = module
    return _PILOT


@contextlib.contextmanager
def locked():
    """The one lock every changing command holds for its whole run (plan section 13): held by the operating system on
    a file beside the state, so it ends with the process whatever happens, and a second command is refused, not queued.
    A removal can therefore never overlap a running trial.
    The lock also goes with every child that could outlive this process (a probe's curl, a change's aws request): they
    are started holding the same open file (lock_fds()), and the operating system keeps the lock until the last holder
    has ended. So when this process is killed, the next command is refused for as long as such a child still runs: no
    time written down beforehand is taken for the child's end (Starting a process has no time
    bound of its own). For the same reason the lock is never released by hand here, only by closing this process's own
    handle: an explicit unlock would take it away from a child that still holds it."""
    global _LOCK_FD
    path = state_path().with_name(state_path().name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused(f"another measure-parked command is running, or a probe or request of a command that was killed has not "
                          f"ended yet (the lock {path} is held); nothing was changed")
        _LOCK_FD = handle.fileno()
        try:
            yield
        finally:
            _LOCK_FD = None


_LOCK_FD = None


def lock_fds():
    """The command's lock, as the file descriptors a child is started with; none when no command holds it (the tests)."""
    return (_LOCK_FD,) if _LOCK_FD is not None else ()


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
    if not isinstance(state, dict) or state.get("v") != VERSION or not RUN.fullmatch(str(state.get("run", ""))):
        raise Refused(f"the state file {path} is not a run's state of this script's version {VERSION} (an older state does "
                      "not hold one entry per request, so nothing is concluded from it); nothing was changed")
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
    state = {"v": VERSION, "run": run, "began": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "zone": {"name": f"m{run}.{PARENT}", "reference": f"testrobin-measure-parked-{run}"}}
    save(state)
    return state


_TRIALS = None


def trials_part():
    """deploy/aws/measure_parked_trials.py, loaded when it is first needed and handed this module: the trials of plan
    sections 13 and 14."""
    global _TRIALS
    if _TRIALS is None:
        spec = importlib.util.spec_from_file_location("measure_parked_trials", HERE / "measure_parked_trials.py")
        module = importlib.util.module_from_spec(spec)
        module.mp = _Here()
        spec.loader.exec_module(module)
        _TRIALS = module
    return _TRIALS


_SOA = None


def soa_part():
    """deploy/aws/measure_parked_soa.py, loaded when it is first needed and handed this module: the SOA trials of plan
    section 15."""
    global _SOA
    if _SOA is None:
        spec = importlib.util.spec_from_file_location("measure_parked_soa", HERE / "measure_parked_soa.py")
        module = importlib.util.module_from_spec(spec)
        module.mp = _Here()
        spec.loader.exec_module(module)
        _SOA = module
    return _SOA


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


def stamp(wall, state=None, what=None):
    """A new operation entry: sent now, outcome unknown. For a record change it carries a marker of its own, which
    goes into the batch's comment so that a change id found later can be told to be this request's."""
    op = {"sent_at": wall(), "change": None, "synced": False}
    if state is not None:
        op["marker"] = f"REQ-594 measure-parked {state['run']} {what} {secrets.token_hex(8)}"
    return op


def ensure_zone(state, wall=time.time):
    z = state["zone"]
    if not z.get("id"):
        found = find_zone(z["name"], z["reference"])
        if not found:
            say(f"creating the run's zone {z['name']} (reference {z['reference']})")
            if z.get("create"):             # the same request again: its first sending and every id it got stay
                z["create"].setdefault("sent_again_at", []).append(wall())
            else:
                z["create"] = stamp(wall)   # sent, outcome unknown, until the zone is read
            save(state)
            rc, out, err = aws_.aws("route53", "create-hosted-zone", "--name", z["name"], "--caller-reference", z["reference"],
                                    "--hosted-zone-config", "Comment=REQ-594 make measure-parked: disposable,PrivateZone=false",
                                    "--output", "json")
            keep_change(state, z["create"], out if rc == 0 else "", f"the create of the run's zone {z['name']}")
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


def operations(state):
    """Every operation entry of the state: the zone's create and delete, each record set's create attempts and delete,
    the deletes of the run's own zone's records, and the changes of its SOA."""
    z = state["zone"]
    found = [z.get("create"), z.get("delete")] + list(state.get("child_deletes") or []) + list((state.get("soa") or {}).get("ops") or [])
    for entry in (state.get("sets") or {}).values():
        found += list(entry["creates"]) + [entry["delete"]] + list(entry.get("deletes") or [])
    return [op for op in found if op]


def keep_change(state, op, out, what):
    """The change id of an accepted request, from its answer, into the operation's entry and into `pending`, saved at
    once. Returns the id, or None when the answer held none."""
    try:
        change = json.loads(out)["ChangeInfo"]["Id"]
    except (ValueError, KeyError, TypeError):
        change = None
    if not isinstance(change, str) or not origin.CHANGE_ID.fullmatch(change):
        return None
    if op.get("change") and op["change"] != change:
        op.setdefault("earlier", []).append(op["change"])     # every id ever known stays, here and in `pending`
    op["change"] = change
    state.setdefault("pending", {})[change] = what
    save(state)
    return change


def settle_pending(state, pause=time.sleep, clock=time.monotonic):
    """Every change this run knows as accepted and not yet INSYNC is asked again; what reads INSYNC leaves the list and
    its operation is marked synced. Returns the changes still pending, as {id: what}."""
    for change in sorted(state.setdefault("pending", {})):
        if origin.in_sync(change, pause, clock):
            del state["pending"][change]
            for op in operations(state):
                if op.get("change") == change:
                    op["synced"] = True
            save(state)
    return dict(state["pending"])


def name_holds(sets, action, wanted_set, beside=None):
    """Whether the name reads as it must after that change. Without `beside`: after a CREATE that set alone, after a
    DELETE no set of that type. With `beside` (the other record sets that belong at the name, such as the routing
    record beside an address): after a CREATE exactly those and the new set, after a DELETE exactly those; the order of
    a listing means nothing, anything more or less is not it."""
    if beside is None:
        return sets == [wanted_set] if action == "CREATE" else not any(s.get("Type") == wanted_set["Type"] for s in sets)
    wanted = list(beside) + ([wanted_set] if action == "CREATE" else [])
    return len(sets) == len(wanted) and all(w in sets for w in wanted)


def batch_args(op, zone, changes):
    """The one request of a record change, as the arguments of aws_once: one batch of (action, record set) pairs with
    the operation's marker as its comment."""
    batch = json.dumps({"Comment": op["marker"], "Changes": [{"Action": a, "ResourceRecordSet": s} for a, s in changes]})
    return ("route53", "change-resource-record-sets", "--hosted-zone-id", zone, "--change-batch", batch, "--output", "json")


def take_answer(state, op, answer, what, name):
    """The request's answer into its operation: the change id when Route 53 gave one (kept and pending at once), or
    the plain statement that the answer settles nothing. Returns the id or None."""
    rc, out, err = answer
    accepted = keep_change(state, op, out if rc == 0 else "", what)
    if not accepted:
        save(state)
        say(f"the batch's answer settles nothing ({aws_.code_of(err, 'ChangeResourceRecordSets') or aws_.first_line(err) or 'no change id'}); "
            f"{name} is read to see what holds")
    return accepted


def change_exact(state, op, zone, action, wanted_set, pause=time.sleep, clock=time.monotonic, beside=None, settle=True):
    """One batch with one CREATE or DELETE of exactly that record set. `op` is the operation's own entry in the state:
    it was saved as sent before this call; the change's id is saved into it and into `pending` as soon as Route 53
    gives one, and leaves `pending` only when Route 53 says INSYNC. Then, unless `settle` is off, the reading of the
    name that decides (name_holds); Refused when it does not hold. With `settle` off the request is only sent and
    journalled, for a trial that observes while the change takes effect, and settle_change() is called later."""
    name = wanted_set["Name"]
    accepted = take_answer(state, op, aws_once(*batch_args(op, zone, [(action, wanted_set)])), f"{action} {wanted_set['Type']} at {name}", name)
    if not settle:
        return accepted
    if accepted:
        settle_pending(state, pause, clock)
    sets = origin.at_name(zone, name)
    for _ in range(origin.SETTLE - 1):
        if name_holds(sets, action, wanted_set, beside) or accepted:
            break
        pause(origin.SETTLE_PAUSE)
        sets = origin.at_name(zone, name)
    if not name_holds(sets, action, wanted_set, beside):
        raise Refused(f"after the {action}, {name} reads as:\n{origin.described(sets) or '  nothing'}\nwhether the request "
                      "still takes effect is not known; nothing was repaired or removed; run --status before anything else")
    op["seen"] = True
    save(state)
    return accepted


def settle_change(state, op, zone, action, wanted_set, beside=None):
    """After a change that was only sent: one reading of the name. It marks the operation seen when the name holds
    as the change wants, and returns whether the name holds NOW: an earlier reading that held stays written down as
    seen, and is no answer about the name as it is. It waits for nothing."""
    holds = name_holds(origin.at_name(zone, wanted_set["Name"]), action, wanted_set, beside)
    if holds and not op.get("seen"):
        op["seen"] = True
        save(state)
    return holds


def open_create(entry):
    """The one create attempt of that record set whose outcome is not known, or None."""
    waiting = [a for a in entry["creates"] if not a.get("seen") and not a.get("synced") and not a.get("attested")]
    if len(waiting) > 1:
        raise Refused("the state holds more than one unresolved create of one record; nothing was changed")
    return waiting[0] if waiting else None


def open_op(entry):
    """The one change of that record whose outcome is not known, a create or (for a record that is created and
    deleted many times) a delete; None when there is none."""
    def settled(a):
        # A change whose propagation matters to what comes next (the trials' address) is settled only when it is
        # confirmed: INSYNC for its own change id, or every name server of the run's zone giving the state it wants.
        # Having read as applied in Route 53's listing, which shows pending changes too, is not that.
        if a.get("attested") or a.get("never_sent"):    # attested by the operator, or never started by the trial that journalled it
            return True
        return bool(a.get("confirmed")) if a.get("propagation") else bool(a.get("seen") or a.get("synced"))
    waiting = [a for a in list(entry["creates"]) + list(entry.get("deletes") or []) if not settled(a)]
    if len(waiting) > 1:
        raise Refused("the state holds more than one unresolved change of one record; nothing was changed")
    return waiting[0] if waiting else None


def sent_ago(op, wall):
    return f"sent {max(0, int(wall() - op['sent_at']))} s ago" if op.get("sent_at") is not None else "sent at an unknown time"


def ensure_set(state, key, zone, wanted_set, what, pause, clock, wall):
    """That record set alone at its name, with its entry in the state. Created when the name is empty and no earlier
    create of it is unresolved; left when it is there (which settles the one unresolved attempt, if any); refused when
    anything else is at the name. A create whose outcome is unknown is never sent again by itself."""
    entry = state.setdefault("sets", {}).get(key)
    if entry and (entry["zone"], entry["set"]) != (zone, wanted_set):
        raise Refused(f"{what} this run wrote down is another than the one it would make now; nothing was changed")
    sets = origin.at_name(zone, wanted_set["Name"])
    if sets and sets != [wanted_set]:
        raise Refused(f"something else is at {wanted_set['Name']}, so nothing was changed:\n{origin.described(sets)}")
    if entry is None:
        entry = state["sets"][key] = {"zone": zone, "set": wanted_set, "creates": [], "delete": None}
        save(state)
    if entry["delete"]:
        raise Refused(f"{what} is being removed; finish with --remove")
    waiting = open_create(entry)
    if sets == [wanted_set]:
        if waiting:
            waiting["seen"] = True          # the one request outstanding is the one that applied
        late = [x for x in entry["creates"] if x.get("attested") and not x.get("seen")]
        if not waiting and late and not any(x.get("seen") for x in entry["creates"]):
            late[-1]["seen"] = True         # it took effect although it was attested unable to: the reading stands
            say(f"NOTE: {what} reads as there although its create was attested unable to take effect; the reading stands")
        elif not entry["creates"]:
            raise Refused(f"{what} is at its name and this run's state holds no request for it; nothing is concluded from that")
        save(state)
        say(f"{what} is already there, alone at its name")
        return
    if waiting:
        raise Refused(f"UNRESOLVED: a create of {what} was {sent_ago(waiting, wall)} and {wanted_set['Name']} reads empty. "
                      "Whether that request still takes effect is not known, so it is not sent again. See OPERATIONS "
                      "(make measure-parked, UNRESOLVED)")
    say(f"creating {what} at {wanted_set['Name']}")
    attempt = {**stamp(wall, state, f"create {key}"), "seen": False}
    entry["creates"].append(attempt)        # sent, outcome unknown: on disk before the request
    save(state)
    change_exact(state, attempt, zone, "CREATE", wanted_set, pause, clock)


def ensure_delegation(state, parent, pause, clock, wall):
    """The one change to the production zone: an NS record set at the run's zone name, naming that zone's servers."""
    z = state["zone"]
    ensure_set(state, "delegation", parent, rrset(z["name"], "NS", [f"{s}." for s in z["servers"]]), "the delegation",
               pause, clock, wall)


def ensure_routing(state, pause, clock, wall):
    z = state["zone"]
    if not state.get("routing"):
        state["routing"] = {"name": f"origin.{z['name']}", "value": origin.new_value()}   # the value, before any request
        save(state)
    r = state["routing"]
    ensure_set(state, "routing", z["id"], rrset(r["name"], "TXT", [r["value"]]), "the measurement name's routing record",
               pause, clock, wall)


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


def verified(state, ask=None, look=None):
    """Refused unless no change of this run is still pending, each of the run's own name servers gives the routing
    record as its authoritative answer, and the public resolver finds it through the delegation."""
    ask, look = ask or origin.dig, look or resolve
    r, lines, ok = state["routing"], [], True
    for server in state["zone"]["servers"]:
        got = ask(server, r["name"], "TXT")
        ok = ok and got == [r["value"]]
        lines.append(f"  {server}: " + ("no authoritative answer" if got is None else ", ".join(got) or "no TXT record"))
    seen = look(r["name"], "TXT")
    lines.append(f"  through the delegation ({RESOLVER}): " + ("no answer" if seen is None else ", ".join(seen) or "no TXT record"))
    say("the measurement name is answered:\n" + "\n".join(lines))
    if state.get("pending") or not ok or seen != [r["value"]]:
        raise Refused("NOT CONFIRMED: the records are in Route 53's listings, but a change did not read INSYNC, or not every "
                      "one of the run's name servers gives the record, or the public resolver does not find it through the "
                      "delegation yet (it may hold an older 'no such name' for up to the parent zone's negative time, 900 s). "
                      "Nothing was undone; run --dns again in a few minutes: it changes nothing and checks again")


def dns(pause=time.sleep, clock=time.monotonic, ask=None, look=None, wall=time.time):
    state = load()
    parent = origin.zone_id()           # read before a run begins: no state file for a run that cannot start
    if state is None:
        state = begin()
        say(f"a new run {state['run']} begins; its state file is {state_path()}")
    else:
        say(f"the run {state['run']} goes on from its state file {state_path()}")
    if state.get("removed") or state.get("removing"):
        raise Refused(f"the run {state['run']} is removed or being removed; finish with --remove, then move its state file "
                      "away to begin another")
    settle_pending(state, pause, clock)
    ensure_zone(state, wall)
    ensure_delegation(state, parent, pause, clock, wall)
    ensure_routing(state, pause, clock, wall)
    settle_pending(state, pause, clock)     # also the changes no record change waited for, such as the zone's create
    verified(state, ask, look)
    say(f"DONE: the measurement name {state['routing']['name']} exists in the run's own zone, with a routing record and no address")


def status(ask=None, look=None):
    state = load()
    if state is None:
        say(f"no run: no state file at {state_path()}")
        return
    say(f"run {state['run']}, begun {state['began']}{', REMOVED' if state.get('removed') else ''}; state file {state_path()}")
    for change, what in sorted((state.get("pending") or {}).items()):
        say(f"a change this run knows as not yet INSYNC: {change} ({what})")
    for line in pilot_part().status_lines(state) + trials_part().status_lines(state) + soa_part().status_lines(state):
        say(line)
    for key, entry in sorted((state.get("sets") or {}).items()):
        for n, attempt in enumerate(entry["creates"], 1):
            if attempt.get("never_sent"):
                say(f"create {n} of the {key} record ({attempt['marker']}) was journalled and never sent: {attempt['never_sent']['why']}; "
                    "nothing went out and nothing is to resolve")
            elif not attempt.get("seen"):
                how = (f"attested unable to take effect by {attempt['attested']['by']} at {attempt['attested']['at']}" if attempt.get("attested")
                       else "accepted by Route 53 and INSYNC" if attempt.get("synced") else "UNRESOLVED")
                say(f"create {n} of the {key} record ({attempt['marker']}, {sent_ago(attempt, time.time)}) has not been read as applied: {how}")
        if entry["delete"] and not entry["delete"].get("seen"):
            say(f"the delete of the {key} record was sent and has not been read as applied")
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
            verified(state, ask, look)
        except Refused as exc:
            say(str(exc).split(":")[0])


def whole_zone(zone):
    """Every record set of the run's own zone; the zone is small, and a listing that is not whole is refused."""
    # One page as Route 53 itself answers it (--no-paginate): it says IsTruncated. With the AWS CLI's own pagination
    # (--max-items) a complete listing comes back WITHOUT that field (seen on the first live run, 2026-12-01), and then
    # nothing in the answer says that it is whole.
    answer = aws_.asked("the run's zone's records", "route53", "list-resource-record-sets", "--hosted-zone-id", zone, "--no-paginate")
    sets = answer.get("ResourceRecordSets")
    if not isinstance(sets, list) or answer.get("IsTruncated") is not False or answer.get("NextToken") \
            or not all(isinstance(s, dict) and isinstance(s.get("Name"), str) and isinstance(s.get("Type"), str) for s in sets):
        raise Refused("the run's zone's records did not read as one whole list")
    return sets


def not_delegated(parent, name, ask):
    """Whether every name server of the production zone itself says the name is not delegated: its own authoritative
    'no such name' or 'no such record'. A referral, a failure or no answer is not that."""
    return all(ask(server, name, "NS") == [] for server in origin.name_servers(parent))


def remove(pause=time.sleep, clock=time.monotonic, ask=None, wall=time.time, observe=None):
    """The plan's order for this part: the run's records, the delegation, the zone. Each stage goes on only from what
    is confirmed; whatever is unresolved, pending or still there is listed, and the run is not called removed."""
    ask = ask or origin.dig
    state = load()
    if state is None:
        say(f"no run: no state file at {state_path()}; nothing to remove")
        return
    state["removing"] = True
    save(state)
    active = trials_part().still_probing(state, wall)
    if active:      # a probe of a command that was killed may still be running; the removal begins after its latest end
        say(f"a probe of an interrupted trial may still be running; waiting {active:.0f} s before anything is removed")
        pause(active)
    z, left = state["zone"], []
    settle_pending(state, pause, clock)
    if not pilot_part().remove_pilot(state, left, pause, clock, wall, ask):
        # The distribution and the bucket go first (plan section 12): the run's DNS stays while either may still use it.
        raise Refused("STILL THERE OR NOT CONFIRMED:\n" + "\n".join(left) + "\nThe run's DNS was not touched. Run "
                      "make measure-parked ARGS=--remove again; it repeats nothing that is done")
    held = find_zone(z["name"], z["reference"])      # by name and this run's reference; None when it is not there
    if not held and not z.get("id") and z.get("create"):
        # A create of the zone was sent and no zone is there. The same reference again makes the outcome definite:
        # it makes the zone now, or is told the reference was used; a second zone cannot come of it.
        say("the zone's create has an unknown outcome; sending it again with the same reference to settle it")
        rc, out, err = aws_.aws("route53", "create-hosted-zone", "--name", z["name"], "--caller-reference", z["reference"],
                                "--hosted-zone-config", "Comment=REQ-594 make measure-parked: disposable,PrivateZone=false",
                                "--output", "json")
        keep_change(state, z["create"], out if rc == 0 else "", f"the create of the run's zone {z['name']}")
        held = find_zone(z["name"], z["reference"])
        if not held:
            left.append("UNRESOLVED: the create of the run's zone was sent and the zone is not there, also after sending the "
                        f"same reference again ({aws_.code_of(err, 'CreateHostedZone') or aws_.first_line(err)}); run --remove again")
    if held and not z.get("id"):
        z["id"] = held
        save(state)
    if held:
        zone_servers(held, z["name"], z["reference"])                    # it is this run's zone, by name and reference
        for s in whole_zone(held):
            if s["Name"] == z["name"] and s["Type"] in KEEP:
                continue
            say(f"removing {s['Type']} at {s['Name']} from the run's zone")
            op = {**stamp(wall, state, f"delete {s['Type']} in the run's zone"), "seen": False}
            state.setdefault("child_deletes", []).append(op)
            save(state)
            change_exact(state, op, held, "DELETE", s, pause, clock)
    d = (state.get("sets") or {}).get("delegation")
    delegation_gone = True
    if d:
        parent, wanted = d["zone"], d["set"]
        if origin.zone_id() != parent:
            raise Refused("the production zone is another than the one this run wrote down; nothing more was changed")
        sets = origin.at_name(parent, wanted["Name"])
        if sets == [wanted] and not d["creates"]:
            # A record of exactly the planned value is there and this run never sent a create for it: a planned value
            # is no receipt. It is not this run's to delete, and the run's zone stays
            # while the production zone delegates to it.
            delegation_gone = False
            left.append(f"a delegation is at {wanted['Name']} in {PARENT} and this run sent no create for it, so it was left:\n"
                        f"{origin.described(sets)}")
        else:
            if sets == [wanted]:
                say(f"removing the delegation at {wanted['Name']} from {PARENT}")
                if open_create(d):
                    open_create(d)["seen"] = True       # it reads as applied: the one outstanding create is settled
                d["delete"] = {**stamp(wall, state, "delete delegation"), "seen": False}
                save(state)
                change_exact(state, d["delete"], parent, "DELETE", wanted, pause, clock)
                sets = []
            if sets:
                delegation_gone = False
                left.append(f"what is at {wanted['Name']} in {PARENT} is not the delegation this run made, so it was left:\n"
                            f"{origin.described(sets)}")
            elif open_create(d):
                delegation_gone = False
                left.append(f"UNRESOLVED: a create of the delegation was {sent_ago(open_create(d), wall)} and {wanted['Name']} reads "
                            "empty; whether it still takes effect is not known. The run's zone is kept. See OPERATIONS (make "
                            "measure-parked, UNRESOLVED)")
            elif d.get("delete") and not d["delete"].get("synced") and not not_delegated(parent, wanted["Name"], ask):
                delegation_gone = False
                left.append(f"NOT CONFIRMED: the delegation at {wanted['Name']} reads as deleted in Route 53's listing, but its "
                            "change did not read INSYNC and not every name server of the production zone says the name is not delegated")
            else:
                say(f"no delegation is at {wanted['Name']} in {PARENT}")
    pending = settle_pending(state, pause, clock)
    # The zone's boundary, asked on every run (plan section 15): an SOA change that is still open after a reading keeps
    # the zone. Nothing is sent for the SOA and the original is not restored: the zone goes with the SOA it has.
    tools = trials_part().Tools(pause=pause, clock=clock, wall=wall, **({"observe": observe} if observe else {}))
    soa_open = bool(held) and soa_part().holds_the_zone(state, tools, left)
    pending = dict(state.get("pending") or {})
    if held and delegation_gone and not pending and not soa_open:
        say(f"deleting the run's zone {held}")
        z["delete"] = stamp(wall)
        save(state)
        rc, out, err = aws_.aws("route53", "delete-hosted-zone", "--id", held, "--output", "json")
        try:
            change = json.loads(out)["ChangeInfo"]["Id"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            change = None
        if isinstance(change, str) and origin.CHANGE_ID.fullmatch(change):
            z["delete"]["change"] = change
            state["pending"][change] = f"the delete of the run's zone {held}"
            save(state)
            pending = settle_pending(state, pause, clock)
        if find_zone(z["name"], z["reference"]) is not None:
            said = (aws_.code_of(err, "DeleteHostedZone") or aws_.first_line(err)) if rc != 0 else "the delete was accepted"
            left.append(f"the run's zone {held} is still there ({said}); again: make measure-parked ARGS=--remove")
    elif held:
        left.append(f"the run's zone {held} is kept: " + ("a change is still pending" if pending else "a change of its SOA is not settled" if soa_open
                                                               else "its delegation is not confirmed gone"))
    for change, what in sorted(pending.items()):
        left.append(f"PENDING: Route 53 has not said INSYNC for {change} ({what})")
    if left:
        raise Refused("STILL THERE OR NOT CONFIRMED:\n" + "\n".join(left) + "\nNothing is called removed. Run "
                      "make measure-parked ARGS=--remove again; it repeats nothing that is done")
    state["removed"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save(state)
    say(f"REMOVED: the run's records, its delegation and its zone read as gone, and no change is pending. The state file "
        f"{state_path()} stays as the run's record; move it away before another run")


def resolve_create(key, change=None, reason=None, evidence=None, wall=time.time, who=None):
    """What the operator brings to the one unresolved create of that record. It reads AWS and writes the state, nothing
    else, and every call is kept in the state's journal, also one that is refused.
    With a change id: bound to the attempt only when GetChange gives that id with this attempt's own marker as its
    comment; then it is pending like any accepted change. With a reason and evidence: the operator's attestation that
    this one request cannot take effect, refused for an attempt Route 53 is known to have accepted."""
    state = load()
    if state is None:
        raise Refused(f"no run: no state file at {state_path()}")
    entry = state.get("bucket") if key == "bucket" else state.get("soa") if key == "soa" else (state.get("sets") or {}).get(key)
    waiting = (soa_part().open_soa(entry) if key == "soa" else open_op(entry)) if entry else None
    at = datetime.datetime.fromtimestamp(wall(), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = {"at": at, "by": who or getpass.getuser(), "record": key, "attempt": waiting.get("marker") if waiting else None,
             "given": {"change": change} if change is not None else {"reason": reason, "evidence": evidence}}

    def journal(outcome, refuse=True):
        state.setdefault("journal", []).append({**event, "outcome": outcome})
        save(state)
        if refuse:
            raise Refused(f"{outcome}; nothing but the journal was changed")
    if not waiting:
        journal(f"no create of the {key} record is unresolved")
    if change is not None:
        if key == "bucket":
            journal("a bucket's create has no change id; only an attestation with reason and evidence can be written down")
        if not origin.CHANGE_ID.fullmatch(change):
            journal("a change id has the form /change/<letters and digits>")
        if waiting.get("change") and waiting["change"] != change:
            journal(f"this attempt is already known to Route 53 as {waiting['change']}; another id is not put in its place")
        rc, out, err = aws_.aws("route53", "get-change", "--id", change, "--output", "json")
        try:
            info = json.loads(out)["ChangeInfo"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            info = None
        if not isinstance(info, dict) or info.get("Id") != change:
            journal(f"Route 53 did not give the change {change} ({aws_.code_of(err, 'GetChange') or aws_.first_line(err)})")
        if info.get("Comment") != waiting["marker"]:
            journal(f"the change {change} does not carry this attempt's marker, so it is not this request's")
        keep_change(state, waiting, out, (f"the SOA's replacement in {entry['zone']['name']}" if key == "soa" else
                                          f"CREATE {entry['set']['Type']} at {entry['set']['Name']}") + " (id brought by the operator)")
        journal(f"bound to the attempt by its marker; Route 53 says {info.get('Status')}", refuse=False)
        say(f"the change {change} is this attempt's (its comment is the attempt's marker); the next command waits for INSYNC")
        return
    if waiting.get("change"):
        journal(f"Route 53 is known to have accepted this attempt as {waiting['change']}; GetChange decides it, not a word")
    if waiting.get("accepted") or waiting.get("seen"):
        journal("this change was accepted or has read as applied; an attestation that the request cannot take effect is not taken. "
                "If its change id is missing, recover it and give it with --resolve, or wait until the name servers confirm it")
    if not (isinstance(reason, str) and reason.strip() and isinstance(evidence, str) and evidence.strip()):
        journal("an attestation needs a reason and a reference to its evidence")
    waiting["attested"] = {"by": event["by"], "at": at, "reason": reason.strip(), "evidence": evidence.strip(),
                           "that": "this one request cannot take effect",
                           "action": "REPLACE" if key == "soa" else "DELETE" if waiting in (entry.get("deletes") or []) else "CREATE",
                           **({"bucket": entry["name"], "region": entry["region"]} if key == "bucket"
                              else {"zone": entry["zone"]["id"], "batch": [["DELETE", waiting["from"]], ["CREATE", waiting["to"]]]} if key == "soa"
                              else {"zone": entry["zone"], "set": entry["set"]})}
    journal("attested by the operator", refuse=False)
    say(f"written down: {event['by']} attests at {at} that the create of the {key} ({waiting.get('marker') or entry.get('name')}, "
        f"{sent_ago(waiting, wall)}) cannot take effect. This is an attestation, not a reading: time passed, an empty "
        "listing or a missing CloudTrail event are no reason for it")


def main(argv):
    modes = {("--dns",): dns, ("--status",): status, ("--remove",): remove, ("--pilot",): lambda: pilot_part().pilot()}
    run = modes.get(tuple(argv))
    if run is None and argv[:1] == ["--trial"] and len(argv) in (2, 3) and argv[2:] in ([], ["--unprimed"]):
        run = lambda: trials_part().trial(argv[1], unprimed=len(argv) == 3)   # noqa: E731
        if argv[1] in soa_part().KINDS and len(argv) == 2:
            run = lambda: soa_part().trial(argv[1])   # noqa: E731
    if run is None and argv[:1] == ["--resolve"] and len(argv) >= 3 and argv[1] in SETS + ("address", "bucket", "soa"):
        if len(argv) == 3 and argv[2] != "--attest":
            run = lambda: resolve_create(argv[1], change=argv[2])   # noqa: E731
        elif len(argv) == 5 and argv[2] == "--attest":
            run = lambda: resolve_create(argv[1], reason=argv[3], evidence=argv[4])   # noqa: E731
    if run is None:
        print("usage: measure_parked.py --dns|--pilot|--trial <kind> [--unprimed]|--status|--remove|--resolve "
              "delegation|routing|address|bucket|soa (<change id> | --attest <reason> <evidence>)", file=sys.stderr)
        return 2
    try:
        if argv == ["--status"]:
            run()
        else:
            with locked():
                run()
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
