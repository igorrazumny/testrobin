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
--activate      (section 9; with approval) on an item without an owner: the ready setup make setup-owner leaves
                (its configuration and package from one GetFunction answer, compared with values of its own; the
                package by its hash and module by module), then two passes that must agree (the service settled on
                one adoptable task, the app's gate of that task, the name's journal published live for it with its
                change id INSYNC, what is wanted and the cutoff), then ONE complete, fsynced line in the attempts'
                record, then ONE conditional write. 0 activated; 1 refused, nothing sent, or another owner; 2 NOT
                KNOWN (never sent again). On an item that holds an owner it only shows the status.
--update [--target COMMIT]   (section 15, v .23; with approval for that run) new code for the LIVE owner's function,
                from a clean main: the freeze, the install, the barrier, the release, one check; deploy/aws/owner_update.py.
                0 installed and released; 1 no update (nothing sent, never frozen, or the old code released); 2 unresolved.
--update-recover [ATTEMPT]   takes an update attempt from its record and the world to its end (section 15's recovery,
                v .24): the attempt that holds the freeze, or the one named, or the one unfinished record; never by time.
"""
import importlib.util
import json
import math
import re
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIFE = HERE / "lifecycle"
REGION = "us-east-2"
FUNCTION = "testrobin-owner"
INVOKE_READ_SECONDS = 360           # well above the function's 300 s: the handler can record the receipt and go on stepping
INVOKE_CONNECT_SECONDS = 10
FINAL = ("recorded", "stale")       # the owner's final answers for a receipt (the contract's section 6, point 2)
USAGE = 'usage: owner_cli.py --status | --receipt FILE | --activate | --update [--target COMMIT] | --update-recover [ATTEMPT]   (make owner ARGS=...)'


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
    "awake": ("a sleep intent (taken only under route direct, refused under every other route) or a route intent of the edge tool; "
              "a wake asked of an awake app is served at once", NOTHING),
    "closing": ("the app's confirmation of the gate's journalled close; the same command is repeated until it comes", NOTHING),
    "reopening": ("the app's confirmation of the gate's journalled reopen (the app counted work: the sleep is given up); then awake", NOTHING),
    "parking": ("the name parked and confirmed by the mover; then the wait", NOTHING + "; the name's journal is shown below"),
    "waiting": ("the deadline after the confirmed parking; then the stop is sent", NOTHING),
    "stopping": ("the accepted stop to finish: the bound task and every task seen read as stopped, none running or pending, desired 0", NOTHING),
    "asleep": ("a wake, a leave, or a recovery it still owes; then a start is sent", NOTHING),
    "starting": ("the accepted start to finish: exactly one task of the service's selected definition running", NOTHING),
    "publishing": ("the name live for the bound task's address and confirmed by the mover; then proving", NOTHING + "; the name's journal is shown below"),
    "proving": ("the public readiness answer: ready, from the bound task, with its start id; then the gate's open", NOTHING),
    "opening": ("the app's confirmation of the gate's journalled open; then awake", NOTHING),
    "unresolved": ("the answer of the open change of the task count (why, above): only that change's own answer settles it, and nothing "
                   "opposite is sent meanwhile, the way back included",
                   "hand in that change's receipt from the function's log with make owner ARGS=\"--receipt FILE\"; no switch clears an unknown"),
    "halted": ("nothing: nothing is sent and nothing is tried again by itself (why and the halt, above)",
               "read the reason; under route leaving only make setup-edge ARGS=\"--to-alb --retry\" takes it up, under another route a leave "
               "(make setup-edge ARGS=--to-alb)"),
    "updating": ("the release by the code update that froze it (above): until then the owner is inert, a held receipt and a wake included",
                 "when that update's command ended without its release: make owner ARGS=--update-recover"),
}


def readers():
    """The read-only clients of --status: one attempt each, bound to this account's region."""
    import boto3
    from botocore.config import Config
    once = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
    return {name: boto3.client(name, region_name=REGION, config=once) for name in ("dynamodb", "lambda")}


def activators():
    """The clients of --activate: one attempt each, bounded socket times, bound to this account's region."""
    import boto3
    from botocore.config import Config
    once = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
    return {name: boto3.client(name, region_name=REGION, config=once) for name in ("sts", "route53", "lambda", "events", "ecs", "ec2", "dynamodb", "ssm")}


def journal_view():
    """The name's journal exactly as make origin ARGS=--status shows it: its own rendering, which reads and never writes."""
    origin = load_origin()
    return origin.mover.view(origin.World(changing=False))


