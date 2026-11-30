"""REQ-594 clause 6 (the parked measurement plan, section 15, on sections 13 and 14): the
SOA trials of the parked measurement, beside the probing trials of measure_parked_trials.py.

  make measure-parked ARGS='--trial soa-low'    the run's own zone's SOA with a record TTL and a MINIMUM of 60 s
  make measure-parked ARGS='--trial soa-back'   the original SOA again

Each is one batch that deletes the exact SOA read and creates the other one: one request, a marker, never an UPSERT,
never sent again. Whether Route 53 accepts that for an apex SOA is not established; the first authorised run shows it,
and a refusal stops both kinds for the rest of the run. Nothing here touches the production zone.

What is kept apart for an SOA change (section 15): accepted (the service acknowledged it, with or without a usable id),
seen (the listing shows exactly the intended set), holds now, confirmed (INSYNC for its own id, or without an id every
name server's own apex SOA with the record TTL and all seven fields), and its other ends: attested, refused, never sent.
A confirmed change makes one propagation event, and every event a barrier: its observed time plus the negative time
BEFORE it plus a margin. The washout that wake and cache wait for is the latest of all barriers: a later change does
not shorten the life of an older cached "no such record".
"""
import time

mp = globals().get("mp")                    # measure_parked.py hands itself over when it loads this file

KINDS = {"soa-low": "low", "soa-back": "back"}
LOW = 60                                    # the lowered record TTL and MINIMUM, in seconds
AFTER = 150.0                               # what must still fit after the request: its answer's limit and the reading


def trials():
    return mp.trials_part()


def negative(soa):
    """The negative time an SOA record set gives: the smaller of its record TTL and its MINIMUM field."""
    return min(int(soa["TTL"]), int(soa["ResourceRecords"][0]["Value"].split()[6]))


def lowered(soa):
    fields = soa["ResourceRecords"][0]["Value"].split()
    return {**soa, "TTL": LOW, "ResourceRecords": [{"Value": " ".join(fields[:6] + [str(LOW)])}]}


def begin(state, soa_now):
    """The run's SOA entry, made at the first trial of any kind: the zone it is about and the SOA as first read, which
    no later read replaces."""
    z = state["zone"]
    state["soa"] = {"zone": {"id": z["id"], "name": z["name"], "reference": z["reference"]}, "original": soa_now, "low": lowered(soa_now),
                    "ops": [], "refused": None, "events": [], "barrier": None, "gaps": []}
    mp.save(state)
    return state["soa"]


def closed(op):
    return bool(op.get("confirmed") or op.get("attested") or op.get("refused") or op.get("never_sent"))


def open_soa(entry):
    """The one SOA change whose end is not known, or None. The closed ones are history."""
    waiting = [op for op in entry["ops"] if not closed(op)]
    if len(waiting) > 1:
        raise mp.Refused("the state holds more than one unresolved change of the SOA; nothing was changed")
    return waiting[0] if waiting else None


def expected(entry):
    """The SOA the history expects now: what the latest confirmed change made, or the original."""
    done = sorted((op for op in entry["ops"] if op.get("confirmed")), key=lambda op: op["seq"])
    return done[-1]["to"] if done else entry["original"]


def apex_holds(state, wanted, tools):
    """Whether every recorded name server itself gives exactly that SOA for the zone's apex: an authoritative, complete,
    positive answer with one record, the intended record TTL and all seven fields. Anything else is not agreement."""
    fields = wanted["ResourceRecords"][0]["Value"].split()
    for server in state["zone"]["servers"]:
        seen = tools.observe(server, state["zone"]["name"], "SOA")
        if "unknown" in seen or not seen["authoritative"] or seen["truncated"] or seen["rcode"] != "NOERROR" or len(seen["answers"]) != 1:
            return False
        if seen["answers"][0]["ttl"] != int(wanted["TTL"]) or seen["answers"][0]["value"].split() != fields:
            return False
    return True


