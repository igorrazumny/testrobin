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
- A change is closed only by evidence: its own id read as INSYNC; or, without an id, Route 53's listing AND every
  authoritative name server giving exactly the pair it wanted, which carries a revision nobody else has; or Route 53's
  own refusal of that one request; or this very call knowing that it did not send. The OLD state proves nothing: a
  request can still be on its way. Such a change stays open, and while one is open nothing else is changed.
- A batch deletes exactly the record sets that were read and creates the new ones; every change raises `rev`, and a
  revision is never used twice.
- The hand-over (the origin name plan's four duties): the journal first holds the hand-over's identity and the exact
  setup value; then the mark /testrobin/origin/handed-over is created with that identity; only then the first change,
  which deletes that exact setup value and publishes this mover's owner even when the name stays parked. An absent
  name is never created here. A mark that names another identity, or a mark without a journal, stops everything.
- view() reads and never writes.

env gives: load() -> (version or None, journal or None); save(version, journal) -> "ok" | "conflict" | "unknown";
listing() -> the record sets at the name, whole; servers() -> one {"TXT": [...] or None, "A": [...] or None} per
authoritative name server; send(batch) -> ("accepted", id) | ("refused", code) | ("unknown", why), exactly one request;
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


def wanted_everywhere(env, op):
    """Whether Route 53's listing and every authoritative name server give exactly the pair `op` wanted."""
    want = op["want"]
    if sorted(env.listing(), key=lambda s: s["Type"]) != pair(env.name, want["txt"], want["address"]):
        return False
    answers = env.servers()
    return bool(answers) and all(a.get("TXT") == [want["txt"]] and a.get("A") == ([want["address"]] if want["address"] else [])
                                 for a in answers)


def close(journal, op, outcome, confirmed, now):
    op = dict(op, outcome=outcome, confirmed=confirmed, closed=now)
    journal = dict(journal, open=None, done=(journal.get("done") or [])[-(KEEP - 1):] + [op])
    if confirmed:
        journal.update(published=dict(op["want"]), rev=op["want"]["rev"])
    return journal


def result(state, text, **more):
    return {"state": state, "text": text, **more}


def settle(env, version, journal):
    """One look at the open change. It is closed by evidence only (the module's rules); otherwise it stays open."""
    op = journal["open"]
    if op["outcome"] == "accepted":
        status = env.change_status(op["id"])
        if status != "INSYNC":
            return result("pending", f"change {op['seq']} ({op['id']}) reads {status or 'unreadable'}, not yet INSYNC")
        if not wanted_everywhere(env, op):
            return result("pending", f"change {op['seq']} ({op['id']}) is INSYNC; not every name server gives the wanted pair yet, "
                                     "or the name was changed since: read with --status")
        confirmed = "insync"
    elif wanted_everywhere(env, op):
        confirmed = "servers"                        # no id: only the wanted pair itself, everywhere, with its own revision
    else:
        return result("unresolved", f"change {op['seq']} (marker {op['marker']}) was sent and has no answer. {UNRESOLVED}")
    saved = env.save(version, close(journal, op, op["outcome"], confirmed, env.now()))
    if saved != "ok":
        return result("retry", f"change {op['seq']} is confirmed ({confirmed}); its closing was not written ({saved}); call again")
    return result("done", f"change {op['seq']} is confirmed ({confirmed}): the name is {op['want']['mode']}"
                          + (f" at {op['want']['address']}" if op["want"]["address"] else "") + f", revision {op['want']['rev']}")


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


def step(env, want=None):
    """Take at most the next step towards `want` (("live", address), ("parked", None), or None to only look at an open
    change). Returns {"state", "text"}: done, idle, pending, unresolved, prepared, marked, sent, refused, conflict,
    store-unknown, never-sent, retry or stopped. Only done means the wanted state is confirmed."""
    try:
        version, journal = env.load()
        if journal and journal.get("open"):
            return settle(env, version, journal)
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
        if published is not None and (now["mode"], now["address"]) == (mode, address):
            op = {"want": published, "seq": journal["seq"]}
            if wanted_everywhere(env, op):
                return result("done", f"the name is already {mode}" + (f" at {address}" if address else "") + f", revision {now['rev']}, and every name server gives it")
            return result("pending", "the name is as wanted in Route 53's listing; not every name server gives it yet")
        rev = max(now["rev"], journal["rev"]) + 1
        value, seq = txt(rev, journal["owner"], "live" if address else "parked", address), journal["seq"] + 1
        marker = f"REQ-594 origin mover {journal['owner']} change {seq}"
        batch = {"Comment": marker, "Changes": [{"Action": "DELETE", "ResourceRecordSet": s} for s in sets]
                 + [{"Action": "CREATE", "ResourceRecordSet": s} for s in pair(env.name, value, address)]}
        op = {"seq": seq, "marker": marker, "batch": batch, "before": {"txt": now["txt"], "address": now["address"]},
              "want": {"txt": value, "address": address, "rev": rev, "mode": "live" if address else "parked"},
              "outcome": "sent", "id": None, "claimed": env.now()}
        claimed = dict(journal, open=op, seq=seq)
        saved = env.save(version, claimed)
        if saved == "conflict":
            return result("conflict", "another writer changed the journal first; nothing was sent")
        if saved != "ok":                             # was the claim kept? This call knows it sent nothing.
            again, kept = env.load()
            if kept and (kept.get("open") or {}).get("marker") == marker:
                closed = env.save(again, close(kept, kept["open"], "never_sent", None, env.now()))
                return result("never-sent", "the claim's write was not answered; it was found kept and is closed as never sent"
                              if closed == "ok" else "the claim's write was not answered and is kept; it was not sent: call again", claim=marker)
            return result("store-unknown", "the claim's write was not answered and is not in the journal; nothing was sent")
        outcome, detail = env.send(batch)
        if outcome == "accepted":
            op = dict(op, outcome="accepted", id=detail)
            saved = env.save(version + 1, dict(claimed, open=op))
            return result("sent", f"change {seq} is accepted by Route 53 as {detail}"
                          + ("" if saved == "ok" else f"; THE ID WAS NOT WRITTEN TO THE JOURNAL ({saved}): keep it; the change is settled by the name servers"), id=detail)
        if outcome == "refused":
            saved = env.save(version + 1, close(claimed, op, f"refused: {detail}", None, env.now()))
            return result("refused", f"Route 53 refused change {seq} ({detail}); nothing was changed"
                          + ("" if saved == "ok" else f"; the refusal was not written to the journal ({saved}), where the change stays open"))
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
                lines.append(f"  OPEN change {op['seq']}: marker {op['marker']!r}, outcome {op['outcome']}, id {op['id']}, "
                             f"before {op['before']}, wanted {op['want']}")
                if op["outcome"] != "accepted":
                    lines.append("  " + UNRESOLVED)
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
