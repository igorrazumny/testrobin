"""REQ-594 step 6 part 4 (b): the lifecycle's owner, the one actor that changes the origin name, the service's task
count and the app's gate. Its contract is the step 6 owner design (I1 to I12, the phases,
the input contract). This module is the state machine alone: it has no I/O of its own, and its caller
gives it the world as `env`, so that the tests and the lifecycle function run the same rules.

step(env, receipt=None) takes AT MOST one external action and returns {"state", "text", "phase", "again"}:
"again" says that the caller should call once more at once (I11); otherwise the next tick, a nudge or `until` decides.

The rules it keeps:
- One operation is open at a time (`open`), written before it is sent, and never sent again while it is unanswered
  (I3). The one exception is the gate on the SAME process: an exact command is repeated with its own seq, and an
  unanswered close may be followed by a reopen with a higher seq, both kept in one envelope until the higher one is
  confirmed.
- A change of the task count is settled only by the answer to that one request. Unanswered, or journalled with no
  receipt (the process ended in between), it leaves the cycle unresolved: a count that reads as asked proves nothing.
- Every proof names one process: task and start id. A task that differs from the bound one voids the cycle's answers
  (I4, I10): before a stop was launched the sleep is abandoned and the new task is brought up as in a wake; with the
  stop accepted it is finished first; with the stop unknown nothing is sent.
- Awake is said only after the name is live for the bound task, the readiness answer of THAT task says ready, and its
  gate is opened and confirmed (I6).
- A wake is never lost: the producer's pending-wake number is copied whenever it is read and acknowledged only for the
  number that was served (section 5). A sleep is consumed once.
- unresolved and halted take no new incompatible effect; they still reconcile the open operation and accept the back
  intent (I9).

env gives (each may raise Unreadable; nothing has then been changed by that call):
  load() -> (version or None, state or None)      the owner's state; None before activation
  save(version, state) -> "ok" | "conflict" | "unknown"     conditional on the owner's AND the name journal's versions (I1)
  wanted() -> {"sleep": seq or 0, "wake": n, "back": seq or 0}     the newest sleep and back intents, the pending-wake number
  service() -> {"task", "definition", "address", "running", "pending", "desired", "closed_at_start", "restartable"}
               one snapshot that agrees with itself: "task" is the one running task's ARN or None
  gate(command) -> ("answered", status, body) | ("unanswered", why)       POST /_control/admission, one request
  ready() -> ("answered", status, body) | ("unanswered", why)             GET /_control/ready through the public name
  scale(count) -> ("accepted", detail) | ("refused", code) | ("unknown", why) | ("unsent", why)     UpdateService, one request
  mover(want, receipt) -> origin_mover.step's result, under the "insync" proof rule
  now() -> seconds
"""
WAIT_SECONDS = 120          # between the confirmed parking and the stop (the plan, section 1)
KEEP = 20                   # completed entries kept; an open operation is never in this list
PHASES = ("awake", "closing", "reopening", "parking", "waiting", "stopping", "asleep", "starting", "publishing", "proving",
          "opening", "unresolved", "halted")
MOVER_PROGRESS = ("prepared", "marked", "pending", "sent", "recorded", "retry", "settled", "idle", "never-sent")
WORK = {"admission_held": bool, "browser_reserved": bool, "run_tasks": int}


class Unreadable(Exception):
    """Something could not be read or did not read as expected; the text says what."""


def result(state, text, phase=None, again=False, **more):
    return {"state": state, "text": text, "phase": phase, "again": again, **more}


def entry(state, what, now):
    """`state` with one completed entry more, the list capped; watermarks and the open operation live elsewhere."""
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


def bound(state, snap):
    """Whether the service's one task is still the bound one."""
    return snap["task"] is not None and snap["task"] == state.get("task")


def acceptable(snap):
    """Why a task may not be adopted (I4, I5); None when it may."""
    if not snap.get("closed_at_start"):
        return "its task definition does not start with admission closed"
    if snap.get("restartable"):
        return "its task definition lets the container restart inside the task"
    if not snap.get("address"):
        return "it has no public address"
    return None


def recover(state, snap, why, now):
    """I10, before any stop was launched: the cycle is abandoned and the task that is there is brought up as in a wake."""
    problem = acceptable(snap)
    cycle = dict(state.get("cycle") or {}, kind="recover", why=why)
    new = entry(dict(state, open=None, deadline=None, gate=None, start=None, cycle=cycle), {"what": "abandoned", "phase": state["phase"], "why": why}, now)
    if (state.get("cycle") or {}).get("kind") == "sleep":            # that sleep is consumed: it does not run again
        new["sleep_seen"] = max(int(state.get("sleep_seen") or 0), int(state["cycle"].get("seq") or 0))
    if problem:
        return dict(new, phase="halted", why=f"the service's task {snap['task']} cannot be adopted: {problem}; it stays closed")
    return dict(new, phase="publishing", task=snap["task"], definition=snap["definition"], address=snap["address"])