def note_event(state, op, by, tools):
    """The propagation event of a confirmed change, once per change (by its seq), and the barrier it gives. The gate
    only ever moves later: a newly confirmed change does not shorten a wait that is still running."""
    entry = state["soa"]
    if any(e["seq"] == op["seq"] for e in entry["events"]):
        return
    event = {"seq": op["seq"], "direction": op["direction"], "observed_at": tools.wall(), "by": by,
             "negative_before": negative(op["from"]), "negative_after": negative(op["to"])}
    entry["events"].append(event)
    until = event["observed_at"] + event["negative_before"] + trials().MARGIN
    if not entry["barrier"] or until > entry["barrier"]["clean_after"]:
        entry["barrier"] = {"clean_after": until, "reason": f"the change {op['seq']} ({op['direction']}) was observed propagated; the negative time before it was "
                                                          f"{event['negative_before']} s"}


def settle(state, op, tools):
    """Reading only. True when the listing shows exactly the intended SOA now, the change is confirmed and nothing of
    the run is pending. The confirmation and its event are saved in one write."""
    mp.settle_pending(state, tools.pause, tools.clock)      # INSYNC for a known id marks its operation (the SOA's too)
    soa_now, _ = trials().negative_time(state)
    holds = soa_now == op["to"]
    if holds:
        op["seen"] = True
    if holds and not op.get("confirmed"):
        by = "INSYNC" if op.get("synced") else ("every name server of the run's zone" if not op.get("change") and apex_holds(state, op["to"], tools) else None)
        if by:
            op["confirmed"], op["confirmed_by"] = True, by
            note_event(state, op, by, tools)
    mp.save(state)
    return holds and bool(op.get("confirmed")) and not state.get("pending")


def settle_open(state, tools):
    """The open SOA change settled by reading if it can be; returns the change that is still open, or None."""
    entry = state.get("soa")
    waiting = open_soa(entry) if entry else None
    if waiting and settle(state, waiting, tools):
        mp.say(f"an earlier change of the SOA ({waiting['marker']}) is settled now: it holds and is confirmed by {waiting['confirmed_by']}. "
               "The trial it belonged to stays as it ended")
        return None
    return waiting


def uncovered(entry):
    """The confirmed changes that have neither their propagation event nor a recorded gap that covers them. Reads only."""
    try:
        covered = {seq for gap in entry["gaps"] for seq in gap["changes_without_an_event"]}
        return [op["seq"] for op in entry["ops"] if op.get("confirmed") and op["seq"] not in covered
                and not any(e["seq"] == op["seq"] for e in entry["events"])]
    except (KeyError, TypeError):
        raise mp.Refused("the SOA's history in the state does not read; no trial that needs clean caches starts")


def washout_until(entry):
    """The wall time until which the washout runs, from the retained facts alone, or None when no change was ever
    confirmed: the latest of every event's own barrier (its observed time plus the negative time before it plus the
    margin), every recorded gap's conservative barrier and the barrier kept in the state. With a confirmed history a
    kept barrier that is missing or does not read is a refusal, never "no wait". It reads
    only and writes nothing: --status calls it without the lock."""
    try:
        required = ([float(e["observed_at"]) + float(e["negative_before"]) + trials().MARGIN for e in entry["events"]]
                    + [float(g["clean_after"]) for g in entry["gaps"]])
        return max(required + [float(entry["barrier"]["clean_after"])]) if required else None
    except (KeyError, TypeError, ValueError):
        raise mp.Refused("the SOA's washout time in the state does not read although the SOA was changed; no trial that needs clean caches starts")


def cover_gaps(state, tools):
    """Under the lock only (a trial's admission): a confirmed change without its event is a gap in the history. For
    every gap not yet covered, the SOA expected NOW is confirmed again (never an old value), the gap is written down
    with the changes it covers, and a conservative barrier is set from then with the largest negative time involved.
    A gap that is covered is not started again; a new one is not excused by an older one."""
    entry = state["soa"]
    missing = uncovered(entry)
    if not missing:
        return
    want = expected(entry)
    soa_now, _ = trials().negative_time(state)
    if soa_now != want or not apex_holds(state, want, tools):
        raise mp.Refused("the SOA's history has a gap and the SOA it expects now cannot be confirmed at every name server; no trial that needs clean caches starts")
    largest = max(negative(s) for op in entry["ops"] for s in (op["from"], op["to"]))
    until = tools.wall() + largest + trials().MARGIN
    reason = (f"a conservative wait: the changes {missing} have no propagation event; counted from when that was found, with the largest "
              f"negative time involved ({largest} s)")
    entry["gaps"].append({"found_at": tools.wall(), "changes_without_an_event": missing, "confirmed_now": "every name server of the run's zone",
                          "clean_after": until, "reason": reason})
    if not entry["barrier"] or until > entry["barrier"]["clean_after"]:
        entry["barrier"] = {"clean_after": until, "reason": reason}
    mp.save(state)