def claims():
    """deploy/aws/deploy_claim.py from this checkout: the bootstrap deploy's claim, which --activate refuses and --status
    shows (section 9, v .17)."""
    name = "deploy_claim_of_owner_cli"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "deploy_claim.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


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
    "updating": (lambda v: isinstance(v, dict) and text(v.get("from")) and isinstance(v.get("attempt"), str) and re.fullmatch(r"[0-9a-f]{32}", v["attempt"]) is not None
                 and text(v.get("target")) and finite(v.get("at")), "a code update's freeze: the phase it froze, its 32-hex attempt, its target and a finite time"),
}


ROUTE_FORMS = {   # what --status renders of 4b's members beyond what the owner's route_state validates: (texts, finite times)
    "prepared": (("task", "start", "definition", "address"), ()), "left": (("task", "start"), ("at",)), "back_done": (("task", "start"), ("at",)),
    "halt": (("op",), ("at",)), "leaving": ((), ("since",)),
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
    owner_ = load("owner")
    try:
        owner_.route_state(state)                    # 4b's members (v .17): absent ones read as the migration says
    except owner_.Unreadable as bad:
        wrong.append(f"its route's members are not of their form ({bad})")
    for key, (texts, times) in ROUTE_FORMS.items():
        value = state.get(key)
        if isinstance(value, dict) and not (all(text(value.get(m)) for m in texts) and all(finite(value.get(m)) for m in times)
                                            and value.get("count", 0) in (0, 1) and not isinstance(value.get("count"), bool)):
            wrong.append(f"{key} lacks its {', '.join(texts + times)} of their form")
    return wrong + [f"{member} is not {what}" for member, (ok, what) in OPTIONAL.items() if state.get(member) is not None and not ok(state[member])]


def waiting(state):
    """(what the owner waits for, what an operator can do) in the owner's own order (owner.step): a phase it
    does not know stops it first (None); a held receipt of the name is handed in before anything else; a change of the
    task count with no recorded terminal answer is the barrier before every phase (I3); then the phase (section 4)."""
    if state["phase"] not in WAITS:
        return None
    if state["phase"] == "updating":                   # frozen: the owner acts on nothing, the receipts included (the owner's 4c)
        return WAITS["updating"]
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
    if state.get("updating"):
        update = state["updating"]
        lines.append(f"updating:    attempt {update['attempt']}, target {update['target']}, since {age(update['at'], now)} (frozen from phase {update['from']})")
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
    r = load("owner").route_state(state)             # 4b's members (v .17), absent ones as the migration reads them; form_problems admitted them
    token, work, leaving, left, back, halt = (r[key] for key in ("prepared", "route_work", "leaving", "left", "back_done", "halt"))
    lines.append(f"route:       {r['route']}, generation {r['route_gen']}; "
                 + (f"goal {goal['kind']}" + ("" if goal.get("seq") is None else f" {goal['seq']}") + f" since {age(goal.get('since'), now)}" if goal else "no goal"))
    lines.append("token:       " + (f"of the direct {token['seq']}, generation {token['gen']}: task {token['task']}, start {token['start']}, address {token['address']}" if token else "none"))
    lines.append("route work:  " + (f"{work['purpose']} {work['seq']}, generation {work['gen']}" if work else "none"))
    lines.append("leaving:     " + (f"the leave {leaving['seq']}, generation {leaving['gen']}, since {age(leaving['since'], now)}; the last retry taken {leaving['retry']}" if leaving else "none"))
    lines.append("witness:     " + (f"the leave {left['seq']} completed (generation {left['gen']}) for task {left['task']}, start {left['start']}, {age(left['at'], now)}" if left else "none"))
    lines.append("back done:   " + (f"the back {back['seq']} (generation {back['gen']}) for task {back['task']}, {age(back['at'], now)}; history, not a reading that the app is up" if back else "none"))
    lines.append("halt:        " + (f"{halt['kind']}" + ("" if "count" not in halt else f" (the count {halt['count']})") + f" of {halt['op']}, after the retry {halt['after']}, {age(halt['at'], now)}" if halt else "none"))
    lines.append(f"wake:        pending {wake.get('pending', 0)}, served {wake.get('served', 0)}")
    lines.append(f"seen:        sleep {state.get('sleep_seen', 0)}; direct {r['direct_seen']}, commit {r['commit_seen']}, leave {r['leave_seen']}, back {state.get('back_seen', 0)}, retry {r['retry_seen']}")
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
    now, failed, seen = time.time() if now is None else now, False, claims().Seen(clients["dynamodb"])
    try:
        (version, state), (jversion, _) = store.Step(seen, TABLE, None, owner_, load("origin_mover")).read()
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
    try:                                               # the same answer as the ownership's (section 9, v .17)
        if not seen.answered:
            raise claims().Unreadable("the item could not be read")
        held, _ = claims().claim_of(seen.item)
        say(f"deploy claim: {claims().line(held)}" if held else "deploy claim: none")
    except claims().Unreadable as unread:
        say(f"deploy claim: UNREADABLE ({unread})")
        failed = True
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


# --- --activate (the contract's section 9, v .16; b2.3b) ---------------------------------------------------------

ZONE = "testrobin.ai."                 # the one public zone that holds the origin name
CLUSTER = SERVICE = "testrobin"
LOG_GROUP = f"/aws/lambda/{FUNCTION}"
STATEMENT = f"{FUNCTION}-schedule"     # the one permission make setup-owner gives the schedule
MODULES = ("owner_function.py", "owner_world.py", "owner_store.py", "owner.py", "origin_mover.py")
PACKAGE_BYTES = 2 * 1024 * 1024        # the archive's bound: five modules of text
PACKAGE_SECONDS = 20.0                 # the whole download, on this command's own clock
SYSTEM_ROOTS = "/etc/ssl/cert.pem"    # the operating system's bundle of roots (macOS; most Linux systems)


class Refused(Exception):
    """Activation is refused before anything was sent; the text says why."""


def asked(what, call):
    """One read's answer as a mapping, or Refused that says what could not be read (the service's code, never a text
    this command does not control)."""
    try:
        answer = call()
    except Exception as failed:  # noqa: BLE001 - whatever the client raised: nothing was read
        raise Refused(f"{what} could not be read ({load('owner_world').said(failed)})") from None
    if not isinstance(answer, dict):
        raise Refused(f"{what} did not read as an answer")
    return answer


def expected(account, zone):
    """What make setup-owner leaves (deploy/aws/setup-owner.sh), as THIS command expects it: values of its own, never
    taken from the configuration they are compared with (section 9, v .16)."""
    env = {"LIFECYCLE_TABLE": TABLE, "ECS_SERVICE_ARN": f"arn:aws:ecs:{REGION}:{account}:service/{CLUSTER}/{SERVICE}",
           "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL_SECRET", "ORIGIN_ZONE_ID": zone,
           "ORIGIN_NAME": "origin.app.testrobin.ai.", "HANDOVER_MARK_PARAM": "/testrobin/origin/handed-over"}
    return {"FunctionName": FUNCTION, "FunctionArn": f"arn:aws:lambda:{REGION}:{account}:function:{FUNCTION}", "Runtime": "python3.13",
            "Handler": "owner_function.handler", "Role": f"arn:aws:iam::{account}:role/{FUNCTION}", "Timeout": 300, "MemorySize": 256,
            "Architectures": ["arm64"], "PackageType": "Zip", "State": "Active", "LastUpdateStatus": "Successful", "Environment": {"Variables": env},
            "rule": f"arn:aws:events:{REGION}:{account}:rule/{FUNCTION}"}


def account_of(clients):
    """The account of this command's credentials (a read of the caller: no gate, no credential of the app)."""
    account = asked("the account", lambda: clients["sts"].get_caller_identity()).get("Account")
    if not isinstance(account, str) or not account.isdigit() or len(account) != 12:
        raise Refused("the account did not read as one")
    return account


def identity(clients):
    """(account, zone id): the account of this command's credentials, and the ONE public zone named ZONE, read whole."""
    return account_of(clients), zone_of(clients)


def zone_of(clients):
    """The id of the ONE public zone named ZONE, from the list of hosted zones read whole."""
    answer = asked("the hosted zones", lambda: clients["route53"].list_hosted_zones())
    zones = answer.get("HostedZones")
    if not isinstance(zones, list) or answer.get("IsTruncated") or answer.get("NextMarker"):
        raise Refused("the hosted zones did not read as one whole list")
    named = [z for z in zones if isinstance(z, dict) and z.get("Name") == ZONE]
    found = re.fullmatch(r"/hostedzone/(Z[A-Z0-9]+)", str(named[0].get("Id", ""))) if len(named) == 1 else None
    if not found or (named[0].get("Config") or {}).get("PrivateZone") is not False:
        raise Refused(f"{len(named)} hosted zone(s) are named {ZONE}; exactly one public zone with an id is expected")
    return found.group(1)


def empty_vpc(vpc):
    """make setup-owner's one accepted form of "no VPC": exactly empty lists and empty text, dual stack off or absent."""
    return (isinstance(vpc, dict) and set(vpc) - {"Ipv6AllowedForDualStack"} == {"SubnetIds", "SecurityGroupIds", "VpcId"}
            and (vpc["SubnetIds"], vpc["SecurityGroupIds"], vpc["VpcId"]) == ([], [], "") and vpc.get("Ipv6AllowedForDualStack", False) is False)


def setup_problems(conf, want):
    """Every way the function's configuration differs from what make setup-owner leaves; empty when it does not."""
    wrong = [f"its {key} is {conf.get(key)!r}, not {value!r}" for key, value in want.items() if key not in ("Environment", "rule") and conf.get(key) != value]
    environment = conf.get("Environment")
    if not isinstance(environment, dict) or environment.get("Error") is not None or environment.get("Variables") != want["Environment"]["Variables"]:
        wrong.append("its environment is not the one make setup-owner gives it")
    log = conf.get("LoggingConfig")
    if not isinstance(log, dict) or (log.get("LogFormat"), log.get("LogGroup")) != ("Text", LOG_GROUP):
        wrong.append("its log is not its own log group in text form")
    if conf.get("Layers"):
        wrong.append("it has layers")
    if "VpcConfig" in conf and not empty_vpc(conf["VpcConfig"]):
        wrong.append("it is attached to a VPC, or its VPC form is not the empty one")
    return wrong


def tls():
    """The TLS context this command verifies the app and the package's location with (section 9, v .21). Python's own
    trust, kept as it is, whenever Python resolves a default CA file or directory or already holds a root: a CA directory
    is read only when used, so an empty store of loaded roots proves nothing. Only a Python that resolves neither and
    holds no root (the python.org build on macOS until its certificates are installed) verifies against the operating
    system's bundle, in a context of its own holding that bundle alone. A bundle that is missing or unreadable, or holds
    no CA root, refuses: no request is ever sent unverified."""
    import ssl
    paths, context = ssl.get_default_verify_paths(), ssl.create_default_context()
    if paths.cafile or paths.capath or context.cert_store_stats()["x509_ca"]:
        return context
    try:
        bundle = ssl.create_default_context(cafile=SYSTEM_ROOTS)
    except (OSError, ssl.SSLError) as failed:
        raise Refused(f"this machine's Python holds no root certificate and {SYSTEM_ROOTS} gave none ({type(failed).__name__})") from None
    if not bundle.cert_store_stats()["x509_ca"]:
        raise Refused(f"this machine's Python holds no root certificate, nor does {SYSTEM_ROOTS}")
    return bundle


def download(location):
    """The archive at the code's location over HTTPS (TLS verified, no redirect, no proxy), within PACKAGE_SECONDS on
    this command's clock; None when it is longer than PACKAGE_BYTES. The address is never printed."""
    import urllib.request
    world = load("owner_world")
    if not location.startswith("https://"):
        raise ValueError("the code's location is not an HTTPS address")

    def get():
        with world.opener(tls()).open(urllib.request.Request(location, headers={"User-Agent": world.USER_AGENT}), timeout=world.HTTP_TIMEOUT) as answer:
            return answer.read(PACKAGE_BYTES + 1)
    raw = world.within(PACKAGE_SECONDS, get)
    return None if len(raw) > PACKAGE_BYTES else raw


def package_problem(location, code_sha, fetch=download):
    """Why the deployed package is not exactly this checkout's five modules; None when it is (the package's identity,
    v .16): downloaded, verified against the hash of the SAME GetFunction answer, then read entry by entry, never
    extracted or executed. A zip built here is never compared by its hash: its metadata differs with equal contents."""
    import base64
    import hashlib
    import io
    import zipfile
    try:
        raw = fetch(location)
    except Exception as failed:  # noqa: BLE001 - the address is never said: only what kind of failure it was
        return f"the package could not be downloaded ({load('owner_world').said(failed)})"
    if raw is None:
        return f"the package is longer than {PACKAGE_BYTES} bytes"
    if not isinstance(code_sha, str) or base64.b64encode(hashlib.sha256(raw).digest()).decode() != code_sha:
        return "the package downloaded is not the one the function names by its hash"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                return "the package holds an entry twice"
            if sorted(names) != sorted(MODULES):
                return f"the package holds {sorted(names)}, not exactly the five modules"
            for name in MODULES:
                if archive.read(name) != (LIFE / name).read_bytes():
                    return f"the package's {name} is not this checkout's"
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, KeyError, EOFError, RuntimeError) as failed:
        return f"the package does not read as a zip ({type(failed).__name__})"
    return None


