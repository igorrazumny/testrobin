"""REQ-594 step 6 part 4 (b): the lifecycle's owner, the one actor that changes the origin name, the service's task
count and the app's gate. Its contract is the step 6 owner design (I1 to I12, the phases,
the input contract). This module is the state machine alone: it has no I/O of its own, and its caller
gives it the world as `env`, so that the tests and the lifecycle function run the same rules.

step(env, receipt=None) takes AT MOST one external action and returns {"state", "text", "phase", "again"}:
"again" says that the caller should call once more at once (I11); otherwise the next tick, a nudge or `until` decides.
A result that carries "receipt" hands the caller what this call learned and could not write down: the caller gives it
back with step(env, receipt=...) until the answer is "recorded". Nothing a call learned is ever dropped. An observation
of tasks seen while a stop completed ({"stop", "kind": "seen", "tasks"}) and a receipt of the task count have one
more final answer, "stale": nothing can apply it and the state does not hold it (its stop or its operation is no
longer the open one, or is settled otherwise), and its caller lets go of it only with that answer in its own record.
An operation of the task count that is merely NOT THERE at one reading is not that yet: the write that journals it can
be unanswered and still land. The owner first writes the state again at the version read (settle), and says "stale"
only when that fence is confirmed; otherwise the receipt goes back.

Every call goes the same way:
1. A receipt, the caller's or one the owner holds for the name, is handed in before anything else.
2. The producer's pending-wake number is copied (section 5 of the contract).
3. A change of the task count that is unanswered, or journalled without its receipt, stops everything else: only its
   own answer settles it (I3). No count that reads as asked does, and no opposite change is sent.
4. The service is read ONCE, fresh. Without that reading nothing that depends on the task is done or sent (I4). The
   reading names every task the service lists as wanted running; one that does not is no reading, in every phase.
5. An accepted change of the task count is finished: asleep needs the bound task and every task seen during the stop
   read as STOPPED and no task running, none pending, desired 0; a start needs exactly one running task of the
   service's selected definition. Wherever the owner is about a task (here, on the way back with a task there, and in
   every task phase) the service must want exactly one: another count stops the call (wants_one). A task is started
   only when the service is positively empty (empty): no task LISTED, none running, none pending, none wanted. No
   single task is not no task, and neither is a task that is listed while the counts still read 0.
6. A new back intent is taken before any further effect of a sleep (I9): no stop is sent after it.
7. The phase: the bound task is compared (ARN, definition and address) before every effect, the gate's included.
   No task while the service wants one is the gap of a replacement: it is waited for, never an end state. A task that
   differs before a stop was launched voids the cycle, and the task that is there is brought up as in a wake (I10).

The rules behind it:
- One gate or task-count operation is open at a time (`open`), with an id, written before it is sent and never sent
  again unanswered. A change of the task count that is recorded as unanswered is settled by its own request's later
  terminal answer, handed in as its receipt, and by nothing else; an accepted one takes no other outcome. The gate's exact command is repeated with its own number; within a sleep a reopen follows only a
  CONFIRMED busy close. The ONE higher-numbered command over an unanswered one is the open of the way back or of a
  recovery on the same process (I3's exception): the unanswered command is carried in full into that open's envelope
  and is recorded as superseded only when the open is confirmed. An open that is journalled for the same process and
  not confirmed IS that open: asked again, or asked over an unanswered reopen, the way back repeats that very command
  and number, never a third.
- What must outlive a cycle is state of its own: `route` ("alb" once the way back was asked: the app is then proved
  through the public name and the origin name is left alone, also for a later replacement, and a sleep is refused),
  `goal` (what the app is owed, a back, a recovery or a wake, kept until awake, with the time it was first set, which a
  new attempt does not renew: a start that was never launched closes the request, not the goal; a start the service REFUSES ends the goal with the cycle halted, is not sent again by
  itself, and only a new back intent takes it up), `affected` (the tasks seen while an accepted stop completes: each
  must read as STOPPED) and `carried` (gate commands journalled and not confirmed).
- The name is the mover's: its unresolved, drift and stopped results do not end anything here, the owner stays in its
  phase and asks the mover again, which reconciles the same change without sending. Only its refusal halts. Every
  receipt it returns is held, whatever its label, until the mover says recorded or no longer shows that claim open.
- The wait after parking counts from the time AFTER the confirming call returned (I8).
- Awake is said only after the name is live for the bound task, the readiness answer of THAT task says ready, and its
  gate is opened and confirmed (I6). A wake is never lost; a sleep is consumed once, also when it is abandoned.

env gives (each may raise Unreadable; nothing has then been changed by that call):
  load() -> (version or None, state or None)      the owner's state; None before activation
  save(version, state) -> "ok" | "conflict" | "unknown"     conditional on the owner's AND the name journal's versions (I1)
  wanted() -> {"sleep": seq or 0, "wake": n, "back": seq or 0}     the newest sleep and back intents, the pending-wake number
  service() -> one snapshot that agrees with itself: "task" (the one running task's ARN or None), "definition" and
               "address" (that task's), "listed" (EVERY task ARN the service lists as wanted running, also when "task" is None),
               "running", "pending", "desired", "selected" (the service's task definition),
               "closed_at_start" and "restartable" (of the task's definition), "unadoptable" (the adapter's reason, in
               words, why that definition is not the reviewed launch; absent or None when it is), and "stopped": the
               ARNs among the tasks this owner asks about that read as STOPPED (the adapter describes the bound task and
               every task in `affected` by their ARNs). "task" is None whenever there is not exactly one running task:
               that is not "no task", and only empty(snap) says that the service is empty
  gate(command) -> ("answered", status, body) | ("unanswered", why)       POST /_control/admission, one request
  ready() -> ("answered", status, body) | ("unanswered", why)             GET /_control/ready through the public name
  scale(count) -> ("accepted", detail) | ("refused", code) | ("unknown", why) | ("unsent", why)     UpdateService, one request
  mover(want, receipt) -> origin_mover.step's result, under the "insync" proof rule; (None, None) only looks. A "done" is
               taken only with its complete "evidence" for the target asked, which is kept as `name`
  now() -> seconds;  new_id() -> a new identifier for an operation
"""
WAIT_SECONDS = 120          # between the confirmed parking and the stop (the plan, section 1)
KEEP = 20                   # completed entries kept; an open operation and a held receipt are never in this list
PHASES = ("awake", "closing", "reopening", "parking", "waiting", "stopping", "asleep", "starting", "publishing", "proving",
          "opening", "unresolved", "halted")
ROUTE_MODEL = "4b-v17"      # the route model this code implements (the owner's contract 4b, v .17): the update's guard
ROUTES = ("alb", "prepared", "direct", "leaving")
PURPOSES = ("prepare", "reprepare", "reprepare-direct", "commit", "leave")
HALT_KINDS = ("count-refused", "not-adoptable", "name-refused")
WATERMARKS = {"direct": "direct_seen", "commit": "commit_seen", "leave": "leave_seen", "back": "back_seen", "retry": "retry_seen"}
ROUTE_MEMBERS = {"route_gen": 0, "direct_seen": 0, "commit_seen": 0, "leave_seen": 0, "retry_seen": 0, "prepared": None,
                 "route_work": None, "leaving": None, "left": None, "back_done": None, "halt": None}      # an ABSENT member reads as this (4b, the migration)
MOVER_PROGRESS = ("prepared", "marked", "sent", "recorded", "settled", "idle", "never-sent")      # call again at once
MOVER_WAITS = ("pending", "retry", "store-unknown", "stopped", "unresolved", "drift")           # the same change is looked at again later
WORK = {"admission_held": bool, "browser_reserved": bool, "run_tasks": int}


class Unreadable(Exception):
    """Something could not be read or did not read as expected; the text says what."""