def write(env, version, state, done, text, again=True):
    """Save a transition; the answer for the caller. A lost condition is a reload, never an incident (I1)."""
    saved = env.save(version, state)
    if saved == "ok":
        return result(done, text, state["phase"], again)
    if saved == "conflict":
        return result("conflict", "another writer changed the lifecycle's journals first; nothing was done: read again", state["phase"], True)
    return result("store-unknown", f"the owner's own write was not answered ({saved}); no external action follows it", state["phase"], False)


def send_gate(env, version, state, command, on_idle, on_busy):
    """Send the journalled gate command (again): it is safe to repeat exactly, the app answers by its seq."""
    outcome, *rest = env.gate(command)
    now = env.now()
    if outcome != "answered":
        return result("pending", f"the gate command (seq {command['seq']}, {command['admission']}) was not answered ({rest[0]}); the same command is repeated", state["phase"])
    status, body = rest
    busy = gate_proof(body, command) if status == 200 else None
    if busy is None:
        if status == 409 and isinstance(body, dict) and body.get("detail") == "not this process":
            return "replaced"
        return result("pending", f"the gate's answer (status {status}) does not confirm seq {command['seq']} for this process; the same command is repeated", state["phase"])
    new = dict(state, gate={"admission": command["admission"], "seq": command["seq"]}, seq_floor=max(int(state.get("seq_floor") or 0), command["seq"]))
    return (on_busy if busy else on_idle)(new, now)