def ready_setup(clients, want, fetch=download):
    """Raises Refused with EVERY way the function is not the ready setup make setup-owner leaves: its configuration and
    its package from ONE GetFunction answer, its reservation, its asynchronous settings, and its schedule enabled with
    its one target and its one permission (section 9, v .16). Returns nothing when it is."""
    lam, events, fn, rule = clients["lambda"], clients["events"], want["FunctionArn"], want["rule"]
    got = asked("the function", lambda: lam.get_function(FunctionName=FUNCTION))
    conf, code = got.get("Configuration"), got.get("Code")
    if not isinstance(conf, dict) or not isinstance(code, dict) or code.get("RepositoryType") != "S3" or not isinstance(code.get("Location"), str):
        raise Refused("the function did not read with its configuration and its code's location")
    wrong = setup_problems(conf, want)
    problem = package_problem(code["Location"], conf.get("CodeSha256"), fetch)
    wrong += [problem] if problem else []
    reserved = asked("the function's reservation", lambda: lam.get_function_concurrency(FunctionName=FUNCTION)).get("ReservedConcurrentExecutions")
    if reserved != 1:
        wrong.append(f"its reservation reads {reserved!r}, not 1")
    tries = asked("the function's asynchronous settings", lambda: lam.get_function_event_invoke_config(FunctionName=FUNCTION))
    goes = tries.get("DestinationConfig") or {}
    if (tries.get("MaximumRetryAttempts"), tries.get("MaximumEventAgeInSeconds")) != (0, 60) or not isinstance(goes, dict) \
            or any(isinstance(where, dict) and where.get("Destination") for where in goes.values()):
        wrong.append("its asynchronous settings are not 0 retries and 60 s with no destination")
    rule_read = asked("the schedule", lambda: events.describe_rule(Name=FUNCTION))
    if (rule_read.get("Arn"), rule_read.get("ScheduleExpression"), rule_read.get("EventPattern"), rule_read.get("State")) != (rule, "rate(1 minute)", None, "ENABLED"):
        wrong.append("its schedule is not this rule, every minute, with no event pattern, ENABLED")
    listing = asked("the schedule's targets", lambda: events.list_targets_by_rule(Rule=FUNCTION))
    if listing.get("NextToken") or listing.get("Targets") != [{"Id": "1", "Arn": fn}]:
        wrong.append("its schedule's targets are not exactly the function under the id 1")
    try:
        statements = json.loads(asked("the function's policy", lambda: lam.get_policy(FunctionName=FUNCTION))["Policy"])["Statement"]
    except (KeyError, TypeError, ValueError):
        statements = None
    if statements != [{"Sid": STATEMENT, "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction",
                       "Resource": fn, "Condition": {"ArnLike": {"AWS:SourceArn": rule}}}]:
        wrong.append("its policy is not exactly the one permission of its schedule")
    if wrong:
        raise Refused("the function is not the ready setup make setup-owner leaves: " + "; ".join(wrong))


