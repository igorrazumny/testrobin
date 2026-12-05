"""REQ-594 step 6 part 4 (b), b2.3: make owner ARGS="--status | --receipt FILE | --activate", the operator's command
for the lifecycle owner's function. Its contract is the step 6 adapter design, sections 6
(point 5), 7 and 9 (v .16).

It runs under the repository's own environment (.venv/bin/python -I: Python 3.13 with the pinned boto3) and loads the
function's own modules from THIS checkout explicitly, so that its checks are the function's own predicates. Every client
is bound to one account, region, table and function.

--receipt FILE  validates the file as one of the three receipt shapes (owner_function.receipt_of) BEFORE any call to
                AWS, then invokes the function synchronously, with {"receipt": ...}, through a client of its own whose
                read timeout is well above the function's 300 s, and prints the answer. It succeeds (exit 0) only on a
                normal answer without a function error whose `handed` (what the owner answered for THIS receipt) says
                recorded or stale; the answer's top-level state is the last step's and its `stale` can name another
                receipt. Anything else is no success (exit 1); the file stays where it is and the function is never
                invoked again by this command. It never runs owner.step and never writes the item.
--status        reads only (section 7): no credential, no request to the app. The item by the store's own reading
                as one activation; the owner's phase, cycle, bound process, its gate as a persisted observation, the
                open operation with its age where the state keeps one, the tasks seen during a stop, what the owner
                waits for and what an operator can do; what is wanted; the reservation; the activation attempts'
                record; and the name's journal as make origin ARGS=--status shows it. A part it cannot read, or a
                state of another form, is said as unreadable, and the command then ends with 1.
"""
import importlib.util
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIFE = HERE / "lifecycle"
REGION = "us-east-2"
FUNCTION = "testrobin-owner"
INVOKE_READ_SECONDS = 360           # well above the function's 300 s: the handler can record the receipt and go on stepping
INVOKE_CONNECT_SECONDS = 10
FINAL = ("recorded", "stale")       # the owner's final answers for a receipt (the contract's section 6, point 2)
USAGE = 'usage: owner_cli.py --status | --receipt FILE | --activate   (make owner ARGS=...)'


def load(name):
    """One of the function's modules, from this checkout, by its path (python -I does not put this folder on the path)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, LIFE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def say(text):
    print(text, flush=True)


def invoker():
    """The client that invokes the function: one attempt, and a read timeout above the function's own 300 s."""
    import boto3
    from botocore.config import Config
    return boto3.client("lambda", region_name=REGION, config=Config(retries={"total_max_attempts": 1}, read_timeout=INVOKE_READ_SECONDS,
                                                                     connect_timeout=INVOKE_CONNECT_SECONDS, tcp_keepalive=True))


def receipt_from(path):
    """The receipt in the file, validated as one of the three shapes, or a ValueError that says why; no AWS call."""
    try:
        receipt = json.loads(Path(path).read_text())
    except (OSError, ValueError) as failed:
        raise ValueError(f"the file {path} does not read as JSON ({type(failed).__name__})") from None
    return load("owner_function").receipt_of({"receipt": receipt}, load("owner").seen_receipt)


