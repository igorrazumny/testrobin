"""REQ-594 clause 6, step 6 part 2 (the step 6 plan, sections 2 and 3): the origin name's mover.

It makes origin.app.testrobin.ai live (one A record with the task's address, and the routing record naming it) or
parked (the routing record alone), and it is the only thing that changes the name after the hand-over. It has no I/O
of its own: its caller gives it an `env` (below), so the bootstrap command (deploy/aws/origin.py, the aws command) and
later the lifecycle owner (boto3) run the same rules.

The rules it keeps (the plan's section 2):
- One call of step() takes at most the next step and returns; nothing waits inside it. The caller calls again.
- The journal is one value in the lifecycle's state item, written only with a condition on the version read. A write
  that loses the condition, or whose outcome is not known, sends nothing.
- One change is outstanding at most. Its entry, with the exact batch, its marker, and the owner and revision it will
  publish, is in the journal before the one request goes out. The request is never sent a second time.
- A change is closed only by evidence: its own id read as INSYNC, with the wanted pair in Route 53's listing and on
  every name server; or, when it is RECORDED that the one request got no answer, Route 53's listing AND every
  authoritative name server giving exactly the pair it wanted, which carries a revision nobody else has; or Route 53's
  own refusal of that one request; or this very call knowing that it did not send. The OLD state proves nothing: a
  request can still be on its way. Such a change stays open, and while one is open nothing else is changed.
- What became of the request (accepted with its id, refused, not answered) is the request's receipt. A change that is
  recorded as not answered still takes its own request's later answer, accepted with its id or refused, and nothing
  else: not "never sent", and never a second answer over an accepted one. A receipt is called recorded only when the
  journal holds exactly it: written by this call, or found by reading back after a write that was not answered. One
  the journal as read can take nothing of, at the hand-in's entry or after such a read-back, is answered "stopped",
  and nothing is written. A change whose
  receipt is not in the journal ("dispatching") is never closed by the name servers: Route 53 may have given it an id,
  and an id is settled only by its own INSYNC. When the receipt cannot be written, step() returns it and the caller
  hands it in again; a call never treats a change as its own because of its owner and number: every claim has an
  identity of its own, and only the claim a call made itself is closed as never sent.
- A batch deletes exactly the record sets that were read and creates the new ones; every change raises `rev`, and a
  revision is never used twice.
- The hand-over (the origin name plan's four duties): the journal first holds the hand-over's identity and the exact
  setup value; then the mark /testrobin/origin/handed-over is created with that identity; only then the first change,
  which deletes that exact setup value and publishes this mover's owner even when the name stays parked. An absent
  name is never created here. A mark that names another identity, or a mark without a journal, stops everything.
- Every fact about a claim that settles a receipt, makes a fence or is given to a caller rests on a reading of the
  journal that passed ONE check (unsound): this mover's whole journal, and at a read-back the very journal the call
  began with. A reading that does not pass is evidence of nothing: nothing is written on it, the receipt stays with
  whoever has it, and the answer says nothing of where the claim is (the owner's contract, I3).
- view() reads and never writes.

env gives: load() -> (version or None, journal or None); save(version, journal) -> "ok" | "conflict" | "unknown";
listing() -> the record sets at the name, whole; servers() -> one {"TXT": [...] or None, "A": [...] or None} per
authoritative name server; send(batch) -> ("accepted", id) | ("refused", code) | ("unknown", why) | ("unsent", why), exactly one request,
where "refused" is the adapter's word that Route 53 itself answered this one request with a code that means nothing
was applied (never a time-out, an unreadable or a lost answer), and "unsent" is its word that it did not launch the
request at all (never said after a launch);
change_status(id) -> "INSYNC" | "PENDING" | None; mark_read() -> the mark's value or None when it is not there;
mark_create(value) -> "created" | "exists" | "unknown"; new_id() -> 32 hex digits; now() -> a time as text;
zone and name. Each may raise Unreadable; step() then reports it and has changed nothing in that call after it.
"""
import re