AGREE = ("task", "definition", "address", "start", "seq", "version", "published")      # what R1 and R2 must agree on
MISSING = object()


def activation_world(clients, account, zone):
    """The function's own World on the settings this command expects (never the function's own), for reads only."""
    world = load("owner_world")
    cfg = world.config(expected(account, zone)["Environment"]["Variables"])
    return world.World(clients, cfg, load("owner"), load("origin_mover"), load("owner_store"), lambda: 300.0, 0.0,
                       open_=world.opener(tls()).open)


def gate_of(answer, task):
    """(seq, start) of the app's gate as GET /_control/quiescence gives it (nested under "gate"), for exactly `task`;
    Refused with every way it is not that. seq is the explicit null of a process that has applied no command yet, or a
    whole number of at least 0; a missing seq is never taken for null."""
    owner_ = load("owner")
    said, *rest = answer
    if said != "answered":
        raise Refused(f"the app's gate could not be read ({rest[0]})")
    status, body = rest
    gate = body.get("gate") if status == 200 and isinstance(body, dict) else None
    if not isinstance(gate, dict):
        raise Refused(f"the app's quiescence answer (status {status}) carries no gate")
    work, seq, wrong = gate.get("work"), gate.get("seq", MISSING), []
    if gate.get("task") != task:
        wrong.append("it is not the service's one task that answers")
    if not isinstance(gate.get("start"), str) or not gate["start"]:
        wrong.append("it names no start id")
    if gate.get("admission") != "closed":
        wrong.append("its admission is not closed")
    if gate.get("error") is not None:
        wrong.append("it reports a gate configuration error")
    if not (seq is None or (isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0)):      # a missing one reads MISSING, never None
        wrong.append("its sequence is missing, or neither null nor a whole number of at least 0")
    shaped = isinstance(work, dict) and set(work) == set(owner_.WORK) and all(
        isinstance(work[key], bool) == (kind is bool) and isinstance(work[key], kind) and not (kind is int and work[key] < 0) for key, kind in owner_.WORK.items())
    if not shaped or gate.get("busy") is not any(bool(value) for value in work.values()):
        wrong.append("its work and busy do not have the shape the owner's gate proof reads")
    if wrong:
        raise Refused("the app's gate: " + "; ".join(wrong))
    return seq, gate["start"]