def hand_in(receipt, client):
    """Invoke the function once with the receipt. (exit code, what to say)."""
    from botocore.exceptions import ClientError
    try:
        got = client.invoke(FunctionName=FUNCTION, InvocationType="RequestResponse", Payload=json.dumps({"receipt": receipt}).encode())
    except ClientError as refused:          # Lambda's own refusal: the function did not run for this request
        code = (refused.response.get("Error") or {}).get("Code") or "unknown"
        return 1, f"the function was not invoked ({code}); the receipt was not handed in; the file stays where it is"
    except Exception as unknown:  # noqa: BLE001 - a timeout or a broken connection: whether it ran is not known
        return 1, (f"the invocation ended without an answer ({type(unknown).__name__}): whether the function ran is NOT KNOWN; it is not invoked "
                   "again by this command; the file stays where it is; make owner ARGS=--status shows what the owner holds")
    error = got.get("FunctionError")         # the header: known before the body is read
    try:
        body = got["Payload"].read()
    except KeyError:                          # an answer without a body: not final (below)
        body = None
    except Exception as lost:  # noqa: BLE001 - a body that does not arrive whole: the function ran, and its answer is lost
        if error:
            return 1, f"the function failed ({error}), and its body could not be read ({type(lost).__name__}): the receipt is not known to be handed in; the file stays where it is"
        return 1, (f"the function was invoked and its answer did not arrive whole ({type(lost).__name__}): what the owner did with this receipt is NOT KNOWN; "
                   "it is not invoked again by this command; the file stays where it is; make owner ARGS=--status shows what the owner holds")
    try:
        answer = json.loads(body)
    except (ValueError, TypeError):
        answer = None
    if error:
        return 1, f"the function failed ({error}): the receipt is not known to be handed in; the file stays where it is\n{json.dumps(answer, sort_keys=True)}"
    handed = answer.get("handed") if isinstance(answer, dict) else None
    state = handed.get("state") if isinstance(handed, dict) else None
    shown = json.dumps(answer, sort_keys=True)
    if state in FINAL:
        return 0, f"the owner answered for this receipt: {state}\n{shown}"
    return 1, f"the owner's answer for this receipt is not final ({state!r}); the file stays where it is\n{shown}"


TABLE = "testrobin-lifecycle"
INTENT_KEY = {"pk": {"S": "intent#live"}}
EPOCHS = Path.home() / ".testrobin" / "owner_epochs.jsonl"      # the activation attempts' record (b2.3b writes it)
NOTHING = "nothing is needed"
WAITS = {   # per phase: what the owner waits for, and what an operator can do (the owner's contract: I3, I8, I9 and section 4)
    "awake": ("a sleep intent (refused while the way back is in force) or the way back; a wake asked of an awake app is served at once", NOTHING),
    "closing": ("the app's confirmation of the gate's journalled close; the same command is repeated until it comes", NOTHING),
    "reopening": ("the app's confirmation of the gate's journalled reopen (the app counted work: the sleep is given up); then awake", NOTHING),
    "parking": ("the name parked and confirmed by the mover; then the wait", NOTHING + "; the name's journal is shown below"),
    "waiting": ("the deadline after the confirmed parking; then the stop is sent", NOTHING),
    "stopping": ("the accepted stop to finish: the bound task and every task seen read as stopped, none running or pending, desired 0", NOTHING),
    "asleep": ("a wake, the way back, or a recovery it still owes; then a start is sent", NOTHING),
    "starting": ("the accepted start to finish: exactly one task of the service's selected definition running", NOTHING),
    "publishing": ("the name live for the bound task's address and confirmed by the mover; then proving", NOTHING + "; the name's journal is shown below"),
    "proving": ("the public readiness answer: ready, from the bound task, with its start id; then the gate's open", NOTHING),
    "opening": ("the app's confirmation of the gate's journalled open; then awake", NOTHING),
    "unresolved": ("the answer of the open change of the task count (why, above): only that change's own answer settles it, and nothing "
                   "opposite is sent meanwhile, the way back included",
                   "hand in that change's receipt from the function's log with make owner ARGS=\"--receipt FILE\"; no switch clears an unknown"),
    "halted": ("nothing: nothing is sent and nothing is tried again by itself (why, above)", "read the reason; only a new back intent takes it up"),
}


def readers():
    """The read-only clients of --status: one attempt each, bound to this account's region."""
    import boto3
    from botocore.config import Config
    once = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
    return {name: boto3.client(name, region_name=REGION, config=once) for name in ("dynamodb", "lambda")}


def journal_view():
    """The name's journal exactly as make origin ARGS=--status shows it: its own rendering, which reads and never writes."""
    origin = load_origin()
    return origin.mover.view(origin.World(changing=False))