TTL = 60
KEEP = 5                                            # closed changes kept in the journal; an open one is never dropped
BOOT = re.compile(r'"v=1 rev=0 owner=setup-[0-9a-f]{16} mode=parked target=none"')
FORM = re.compile(r'"v=1 rev=(0|[1-9][0-9]*) owner=(setup-[0-9a-f]{16}|[0-9a-f]{32}) mode=(parked|live) target=(none|[0-9]{1,3}(?:\.[0-9]{1,3}){3})"')
ADDRESS = re.compile(r"(?:(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])")
ID = re.compile(r"[0-9a-f]{32}")
NEVER_SENT = "never sent by its caller"             # how a receipt says that its request was not launched at all
OPEN_AS, CLOSED_AS = ("dispatching", "accepted", "unanswered"), ("accepted", "unanswered", "never_sent")      # what an open and a closed change say became of their request; a closed one also "refused: <code>"
UNRESOLVED = ("UNRESOLVED: the old state does not prove this request cannot still apply; no new change will be sent. "
              "It closes by itself when Route 53 and every name server give the wanted pair, or when its change id reads INSYNC")


class Unreadable(Exception):
    """Something could not be read or did not read as expected; the text says what."""


def txt(rev, owner, mode, address):
    return f'"v=1 rev={rev} owner={owner} mode={mode} target={address or "none"}"'


def pair(name, value, address):
    """The record sets of one state, as Route 53 lists them: the routing record, and the address when live."""
    sets = [{"Name": name, "Type": "TXT", "TTL": TTL, "ResourceRecords": [{"Value": value}]}]
    if address:
        sets.insert(0, {"Name": name, "Type": "A", "TTL": TTL, "ResourceRecords": [{"Value": address}]})
    return sets


def canonical(name, sets):
    """What the name holds, when it holds exactly one state of the plan: {"txt", "rev", "owner", "mode", "address"}.
    Anything else (another type, two values, another TTL, a live record without its address or with another one, a
    parked record with an address) raises Unreadable with what is there."""
    texts = [s for s in sets if s.get("Type") == "TXT"]
    value = texts[0]["ResourceRecords"][0].get("Value") if len(texts) == 1 and len(texts[0].get("ResourceRecords") or []) == 1 else None
    found = FORM.fullmatch(value) if isinstance(value, str) else None
    if found:
        rev, owner, mode, target = found.groups()
        address = None if target == "none" else target
        if (mode == "live") == bool(address) and (not address or ADDRESS.fullmatch(address)):
            state = {"txt": value, "rev": int(rev), "owner": owner, "mode": mode, "address": address}
            if sorted(sets, key=lambda s: s["Type"]) == pair(name, value, address):
                return state
    raise Unreadable(f"the name does not hold exactly one state of the plan: {sets!r}")


def listed(env, op):
    """Whether Route 53's listing holds exactly the pair `op` wanted."""
    want = op["want"]
    return sorted(env.listing(), key=lambda s: s["Type"]) == pair(env.name, want["txt"], want["address"])


def served(env, op):
    """Whether every authoritative name server gives exactly the pair `op` wanted."""
    want, answers = op["want"], env.servers()
    return bool(answers) and all(a.get("TXT") == [want["txt"]] and a.get("A") == ([want["address"]] if want["address"] else [])
                                 for a in answers)


def close(journal, op, outcome, confirmed, now):
    op = dict(op, outcome=outcome, confirmed=confirmed, closed=now)
    journal = dict(journal, open=None, done=(journal.get("done") or [])[-(KEEP - 1):] + [op])
    if confirmed:                                     # the id and how it was confirmed stay with what is published: the
        journal.update(published=dict(op["want"], id=op.get("id"), claim=op.get("claim"), confirmed=confirmed), rev=op["want"]["rev"])   # "insync" rule recognises it by them
    return journal


def result(state, text, **more):
    return {"state": state, "text": text, **more}


def evidence(state, version, confirmed):
    """What a "done" rests on, for a caller that keeps it (the owner's contract, I1): the target, its revision, the claim and
    the change id that published it, how THIS result was confirmed, and the journal version at which that holds (the
    version after this call's own confirming save, or the version read when the target was already published)."""
    return {"target": [state["mode"], state["address"]], "revision": state["rev"], "claim": state.get("claim"), "id": state.get("id"),
            "confirmed": confirmed, "version": version}


def is_want(op, want):
    return want is not None and (op["want"]["mode"], op["want"]["address"]) == tuple(want)