def result(state, text, phase=None, again=False, **more):
    return {"state": state, "text": text, "phase": phase, "again": again, **more}


def entry(state, what, now):
    """`state` with one completed entry more, the list capped; watermarks, the open operation and a held receipt live elsewhere."""
    return dict(state, done=(state.get("done") or [])[-(KEEP - 1):] + [dict(what, at=now)])


def gate_proof(body, command):
    """Whether an admission answer is the confirmation of exactly `command` by exactly its process; then its "busy"."""
    if not isinstance(body, dict):
        return None
    work = body.get("work")
    if (body.get("task"), body.get("start"), body.get("seq"), body.get("admission")) != (command["task"], command["start"], command["seq"], command["admission"]):
        return None
    if not isinstance(work, dict) or set(work) != set(WORK):
        return None
    for key, kind in WORK.items():
        if isinstance(work[key], bool) != (kind is bool) or not isinstance(work[key], kind) or (kind is int and work[key] < 0):
            return None
    busy = any(bool(v) for v in work.values())
    return busy if body.get("busy") is busy else None


def next_seq(version, state):
    """A gate sequence above every one this owner has used: the version about to be written, and never below the floor."""
    return max((version or 0) + 1, int(state.get("seq_floor") or 0) + 1)


def route_state(state):
    """`state` with every route member of section 4b (v .17) present. An ABSENT member reads as its default (the
    migration of a state activated before part 5; it is written with the owner's next write); a PRESENT member that is
    malformed is Unreadable and never taken for a default: the route, the watermarks, the token only under prepared and
    direct, route_work, `leaving` exactly under route leaving with its identity, since and taken retry, the witnesses,
    and `halt` only in phase halted."""
    new = dict(state)
    for key, default in ROUTE_MEMBERS.items():
        new.setdefault(key, default)
    new.setdefault("route", "alb")
    route, token, work, leaving, halt, goal = new["route"], new["prepared"], new["route_work"], new["leaving"], new["halt"], new.get("goal")
    if route not in ROUTES:
        raise Unreadable(f"the owner's route is {route!r}, not one of {ROUTES}")
    if not all(_whole(new.get(key)) for key in ("route_gen", *WATERMARKS.values())):     # back_seen is no route member: absent is unreadable, never a KeyError
        raise Unreadable("the owner's route_gen or a route watermark is not a whole number")
    if token is not None and (route not in ("prepared", "direct") or not _token(token)):
        raise Unreadable("the owner's token is malformed (v .19: its epoch, gen, seq, process and name), or held outside route prepared and direct")
    if work is not None and not (isinstance(work, dict) and work.get("purpose") in PURPOSES and _seq(work.get("seq")) and _whole(work.get("gen")) and _text(work.get("epoch"))):
        raise Unreadable("the owner's route_work is malformed")
    if (route == "leaving") != (leaving is not None):
        raise Unreadable("the owner's `leaving` is held exactly under route leaving, and it is not")
    if leaving is not None and not (isinstance(leaving, dict) and _seq(leaving.get("seq")) and _whole(leaving.get("gen")) and _text(leaving.get("epoch"))
                                    and _finite(leaving.get("since")) and _whole(leaving.get("retry"))):
        raise Unreadable("the owner's `leaving` is malformed (its seq, gen, epoch, since or retry)")
    if new["left"] is not None and not (_witness(new["left"]) and all(_text(new["left"].get(key)) for key in ("definition", "address")) and _name(new["left"].get("name"))):
        raise Unreadable("the owner's left is malformed (its seq, gen, epoch, process, name or time)")
    if new["back_done"] is not None and not _witness(new["back_done"]):
        raise Unreadable("the owner's back_done is malformed (its seq, gen, epoch, task, start or time)")
    if halt is not None and not (new.get("phase") == "halted" and isinstance(halt, dict) and halt.get("kind") in HALT_KINDS and _whole(halt.get("after"))
                                 and _text(halt.get("op")) and _finite(halt.get("at"))
                                 and (("count" in halt and _whole(halt["count"]) and halt["count"] in (0, 1)) if halt["kind"] == "count-refused" else "count" not in halt)):
        raise Unreadable("the owner's `halt` is malformed (its kind, count, op, time or the retry it followed), or held outside phase halted")
    if isinstance(goal, dict) and goal.get("kind") in ("leave", "back") and not (
            _seq(goal.get("seq")) and (goal.get("since") is None or _finite(goal["since"]))
            and (goal["kind"] == "leave" or (_whole(goal.get("gen")) and _text(goal.get("epoch"))))):
        raise Unreadable(f"the owner's {goal['kind']} goal is malformed (its seq, generation, epoch or time)")
    return new