def step(env, receipt=None):
    try:
        version, state = env.load()
        if state is None:
            return result("inactive", "the owner is not activated; nothing is done", None)
        if state.get("phase") not in PHASES:
            raise Unreadable(f"the owner's state has no known phase: {state.get('phase')!r}")
        now, want, phase, op = env.now(), env.wanted(), state["phase"], state.get("open")
        wake = dict(state.get("wake") or {"pending": 0, "served": 0})
        if int(want["wake"]) > wake["pending"]:                            # section 5: copied whenever it is read
            state = dict(state, wake=dict(wake, pending=int(want["wake"])))
            return write(env, version, state, "latched", f"a wake is pending (number {want['wake']}); it is kept until it is served")
        wake_due = wake["pending"] > wake["served"]

        # --- a held receipt of the name's mover goes in before anything else (I3)
        held = receipt if receipt is not None else (op or {}).get("receipt") if (op or {}).get("kind") == "name" else None
        if held is not None:
            got = env.mover(None, held)
            if got["state"] == "receipt-unsaved":
                return result("receipt-unsaved", got["text"], phase, False, receipt=got["receipt"])
            if (op or {}).get("kind") == "name":
                return write(env, version, dict(state, open=None), "progress", f"the name change's receipt was handed in ({got['state']})")
            return result("progress", f"the name change's receipt was handed in ({got['state']})", phase, True)

        # --- the task count: only its own answer settles it (I3)
        if op and op["kind"] == "scale":
            if op["outcome"] in ("dispatching", "unknown"):
                why = "was journalled and has no receipt: it may have been sent" if op["outcome"] == "dispatching" else "was sent and not answered"
                if phase != "unresolved":
                    return write(env, version, dict(state, phase="unresolved", why=f"the change of the task count to {op['count']} {why}"), "unresolved",
                                 f"the change of the task count to {op['count']} {why}; no count that reads as asked settles it, and nothing opposite is sent", False)
                return result("unresolved", state.get("why") or "", phase)
            snap = env.service()
            if op["count"] == 0:
                if snap["running"] or snap["pending"] or snap["desired"] != 0 or snap["task"] is not None:
                    return result("pending", f"the stop is accepted; the service still shows running {snap['running']}, pending {snap['pending']}, desired {snap['desired']}", phase)
                new = entry(dict(state, phase="asleep", open=None, task=None, start=None, address=None, gate=None, deadline=None, cycle=None,
                                 sleep_seen=max(int(state.get("sleep_seen") or 0), int((state.get("cycle") or {}).get("seq") or 0))),
                            {"what": "asleep", "cycle": state.get("cycle")}, now)
                return write(env, version, new, "progress", "no task runs and none is starting: asleep")
            if snap["running"] != 1 or snap["pending"] or snap["task"] is None:
                return result("pending", f"the start is accepted; the service shows running {snap['running']}, pending {snap['pending']}", phase)
            problem = acceptable(snap)
            if problem:
                return write(env, version, dict(state, phase="halted", open=None, why=f"the started task {snap['task']} cannot be adopted: {problem}; it stays closed"),
                             "halted", f"the started task cannot be adopted: {problem}", False)
            after = "proving" if (state.get("cycle") or {}).get("kind") == "back" else "publishing"
            new = dict(state, phase=after, open=None, task=snap["task"], start=None, definition=snap["definition"], address=snap["address"], gate=None)
            return write(env, version, new, "progress", f"one task runs ({snap['task']}); next: {after}")

        # --- the gate's operations are repeated exactly, by their own seq (I3)
        if op and op["kind"] == "gate":
            command = op["commands"][-1]
            if phase == "closing":
                def idle(new, at):
                    return write(env, version, dict(new, phase="parking", open=None), "progress", "the gate is closed and the app counts no work: parking the name")

                def busy(new, at):
                    reopen = dict(command, admission="open", seq=next_seq(version, new))
                    refused = entry(dict(new, phase="reopening", open=dict(op, commands=op["commands"] + [reopen]),
                                         sleep_seen=max(int(new.get("sleep_seen") or 0), int(new["cycle"]["seq"]))),
                                    {"what": "sleep refused", "why": "the app counts work", "seq": new["cycle"]["seq"]}, at)
                    return write(env, version, refused, "progress", "the app counts work: the sleep is given up and the gate is opened again")
                got = send_gate(env, version, state, command, idle, busy)
            else:                                                          # reopening, opening
                def opened(new, at):
                    done = entry(dict(new, phase="awake", open=None, cycle=None, why=None,
                                      wake=dict(wake, served=wake["pending"])),      # every wake read so far is served by this
                                 {"what": "awake", "superseded": [c["seq"] for c in op["commands"][:-1]], "cycle": new.get("cycle")}, at)
                    return write(env, version, done, "progress", "the gate is open for the proved process: awake", False)
                got = send_gate(env, version, state, command, opened, opened)
            if got != "replaced":
                return got
            snap = env.service()
            if bound(state, snap):
                return result("pending", "the app says the command is not for this process, and the service still shows the bound task: asked again", phase)
            return write(env, version, recover(state, snap, "the gate answered for another process", now), "progress", "the bound task was replaced: the new one is brought up")

        # --- no operation is open: decide by the phase
        if phase in ("unresolved", "halted"):
            if int(want["back"]) > int(state.get("back_seen") or 0):
                snap = env.service()
                problem = acceptable(snap) if snap["task"] else None
                if problem:
                    return result(phase, f"the way back is asked and the task cannot be adopted: {problem}", phase)
                new = dict(state, back_seen=int(want["back"]), why=None, cycle={"kind": "back", "seq": int(want["back"]), "began": now, "wake": wake["pending"]})
                if snap["task"] is None:
                    return begin_scale(env, version, new, 1, "starting")
                return write(env, version, dict(new, phase="proving", task=snap["task"], start=None, definition=snap["definition"], address=snap["address"], gate=None),
                             "progress", "the way back: the task that runs is proved through the public name, then opened")
            return result(phase, state.get("why") or "", phase)

        if phase == "asleep":
            if wake_due or int(want["back"]) > int(state.get("back_seen") or 0):
                kind = "back" if int(want["back"]) > int(state.get("back_seen") or 0) else "wake"
                new = dict(state, cycle={"kind": kind, "began": now, "wake": wake["pending"], "seq": int(want["back"]) if kind == "back" else None},
                           back_seen=max(int(state.get("back_seen") or 0), int(want["back"])))
                return begin_scale(env, version, new, 1, "starting")
            return result("idle", "asleep; nothing is wanted", phase)

        snap = env.service()                                               # every phase below is about the bound task (I4)
        if not bound(state, snap):
            if snap["task"] is None and phase in ("awake", "closing", "reopening", "parking", "waiting"):
                return write(env, version, dict(state, phase="unresolved", why="the bound task is gone and no task runs; nothing is sent"), "unresolved",
                             "the bound task is gone and no task runs", False)
            if snap["task"] is None:
                return result("pending", "the service shows no running task yet", phase)
            return write(env, version, recover(state, snap, f"the service's task is {snap['task']}, not the bound one", now), "progress",
                         "the bound task was replaced: nothing of the old cycle is used, and the new one is brought up")

        if phase == "awake":
            if int(want["sleep"]) > int(state.get("sleep_seen") or 0):
                if not state.get("start"):
                    raise Unreadable("awake without a bound start id")
                command = {"task": state["task"], "start": state["start"], "admission": "closed", "seq": next_seq(version, state)}
                new = dict(state, phase="closing", cycle={"kind": "sleep", "seq": int(want["sleep"]), "began": now},
                           open={"kind": "gate", "commands": [command]}, seq_floor=command["seq"])
                return write(env, version, new, "progress", f"a sleep is wanted (intent {want['sleep']}): the gate's close is journalled with seq {command['seq']}")
            if wake_due:                                                   # a wake asked of an app that is awake is served by that
                return write(env, version, dict(state, wake=dict(wake, served=wake["pending"])), "progress", "awake: the pending wake is served", False)
            return result("idle", "awake; nothing is wanted", phase)

        if phase in ("parking", "publishing"):
            target = ("parked", None) if phase == "parking" else ("live", state["address"])
            got = env.mover(target, None)
            if got["state"] == "done":
                if phase == "parking":
                    return write(env, version, dict(state, phase="waiting", deadline=now + WAIT_SECONDS), "progress",
                                 f"the name is parked and confirmed; the task is stopped {WAIT_SECONDS} s from now", False)
                return write(env, version, dict(state, phase="proving"), "progress", "the name is live for the bound task and confirmed: proving")
            if got["state"] == "receipt-unsaved":
                saved = env.save(version, dict(state, open={"kind": "name", "target": list(target), "receipt": got["receipt"]}))
                return result("receipt-unsaved", got["text"] + ("" if saved == "ok" else " (and the owner could not keep it either: hand it in)"), phase, False, receipt=got["receipt"])
            if got["state"] in MOVER_PROGRESS:
                return result("progress", f"the name: {got['text']}", phase, got["state"] not in ("pending", "retry"))
            if got["state"] == "conflict":
                return result("conflict", "the name's journal was changed first; read again", phase, True)
            if got["state"] == "store-unknown":
                return result("store-unknown", f"the name's journal: {got['text']}", phase)
            later = "halted" if got["state"] == "refused" else "unresolved"
            return write(env, version, dict(state, phase=later, why=f"the name's change: {got['state']}: {got['text']}"), later, f"the name's change is {got['state']}: {got['text']}", False)

        if phase == "waiting":
            if now < state["deadline"]:
                return result("waiting", f"parked; the task is stopped at {state['deadline']:.0f}", phase, False, until=state["deadline"])
            return begin_scale(env, version, state, 0, "stopping")

        if phase == "proving":
            outcome, *rest = env.ready()
            body = rest[1] if outcome == "answered" and rest[0] == 200 else None
            if not isinstance(body, dict) or body.get("ready") is not True or body.get("task") != state["task"] or not isinstance(body.get("start"), str) or not body["start"]:
                return result("pending", "the public readiness answer is not 'ready' from the bound task with its start id", phase)
            command = {"task": state["task"], "start": body["start"], "admission": "open", "seq": next_seq(version, state)}
            new = dict(state, phase="opening", start=body["start"], open={"kind": "gate", "commands": [command]}, seq_floor=command["seq"])
            return write(env, version, new, "progress", f"the bound task is ready ({body['start']}): the gate's open is journalled with seq {command['seq']}")

        raise Unreadable(f"phase {phase} has no open operation")
    except Unreadable as stop:
        return result("stopped", str(stop), None)