def takes(op, receipt):
    """Whether the open change takes this receipt. It must carry this very claim. A change of whose request nothing is
    recorded yet ("dispatching") takes any receipt. One that is RECORDED as unanswered takes only its own request's
    later terminal answer: accepted, or Route 53's refusal (the owner's contract, I3). "Not answered" again says
    nothing new, "never sent" is no answer of a request that is recorded as sent, and an accepted change takes
    nothing more: neither another outcome nor another id."""
    if not op or op.get("claim") != receipt["claim"]:
        return False
    late = receipt["outcome"] == "accepted" or (receipt["outcome"] == "refused" and not never_sent(receipt))
    return op["outcome"] == "dispatching" or (op["outcome"] == "unanswered" and late)


def record(env, version, journal, receipt):
    """Write what became of the one request into the open change: the save's answer, or "stopped". The receipt is
    {"claim", "outcome": accepted | unanswered | refused, "detail"}. It is written only into the open change that
    takes it (takes); anything else in the journal is left as it is."""
    op = (journal or {}).get("open")
    if not takes(op, receipt):
        return "stopped"
    if receipt["outcome"] == "refused":
        new = close(journal, op, f"refused: {receipt['detail']}", None, env.now())
    else:
        new = dict(journal, open=dict(op, outcome=receipt["outcome"], id=receipt["detail"] if receipt["outcome"] == "accepted" else None))
    return env.save(version, new)


def holds(journal, receipt):
    """Whether the journal holds exactly this receipt: its claim open with this very answer (for an acceptance, with
    this id), or closed by the entry this answer makes. Another answer for the same claim is not this receipt, and
    neither is another id (the owner's contract, section 4a.1)."""
    outcome, detail = receipt["outcome"], receipt.get("detail")
    op = (journal or {}).get("open")
    if op and op.get("claim") == receipt["claim"]:
        return op.get("outcome") == outcome and (outcome != "accepted" or op.get("id") == detail)
    closed = [d for d in (journal or {}).get("done") or [] if d.get("claim") == receipt["claim"]]
    if not closed:
        return False
    if never_sent(receipt) and closed[-1].get("outcome") == "never_sent":
        return True                                   # the claim's own closing, made by the call that knew it sent nothing
    return closed[-1].get("outcome") == (f"refused: {detail}" if outcome == "refused" else outcome) and (outcome != "accepted" or closed[-1].get("id") == detail)


def never_sent(receipt):
    """Whether a receipt says that its request was not launched at all."""
    return receipt["outcome"] == "refused" and str(receipt.get("detail")).startswith(NEVER_SENT)


def where(journal, claim):
    """What the journal as read holds for a claim, for a caller that must say why a receipt settles nothing (the owner's
    contract, section 4a.1): the open change, a closed one, or neither."""
    op = (journal or {}).get("open")
    if op and op.get("claim") == claim:
        return {"where": "open", "outcome": op.get("outcome"), "id": op.get("id")}
    closed = [d for d in (journal or {}).get("done") or [] if d.get("claim") == claim]
    if closed:
        return {"where": "closed", "outcome": closed[-1].get("outcome"), "id": closed[-1].get("id")}
    return {"where": "absent", "outcome": None, "id": None}


def whole(number, least=0):
    """A whole number of at least `least`; a boolean is no number."""
    return isinstance(number, int) and not isinstance(number, bool) and number >= least


def entry(op, outcomes):
    """Whether an open or a closed change reads as one, as far as where() and holds() read it: its claim's identity,
    an outcome the mover writes for an entry in that place, and an id exactly when it was accepted."""
    if not isinstance(op, dict) or not isinstance(op.get("claim"), str) or not ID.fullmatch(op["claim"]):
        return False
    outcome, change = op.get("outcome"), op.get("id")
    refused = outcomes is CLOSED_AS and isinstance(outcome, str) and outcome.startswith("refused: ")
    return (refused or outcome in outcomes) and (isinstance(change, str) and bool(change) if outcome == "accepted" else change is None)


def published_as(published, owner):
    """Whether the published state reads as none, or as one whole state of the plan in the mover's own text for this
    owner. Its change id and its claim are not asked: a state published before the mover kept them is valid."""
    if published is None:
        return True
    if not isinstance(published, dict):
        return False
    rev, mode, address = published.get("rev"), published.get("mode"), published.get("address")
    return (whole(rev) and mode in ("live", "parked") and (mode == "live") == bool(address)
            and (address is None or (isinstance(address, str) and bool(ADDRESS.fullmatch(address))))
            and published.get("txt") == txt(rev, owner, mode, address))


