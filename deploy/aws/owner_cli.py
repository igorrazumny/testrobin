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
"""
import importlib.util
import json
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
    try:
        answer = json.loads(got["Payload"].read())
    except (KeyError, ValueError, TypeError):
        answer = None
    if got.get("FunctionError"):
        return 1, f"the function failed ({got['FunctionError']}): the receipt is not known to be handed in; the file stays where it is\n{json.dumps(answer, sort_keys=True)}"
    handed = answer.get("handed") if isinstance(answer, dict) else None
    state = handed.get("state") if isinstance(handed, dict) else None
    shown = json.dumps(answer, sort_keys=True)
    if state in FINAL:
        return 0, f"the owner answered for this receipt: {state}\n{shown}"
    return 1, f"the owner's answer for this receipt is not final ({state!r}); the file stays where it is\n{shown}"


TABLE = "testrobin-lifecycle"
INTENT_KEY = {"pk": {"S": "intent#live"}}
EPOCHS = Path.home() / ".testrobin" / "owner_epochs.jsonl"      # the activation attempts' record (b2.3b writes it)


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


def age(at, now):
    return f"{max(0, int(now - at))} s ago" if isinstance(at, (int, float)) and not isinstance(at, bool) else "unknown"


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
            say(f"ownership:   ACTIVE: epoch {state.get('epoch')}, phase {state.get('phase')}, owner_version {version}, journal version {jversion}")
            op, goal, wake = state.get("open") or {}, state.get("goal") or {}, state.get("wake") or {}
            say(f"bound:       task {state.get('task')}, definition {state.get('definition')}, address {state.get('address')}, start {state.get('start')}")
            say(f"gate:        {state.get('gate')} (the owner's persisted observation, not a current reading)")
            say(f"open:        {op.get('kind')} {op.get('id')} outcome {op.get('outcome')}" if op else "open:        nothing")
            say(f"held:        {'a receipt of the name is held' if state.get('held') else 'nothing'}")
            say(f"route:       {state.get('route')}; goal {goal.get('kind')} since {age(goal.get('since'), now)}" if goal else f"route:       {state.get('route')}; no goal")
            say(f"wake:        pending {wake.get('pending', 0)}, served {wake.get('served', 0)}; back_seen {state.get('back_seen', 0)}, sleep_seen {state.get('sleep_seen', 0)}")
            for entry in (state.get("done") or [])[-3:]:
                say(f"done:        {entry.get('what')} ({age(entry.get('at'), now)})")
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
        say(f"activation attempts recorded: {len(attempts)}" + (f"; the last: {attempts[-1]}" if attempts else ""))
    except OSError as unread:
        say(f"activation attempts: UNREADABLE ({type(unread).__name__})")
        failed = True
    try:
        say("\n".join(journal()))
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