def begin_scale(env, version, state, count, phase):
    """Journal the change of the task count, then send it once, then keep its receipt. A receipt that cannot be kept
    leaves the entry as journalled, which a later call reads as "may have been sent"."""
    op = {"kind": "scale", "count": count, "outcome": "dispatching", "at": env.now()}
    journalled = dict(state, phase=phase, open=op)
    saved = env.save(version, journalled)
    if saved != "ok":
        return result("conflict" if saved == "conflict" else "store-unknown",
                      "the change of the task count was not journalled; nothing was sent" + ("" if saved == "conflict" else f" ({saved})"), state["phase"], saved == "conflict")
    try:
        outcome, detail = env.scale(count)
    except Unreadable as failed:
        outcome, detail = "unknown", str(failed)
    version = (version or 0) + 1
    if outcome == "unsent":                                                # the adapter's word that nothing was launched
        back = env.save(version, dict(state, open=None))
        return result("progress" if back == "ok" else "store-unknown", f"the change of the task count was not launched ({detail})", state["phase"], False)
    if outcome == "refused":
        halted = dict(journalled, phase="halted", open=None, why=f"the service refused the task count {count} ({detail}); nothing was changed")
        return write(env, version, halted, "halted", halted["why"], False)
    kept = dict(journalled, open=dict(op, outcome="accepted" if outcome == "accepted" else "unknown", detail=detail))
    for _ in range(2):                                                     # the receipt: written, and once more when not answered
        saved = env.save(version, kept)
        if saved == "ok":
            return result("progress" if outcome == "accepted" else "unresolved",
                          f"the task count {count} is {'accepted' if outcome == 'accepted' else 'not answered'} ({detail})", phase, outcome == "accepted")
        if saved == "conflict":
            break
    return result("receipt-unsaved", f"the task count {count} was {outcome} and that could not be written: the entry reads as journalled only", phase, False)