def unsound(env, version, journal, like=None):
    """Why a reading of the journal is not this mover's whole journal; None when it is (the owner's contract, I3).
    Every fact about a claim that settles a receipt, makes a fence or is given to a caller (holds, where) rests on a
    reading that passed. `like` is the journal the call began with: a read-back must be that very journal, the same
    hand-over and owner, and another journal for the same zone and name is not. Nothing here repairs or completes
    anything; a member the mover does not know (the owner's `active`) is not looked at."""
    if not whole(version, 1) or not isinstance(journal, dict):
        return "it has no version and value of a journal"
    bound = journal.get("handover")
    if not (isinstance(bound, dict) and (bound.get("zone"), bound.get("name")) == (env.zone, env.name) and isinstance(bound.get("id"), str)
            and ID.fullmatch(bound["id"]) and isinstance(bound.get("setup"), str) and BOOT.fullmatch(bound["setup"])
            and isinstance(bound.get("at"), str) and bound["at"]):
        return "its hand-over is not one for this zone and name with its identity, its setup value and its time"
    if journal.get("owner") != bound["id"]:
        return "its owner is not its hand-over's identity"
    if not (whole(journal.get("seq")) and whole(journal.get("rev"))):
        return "its sequence or its revision is not a whole number"
    if not ("published" in journal and "open" in journal and "done" in journal):
        return "published, open or done is not there"
    if not published_as(journal["published"], bound["id"]):
        return "its published state is not one whole state of the plan of this owner"
    if not ((journal["open"] is None or entry(journal["open"], OPEN_AS)) and isinstance(journal["done"], list) and all(entry(done, CLOSED_AS) for done in journal["done"])):
        return "its open change or a closed one does not read as a change with its claim, its outcome and its id"
    if like is not None and not (like.get("owner") == bound["id"] == (like.get("handover") or {}).get("id")):
        return "it is not the journal this call began with: another hand-over or owner"
    return None


def keep(env, version, journal, receipt):
    """record(), and when its write was not answered: read, and ask the journal read what the hand-in's entry asks.
    ("recorded", None) when it holds exactly this receipt (holds), or takes it and is written once more. ("stopped",
    what the journal read back holds for that claim: where()) when the journal as read can take nothing of it (another answer or another id for its claim, a claim closed
    otherwise, or no such claim): nothing is written then, an accepted change is never given another id, and the
    receipt is not called recorded. ("unsaved", why) when a write or a read was not confirmed, and when the journal
    read back is not this mover's whole journal as the call found it (unsound): such a reading says nothing of the
    receipt or of its claim. It never raises: a store that cannot be read or written at this moment must not cost the
    caller the receipt it holds."""
    try:
        try:
            saved = record(env, version, journal, receipt)
        except Unreadable:
            saved = "unknown"                         # a write that raised may have been kept: read, as after no answer
        if saved == "ok":
            return "recorded", None
        again, kept = env.load()
        why = unsound(env, again, kept, like=journal)
        if why:                                       # evidence of nothing: neither recorded nor stopped with what it holds
            return "unsaved", f"the journal as read back is not this mover's whole journal as this call found it: {why}"
        if holds(kept, receipt):
            return "recorded", None                   # the write was kept without its answer
        saved = record(env, again, kept, receipt)     # "stopped" when the journal as read does not take it
        if saved == "ok":
            return "recorded", None
        if saved == "stopped":
            return "stopped", where(kept, receipt["claim"])
        return "unsaved", f"the journal's write answered {saved}"
    except Unreadable as failed:
        return "unsaved", f"the journal could not be read or written ({failed})"