def washout_left(state, tools):
    """Seconds until caches that held a "no such record" from before an SOA change can be taken as clean; 0 when no
    change was ever confirmed. For a trial's admission, under the lock: gaps in the history are covered first."""
    if not state.get("soa"):
        return 0.0
    cover_gaps(state, tools)
    until = washout_until(state["soa"])
    return 0.0 if until is None else max(0.0, until - tools.wall())


def as_expected(state, soa_now):
    """Refused when the SOA just read is not the one the run's history expects. Asked before a trial and after it: an
    SOA that changed while a trial ran, without a change of this run that explains it, makes the trial no result. The
    original and the history are never replaced by the reading."""
    if soa_now != expected(state["soa"]):
        raise mp.Refused("the run's zone's SOA is not the one its history expects, and no change of this run explains it")


def gate(state, kind, tools, soa_now):
    """For a probing trial, after its reading of the state: no open SOA change, the SOA the history expects (an SOA that
    differs without a change that explains it authorises nothing), and for wake and cache the washout."""
    entry = state.get("soa") or begin(state, soa_now)
    if settle_open(state, tools):
        raise mp.Refused("a change of the SOA is unresolved or still pending; no trial starts (see --status, --resolve soa)")
    try:
        as_expected(state, soa_now)
    except mp.Refused as exc:
        raise mp.Refused(f"{exc}; no trial starts")
    if kind in ("wake", "cache"):
        left = washout_left(state, tools)
        if left > 0:
            why = (state["soa"].get("barrier") or {}).get("reason") or "from the propagation events the state holds"
            raise mp.Refused(f"the SOA was changed and caches may still hold an older answer: {left:.0f} s of the washout are left "
                             f"({why}); a {kind} trial does not start before")


def dns_side(state, tools):
    """What an SOA trial reads, before and after (the exception to "every kind reads the whole state": the distribution
    and the origin are no evidence about the SOA of the run's own zone while the name has no address): the recorded
    run's zone by id, name and caller reference; exactly the routing record at the measurement name; every name
    server's own answers; no open or pending change. Returns (the SOA as listed, its negative time)."""
    z, r = state["zone"], state["routing"]
    mp.zone_servers(z["id"], z["name"], z["reference"])                 # the recorded run's zone, never another
    sets = mp.origin.at_name(z["id"], r["name"])
    if sets != [mp.rrset(r["name"], "TXT", [r["value"]])]:
        raise mp.Refused(f"the measurement name does not hold exactly its routing record:\n{mp.origin.described(sets) or '  nothing'}")
    held = (state.get("sets") or {}).get("address")
    if (held and mp.open_op(held)) or state.get("pending"):
        raise mp.Refused("a change of the address is unresolved, or a change of this run is still pending; see --status")
    for server in z["servers"]:
        if not trials().holds(tools.observe(server, r["name"], "A"), []) or not trials().holds(tools.observe(server, r["name"], "TXT"), [r["value"]]):
            raise mp.Refused(f"the name server {server} does not give the measurement name as it must be (its routing record, no address)")
    return trials().negative_time(state)