def journal_problems(names, version, journal, address):
    """Every way the name's journal is not the hand-over activation takes (section 9); empty when it is."""
    mover = load("origin_mover")
    why = mover.unsound(names, version, journal)
    if why:
        return [f"the name's journal is not the mover's whole journal: {why}"]
    published, wrong = journal["published"] or {}, []          # an active marker never comes here: the store's reading refuses it
    if journal["open"] is not None:
        wrong.append("a change of the name is open")
    if published.get("mode") != "live" or published.get("address") != address:
        wrong.append(f"the name is not published live for the task's address {address}")
    if not (isinstance(published.get("id"), str) and re.fullmatch(r"/change/[A-Z0-9]+", published["id"])
            and isinstance(published.get("claim"), str) and re.fullmatch(r"[0-9a-f]{32}", published["claim"])):
        wrong.append("the published state has no recorded change id and claim (make origin ARGS=--live records them for a change it made)")
    if wrong:
        return wrong
    if names.change_status(published["id"]) != "INSYNC":
        wrong.append(f"its change {published['id']} does not read INSYNC")
    try:
        held = mover.canonical(names.name, names.listing())
    except mover.Unreadable as failed:
        return wrong + [f"the name's record sets: {failed}"]
    if (held["txt"], held["address"]) != (published.get("txt"), address):
        wrong.append("the name's record sets are not the published pair")
    return wrong