def load_origin():
    spec = importlib.util.spec_from_file_location("origin_for_owner_cli", HERE / "origin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def finite(value):
    """A number that is a finite time: never a boolean; an int too large for a float is not finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def text(value):
    return isinstance(value, str) and bool(value)


def age(at, now):
    return f"{max(0, int(now - at))} s ago" if finite(at) else "unknown"


def until(deadline, now):
    """The deadline against now; form_problems has admitted only a finite one."""
    left = int(deadline - now)
    return f"in {left} s" if left > 0 else f"passed {-left} s ago"


OPTIONAL = {   # a member --status renders: its test when present, and what it is not when that fails; absent or null is its documented form
    "cycle": (lambda v: isinstance(v, dict) and text(v.get("kind")) and (v.get("seq") is None or whole(v["seq"])) and (v.get("began") is None or finite(v["began"])),
              "a mapping with its kind, its intent's sequence and a finite beginning"),
    "goal": (lambda v: isinstance(v, dict) and text(v.get("kind")) and (v.get("since") is None or finite(v["since"])), "a mapping with its kind and a finite time"),
    "wake": (lambda v: isinstance(v, dict) and whole(v.get("pending")) and whole(v.get("served")), "a mapping of whole numbers pending and served"),
    "affected": (lambda v: isinstance(v, list) and all(text(arn) for arn in v), "a list of task ARNs"),
    "held": (lambda v: isinstance(v, dict) and text(v.get("claim")) and text(v.get("outcome")), "a receipt of the name with its claim and its outcome"),
    "done": (lambda v: isinstance(v, list) and all(isinstance(d, dict) and text(d.get("what")) and (d.get("at") is None or finite(d["at"])) for d in v),
             "a list of completed entries, each with what and a finite time"),
    "deadline": (finite, "a finite time"), "back_seen": (whole, "a whole number"), "sleep_seen": (whole, "a whole number"), "route": (text, "text"),
    "task": (text, "text"), "definition": (text, "text"), "address": (text, "text"), "start": (text, "text"), "why": (text, "text"),
    "gate": (lambda v: isinstance(v, dict) and set(v) == {"admission", "seq"} and v["admission"] in ("closed", "open") and whole(v["seq"]),
             "the persisted gate: its admission, closed or open, and its whole sequence"),
}


def form_problems(state):
    """Every member --status renders that is not of its form; empty when all are. A present member must be
    of its type, and a time a finite number; formatting a value is no proof of it."""
    wrong, op = [], state.get("open")
    if not text(state.get("phase")):                 # a text the owner does not know is shown, with what it waits for UNREADABLE
        wrong.append("its phase is not text")
    if op is not None and not isinstance(op, dict):
        wrong.append("open is neither null nor a mapping")
    elif op is not None and op.get("kind") == "scale":
        if not (text(op.get("id")) and op.get("count") in (0, 1) and not isinstance(op.get("count"), bool)
                and op.get("outcome") in ("dispatching", "unknown", "accepted") and finite(op.get("at"))):
            wrong.append("open, a change of the task count, lacks its id, its count of 0 or 1, an outcome it is kept with, or a finite time")
    elif op is not None and op.get("kind") == "gate":
        commands = op.get("commands")
        if not (text(op.get("id")) and isinstance(commands, list) and commands
                and all(isinstance(c, dict) and c.get("admission") in ("closed", "open") and whole(c.get("seq")) for c in commands)):
            wrong.append("open, a gate operation, lacks its id or its commands with their admission and sequence")
    elif op is not None:
        wrong.append(f"open is of a kind the owner does not know ({op.get('kind')!r})")
    return wrong + [f"{member} is not {what}" for member, (ok, what) in OPTIONAL.items() if state.get(member) is not None and not ok(state[member])]


def waiting(state):
    """(what the owner waits for, what an operator can do) in the owner's own order (owner.step): a phase it
    does not know stops it first (None); a held receipt of the name is handed in before anything else; a change of the
    task count with no recorded terminal answer is the barrier before every phase (I3); then the phase (section 4)."""
    if state["phase"] not in WAITS:
        return None
    op = state.get("open") or {}
    if state.get("held"):
        return "the mover's answer for the held receipt of the name, which is handed in first at every step", NOTHING + "; the name's journal is shown below"
    if op.get("kind") == "scale" and op.get("outcome") in ("dispatching", "unknown"):
        how = "journalled, and it may have been sent" if op["outcome"] == "dispatching" else "sent and not answered"
        return (f"the answer of the change of the task count to {op['count']}, which has no recorded terminal answer ({op['outcome']}: {how}): only its own "
                "receipt settles it, and nothing opposite is sent meanwhile, the way back included",
                "if the function's log holds that change's receipt, hand it in with make owner ARGS=\"--receipt FILE\"; no switch clears an unknown")
    return WAITS[state["phase"]]


def opened(op, now):
    """The open operation in words: its kind, id, outcome and age. A gate command keeps no time: none is shown for it."""
    if not op:
        return "nothing"
    if op["kind"] == "scale":                    # form_problems has admitted only these two kinds
        return f"scale {op['id']}: the task count {op['count']}, outcome {op['outcome']}, journalled {age(op.get('at'), now)}"
    last = op["commands"][-1]
    return f"gate {op['id']}: {len(op['commands'])} command(s), the last {last['admission']} with seq {last['seq']}, not confirmed; no time is kept for it"


def described(state, version, jversion, now):
    """The owner's state for a person (section 7), once form_problems has found none: its lines, and whether its phase
    is one the owner knows (an unknown one is shown, with what it waits for said as UNREADABLE)."""
    op, goal, wake, cycle, held = (state.get(key) or {} for key in ("open", "goal", "wake", "cycle", "held"))
    lines = [f"ownership:   ACTIVE: epoch {state['epoch']}, phase {state['phase']}, owner_version {version}, journal version {jversion}"]
    if cycle:
        intent = "" if cycle.get("seq") is None else f" (intent {cycle['seq']})"
        lines.append(f"cycle:       {cycle['kind']}{intent}, began {age(cycle.get('began'), now)}")
    else:
        lines.append("cycle:       none")
    lines.append(f"bound:       task {state.get('task')}, definition {state.get('definition')}, address {state.get('address')}, start {state.get('start')}")
    gate = state.get("gate")
    lines.append(f"gate:        {gate['admission']} at seq {gate['seq']}" if gate else "gate:        none confirmed yet")
    lines[-1] += " (the owner's persisted observation, not a current reading)"
    lines.append(f"open:        {opened(op, now)}")
    if state.get("affected"):
        stop = op if (op.get("kind"), op.get("count")) == ("scale", 0) else {}
        lines.append(f"affected:    {len(state['affected'])} task(s) seen while the accepted stop completes: {', '.join(state['affected'])}"
                     + (f"; the stop {stop['id']} was journalled {age(stop.get('at'), now)}" if stop else ""))
    if state.get("deadline") is not None:
        lines.append(f"deadline:    {until(state['deadline'], now)}; then the stop is sent")
    lines.append(f"held:        the mover's receipt for claim {held['claim']}, outcome {held['outcome']}; it is handed in first at the next step" if held else "held:        nothing")
    lines.append(f"route:       {state.get('route')}; " + (f"goal {goal['kind']} since {age(goal.get('since'), now)}" if goal else "no goal"))
    lines.append(f"wake:        pending {wake.get('pending', 0)}, served {wake.get('served', 0)}; back_seen {state.get('back_seen', 0)}, sleep_seen {state.get('sleep_seen', 0)}")
    lines.extend(f"done:        {entry['what']} ({age(entry.get('at'), now)})" for entry in (state.get("done") or [])[-3:])
    if state.get("why"):
        lines.append(f"why:         {state['why']}")
    waits = waiting(state)
    if waits is None:
        return lines + [f"waits for:   UNREADABLE: the phase {state['phase']!r} is none the owner knows"], False
    return lines + [f"waits for:   {waits[0]}", f"operator:    {waits[1]}"], True


def status(clients, journal=journal_view, now=None):
    """Reads only (the contract's section 7, v .16): no credential, no request to the app. 0, or 1 when a part could
    not be read: that part is said as unreadable, never as absent."""
    import time
    store, world, owner_ = load("owner_store"), load("owner_world"), load("owner")
    now, failed = time.time() if now is None else now, False
    try:
        (version, state), (jversion, _) = store.Step(clients["dynamodb"], TABLE, None, owner_, load("origin_mover")).read()
    except store.Problem as problem:
        say(f"ownership:   UNREADABLE ({problem}); nothing is concluded from it")
        failed, state = True, None
    else:
        if state is None:
            say("ownership:   INACTIVE (no owner on the item)")
        else:
            try:                                       # ONE boundary for the check and the rendering
                problems = form_problems(state)
                if problems:                           # not rendered at all: a malformed member is never shown as a value
                    lines, known = [f"ownership:   ACTIVE, and the owner's state is UNREADABLE in its form: {'; '.join(problems)}"], False
                else:
                    lines, known = described(state, version, jversion, now)
            except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError) as bad:      # a form the check does not know
                lines, known = [f"ownership:   ACTIVE, and the owner's state is UNREADABLE in its form ({type(bad).__name__}: {bad})"], False
            say("\n".join(lines))
            failed = not known
    try:
        answer = clients["dynamodb"].get_item(TableName=TABLE, Key=INTENT_KEY, ConsistentRead=True)
        item = {key: world.plain(value) for key, value in (answer.get("Item") or {}).items() if key != "pk"}
        say(f"wanted:      {json.dumps(world.wanted_of(item, now, owner_.Unreadable), sort_keys=True)}")
    except Exception as unread:  # noqa: BLE001 - any failure of this read is said, never taken for "nothing wanted"
        say(f"wanted:      UNREADABLE ({type(unread).__name__}: {unread})")
        failed = True
    try:
        reserved = clients["lambda"].get_function_concurrency(FunctionName=FUNCTION).get("ReservedConcurrentExecutions")
        say(f"reservation: {reserved if reserved is not None else 'none'}")
    except Exception as unread:  # noqa: BLE001
        say(f"reservation: UNREADABLE ({type(unread).__name__})")
        failed = True
    try:
        attempts = EPOCHS.read_text().splitlines() if EPOCHS.exists() else []
        say(f"activation attempts in this machine's local record (unfiltered, not attributed to an account or function): {len(attempts)}"
            + (f"; the last: {attempts[-1]}" if attempts else ""))
    except (OSError, UnicodeDecodeError) as unread:      # read only, never decoded with replacement
        say(f"activation attempts: UNREADABLE ({type(unread).__name__})")
        failed = True
    try:
        lines = list(journal())
        say("\n".join(lines))
        if any(line.startswith("could not be read") for line in lines):       # make origin's view says a reading it could not make so
            say("journal:     UNREADABLE (said above)")
            failed = True
    except Exception as unread:  # noqa: BLE001
        say(f"journal:     UNREADABLE ({type(unread).__name__}: {unread})")
        failed = True
    return 1 if failed else 0


def main(argv, client=None, clients=None, journal=journal_view):
    if argv == ["--status"]:
        return status(clients or readers(), journal)
    if argv[:1] == ["--receipt"] and len(argv) == 2:
        try:
            receipt = receipt_from(argv[1])
        except ValueError as bad:
            say(f"REFUSED, nothing was sent: {bad}")
            return 1
        code, text = hand_in(receipt, client or invoker())
        say(text)
        return code
    if argv == ["--activate"]:
        say("--activate is not built yet (b2.3b); nothing was read or sent")
        return 1
    say(USAGE)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