def trial(kind, tools=None):
    t = trials()
    tools = tools or t.Tools()
    state = mp.load()
    if state is None or not state.get("routing") or not (state.get("zone") or {}).get("servers"):
        raise mp.Refused("the run's DNS is not there yet: make measure-parked ARGS=--dns first")
    if state.get("removed") or state.get("removing"):
        raise mp.Refused(f"the run {state['run']} is removed or being removed; finish with --remove")
    left = t.budget_left(state, tools.wall)
    if left <= 0:
        raise mp.Refused("the run's two hours are over (or its beginning cannot be read): no new trial starts; make measure-parked ARGS=--remove")
    ends = tools.clock() + left

    def remaining():
        return ends - tools.clock()
    t.probing_over(state, tools.wall)
    for old in t.unfinished(state):
        old["ended"], old["why"] = "incomplete", "no end was written; found by a later command"
    mp.save(state)
    mp.settle_pending(state, tools.pause, tools.clock)
    if state.get("endpoint"):                   # a run with the pilot can have an address change of an earlier trial open
        t.settle_address_open(state, tools)
    soa_now, _ = dns_side(state, tools)
    entry = state.get("soa") or begin(state, soa_now)
    if entry["refused"]:
        raise mp.Refused(f"Route 53 refused the SOA's replacement earlier in this run (change {entry['refused']['seq']}: {entry['refused']['text']}); "
                         "the SOA trials do not run again in this run")
    if settle_open(state, tools):
        raise mp.Refused("a change of the SOA is unresolved or still pending; nothing is sent (see --status, --resolve soa)")
    soa_now, _ = t.negative_time(state)
    try:
        as_expected(state, soa_now)
    except mp.Refused as exc:
        raise mp.Refused(f"{exc}; nothing is sent")
    start, to = (entry["original"], entry["low"]) if KINDS[kind] == "low" else (entry["low"], entry["original"])
    if soa_now == to:
        mp.say(f"the SOA is already at the requested setting (record TTL {to['TTL']} s, negative time {negative(to)} s); nothing was sent")
        return
    if remaining() < AFTER:
        raise mp.Refused(f"an SOA trial may need {AFTER:.0f} s and {max(0.0, remaining()):.0f} s of the run's two hours are left; it is not started")
    reserved = t.reserve_trial(state, kind, tools.wall)
    try:
        record = t.Record(state)
        record.write("trial-start", trial=reserved["id"], run=state["run"], kind=kind, before={"soa": soa_now, "negative_time": negative(soa_now)},
                     intends={"DELETE": start, "CREATE": to}, budget_left=remaining())
    except t.EvidenceLost as exc:
        raise mp.Refused(f"{exc}; the trial {reserved['id']} did not begin and nothing was sent")
    reserved["started"] = True
    op = {**mp.stamp(tools.wall, state, f"soa {KINDS[kind]}"), "seq": len(entry["ops"]) + 1, "direction": KINDS[kind], "trial": reserved["id"],
          "from": start, "to": to, "accepted": False, "seen": False, "propagation": True, "confirmed": False}
    entry["ops"].append(op)                     # sent, outcome unknown: on disk before the request
    mp.save(state)
    lost, outcome, why = None, None, None

    def write(line, /, **fields):
        nonlocal lost
        if lost:
            return
        try:
            record.write(line, trial=reserved["id"], **fields)
        except t.EvidenceLost as exc:
            lost = str(exc)
    write("change", phase="journalled", marker=op["marker"], seq=op["seq"], direction=op["direction"])
    if lost or remaining() < AFTER:             # the launch: after the reading, the journal and the record's line
        op["never_sent"] = {"at": tools.wall(), "why": lost or "the run's two hours could no longer hold what must follow the change"}
        mp.save(state)
        write("change", phase="never-sent", marker=op["marker"])
        outcome, why = "incomplete", lost or "the run's two hours ended before the change could be sent"
    else:
        rc, out, err = mp.aws_once(*mp.batch_args(op, entry["zone"]["id"], [("DELETE", start), ("CREATE", to)]))
        if rc == 0:
            op["accepted"] = True               # the service acknowledged it: kept before anything else can fail
            mp.save(state)
            mp.keep_change(state, op, out, f"the SOA's replacement ({op['direction']}) in {entry['zone']['name']}")
        elif mp.aws_.code_of(err, "ChangeResourceRecordSets") == "InvalidChangeBatch":
            op["refused"] = {"at": tools.wall(), "code": "InvalidChangeBatch", "text": mp.aws_.first_line(err)}
            entry["refused"] = {"seq": op["seq"], "text": op["refused"]["text"]}
            mp.save(state)
        else:
            mp.say(f"the batch's answer settles nothing ({mp.aws_.code_of(err, 'ChangeResourceRecordSets') or mp.aws_.first_line(err) or 'no answer'}); the SOA is read")
        write("change", phase="answer", accepted=op["accepted"], change=op.get("change"), refused=op.get("refused"),
              said=None if rc == 0 else (err or "")[:trials().KEPT])
        if op.get("refused"):
            outcome, why = "incomplete", "Route 53 refused the SOA replacement"
        elif not settle(state, op, tools):
            outcome, why = "incomplete", "the SOA's change is not confirmed; it stays the open SOA change (see --status, --resolve soa)"
    after = None
    if outcome is None:
        try:
            after, _ = dns_side(state, tools)
            as_expected(state, after)               # what this trial confirmed must be what the zone holds at its end
        except mp.Refused as exc:
            outcome, why = "void", f"after the trial: {exc}"
    if outcome is None:
        outcome, why = ("incomplete", lost) if lost else ("valid", None)
    write("trial-end", outcome=outcome, why=why, after={"soa": after} if after else None, events=entry["events"], barrier=entry["barrier"])
    if lost and outcome == "valid":
        outcome, why = "incomplete", lost
    record.close()
    reserved["ended"], reserved["why"] = outcome, why
    mp.save(state)
    mp.say(f"the trial {reserved['id']} ended {outcome}" + (f": {why}" if why else "") + f"; its record is {record.path}")
    if outcome != "valid":
        raise mp.Refused(f"{outcome.upper()}: the trial {reserved['id']} is not a result ({why}). Nothing was rolled back; see --status")
    mp.say(f"  the SOA's negative time is {negative(to)} s now; wake and cache trials start after {entry['barrier']['clean_after'] - tools.wall():.0f} s")