def intents(ddb, now):
    """(what is wanted, S): intent#live by the function's own reading, and S, its RAW operator sequence (0 for a
    valid item without one): the cutoff of the intents the bootstrap does not execute (section 9, v .16)."""
    world = load("owner_world")
    answer = asked("what is wanted", lambda: ddb.get_item(TableName=TABLE, Key=INTENT_KEY, ConsistentRead=True))
    try:
        item = {key: world.plain(value) for key, value in (answer.get("Item") or {}).items() if key != "pk"}
    except (ValueError, TypeError, AttributeError):
        raise Refused("what is wanted did not read as an item") from None
    want = world.wanted_of(item, now, Refused)
    return want, item.get("seq") or 0


def one_pass(clients, world, now):
    """ONE fresh reading of everything activation rests on (section 9): the item without an owner, the service settled
    on one adoptable task, the app's gate of that task, the name's journal and what is wanted. Refused with every way it
    is not that; else what it binds and what the two passes must agree on."""
    store, owner_, seen = load("owner_store"), load("owner"), claims().Seen(clients["dynamodb"])
    step = store.Step(seen, TABLE, None, owner_, load("origin_mover"))
    try:
        (_, state), (version, journal) = step.read()
    except store.Problem as problem:
        raise Refused(f"the lifecycle's state item: {problem}") from None
    if state is not None:
        raise Refused("the item holds an owner")
    try:                                               # the same answer: a bootstrap deploy's claim excludes activation (v .17)
        held, _ = claims().claim_of(seen.item)
    except claims().Unreadable as unread:
        raise Refused(f"the deploy's claim on the item is UNREADABLE ({unread}); activation waits") from None
    if held is not None:
        raise Refused(f"a bootstrap deploy holds the item ({claims().line(held)}); activation waits: make deploy-app ARGS=--settle settles "
                      "or cancels it")
    if journal is None:
        raise Refused("the item holds no journal of the name: the name was never handed over")
    try:
        snap = world.service([], step.deploy)
        owner_.wants_one(snap, "activation")
    except owner_.Unreadable as failed:
        raise Refused(f"the service: {failed}") from None
    problem = owner_.settled(snap) or owner_.acceptable(snap)
    if problem:
        raise Refused(f"the service: {problem}")
    seq, start = gate_of(world.ask("GET", "/_control/quiescence"), snap["task"])
    wrong = journal_problems(world.names, version, journal, snap["address"])
    if wrong:
        raise Refused("; ".join(wrong))
    want, cutoff = intents(clients["dynamodb"], now)
    published = journal["published"]
    return {"task": snap["task"], "definition": snap["definition"], "address": snap["address"], "start": start, "seq": seq, "version": version,
            "published": {key: published.get(key) for key in ("rev", "address", "id", "claim")}, "journal": journal, "cutoff": cutoff, "wake": want["wake"]}


def agreed(first, second):
    """Refused unless the two passes agree on everything the write binds (section 9, v .16)."""
    differ = [key for key in AGREE if first[key] != second[key]]
    if differ:
        raise Refused(f"the two readings differ in {', '.join(differ)}: something changed while activation read; nothing was sent")


POLL_SECONDS, POLL_BUDGET = 3.0, 60.0          # after a write whose answer is not known: reads 3 s apart, none begun past 60 s