def unsettled(env, version, journal, receipt):
    """The answer for a receipt handed in that the open change does not take. "recorded" when the journal holds exactly
    it already (holds: the claim's own closing as never sent included, whose answer may have been lost). For a NEVER-SENT
    receipt whose claim is neither open nor among the closed changes kept, absence at one reading is no evidence: the
    claim's own write can be unanswered and still land. The journal as read, which is this mover's whole journal (step
    asked unsound before this), is written again unchanged at the version read; confirmed, no earlier write can apply
    and the receipt is "void": finally settled without a change (never "done"; nothing is published). Everything else
    is "stopped". A "stopped" and a "void" say what the journal holds for that claim (where), so that the caller can
    say why."""
    seen = where(journal, receipt["claim"])
    if holds(journal, receipt):
        return result("recorded", f"the receipt of claim {receipt['claim']} is in the journal already ({receipt['outcome']})")
    if never_sent(receipt) and seen["where"] == "absent":
        saved = env.save(version, journal)            # the fence: only a confirmed write counts
        if saved == "ok":
            return result("void", f"claim {receipt['claim']} is not in the journal and can no longer be written; nothing was sent, and its receipt is settled", journal=seen)
        return result("stopped", f"claim {receipt['claim']} is not in the journal as read, and that it can no longer be written is not settled "
                                 f"(the journal's write answered {saved}); nothing was sent", journal=seen)
    return result("stopped", "the receipt names no open change of this journal that it could settle; nothing was written", journal=seen)


PROOFS = ("servers", "insync")


def settle(env, version, journal, want, proof="servers"):
    """One look at the open change. It is closed by evidence only (the module's rules); otherwise it stays open.
    `proof` is the caller's rule for propagation (step's docstring)."""
    op = journal["open"]
    if op["outcome"] == "dispatching":
        return result("unresolved", f"change {op['seq']} (claim {op['claim']}) was claimed and what became of its request is not "
                                    "recorded: it may have been sent, and Route 53 may have given it an id. It is closed only with its "
                                    "receipt (step's receipt, from the call that sent it); no new change will be sent", claim=op["claim"])
    if op["outcome"] == "accepted":
        status = env.change_status(op["id"])
        if status != "INSYNC":
            return result("pending", f"change {op['seq']} ({op['id']}) reads {status or 'unreadable'}, not yet INSYNC")
        if not listed(env, op):
            return result("drift", f"change {op['seq']} ({op['id']}) is INSYNC and Route 53's listing does not hold the pair it "
                                   "wanted: the name was changed since. Nothing is repaired and the change stays open: read with view()")
        if proof == "servers" and not served(env, op):
            return result("pending", f"change {op['seq']} ({op['id']}) is INSYNC; not every name server gives the wanted pair yet")
        confirmed = "insync"
    elif proof == "servers" and listed(env, op) and served(env, op):
        confirmed = "servers"                        # recorded as unanswered: only the wanted pair itself, everywhere
    elif proof != "servers":                         # no id, and this caller reads no name server: the listing alone proves nothing
        return result("unresolved", f"change {op['seq']} (marker {op['marker']}) was sent and has no answer, so it has no id, and this caller's "
                                    "rule (insync) can confirm only a change by its id. It stays open and no new change is sent; a caller "
                                    "that reads the name servers can settle it")
    else:
        return result("unresolved", f"change {op['seq']} (marker {op['marker']}) was sent and has no answer. {UNRESOLVED}")
    saved = env.save(version, close(journal, op, op["outcome"], confirmed, env.now()))
    if saved != "ok":
        return result("retry", f"change {op['seq']} is confirmed ({confirmed}); its closing was not written ({saved}); call again")
    text = (f"change {op['seq']} is confirmed ({confirmed}): the name is {op['want']['mode']}"
            + (f" at {op['want']['address']}" if op["want"]["address"] else "") + f", revision {op['want']['rev']}")
    if is_want(op, want):                             # the closing was written at the version read: the journal is one further
        return result("done", text, evidence=evidence(dict(op["want"], id=op.get("id"), claim=op.get("claim")), version + 1, confirmed))
    return result("settled", text + ("; this is not the state asked for now: call again" if want is not None else ""))