def status_lines(state, wall=time.time):
    entry = state.get("soa")
    if not entry:
        return []
    lines = [f"the SOA the run's history expects: record TTL {expected(entry)['TTL']} s, negative time {negative(expected(entry))} s "
             f"(the original: {negative(entry['original'])} s)"]
    for op in entry["ops"]:
        how = ("confirmed by " + op["confirmed_by"] if op.get("confirmed") else "refused by Route 53: " + op["refused"]["text"] if op.get("refused")
               else "journalled and never sent: " + op["never_sent"]["why"] if op.get("never_sent")
               else f"attested unable to take effect by {op['attested']['by']}" if op.get("attested")
               else "OPEN: " + ("accepted by Route 53" + ("" if op.get("change") else " without a usable change id") if op.get("accepted") else "no acknowledgement came")
               + ("; it reads as applied and its propagation is not confirmed" if op.get("seen") else "; it does not read as applied")
               + ". No trial starts and the zone is kept until it is settled (--resolve soa)")
        lines.append(f"SOA change {op['seq']} ({op['direction']}, {op['marker']}): {how}")
    for gap in entry["gaps"]:
        lines.append(f"the SOA's history has a gap (changes {gap['changes_without_an_event']} without an event); a conservative wait was set")
    try:                                        # reading only: --status runs without the lock and never writes the state
        gap = uncovered(entry)
        if gap:
            lines.append(f"the SOA's history has a gap that no command has covered yet (changes {gap} without an event): the next wake or cache "
                         "trial confirms the SOA again and sets a conservative wait before it may start")
        until = washout_until(entry)
        if until is not None:
            left = max(0.0, until - wall())
            lines.append(f"the washout for wake and cache: {left:.0f} s left ({(entry.get('barrier') or {}).get('reason') or 'from the propagation events'})"
                         if left else "the washout for wake and cache is over" + (", apart from the gap above" if gap else ""))
    except mp.Refused as exc:
        lines.append(f"the washout for wake and cache: {exc}")
    return lines


def holds_the_zone(state, tools, left):
    """For --remove, at the zone's boundary on every run: an SOA change that is still open after a reading keeps the
    zone, and says so. The removal sends no SOA change and does not restore the original."""
    if not state.get("soa"):
        return False
    waiting = settle_open(state, tools)
    if not waiting:
        return False
    left.append(("PENDING" if waiting.get("change") else "UNRESOLVED") + f": a change of the run's zone's SOA ({waiting['marker']}) is not settled; "
                "the zone is kept. See OPERATIONS (make measure-parked, --resolve soa)")
    return True