def _whole(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _seq(v):
    return _whole(v) and v >= 1


def _text(v):
    return isinstance(v, str) and bool(v)


def _finite(v):
    """A finite time: a number that is no boolean and converts to a finite float (an int too large for one is not)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        f = float(v)
    except OverflowError:
        return False
    return f == f and f not in (float("inf"), float("-inf"))      # NaN is not equal to itself; the owner imports nothing


def _name(v):
    return isinstance(v, dict) and _whole(v.get("revision")) and _text(v.get("claim")) and _text(v.get("id"))


def _token(t):
    """The token's whole form (the rules of owner_world.whole_token, mirrored: the five modules are loaded apart)."""
    return (isinstance(t, dict) and _text(t.get("epoch")) and _whole(t.get("gen")) and _seq(t.get("seq"))
            and all(_text(t.get(key)) for key in ("task", "start", "definition", "address")) and _name(t.get("name")))


def _witness(v):
    return isinstance(v, dict) and _seq(v.get("seq")) and _whole(v.get("gen")) and _text(v.get("epoch")) and _text(v.get("task")) and _text(v.get("start")) and _finite(v.get("at"))


def name_held(state):
    """The stored proof of the name, when it is the mover's complete evidence that the name is live for the bound
    address (name_proof's rules: target, insync, revision, claim, id, journal version); None otherwise (v .19)."""
    return name_proof({"evidence": state.get("name")}, ("live", state.get("address"))) if state.get("address") else None


def halt_state(state, kind, op, now, why, count=None):
    """`state` halted by a definitive end (4b, v .17): the structured `halt` {kind, count, op, at, after} with the
    leave's taken retry as `after`, the goal it was for ended; `leaving` and route_work stay."""
    leaving = state.get("leaving") or {}
    halt = {"kind": kind, "op": op, "at": now, "after": int(leaving.get("retry") or 0), **({"count": count} if count is not None else {})}
    return dict(state, phase="halted", goal=None, halt=halt, why=why)


def route_write(state, route, now):
    """The route intent's ONE write before the task count's barrier (4b, v .17, the order of a step, 3), in any phase:
    (new state, text); None when the intent was seen already or waits for its rule (a direct or a commit that waits).
    A refusal advances the kind's watermark with an entry and never touches route_work or the goal."""
    if route is None:
        return None
    kind, seq = route["kind"], route["seq"]
    mark = WATERMARKS[kind]
    if seq <= int(state.get(mark) or 0):
        return None

    def refuse(why):
        return entry(dict(state, **{mark: seq}), {"what": f"{kind} refused", "seq": seq, "why": why}, now), f"the {kind} intent {seq} is refused: {why}"
    if route["old"]:
        return refuse("an intent of the old form (no epoch and no generation) is refused once")
    epoch, gen, at = state.get("epoch"), state["route_gen"], state["route"]
    if route["epoch"] != epoch or route["gen"] != gen:
        return refuse(f"it names epoch {route['epoch']} and generation {route['gen']}, not the owner's {epoch} and {gen}")
    if kind == "leave":
        if at == "leaving":
            return entry(dict(state, leave_seen=seq), {"what": "leave seen", "seq": seq}, now), f"the leave {seq} is seen: the return under way keeps its own leave and witness"
        if (state.get("phase"), at, state.get("route_work"), state.get("goal"), state.get("open"), state.get("carried")) in (("awake", "alb", None, None, None, None), ("awake", "alb", None, None, None, [])):
            return entry(dict(state, leave_seen=seq), {"what": "nothing to leave", "seq": seq}, now), f"the leave {seq}: nothing to leave at a quiet alb"
        new = gen + 1
        latched = dict(state, route="leaving", prepared=None, route_gen=new, leave_seen=seq, halt=None, why=None,
                       leaving={"seq": seq, "gen": new, "epoch": epoch, "since": now, "retry": 0},
                       route_work={"purpose": "leave", "seq": seq, "gen": new, "epoch": epoch}, goal={"kind": "leave", "seq": seq, "since": now})
        return entry(latched, {"what": "leave latched", "seq": seq, "gen": new}, now), f"the leave {seq} is latched: route leaving, generation {new}"
    if kind == "back":
        left = state.get("left") or {}
        if at != "leaving" or (left.get("seq"), left.get("gen"), left.get("epoch")) != (route.get("leave"), gen, epoch):
            return refuse("a back is taken only under route leaving, naming the completed leave whose witness is current")
        new = gen + 1
        taken = dict(state, route="alb", route_gen=new, back_seen=seq, prepared=None, leaving=None, route_work=None,
                     goal={"kind": "back", "seq": seq, "gen": new, "epoch": epoch, "since": now})
        return entry(taken, {"what": "back taken", "seq": seq, "gen": new}, now), f"the back {seq} is taken: route alb, generation {new}; the way back runs"
    if kind == "retry":
        leaving, work = state.get("leaving") or {}, state.get("route_work") or {}
        if not (state.get("phase") == "halted" and state.get("halt") and at == "leaving" and not state.get("goal")
                and (leaving.get("seq"), leaving.get("gen"), leaving.get("epoch")) == (route["leave"], gen, epoch)
                and work == {"purpose": "leave", "seq": route["leave"], "gen": gen, "epoch": epoch}):
            return refuse("a retry is taken only on a definitive halt under its own route leaving, with no goal active")
        taken = dict(state, retry_seen=seq, leaving=dict(leaving, retry=seq), goal={"kind": "leave", "seq": leaving["seq"], "since": leaving["since"]}, halt=None, why=None)
        return entry(taken, {"what": "retry", "seq": seq, "leave": leaving["seq"]}, now), f"the retry {seq} of the leave {leaving['seq']} is taken: its way up runs again"
    if kind == "commit" and (at in ("alb", "leaving") or (at in ("prepared", "direct") and route["token"] != state.get("prepared"))):
        return refuse(f"a commit under route {at}, or for another token")
    if kind in ("direct", "commit") and at == "direct":                   # rules 2 and 3 (v .18): nothing waits under direct
        return entry(dict(state, **{mark: seq}), {"what": f"{kind} seen", "seq": seq}, now), f"the {kind} {seq} is seen: the route is direct already"
    return None


def bound(state, snap):
    """Whether the service's one task is still the bound one: its ARN, its definition and its address."""
    return snap["task"] is not None and (snap["task"], snap["definition"], snap["address"]) == (state.get("task"), state.get("definition"), state.get("address"))


def settled(snap):
    """Why the service is not in the shape every effect on a running task needs; None when it is: exactly one running
    task, none pending, of the definition the service selects. One predicate for every phase about a task (A task that is still the bound one does not make an unsettled service settled)."""
    if snap.get("running") != 1 or snap.get("pending") or snap.get("task") is None:
        return f"it shows running {snap.get('running')} and pending {snap.get('pending')}: it is between tasks"
    if snap.get("definition") != snap.get("selected"):
        return "its one task is not of the definition it selects: a replacement is on its way"
    return None


def wants_one(snap, where):
    """The service must want exactly ONE task wherever the owner is about a task: in every task phase, at an accepted
    start, and on the way back when a task is there. Another count means that somebody else changed it: the call stops,
    and nothing is written or sent. One rule for all three places (the contract's section 4a.3)."""
    if snap["desired"] != 1:
        raise Unreadable(f"{where}, and the service shows desired {snap['desired']}: somebody else changed it; nothing is done")


def empty(snap):
    """Whether the service is positively empty: no task listed, none running, none pending, none wanted. "Not exactly
    one task" is never "no task": two running tasks, or one that is pending, also read as no single task, and a task
    that is listed while every count still reads 0 is a task. A start is sent only on this, and asleep rests on it
    (the adapter's contract, sections 4 and 12; the owner's, section 4a.3). Its callers have a validated `listed`."""
    return snap["task"] is None and not snap["listed"] and not snap["running"] and not snap["pending"] and snap["desired"] == 0


def acceptable(snap):
    """Why the service's ONE task may not be adopted (I4, I5); None when it may. Its callers have seen a settled
    service: exactly one running task, none pending, of the selected definition. The adapter's own reason comes first:
    a definition that is not the reviewed launch (more than one container, an image by tag, an entry point or a
    command of its own) is given as "unadoptable", in words."""
    if snap.get("unadoptable"):
        return f"its task definition is not the reviewed launch: {snap['unadoptable']}"
    if not snap.get("closed_at_start"):
        return "its task definition does not start with admission closed"
    if snap.get("restartable"):
        return "its task definition lets the container restart inside the task"
    if not snap.get("address"):
        return "it has no public address"
    return None


def name_proof(got, target):
    """The evidence of the mover's "done", when it is complete and for the target asked; None otherwise (I1: a transition
    that consumes a result of the mover names what it consumed, and nothing of another call is ever taken for it)."""
    ev = got.get("evidence")
    whole = lambda v: isinstance(v, int) and not isinstance(v, bool)      # noqa: E731
    if not isinstance(ev, dict) or not isinstance(ev.get("target"), (list, tuple)) or list(ev["target"]) != [target[0], target[1]] or ev.get("confirmed") != "insync":
        return None
    if not (whole(ev.get("revision")) and whole(ev.get("version")) and isinstance(ev.get("claim"), str) and ev["claim"] and isinstance(ev.get("id"), str) and ev["id"]):
        return None
    return {key: ev[key] for key in ("target", "revision", "claim", "id", "confirmed", "version")}


def consumed(state):
    """The watermark of sleeps after the one this cycle answers has been given up or done: it never runs again."""
    cycle = state.get("cycle") or {}
    seen = int(state.get("sleep_seen") or 0)
    return max(seen, int(cycle.get("seq") or 0)) if cycle.get("kind") == "sleep" else seen


def route_after(state):
    """Where a way up goes after its task is bound (4b, v .17): under route alb with no route work, proving (the origin
    name is left alone); otherwise publishing first (prepared, direct, leaving, and a first preparation from alb, D2)."""
    return "proving" if state.get("route") == "alb" and not state.get("route_work") else "publishing"


def rebind(state):
    """The route's part of a write that binds ANOTHER process (rule 6, v .17): under prepared or direct with no work
    under way, the token's D, gen and epoch are pinned as reprepare or reprepare-direct BEFORE the token is void; under
    leaving the witness is cleared, and after a COMPLETED leave its work and goal are recreated from `leaving`, so that
    the refreshed witness names the ORIGINAL L."""
    at, token, work, leaving = state.get("route"), state.get("prepared"), state.get("route_work"), state.get("leaving")
    if at in ("prepared", "direct") and token:
        new = dict(state, prepared=None)                 # v .19: the old token is ALWAYS void on a binding change
        if work is None or work.get("purpose") == "commit":                       # a displaced commit's authority is void too
            purpose = "reprepare" if at == "prepared" else "reprepare-direct"
            new["route_work"] = {"purpose": purpose, "seq": token["seq"], "gen": token["gen"], "epoch": token["epoch"]}
        return new                                       # a preparation under way (a newer D) is kept: it completes for the process bound at its end
    if at == "leaving" and leaving:
        new = dict(state, left=None)
        if work is None:
            new.update(route_work={"purpose": "leave", "seq": leaving["seq"], "gen": leaving["gen"], "epoch": leaving["epoch"]},
                       goal={"kind": "leave", "seq": leaving["seq"], "since": leaving["since"]})
        return new
    return state


def arrive(state, now):
    """The awake that ends a way up applies the route's pinned work in the SAME conditional write, only on its WHOLE pin
    (rule 8: purpose, seq, gen, epoch and the route it is allowed under); anything else is "route work voided" and sets
    nothing of the route. prepare and reprepare under alb or prepared: route prepared with a NEW token of this process;
    reprepare-direct under direct: the token rebuilt, the route kept direct; commit under prepared with the same token for
    this process: route direct; leave under leaving for its own L: the witness `left`. A back goal of this generation and
    epoch writes back_done from the goal's OWN pin (rule 5). route_work is cleared in every case."""
    work, goal, at, gen, epoch = state.get("route_work"), state.get("goal") or {}, state.get("route"), state["route_gen"], state.get("epoch")
    process = {key: state.get(key) for key in ("task", "start", "definition", "address")}
    held = name_held(state)                              # v .19: the mover's whole proof that the name is live for THIS address
    name = {key: (held or {}).get(key) for key in ("revision", "claim", "id")}
    new, notes = dict(state, route_work=None), []
    if work:
        pinned, purpose, token = (work["gen"], work["epoch"]) == (gen, epoch), work["purpose"], state.get("prepared")
        if pinned and held and ((purpose in ("prepare", "reprepare") and at in ("alb", "prepared")) or (purpose == "reprepare-direct" and at == "direct")):
            new.update(prepared=dict(process, epoch=epoch, gen=gen, seq=work["seq"], name=name), route="direct" if at == "direct" else "prepared")
            notes.append({"what": "prepared", "seq": work["seq"], "gen": gen, "task": process["task"]})
        elif pinned and purpose == "commit" and at == "prepared" and token and (token["task"], token["start"]) == (process["task"], process["start"]):
            new.update(route="direct")
            notes.append({"what": "direct", "seq": work["seq"], "gen": gen})
        elif pinned and purpose == "leave" and at == "leaving" and (state.get("leaving") or {}).get("seq") == work["seq"] and held:
            new.update(left=dict(process, seq=work["seq"], gen=gen, epoch=epoch, name=name, at=now))
            notes.append({"what": "left", "seq": work["seq"], "gen": gen})
        elif pinned and purpose == "leave" and at == "leaving" and (state.get("leaving") or {}).get("seq") == work["seq"]:
            new["route_work"] = work                     # v .19: the CURRENT leave is not completed without the name's evidence: its work and
            notes.append({"what": "leave owed", "seq": work["seq"], "gen": gen,           # goal stay, and the next call publishes, proves, opens
                          "why": "the name is not proven live for the bound process"})
        else:
            notes.append({"what": "route work voided", "work": work, "route": at, "gen": gen})
    if goal.get("kind") == "back" and (goal.get("gen"), goal.get("epoch")) == (gen, epoch) and at == "alb":
        new.update(back_done={"seq": goal["seq"], "gen": gen, "epoch": epoch, "task": process["task"], "start": process["start"], "at": now})
        notes.append({"what": "back done", "seq": goal["seq"], "gen": gen})
    for note in notes:
        new = entry(new, note, now)
    return new


def adopt(state, snap, cycle, now, why):
    """The cycle so far is void; the task that is there is bound, or the cycle halts when it may not be (it stays
    closed; a definitive end: `halt`, the goal ended). Where it goes next is the route's (route_after), and binding
    another process is the route's too (rebind).
    Gate commands that were journalled and not confirmed are CARRIED, in full, into the next gate operation's
    envelope: on the same process the higher number of the open that follows supersedes them, and they are recorded
    as superseded only when that open is confirmed (I3's one exception)."""
    carried = (state.get("carried") or []) + [c for c in (state.get("open") or {}).get("commands") or [] if (state.get("open") or {}).get("kind") == "gate"]
    new = entry(dict(state, open=None, deadline=None, gate=None, start=None, cycle=cycle, sleep_seen=consumed(state), why=None, carried=carried),
                {"what": "abandoned", "phase": state["phase"], "why": why}, now)
    if (snap["task"], snap["definition"], snap["address"]) != (state.get("task"), state.get("definition"), state.get("address")):
        if snap["task"] != state.get("task"):
            new["carried"] = []                          # another process: its gate was never sent anything of the old one's
        new = rebind(new)                                # rule 6 (v .19: any change of the binding), also when that process is not adopted: no witness or token of the old one stays,
    problem = acceptable(snap)                           # and a completed leave's work is back, so that a retry can take the halt up (trace 46)
    if problem:
        return halt_state(new, "not-adoptable", snap["task"], now, f"the service's task {snap['task']} cannot be adopted: {problem}; it stays closed")
    return dict(new, phase=route_after(new), task=snap["task"], definition=snap["definition"], address=snap["address"])


def write(env, version, state, done, text, again=True, **more):
    """Save a transition; the answer for the caller. A lost condition is a reload, never an incident (I1)."""
    saved = env.save(version, state)
    if saved == "ok":
        return result(done, text, state["phase"], again, **more)
    if saved == "conflict":
        return result("conflict", "another writer changed the lifecycle's journals first; nothing was done: read again", state["phase"], True, **more)
    return result("store-unknown", f"the owner's own write was not answered ({saved}); no external action follows it", state["phase"], False, **more)


def with_receipt(state, receipt, now):
    """The owner's state once a task-count receipt is in it; None when the receipt changes nothing of this state: it
    names no open operation, or its operation cannot take it. An operation with no receipt yet takes any. One that is
    recorded as unanswered takes only its own request's later TERMINAL answer, accepted or refused (I3): a receipt that
    says less (not answered, never sent) settles nothing of it. One that is accepted takes nothing more."""
    op = state.get("open")
    if not op or op.get("kind") != "scale" or op.get("id") != receipt["op"]:
        return None
    count, outcome, detail = op["count"], receipt["outcome"], receipt.get("detail")
    if op["outcome"] != "dispatching" and not (op["outcome"] == "unknown" and outcome in ("accepted", "refused")):
        return None
    if outcome == "accepted":                                              # also out of "unresolved", when the receipt came late
        return dict(state, phase=op["to"], why=None, open=dict(op, outcome="accepted", detail=detail))
    if outcome == "refused":                                               # a refusal ends what the request was for, whatever that was: it is
        return entry(halt_state(dict(state, open=None), "count-refused", op["id"], now,      # not sent again by itself (4b, v .17: a leave
                                f"the service refused the task count {count} ({detail}); nothing was changed", count=count),      # or a retry takes it up)
                     {"what": "task count refused", "op": op["id"], "count": count, "for": state.get("goal")}, now)
    if outcome == "unsent":
        return entry(dict(state, phase=op["from"], open=None), {"what": "task count never launched", "op": op["id"], "count": count, "why": detail}, now)
    return dict(state, phase="unresolved", open=dict(op, outcome="unknown", detail=detail),
                why=f"the change of the task count to {count} was sent and not answered ({detail})")


CLOSED_AS = {"accepted": ("started", "asleep", "start not adopted"), "refused": ("task count refused",), "unsent": ("task count never launched",)}


def standing(state, receipt):
    """What `state` says of a task-count receipt that with_receipt does not apply to it (section 4a.1): ("recorded",
    why) when it holds that very answer already (the operation open with the same outcome, or closed by the entry that
    outcome makes); ("stale", why) when the operation is there and settled otherwise, or the receipt says less than
    what is recorded: no later write makes it take that receipt; ("absent", why) when no operation with that id is
    open or among the completed entries kept, which ONE reading does not make final (settle)."""
    op = state.get("open") or {}
    if op.get("id") == receipt["op"]:
        return ("recorded" if op.get("outcome") == receipt["outcome"] else "stale"), f"its operation is recorded as {op.get('outcome')}"
    closed = [d.get("what") for d in state.get("done") or [] if d.get("op") == receipt["op"]]
    if not closed:
        return "absent", "no operation with that id is open or among the completed entries kept"
    return ("recorded" if closed[-1] in CLOSED_AS.get(receipt["outcome"], ()) else "stale"), f"its operation is closed ({closed[-1]})"


def settle(env, version, state, receipt):
    """What becomes of a task-count receipt that with_receipt does not apply to `state`, read at `version`: (said,
    why). "recorded" and "stale" are standing's. An operation that is NOT THERE is no evidence that it never will be:
    the write that journals an operation can be unanswered and still land (I3). So the state is written once more, as
    it was read and at the version read: the save is conditional on that version and versions only grow, and once this
    write is confirmed no earlier one can apply. Then the operation is "gone": it cannot appear any more. A fence that
    is not confirmed settles nothing: (None, why), and the receipt goes back to its caller; so does one that raises,
    which is its caller's (keep) to answer."""
    said, why = standing(state, receipt)
    if said != "absent":
        return said, why
    saved = env.save(version, state)
    if saved == "ok":
        return "gone", why + ", and none can appear any more: the state was written again at the version read, so that no earlier write can still land"
    return None, why + f" at this reading, and that none can appear any more could not be written ({saved})"


def keep(env, version, state, receipt):
    """Write a task-count receipt into the owner's state, or say what the state makes of it: (said, why, the state as
    kept or read). "recorded": the state holds this answer, written now and confirmed, or found there. "stale" and
    "gone": nothing can apply it (settle). None: not settled, and the caller is given the receipt. A save that is not
    confirmed is READ BACK, and the state read is asked the same question as the state at entry: it takes the receipt,
    which is written once more with the version read, or settle judges it; an unanswered entry with the same id never
    makes a terminal receipt recorded, and neither does another answer for that operation. Never raises."""
    try:
        new = with_receipt(state, receipt, env.now())
        if new is None:
            return (*settle(env, version, state, receipt), state)
        try:
            saved = env.save(version, new)
        except Unreadable:
            saved = "unknown"                                              # a write that raised may have been kept: read
        if saved == "ok":
            return "recorded", None, new
        again, kept = env.load()
        if kept is None:
            return None, "the owner's state is not there as read", None
        newer = with_receipt(kept, receipt, env.now())
        if newer is None:
            return (*settle(env, again, kept, receipt), kept)
        saved = env.save(again, newer)
        return ("recorded", None, newer) if saved == "ok" else (None, f"the owner's write answered {saved}", None)
    except Unreadable as failed:
        return None, f"the owner's state could not be read or written ({failed})", None


def begin_scale(env, version, state, count, phase):
    """Journal the change of the task count with its id, send it ONCE, and keep what the service answered."""
    op = {"id": env.new_id(), "kind": "scale", "count": count, "outcome": "dispatching", "from": state["phase"], "to": phase, "at": env.now()}
    journalled = dict(state, phase=phase, open=op)
    unsent = {"op": op["id"], "kind": "scale", "outcome": "unsent", "detail": "never sent by its caller"}
    try:
        saved = env.save(version, journalled)
    except Unreadable as failed:
        saved = f"unknown ({failed})"
    if saved == "conflict":
        return result("conflict", "another writer changed the lifecycle's journals first; nothing was sent: read again", state["phase"], True)
    if saved != "ok":                                                      # only this call knows that it sent nothing: that is a receipt
        said, why, _ = keep(env, version, journalled, unsent)
        if said in ("recorded", "gone"):                                   # closed as never launched; or never journalled, and now it cannot be
            return result("store-unknown", "the change of the task count was not journalled for certain; nothing was sent", state["phase"], False)
        return result("receipt-unsaved", f"the change of the task count was not journalled for certain; nothing was sent; that could not be written either ({why})",
                      state["phase"], False, receipt=unsent)                # absence at one reading lets go of nothing (I3)
    try:
        outcome, detail = env.scale(count)
    except Unreadable as failed:                                           # the adapter could not say: it may have gone out
        outcome, detail = "unknown", str(failed)
    receipt = {"op": op["id"], "kind": "scale", "outcome": outcome if outcome in ("accepted", "refused", "unsent") else "unknown", "detail": detail}
    said, why, kept = keep(env, (version or 0) + 1, journalled, receipt)
    if said != "recorded":                                                 # also when the state read back holds another answer: said at its hand-in
        return result("receipt-unsaved", f"the task count {count} was {receipt['outcome']} ({detail}) and that could not be written ({why}); hand its receipt in",
                      phase, False, receipt=receipt)
    words = {"accepted": "progress", "refused": "halted", "unsent": "progress", "unknown": "unresolved"}[receipt["outcome"]]
    return result(words, f"the task count {count}: {receipt['outcome']} ({detail})", kept["phase"], receipt["outcome"] == "accepted")


def note_seen(env, version, state, op, seen):
    """Write the tasks seen while the accepted stop `op` completes into `affected`, in ONE write. When that write is
    not confirmed the observation is not dropped: a lost condition or an unanswered write is no proof that a seen task
    stopped. It goes back to the caller as a receipt of its own kind, bound to that stop, to be handed in before
    anything else (section 4a.6)."""
    words = f"{len(seen)} task(s) that are not the bound one ({', '.join(seen)}) are listed while the accepted stop completes"
    try:
        saved = env.save(version, dict(state, affected=list(state.get("affected") or []) + seen))
    except Unreadable as failed:
        saved = f"unknown ({failed})"
    if saved == "ok":
        return result("progress", words + ": each is remembered, the stop is finished for each on its own stopped reading, and then the app is brought up again", state["phase"], True)
    return result("receipt-unsaved", words + f", and that could not be written ({saved}): the observation is handed back; hand it in", state["phase"], False,
                  receipt={"stop": op["id"], "kind": "seen", "tasks": seen})


def seen_receipt(receipt):
    """Whether `receipt` is a whole observation of tasks seen while a stop completed: its kind, the stop's id as a
    text, and a list of at least one task identity, each a text, and nothing else. A missing, an empty or a malformed
    list is never an observation of no task (section 4a.6)."""
    tasks = receipt.get("tasks") if isinstance(receipt, dict) else None
    return (isinstance(receipt, dict) and set(receipt) == {"stop", "kind", "tasks"} and receipt["kind"] == "seen" and isinstance(receipt["stop"], str)
            and bool(receipt["stop"]) and isinstance(tasks, list) and bool(tasks) and all(isinstance(arn, str) and arn for arn in tasks))


def holds(state, receipt):
    """None when the stop of the observation is not the OPEN operation of `state`, a change of the task count to 0
    that was accepted (an id found anywhere else in the state applies nothing); else whether that stop has every
    task of the observation remembered for it."""
    op = state.get("open") or {}
    if (op.get("id"), op.get("kind"), op.get("count"), op.get("outcome")) != (receipt["stop"], "scale", 0, "accepted"):
        return None                                      # that stop is not the open, accepted one
    return all(arn == state.get("task") or arn in (state.get("affected") or []) for arn in receipt["tasks"])


def hand_in_seen(env, version, state, receipt):
    """An observation handed back by note_seen: its tasks are written into `affected` of the very stop it names, with
    nothing removed and the bound task never added. "recorded" is said only of what the state durably holds: that
    stop, open and accepted, with every task of the observation (written now and confirmed, or found by reading), or
    that stop's own completed entry naming each of them among the tasks it read as stopped. Every save and read-back
    that is not confirmed gives the receipt back. A stop that is no longer the open one, and does not show them
    reconciled, is answered "stale", never "recorded": nothing can apply the observation any more, and its caller
    lets go of it only with that answer in its own record."""
    if not seen_receipt(receipt):
        raise Unreadable("the receipt does not read as an observation of tasks seen while a stop completed; nothing is done")
    phase, there = state["phase"], holds(state, receipt)
    if there:
        return result("recorded", "the tasks of the observation are remembered for the stop", phase, True)
    if there is None:
        closed = [d for d in state.get("done") or [] if d.get("what") == "asleep" and d.get("op") == receipt["stop"]]
        left = [arn for arn in dict.fromkeys(receipt["tasks"]) if not closed or arn not in (closed[-1].get("also_stopped") or [])]
        if not left:
            return result("recorded", "the stop of the observation is complete, and each of its tasks was read as stopped for it", phase, True)
        why = "that stop is complete, and its entry does not name them among the tasks it read as stopped" if closed else "no accepted stop with that id is the open operation"
        return result("stale", f"the observation of {', '.join(left)} names the stop {receipt['stop']}, and {why}: nothing is written, and it is not recorded", phase, True)
    affected = list(state.get("affected") or [])
    new = [arn for arn in dict.fromkeys(receipt["tasks"]) if arn != state.get("task") and arn not in affected]
    try:
        saved = env.save(version, dict(state, affected=affected + new))
        if saved != "ok":                                # not confirmed, a lost condition included: decide by what is there
            _, kept = env.load()
            if kept is None or not holds(kept, receipt):
                return result("receipt-unsaved", f"the observation could not be written ({saved}); hand it in again", phase, False, receipt=receipt)
    except Unreadable as failed:                         # the write or the read-back raised: nothing is known, so it is given back
        return result("receipt-unsaved", f"the observation could not be written or read back ({failed}); hand it in again", phase, False, receipt=receipt)
    return result("recorded", f"{len(new)} task(s) seen while the stop completed are remembered: each owes its own stopped reading", phase, True)


def hand_in(env, version, state, receipt, own):
    """A receipt comes first (I3). A task-count receipt goes into the owner's state by its operation's id; an
    observation of tasks seen during a stop goes into that stop's `affected`; a receipt of the name goes to the mover.
    One the mover does not record is let go only for the actual reason (what the journal as read holds for its claim)
    and behind the owner's own conditional write: absence at one reading is no evidence for a claim either (I3). The
    answer is then "stale"; a receipt the owner held itself is carried in it under "released", for its caller's record
    (section 4a.1)."""
    phase = state["phase"]
    if not isinstance(receipt, dict):
        raise Unreadable("what was handed in is no receipt; nothing is done")
    if "stop" in receipt or receipt.get("kind") == "seen":
        return hand_in_seen(env, version, state, receipt)
    if "op" in receipt:
        said, why, kept = keep(env, version, state, receipt)              # written, or one of three answers (section 4a.1)
        if said == "recorded":
            return result("recorded", f"the task-count receipt ({receipt['outcome']}) is in the owner's state" + (f" already: {why}" if why else ""), kept["phase"], True)
        if said in ("stale", "gone"):
            return result("stale", f"the task-count receipt ({receipt['outcome']}) for the operation {receipt['op']} changes nothing and is not recorded: {why}", kept["phase"], True)
        return result("receipt-unsaved", f"the task-count receipt could not be written ({why}); hand it in again", phase, False, receipt=receipt)
    got = env.mover(None, receipt)
    if got.get("receipt") is not None:
        return result("receipt-unsaved", got["text"], phase, False, receipt=got["receipt"])
    if got["state"] == "recorded":                                         # said of a name's receipt only when the mover said it
        if own:
            return write(env, version, dict(state, held=None), "recorded", "the name's receipt was handed in (recorded)")
        return result("recorded", "the name's receipt was handed in (recorded)", phase, True)
    seen = got.get("journal")                                              # what the journal AS READ holds for that claim (the mover's where())
    if got["state"] not in ("stopped", "void") or not isinstance(seen, dict) or seen.get("where") not in ("open", "closed", "absent"):
        return result("receipt-unsaved", f"the name's receipt is not recorded, and the journal was not read for it ({got['state']}: {got['text']}); hand it in again",
                      phase, False, receipt=receipt)                       # no evidence either way: it stays
    why = {"open": f"the journal holds {seen.get('outcome')} for that claim", "closed": f"that claim is closed in the journal ({seen.get('outcome')})",
           "absent": "that claim is not in the journal, and it can no longer be written"}[seen["where"]]
    if own or got["state"] != "void":                                      # let go only behind the owner's own conditional write, which in the store carries
        try:                                                               # the journal's version as read; the mover's void is its journal's fence already
            saved = env.save(version, dict(state, held=None) if own else state)
        except Unreadable as failed:
            saved = f"unknown ({failed})"
        if saved != "ok":
            return result("receipt-unsaved", f"the name's receipt cannot be let go yet (the write that makes it final answered {saved}); hand it in again",
                          phase, False, receipt=receipt)
    return result("stale", f"the name's receipt for the claim {receipt.get('claim')} is not recorded and settles nothing: {why}", phase, True,
                  **({"released": receipt} if own else {}))


def send_gate(env, state, command):
    """Send the journalled gate command (again): it is safe to repeat exactly, the app answers by its number.
    Returns ("confirmed", busy) | ("pending", text). An answer for another process is no confirmation: the service's
    own reading, taken before every command, is what finds a replacement."""
    outcome, *rest = env.gate(command)
    if outcome != "answered":
        return "pending", f"the gate command (seq {command['seq']}, {command['admission']}) was not answered ({rest[0]}); the same command is repeated"
    status, body = rest
    busy = gate_proof(body, command) if status == 200 else None
    if busy is not None:
        return "confirmed", busy
    return "pending", f"the gate's answer (status {status}) does not confirm seq {command['seq']} for this process; the same command is repeated"


def step(env, receipt=None):
    phase = None
    try:
        try:
            version, state = env.load()
        except Unreadable as failed:
            if receipt is None:
                raise
            return result("receipt-unsaved", f"the owner's state could not be read ({failed}); hand the receipt in again", None, False, receipt=receipt)
        if state is None:
            return result("inactive", "the owner is not activated; nothing is done", None, False, **({"receipt": receipt} if receipt else {}))
        phase = state.get("phase")
        if phase not in PHASES:
            raise Unreadable(f"the owner's state has no known phase: {phase!r}")
        state = route_state(state)                                         # 4b's members; a malformed one stops here (v .17)
        # 1. receipts first
        if receipt is not None:
            return hand_in(env, version, state, receipt, own=False)
        if state.get("held"):
            return hand_in(env, version, state, state["held"], own=True)
        # 2. the pending wake
        want, op = env.wanted(), state.get("open")
        wake = dict(state.get("wake") or {"pending": 0, "served": 0})
        if int(want["wake"]) > wake["pending"]:
            return write(env, version, dict(state, wake=dict(wake, pending=int(want["wake"]))), "latched", f"a wake is pending (number {want['wake']}); it is kept until it is served")
        wake_due = wake["pending"] > wake["served"]
        # 2b. the route intents that are only writes, in any phase, before the barrier (4b, v .17): refused, seen,
        # a leave latched, a back taken, a retry taken; none of them has an external effect
        routed = route_write(state, want.get("route"), env.now())
        if routed is not None:
            return write(env, version, routed[0], "progress", routed[1])
        # 3. the task count's barrier
        if op and op["kind"] == "scale" and op["outcome"] in ("dispatching", "unknown"):
            why = (f"the change of the task count to {op['count']} " + ("was journalled and has no receipt: it may have been sent" if op["outcome"] == "dispatching" else "was sent and not answered")
                   + "; no count that reads as asked settles it, nothing opposite is sent, and the way back waits for it too")
            if phase != "unresolved" or state.get("why") != why:
                return write(env, version, dict(state, phase="unresolved", why=why), "unresolved", why, False)
            return result("unresolved", why, phase)
        # 4. one fresh reading of the service; without it nothing below is done
        snap, now = env.service(), env.now()
        listed = snap.get("listed")
        if not isinstance(listed, list) or not all(isinstance(arn, str) and arn for arn in listed):
            raise Unreadable("the service's reading does not say which tasks it lists; nothing is done")       # never taken for "none"
        # 5. an accepted change of the task count is finished
        if op and op["kind"] == "scale":
            if op["count"] == 0:
                affected = list(state.get("affected") or [])
                seen = [arn for arn in dict.fromkeys(listed) if arn != state.get("task") and arn not in affected]
                if seen:                                # EVERY listed task, also when several are listed and no single one is named (4a.6)
                    return note_seen(env, version, state, op, seen)
                gone = all(arn in (snap.get("stopped") or []) for arn in ([state["task"]] if state.get("task") else []) + affected)
                if not gone or not empty(snap):          # the same empty service as before every start: a stopped task that is still listed is not gone
                    return result("pending", f"the stop is accepted; the bound task and {len(affected)} other(s) seen read as {'stopped' if gone else 'not all stopped'}, running {snap['running']}, "
                                             f"pending {snap['pending']}, desired {snap['desired']}, {len(listed)} listed", phase)
                goal = state.get("goal") or ({"kind": "recover", "since": now} if affected else None)       # a replacement was seen: the app is owed (I10)
                new = entry(dict(state, phase="asleep", open=None, task=None, start=None, definition=None, address=None, gate=None, deadline=None, cycle=None,
                                 sleep_seen=consumed(state), affected=[], carried=[], goal=goal), {"what": "asleep", "op": op["id"], "cycle": state.get("cycle"), "also_stopped": affected}, now)
                return write(env, version, new, "progress", "the bound task is stopped, no task runs and none is starting: asleep")
            wants_one(snap, "the start is accepted")
            if settled(snap):
                return result("pending", f"the start is accepted; the service is not settled yet: {settled(snap)}", phase)
            changed = (snap["task"], snap["definition"], snap["address"]) != (state.get("task"), state.get("definition"), state.get("address"))
            problem, bound_ = acceptable(snap), rebind(state) if changed else state      # rule 6 (v .19: any change of the binding), adopted or not
            if problem:
                stopped = entry(halt_state(dict(bound_, open=None), "not-adoptable", snap["task"], now, f"the started task {snap['task']} cannot be adopted: {problem}; it stays closed"),
                                {"what": "start not adopted", "op": op["id"]}, now)
                return write(env, version, stopped, "halted", stopped["why"], False)
            after = route_after(state)
            new = entry(dict(bound_, phase=after, open=None, task=snap["task"], start=None,
                             definition=snap["definition"], address=snap["address"], gate=None, carried=[]),
                        {"what": "started", "op": op["id"], "task": snap["task"]}, now)
            return write(env, version, new, "progress", f"one task runs ({snap['task']}); next: {after}")
        # 6. the way up owed to a route goal (a back's way back, a latched leave, a taken retry) comes before any further
        # effect of a sleep. The cached phase proves nothing: also from "awake" the task that is there is read,
        # proved through the public name and opened again before it counts as done; the goal stays until then
        goal = state.get("goal") or {}
        if goal.get("kind") in ("back", "leave") and phase not in ("starting", "publishing", "proving", "opening", "asleep"):
            kind, seq = goal["kind"], int(goal.get("seq") or 0)
            marked = dict(state, goal=dict(goal, since=goal.get("since") or now))
            cycle = {"kind": kind, "seq": seq, "began": now}
            if empty(snap):                                               # positively empty: the way up starts a task
                return begin_scale(env, version, dict(marked, sleep_seen=consumed(state), cycle=cycle, deadline=None, why=None), 1, "starting")
            wants_one(snap, f"the {kind} is owed")                        # before anything of it is written
            if settled(snap):
                return result("pending", f"the {kind} is owed; the service is not settled: {settled(snap)}", phase)
            problem = acceptable(snap)
            if problem:                                                    # a definitive end: halted, the goal ended (4b, v .17)
                return write(env, version, adopt(marked, snap, cycle, now, f"the {kind} is owed"), "halted", f"the {kind} is owed and the task cannot be adopted: {problem}", False)
            return write(env, version, adopt(marked, snap, cycle, now, f"the {kind} is owed"), "progress",
                         f"the {kind}: the task that runs is " + ("published, proved and opened" if route_after(state) == "publishing" else "proved through the public name and opened; the origin name is left alone"))
        if phase == "halted":
            return result("halted", state.get("why") or "", phase)
        if phase == "asleep":
            if not empty(snap):
                raise Unreadable(f"asleep, and the service is not empty (desired {snap['desired']}, running {snap['running']}, pending {snap['pending']}, "
                                 f"{len(listed)} listed, task {snap['task']}): somebody else changed it; nothing is done")
            if wake_due or goal:                                           # the goal is kept until the app is awake: a start that was
                kind = goal.get("kind") or "wake"                          # never launched does not finish it
                new = dict(state, cycle={"kind": kind, "began": now}, goal=dict(goal, kind=kind, seq=goal.get("seq"), since=goal.get("since") or now))
                return begin_scale(env, version, new, 1, "starting")
            if int(want["sleep"]) > int(state.get("sleep_seen") or 0):     # asked while asleep and nothing else is due: acknowledged
                seq = int(want["sleep"])                                    # once, after the checks above, never before them (v .14)
                done = entry(dict(state, sleep_seen=seq), {"what": "already asleep", "seq": seq}, now)
                return write(env, version, done, "progress", f"asleep: the sleep intent {seq} is acknowledged, the app is already asleep", False)
            return result("idle", "asleep; nothing is wanted", phase)
        # 7. the phases about the bound task
        wants_one(snap, f"phase {phase}")
        if settled(snap):                                                  # bound or not: nothing is sent to, or about, a service between tasks
            return result("pending", f"the service is not settled: {settled(snap)}; nothing is sent meanwhile", phase)
        if not bound(state, snap):
            return write(env, version, adopt(state, snap, dict(state.get("cycle") or {}, kind="recover"), now,
                                             f"the service's task is {snap['task']} at {snap['address']}, not the bound one"), "progress",
                         "the bound task was replaced: nothing of the old cycle is used, and the task that is there is brought up")
        if phase == "awake":
            route, gen, epoch = want.get("route") or {}, state["route_gen"], state.get("epoch")
            if int(want["sleep"]) > int(state.get("sleep_seen") or 0) and (state.get("route") != "direct" or state.get("route_work")):
                why = f"the route is {state.get('route')}" + (" with route work under way" if state.get("route_work") else "") + ": a sleep is taken only under direct (rule 1)"
                refused = entry(dict(state, sleep_seen=int(want["sleep"])), {"what": "sleep refused", "why": why, "seq": int(want["sleep"])}, now)
                return write(env, version, refused, "progress", f"a sleep is wanted and {why}; the app stays awake", False)
            if (route.get("kind") == "direct" and not route.get("old") and route["seq"] > int(state.get("direct_seen") or 0) and (route["epoch"], route["gen"]) == (epoch, gen)
                    and state.get("route") in ("alb", "prepared") and not state.get("route_work") and not op):          # rule 2: the one way up from here
                taken = dict(state, direct_seen=route["seq"], route_work={"purpose": "prepare", "seq": route["seq"], "gen": gen, "epoch": epoch}, phase="publishing", cycle={"kind": "direct", "seq": route["seq"], "began": now})
                return write(env, version, entry(taken, {"what": "direct taken", "seq": route["seq"], "gen": gen}, now), "progress", f"the direct {route['seq']} is taken: the origin name is published for the bound task, then proved and opened")
            if (route.get("kind") == "commit" and not route.get("old") and route["seq"] > int(state.get("commit_seen") or 0) and (route["epoch"], route["gen"]) == (epoch, gen)
                    and state.get("route") == "prepared" and not state.get("route_work") and route["token"] == state.get("prepared")
                    and (route["token"]["task"], route["token"]["start"]) == (state.get("task"), state.get("start"))):    # rule 3
                taken = dict(state, commit_seen=route["seq"], route_work={"purpose": "commit", "seq": route["seq"], "gen": gen, "epoch": epoch}, phase="proving", cycle={"kind": "commit", "seq": route["seq"], "began": now})
                return write(env, version, entry(taken, {"what": "commit taken", "seq": route["seq"], "gen": gen}, now), "progress", f"the commit {route['seq']} is taken: the bound task is proved once more and its gate confirmed")
            if int(want["sleep"]) > int(state.get("sleep_seen") or 0):
                if not state.get("start"):
                    raise Unreadable("awake without a bound start id")
                command = {"task": state["task"], "start": state["start"], "admission": "closed", "seq": next_seq(version, state)}
                new = dict(state, phase="closing", cycle={"kind": "sleep", "seq": int(want["sleep"]), "began": now},
                           open={"id": env.new_id(), "kind": "gate", "commands": [command]}, seq_floor=command["seq"])
                return write(env, version, new, "progress", f"a sleep is wanted (intent {want['sleep']}): the gate's close is journalled with seq {command['seq']}")
            if wake_due:                                                   # a wake asked of an app that is awake is served by that
                return write(env, version, dict(state, wake=dict(wake, served=wake["pending"])), "progress", "awake: the pending wake is served", False)
            return result("idle", "awake; nothing is wanted", phase)
        if phase in ("closing", "reopening", "opening"):
            command = op["commands"][-1]
            said, more = send_gate(env, state, command)
            if said == "pending":
                return result("pending", more, phase)
            at = env.now()
            new = dict(state, gate={"admission": command["admission"], "seq": command["seq"]}, seq_floor=max(int(state.get("seq_floor") or 0), command["seq"]))
            if phase == "closing" and not more:
                return write(env, version, dict(new, phase="parking", open=None), "progress", "the gate is closed and the app counts no work: parking the name")
            if phase == "closing":
                reopen = dict(command, admission="open", seq=next_seq(version, new))
                refused = entry(dict(new, phase="reopening", open=dict(op, commands=op["commands"] + [reopen]), sleep_seen=consumed(new), seq_floor=reopen["seq"]),
                                {"what": "sleep refused", "why": "the app counts work", "seq": new["cycle"]["seq"]}, at)
                return write(env, version, refused, "progress", "the app counts work: the sleep is given up and the gate is opened again")
            new = arrive(new, at) if phase == "opening" else new           # the way up's end applies its pinned route work (rules 2, 3, 5, 6, 8)
            owed = new.get("goal") if new.get("route_work") is not None else None     # a leave left owed keeps its goal (v .19)
            done = entry(dict(new, phase="awake", open=None, cycle=None, why=None, goal=owed, carried=[], wake=dict(wake, served=wake["pending"])),      # every wake read so far is served by this
                         {"what": "awake", "op": op["id"], "superseded": [c["seq"] for c in op["commands"][:-1]], "cycle": new.get("cycle")}, at)
            if owed:                                                       # its way up (step 6: publish, prove, open) is the very next call (I11)
                return write(env, version, done, "progress", "the gate is open for the proved process; the leave is owed: the name is published for it next")
            return write(env, version, done, "progress", "the gate is open for the proved process: awake", False)
        if phase in ("parking", "publishing"):
            target = ("parked", None) if phase == "parking" else ("live", state["address"])
            got = env.mover(target, None)
            if got.get("receipt") is not None:                             # whatever the label: what the mover could not write is held
                held = dict(state, held=got["receipt"])
                try:
                    env.save(version, held)
                except Unreadable:
                    pass
                return result("receipt-unsaved", got["text"], phase, False, receipt=got["receipt"])
            if got["state"] == "done":
                proof = name_proof(got, target)
                if proof is None:
                    raise Unreadable("the mover said done without complete evidence for the target asked; nothing advances")
                if phase == "parking":
                    at = env.now()                                         # AFTER the confirming call returned (I8)
                    return write(env, version, dict(state, phase="waiting", deadline=at + WAIT_SECONDS, name=proof), "progress",
                                 f"the name is parked and confirmed; the task is stopped {WAIT_SECONDS} s from now", False)
                return write(env, version, dict(state, phase="proving", name=proof), "progress", "the name is live for the bound task and confirmed: proving")
            if got["state"] == "refused":                                  # a definitive end (4b, v .17: name-refused)
                stopped = halt_state(state, "name-refused", got.get("claim") or "the name's change", env.now(), f"Route 53 refused the name's change: {got['text']}")
                return write(env, version, stopped, "halted", f"the name's change was refused: {got['text']}", False)
            if got["state"] == "conflict":
                return result("conflict", "the name's journal was changed first; read again", phase, True)
            if got["state"] in MOVER_PROGRESS:
                return result("progress", f"the name: {got['text']}", phase, True)
            if got["state"] in MOVER_WAITS:                                # the same change is asked about again; nothing is sent for it here
                return result("unresolved" if got["state"] in ("unresolved", "drift") else "pending", f"the name ({got['state']}): {got['text']}", phase)
            raise Unreadable(f"the mover answered with a state this owner does not know: {got['state']!r}")
        if phase == "waiting":
            if now < state["deadline"]:
                return result("waiting", f"parked; the task is stopped at {state['deadline']:.0f}", phase, False, until=state["deadline"])
            return begin_scale(env, version, state, 0, "stopping")
        if phase == "proving":
            outcome, *rest = env.ready()
            body = rest[1] if outcome == "answered" and rest[0] == 200 else None
            if not isinstance(body, dict) or body.get("ready") is not True or body.get("task") != state["task"] or not isinstance(body.get("start"), str) or not body["start"]:
                return result("pending", "the public readiness answer is not 'ready' from the bound task with its start id", phase)
            before = [c for c in state.get("carried") or [] if (c["task"], c["start"]) == (state["task"], body["start"])]            # the envelope: what this open supersedes
            if before and before[-1]["admission"] == "open":               # an open journalled for this very process and not confirmed IS the
                command, before = before[-1], before[:-1]                  # open: that command and number are repeated, never a third (I3)
            else:
                command = {"task": state["task"], "start": body["start"], "admission": "open", "seq": next_seq(version, state)}
            new = dict(state, phase="opening", start=body["start"], carried=[], open={"id": env.new_id(), "kind": "gate", "commands": before + [command]},
                       seq_floor=max(int(state.get("seq_floor") or 0), command["seq"]))
            return write(env, version, new, "progress", f"the bound task is ready ({body['start']}): the gate's open is journalled with seq {command['seq']}")
        raise Unreadable(f"phase {phase} has nothing to do and no open operation")
    except Unreadable as stop:
        return result("stopped", str(stop), phase, False, **({"receipt": receipt} if receipt else {}))