def hand_over(env, version, journal, sets):
    """The steps before the first change, one per call: the journal's hand-over entry, then the mark. None when both hold."""
    if not journal or not journal.get("handover"):
        value = sets[0]["ResourceRecords"][0].get("Value") if len(sets) == 1 and len(sets[0].get("ResourceRecords") or []) == 1 else None
        if not (isinstance(value, str) and BOOT.fullmatch(value) and sets == pair(env.name, value, None)):
            raise Unreadable("no hand-over is recorded and the name does not hold the setup record alone; an absent or other "
                             f"name is never taken over: {sets!r}")
        if env.mark_read() is not None:
            raise Unreadable("the hand-over mark exists and the journal records no hand-over: an incident, nothing is reconstructed")
        owner = env.new_id()
        if not ID.fullmatch(str(owner)):
            raise Unreadable("the new owner id is not 32 hex digits")
        new = {"handover": {"id": owner, "zone": env.zone, "name": env.name, "setup": value, "at": env.now()},
               "owner": owner, "seq": 0, "rev": 0, "published": None, "open": None, "done": []}
        saved = env.save(version, new)
        return result("prepared" if saved == "ok" else "conflict" if saved == "conflict" else "store-unknown",
                      f"the hand-over is recorded in the journal ({owner})" if saved == "ok" else f"the journal was not written ({saved}); nothing was changed")
    mark = env.mark_read()
    if mark is None:
        made = env.mark_create(journal["handover"]["id"])
        if made == "unknown":
            return result("retry", "the hand-over mark's creation was not answered; it is read at the next call; nothing was sent to Route 53")
        mark = env.mark_read()
        if mark == journal["handover"]["id"]:
            return result("marked", "the hand-over mark is written and names this journal's hand-over")
    if mark != journal["handover"]["id"]:
        raise Unreadable("the hand-over mark does not name this journal's hand-over: somebody else took the name over; nothing is changed")
    return None


