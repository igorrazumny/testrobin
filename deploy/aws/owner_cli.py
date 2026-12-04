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


def main(argv, client=None):
    if argv[:1] == ["--receipt"] and len(argv) == 2:
        try:
            receipt = receipt_from(argv[1])
        except ValueError as bad:
            say(f"REFUSED, nothing was sent: {bad}")
            return 1
        code, text = hand_in(receipt, client or invoker())
        say(text)
        return code
    if argv in (["--status"], ["--activate"]):
        say(f"{argv[0]} is not built yet (b2.3a builds --status, b2.3b --activate); nothing was read or sent")
        return 1
    say(USAGE)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