def record_attempt(line, path=None):
    """Append ONE complete, independently readable line to the attempts' record and make it durable before the activation
    write may follow (section 9, v .16). All under ONE exclusive lock: a record whose last byte is not a
    newline ends in bytes an earlier append left (cut short, or its process lost; no write was sent for that attempt):
    they stay, and the new line starts on a line of its own; the bytes are written to the end; then the file, its folder
    and the folder's parent are fsynced, on EVERY append, since an earlier failed sync is never proved by a file that
    exists. OSError when any of it is not done: then nothing may be sent. The line is an attempt, not that it applied; it
    holds no credential."""
    import fcntl
    import os
    path = path or EPOCHS
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(line, sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            data = b"\n" + data                    # an earlier append's bytes stay, as a line of their own
        while data:
            written = os.write(fd, data)
            if written <= 0:
                raise OSError("the attempt's record was written in part")
            data = data[written:]
        os.fsync(fd)
        for folder in (path.parent, path.parent.parent):
            handle = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
    finally:
        os.close(fd)                               # and with it the lock


def sent_epochs(account, path=None):
    """The epochs this command recorded as sent for exactly this account, region, table, key and function: the scoped,
    parsed records (#617's answer 8). A line that does not read as one such record is none of them, and the record's
    other lines are never taken for this account's or this function's."""
    scope, epochs = {"account": account, "region": REGION, "table": TABLE, "key": "app", "function": FUNCTION}, set()
    for line in (path or EPOCHS).read_text().splitlines() if (path or EPOCHS).exists() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and all(row.get(key) == value for key, value in scope.items()) and text(row.get("epoch")):
            epochs.add(row["epoch"])
    return epochs


def attributed(there, account):
    """Whether the owner `there` is one this command sent, by the scoped records: True, False, or None when that is not
    known: the account or the record could not be read (an undecodable record is never evidence of "not ours")."""
    if account is None:
        return None
    try:
        return there in sent_epochs(account)
    except (OSError, UnicodeDecodeError):
        return None


def owner_state(epoch, bound, at):
    """The owner's first state (section 9): proving, the route at the load balancer, the task bound without its start
    id, seq_floor the gate's sequence (0 for null), the producer's wake pending and unserved, the intents through the
    cutoff seen."""
    return {"epoch": epoch, "phase": "proving", "route": "alb", "task": bound["task"], "definition": bound["definition"], "address": bound["address"],
            "start": None, "seq_floor": bound["seq"] or 0, "wake": {"pending": bound["wake"], "served": 0}, "back_seen": bound["cutoff"],
            "sleep_seen": bound["cutoff"], "done": [{"what": "activated", "at": at, "cutoff": bound["cutoff"]}]}


def written(ddb, bound, epoch, state, at):
    """The ONE activation write: "ok" | "conflict" (the service's own failed condition) | "unknown" (it may apply).
    Conditional on no owner, no owner_version and no deploy claim (v .17: whichever of a bootstrap deploy's claim and
    this write lands first excludes the other) and on the journal's version as read; every other attribute of the item
    is left as it is."""
    import time
    store = load("owner_store")
    journal = dict(bound["journal"], active={"epoch": epoch, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))})
    values = {":o": {"S": json.dumps(state, sort_keys=True)}, ":one": {"N": "1"}, ":j": {"S": json.dumps(journal, sort_keys=True)},
              ":jn": {"N": str(bound["version"] + 1)}, ":jv": {"N": str(bound["version"])}}
    try:
        ddb.update_item(TableName=TABLE, Key=store.KEY, UpdateExpression="SET #o = :o, #ov = :one, #j = :j, #jv = :jn",
                        ConditionExpression="attribute_not_exists(#o) AND attribute_not_exists(#ov) AND #jv = :jv AND attribute_not_exists(#c)",
                        ExpressionAttributeNames=dict(store.NAMES, **{"#c": "deploy_claim"}), ExpressionAttributeValues=values, ReturnValues="NONE")
    except Exception as failed:  # noqa: BLE001 - only the service's own failed condition says "not applied"
        return "conflict" if store.code_of(failed) == store.CONFLICT else "unknown"
    return "ok"


def found(clients):
    """The owner's epoch on the item, None when there is none; the store's Problem when it does not read as one
    activation or none (a malformed or partial activation is no inactive item)."""
    store = load("owner_store")
    (_, state), _ = store.Step(clients["dynamodb"], TABLE, None, load("owner"), load("origin_mover")).read()
    return None if state is None else state.get("epoch")


def settled_by(clients, epoch, clock, sleep):
    """After a write whose answer is not known: consistent reads POLL_SECONDS apart, none begun past POLL_BUDGET on a
    monotonic clock (one begun inside it may overrun it). The epoch found, another owner's, or None: not found."""
    store, end = load("owner_store"), clock() + POLL_BUDGET
    while clock() < end:
        try:
            there = found(clients)
        except store.Problem:
            there = None
        if there is not None:
            return there
        sleep(POLL_SECONDS)
    return None