def step(env, want=None, receipt=None, proof="servers"):
    """Take at most the next step towards `want` (("live", address), ("parked", None), or None to only look at an open
    change). Returns {"state", "text"}; only "done" means that the state asked for in THIS call is confirmed, and a
    "done" carries "evidence": what it rests on (evidence()), for a caller that keeps it.
    The states: done; settled (an open change was confirmed; it is not, or nothing was, asked for: call again); idle;
    pending; drift; unresolved; prepared; marked; sent; recorded; refused; conflict; store-unknown; never-sent; retry;
    stopped; void (a never-sent receipt whose claim can no longer be written: settled without a change); and receipt-unsaved, which carries "receipt": the request went out and what became of it could not be
    written. The caller must hand that receipt to step(receipt=...) until it is "recorded"; until then the change stays
    open and nothing else is sent. A receipt is never guessed: only the call that sent the request has it.
    env.save's contract: "ok" means the journal now holds exactly this value at the version read plus one.

    `proof` is the caller's rule for "the change has propagated" (the step 6 owner design,
    section 6). "servers" (the default, the operator's command): as above, every authoritative name server gives the
    wanted pair. "insync" (a caller that cannot ask the name servers, the lifecycle function): for a change with a
    recorded accepted id, that exact id reading INSYNC together with the exact wanted pair in Route 53's listing; AWS
    defines INSYNC as propagated to all of the zone's Route 53 servers. Under it env.servers() is never called; a change
    without an id (unanswered) is never settled; and a published state is recognised as already there only by the id
    recorded with it. The rule relaxes nothing else."""
    if proof not in PROOFS:
        return result("stopped", f"not a proof rule: {proof!r}")
    try:
        try:
            version, journal = env.load()
        except Unreadable as failed:
            if receipt is None:
                raise
            return result("receipt-unsaved", f"the journal could not be read ({failed}); hand the receipt in again", receipt=receipt)
        if receipt is not None:
            why = unsound(env, version, journal)
            if why:                                   # evidence of nothing: no record, no fence, and no word of where the claim is
                return result("stopped", f"the journal as read is not this mover's whole journal ({why}): it is evidence for no receipt; "
                                         "nothing was written, and the receipt stays with its caller")
        bound = (journal or {}).get("handover")
        if bound and (bound.get("zone"), bound.get("name")) != (env.zone, env.name):
            raise Unreadable("the journal's hand-over is for another zone or name than this caller's; nothing is changed")
        if receipt is not None:
            op = (journal or {}).get("open")
            if not takes(op, receipt):
                return unsettled(env, version, journal, receipt)
            said, why = keep(env, version, journal, receipt)
            if said == "stopped":                     # as at the entry above: not recorded, and nothing was written
                return result("stopped", "the receipt can settle nothing of this journal as read back; nothing was written", journal=why)
            if said != "recorded":
                return result("receipt-unsaved", f"the receipt could not be written ({why}); hand it in again", receipt=receipt)
            return result("recorded", f"the receipt of claim {receipt['claim']} is in the journal ({receipt['outcome']})")
        if journal and journal.get("open"):
            return settle(env, version, journal, want, proof)
        if want is None:
            return result("idle", "no change is open")
        mode, address = want
        if mode not in ("live", "parked") or (mode == "live") != bool(address) or (address and not ADDRESS.fullmatch(address)):
            raise Unreadable(f"not a state of the plan: {want!r}")
        sets = env.listing()
        stage = hand_over(env, version, journal, sets)
        if stage is not None:
            return stage
        now = canonical(env.name, sets)
        published = journal.get("published")
        if published is None and now["txt"] != journal["handover"]["setup"]:
            raise Unreadable("the name no longer holds the setup value the hand-over recorded; nothing is changed")
        if published is not None and (now["txt"], now["address"]) != (published["txt"], published["address"]):
            raise Unreadable(f"the name is not as this mover left it (revision {published['rev']}): {sets!r}; nothing is changed")
        if published is not None and (now["mode"], now["address"]) == (mode, address) and proof == "insync":
            if not published.get("id"):
                raise Unreadable(f"the published revision {published['rev']} has no change id recorded with it, so the insync rule cannot "
                                 "recognise it; a caller that reads the name servers can (make origin), and its next change records one")
            if not published.get("claim"):
                raise Unreadable(f"the published revision {published['rev']} has no claim recorded with it (it was published before the mover "
                                 "kept one), so the insync rule cannot say what it rests on; the next change by a caller that reads the name "
                                 "servers records one")
            status = env.change_status(published["id"])
            if status == "INSYNC":
                return result("done", f"the name is already {mode}" + (f" at {address}" if address else "") + f", revision {now['rev']}; its change {published['id']} reads INSYNC and the listing holds exactly its pair",
                              evidence=evidence(published, version, "insync"))
            return result("pending", f"the name is as wanted in Route 53's listing; its change {published['id']} reads {status or 'unreadable'}, not INSYNC")
        if published is not None and (now["mode"], now["address"]) == (mode, address):
            if served(env, {"want": published}):
                return result("done", f"the name is already {mode}" + (f" at {address}" if address else "") + f", revision {now['rev']}, and every name server gives it",
                              evidence=evidence(published, version, "servers"))
            return result("pending", "the name is as wanted in Route 53's listing; not every name server gives it yet")
        rev, seq, claim = max(now["rev"], journal["rev"]) + 1, journal["seq"] + 1, env.new_id()
        if not ID.fullmatch(str(claim)):
            raise Unreadable("the new claim id is not 32 hex digits")
        value = txt(rev, journal["owner"], "live" if address else "parked", address)
        marker = f"REQ-594 origin mover {journal['owner']} change {seq} claim {claim}"
        batch = {"Comment": marker, "Changes": [{"Action": "DELETE", "ResourceRecordSet": s} for s in sets]
                 + [{"Action": "CREATE", "ResourceRecordSet": s} for s in pair(env.name, value, address)]}
        op = {"seq": seq, "claim": claim, "marker": marker, "batch": batch, "before": {"txt": now["txt"], "address": now["address"]},
              "want": {"txt": value, "address": address, "rev": rev, "mode": "live" if address else "parked"},
              "outcome": "dispatching", "id": None, "claimed": env.now()}
        claimed = dict(journal, open=op, seq=seq)
        # From here this call knows something nobody else can: whether it sent. That knowledge is a receipt, made before
        # any further store call, and it is handed back whenever the store cannot take it, whatever the store does.
        unsent = {"claim": claim, "outcome": "refused", "detail": NEVER_SENT}
        try:
            saved = env.save(version, claimed)
        except Unreadable as failed:
            saved = f"unknown ({failed})"
        if saved == "conflict":
            return result("conflict", "another writer changed the journal first; nothing was sent")
        if saved != "ok":                             # was THIS claim kept? Only this call knows that it sent nothing.
            try:
                again, kept = env.load()
                why = unsound(env, again, kept, like=journal)
                mine = None if why else kept["open"]
                if why:                                       # not the journal this call began with, whole: nothing is written on it
                    closed = f"the journal as read back is not this mover's whole journal as this call found it ({why}); nothing was written on it"
                elif not mine or mine["claim"] != claim:      # not there at this reading: no evidence that it never will be
                    fenced = env.save(again, kept) if where(kept, claim)["where"] == "absent" else "the claim is closed in the journal as read"
                    if fenced == "ok":                        # the journal as read, written again: the claim's own write is dead
                        return result("store-unknown", "the claim's write was not answered, this claim is not in the journal and can no longer be written; nothing was sent")
                    closed = f"this claim is not in the journal as read, and that it can no longer be written is not settled ({fenced})"
                else:
                    closed = env.save(again, close(kept, mine, "never_sent", None, env.now())) if mine["outcome"] == "dispatching" else "ok"
            except Unreadable as failed:
                closed = f"the journal could not be read or written ({failed})"
            if closed == "ok":
                return result("never-sent", "the claim's write was not answered; it was found kept and is closed as never sent", claim=claim)
            return result("never-sent", "the claim's write was not answered and it was not sent; whether it is kept, or its closing, "
                                        f"is not settled ({closed}): hand in its receipt", claim=claim, receipt=unsent)
        try:
            outcome, detail = env.send(batch)
        except Unreadable as failed:                  # the adapter could not say: the request may have gone out
            outcome, detail = "unknown", str(failed)
        if outcome == "unsent":                       # the adapter's word that it did not launch the request at all
            outcome, detail, unsent = "refused", f"{NEVER_SENT}: {detail}", True
        else:
            unsent = False
        receipt = {"claim": claim, "outcome": {"accepted": "accepted", "refused": "refused"}.get(outcome, "unanswered"), "detail": detail}
        said, why = keep(env, version + 1, claimed, receipt)
        if said != "recorded":                        # also when the journal read back holds another answer: the caller has the receipt
            return result("receipt-unsaved", f"change {seq}: what became of its request ({receipt['outcome']}: {detail}) could not be written to the "
                                             f"journal ({why}); hand its receipt in again", receipt=receipt)
        if outcome == "accepted":
            return result("sent", f"change {seq} is accepted by Route 53 as {detail}", id=detail)
        if unsent:
            return result("never-sent", f"change {seq} was claimed and its request was not launched ({detail}); the claim is closed")
        if outcome == "refused":
            return result("refused", f"Route 53 refused change {seq} ({detail}); nothing was changed")
        return result("unresolved", f"change {seq} was sent and not answered ({detail}). {UNRESOLVED}")
    except Unreadable as stop:
        return result("stopped", str(stop))


def view(env):
    """What holds, for a person; nothing is written."""
    lines = []
    try:
        version, journal = env.load()
        lines.append(f"journal: version {version}" + ("" if journal else ", empty (no hand-over yet)"))
        if journal:
            lines.append(f"  hand-over {journal['handover']['id']} at {journal['handover']['at']}; owner {journal['owner']}; "
                         f"last revision {journal['rev']}; changes claimed {journal['seq']}")
            op = journal.get("open")
            if op:
                lines.append(f"  OPEN change {op['seq']}: claim {op['claim']}, marker {op['marker']!r}, outcome {op['outcome']}, id {op['id']}, "
                             f"before {op['before']}, wanted {op['want']}")
                if op["outcome"] == "unanswered":
                    lines.append("  " + UNRESOLVED)
                if op["outcome"] == "dispatching":
                    lines.append("  UNRESOLVED: what became of its request is not recorded; it closes only with its receipt")
            for op in journal.get("done") or []:
                lines.append(f"  change {op['seq']}: {op['outcome']}, confirmed {op['confirmed']}, wanted {op['want']['txt']}")
        mark = env.mark_read()
        lines.append(f"hand-over mark: {mark if mark is not None else 'not there'}")
        sets = env.listing()
        lines.append("Route 53's listing: " + ("; ".join(f"{s['Type']} TTL {s.get('TTL')} " + ", ".join(r.get("Value", "?") for r in s.get("ResourceRecords") or [])
                                                         for s in sets) or "nothing at the name"))
        for n, answer in enumerate(env.servers(), 1):
            lines.append(f"  name server {n}: TXT {answer.get('TXT')}, A {answer.get('A')}")
    except Unreadable as stop:
        lines.append(f"could not be read: {stop}")
    return lines