def activate(clients, show, fetch=download, now=None, clock=None, sleep=None, new_epoch=None):
    """make owner ARGS=--activate (section 9, v .16). 0: activated, or the owner there is one this command sent; 1:
    refused, nothing sent, or another owner; 2: whether the write applied is NOT KNOWN."""
    import secrets
    import time
    now, clock, sleep = now or time.time, clock or time.monotonic, sleep or time.sleep
    new_epoch, store = new_epoch or (lambda: secrets.token_hex(16)), load("owner_store")
    try:
        account = account_of(clients)
    except Refused as refused:                     # an owner that is there is still shown, its attribution not known
        account, unread = None, refused
    try:
        there = found(clients)
    except store.Problem as problem:
        say(f"REFUSED, nothing was sent: the item does not read as one activation or none ({problem}); its status follows")
        show()
        return 1
    if there is not None:                          # the read-only path, before any credential, gate or setup is read
        mine = attributed(there, account)
        if mine is None:
            why = unread if account is None else "the attempts' record could not be read"
            said = f"whether this command sent it is NOT KNOWN ({why})"
        else:
            said = "one this command sent" if mine else "NOT one this command sent"
        say(f"an owner is active already: epoch {there}, {said}; nothing was sent; its status follows")
        show()
        return 0 if mine else 1
    if account is None:
        say(f"REFUSED, nothing was sent: {unread}")
        return 1
    try:
        zone = zone_of(clients)
        want = expected(account, zone)
        world = activation_world(clients, account, zone)
        ready_setup(clients, want, fetch)
        first = one_pass(clients, world, now())
        ready_setup(clients, want, fetch)          # R2: everything read fresh again, the credential included
        world.fresh()
        second = one_pass(clients, world, now())
        agreed(first, second)
    except Refused as refused:
        say(f"REFUSED, nothing was sent: {refused}")
        return 1
    epoch, at = new_epoch(), now()
    try:
        record_attempt({"epoch": epoch, "account": account, "region": REGION, "table": TABLE, "key": "app", "function": FUNCTION, "at": at,
                        "task": second["task"], "definition": second["definition"], "address": second["address"], "start": second["start"],
                        "cutoff": second["cutoff"], "wake": second["wake"]})
    except OSError as failed:
        say(f"REFUSED, nothing was sent: the attempt could not be recorded durably in {EPOCHS} ({type(failed).__name__})")
        return 1
    said = written(clients["dynamodb"], second, epoch, owner_state(epoch, second, at), at)
    if said == "ok":
        try:
            there = found(clients)
        except store.Problem:
            say(f"ACTIVATED: epoch {epoch}; the write is confirmed, and the status is unavailable: make owner ARGS=--status")
            return 0
        if there == epoch:
            say(f"ACTIVATED: epoch {epoch}; the owner proves task {second['task']} and opens it at its next step (the cutoff of the intents: {second['cutoff']})")
        else:
            say(f"ACTIVATED: epoch {epoch}; the write is confirmed, and the item now reads {'no owner' if there is None else 'the owner ' + there}: make owner ARGS=--status")
        return 0
    there = None
    if said == "conflict":
        try:
            there = found(clients)
        except store.Problem:
            pass
    else:
        there = settled_by(clients, epoch, clock, sleep)
    if there == epoch:
        say(f"ACTIVATED: epoch {epoch}; the write's answer was lost and the epoch is found on the item")
        return 0
    if there is not None:
        mine = attributed(there, account)
        said = {True: "one this command sent earlier", False: "NOT one this command sent", None: "whether this command sent it is NOT KNOWN (the attempts' record could not be read)"}
        say(f"not activated by this write: the item holds the owner {there}, {said[mine]}")
        return 0 if mine else 1
    if said == "conflict":
        say("REFUSED by the item's condition: the name's journal moved, a bootstrap deploy claimed the item, or an owner came and is not "
            "readable now; nothing was applied (make owner ARGS=--status shows the item)")
        return 1
    say(f"NOT KNOWN whether the write of epoch {epoch} applied: it was not found within {POLL_BUDGET:g} s; it is never sent again by this command; "
        "make owner ARGS=--status shows the item, and --activate again only reads while an owner is there")
    return 2


def updater():
    """deploy/aws/owner_update.py from this checkout: make owner ARGS=--update and --update-recover (section 15)."""
    name = "owner_update_of_owner_cli"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "owner_update.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


def this():
    """This module as one object, whether it runs as the script or was loaded by its path."""
    return sys.modules.get(__name__) or types.SimpleNamespace(**globals())


def main(argv, client=None, clients=None, journal=journal_view, update=None):
    if argv[:1] == ["--update"] and (len(argv) == 1 or (len(argv) == 3 and argv[1] == "--target")):
        return (update or updater()).run(argv[2] if len(argv) == 3 else None, this(), clients)
    if argv[:1] == ["--update-recover"] and len(argv) in (1, 2):
        return (update or updater()).recover(this(), clients, attempt=argv[1] if len(argv) == 2 else None)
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
        given = clients or activators()
        return activate(given, show=lambda: status(given, journal))
    say(USAGE)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
