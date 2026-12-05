"""REQ-594 step 6: the target checks of make owner ARGS=--update (the adapter's contract, section 15, "The target
checks", v .23). deploy/aws/owner_update.py runs this file once per check, each in a process of its own:

    python -I -B owner_update_check.py <target folder> <handler|step|read|rest> <input.json> <verdict.json>

The target's five modules are imported from <target folder>, put first on the path, and no module of this checkout is
imported: the target's own code is what is judged. Nothing is sent. Every dependency other than the item's load is a
TRAP, recorded when it is called even if the code catches what it raises, and the network itself is closed. The
verdict, {"ok", "why", "traps"}, is written to <verdict.json>; a process that writes none has failed. These checks are
compatibility guards; the target's own review stays the proof of its behaviour.

- handler (i): the target's handler AS CONFIGURED (the function's Handler, module and attribute, resolved in the target;
  v .24), once, in a stand-in world. boto3 and botocore are stand-ins whose every call is a trap but dynamodb.get_item
  of `app` from the configured table, which answers the frozen item exactly as it will be written; the
  app's HTTPS opener is a trap; the event hands in a receipt, and what is wanted is never asked without a trap. It must
  call nothing but that load and answer `stopped`, the receipt answered `stopped` too (not handled, not held).
- step (ii): the target's owner.step on the frozen state, its load allowed and every other dependency a trap, with a
  receipt handed in: no other read or effect, the answer `stopped`, and the receipt given back.
- read (iii): the target's store reads the item as it will be after the release (both versions + 2) as the state and
  the journal read before the freeze.
- rest (iv): the target's owner.step on that restored state, in a stand-in world that agrees with it: what is wanted
  by the target's own reading of intent#live as read, the service as the state binds it (its one task, or none while
  asleep), the public readiness of the bound task. A state at protocol rest calls for nothing, and the owner's answer
  for nothing is `idle` in its own phase: any effect (a save, a gate command, a change of the task count, the name's
  mover) and any other answer, a `stopped` caused by Unreadable among them, fails the check.
"""
import contextlib
import copy
import io
import json
import os
import socket
import sys
import time
import types
from pathlib import Path

TRAPS = []
SLEPT = [0.0]
APP = {"pk": {"S": "app"}}


class Trapped(Exception):
    """A forbidden dependency was called; it is in TRAPS before this is raised."""


def trap(name):
    def sprung(*args, **kwargs):
        TRAPS.append(name)
        raise Trapped(name)
    return sprung


class Traps:
    """Every attribute a trap, but those given."""

    def __init__(self, what, **allowed):
        self.__dict__.update(allowed, _what=what)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return trap(f"{self._what}.{name}")


def close_network():
    """No connection is made and no name is resolved from this process."""
    socket.create_connection = trap("the network: create_connection")
    socket.getaddrinfo = trap("the network: getaddrinfo")
    socket.socket.connect = lambda self, *args: trap("the network: connect")()
    socket.socket.connect_ex = lambda self, *args: trap("the network: connect_ex")()


def no_wait(seconds):
    """time.sleep for the target's code: no time passes, but its invocation's remaining time is used up by it."""
    SLEPT[0] += max(0.0, float(seconds))


class Context:
    """The Lambda context of one invocation: 300 s, less what the target slept."""
    aws_request_id = "owner-update-check"

    def get_remaining_time_in_millis(self):
        return int(max(0.0, 300.0 - SLEPT[0]) * 1000)


class Client:
    """boto3's client, every method a trap but the load of `app` from the configured table, which answers the given
    item (v .24: a load of any other table or key is a trap)."""

    def __init__(self, name, item, table):
        self._name, self._item, self._table = name, item, table

    def __getattr__(self, method):
        if method.startswith("__"):
            raise AttributeError(method)
        if (self._name, method) == ("dynamodb", "get_item"):
            return self._load
        return trap(f"{self._name}.{method}")

    def _load(self, **asked):
        if asked.get("Key") != APP or asked.get("TableName") != self._table:
            return trap(f"dynamodb.get_item of {asked.get('TableName')!r} {json.dumps(asked.get('Key'), sort_keys=True)}")()
        return {"Item": copy.deepcopy(self._item)}


def stand_in_sdk(item, table):
    """boto3 and botocore as stand-ins, put where `import` finds them before the target is imported."""
    boto3, botocore = types.ModuleType("boto3"), types.ModuleType("botocore")
    config, exceptions = types.ModuleType("botocore.config"), types.ModuleType("botocore.exceptions")
    boto3.client = lambda name, **kwargs: Client(name, item, table)
    config.Config = type("Config", (), {"__init__": lambda self, **kwargs: None})
    exceptions.ClientError = type("ClientError", (Exception,), {})
    botocore.config, botocore.exceptions = config, exceptions
    sys.modules.update({"boto3": boto3, "botocore": botocore, "botocore.config": config, "botocore.exceptions": exceptions})


def check_handler(data):
    """(i): the target's handler AS CONFIGURED (its module and attribute from the function's Handler) on the frozen item."""
    os.environ.update({key: value for key, value in data["environment"].items() if isinstance(value, str)})
    stand_in_sdk(data["frozen_item"], data["table"])
    import importlib
    import owner_world
    owner_world.opener = lambda context=None: Traps("the app's opener")
    module, _, name = str(data.get("handler") or "").rpartition(".")
    if not module or not name:
        return False, f"the configured handler {data.get('handler')!r} names no module and attribute"
    try:
        entry = getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as missing:
        return False, f"the configured handler {data['handler']!r} is not in the target ({type(missing).__name__})"
    with contextlib.redirect_stdout(io.StringIO()):
        answer = entry({"receipt": data["receipt"]}, Context())
    handed = answer.get("handed") if isinstance(answer, dict) else None
    if not isinstance(answer, dict) or answer.get("state") != "stopped":
        return False, f"the handler answered {answer.get('state') if isinstance(answer, dict) else answer!r}, not stopped"
    if not isinstance(handed, dict) or handed.get("state") != "stopped" or answer.get("receipts"):
        return False, "the receipt handed in was not answered stopped, or it was held"
    return True, "the handler loaded the frozen item, called nothing else and answered stopped"


def check_step(data):
    """(ii): the target's owner.step on the frozen state."""
    import owner
    item = data["frozen_item"]
    version, state = int(item["owner_version"]["N"]), json.loads(item["owner"]["S"])
    got = owner.step(Traps("env", load=lambda: (version, copy.deepcopy(state))), receipt=data["receipt"])
    if not isinstance(got, dict) or got.get("state") != "stopped":
        return False, f"the step answered {got.get('state') if isinstance(got, dict) else got!r}, not stopped"
    if got.get("receipt") != data["receipt"]:
        return False, "the step did not give the receipt back"
    return True, "the step loaded the frozen state, did nothing else, answered stopped and gave the receipt back"


def check_read(data):
    """(iii): the target's store reads the restored item as the state and journal read before the freeze."""
    import origin_mover
    import owner
    import owner_store
    restored = data["restored_item"]

    def load(**asked):
        if asked.get("Key") != APP or asked.get("TableName") != data["table"]:
            return trap(f"dynamodb.get_item of {asked.get('TableName')!r} {json.dumps(asked.get('Key'), sort_keys=True)}")()
        return {"Item": copy.deepcopy(restored)}
    (version, state), (jversion, journal) = owner_store.Step(Traps("dynamodb", get_item=load), data["table"], None, owner, origin_mover).read()
    want = (data["versions"][0] + 2, data["state"], data["versions"][1] + 2, data["journal"])
    if (version, state, jversion, journal) != want:
        return False, "the target's store does not read the restored item as the state and journal read before the freeze"
    return True, "the target's store reads the restored item as it was read, both versions + 2"


def agreeing(state):
    """The service's one snapshot that agrees with the state: its bound task, or no task while asleep."""
    if state.get("phase") == "asleep":
        return {"task": None, "definition": None, "address": None, "listed": [], "running": 0, "pending": 0, "desired": 0,
                "selected": "the service's definition", "closed_at_start": True, "restartable": False, "unadoptable": None, "stopped": []}
    return {"task": state["task"], "definition": state["definition"], "address": state["address"], "listed": [state["task"]], "running": 1,
            "pending": 0, "desired": 1, "selected": state["definition"], "closed_at_start": True, "restartable": False, "unadoptable": None, "stopped": []}


def check_rest(data):
    """(iv): the target's step on the restored state, in a world that agrees with it."""
    import owner
    import owner_world
    state, version = data["state"], data["versions"][0] + 2
    intent = {key: owner_world.plain(value) for key, value in data["intent_item"].items() if key != "pk"}
    asleep = state.get("phase") == "asleep"
    env = Traps("env", load=lambda: (version, copy.deepcopy(state)), wanted=lambda: owner_world.wanted_of(dict(intent), time.time(), owner.Unreadable),
                service=lambda: copy.deepcopy(agreeing(state)), now=time.time, new_id=lambda: "0" * 32,
                ready=lambda: ("unanswered", "asleep: no task answers") if asleep else ("answered", 200, {"ready": True, "task": state["task"], "start": state["start"]}))
    got = owner.step(env)
    if not isinstance(got, dict) or (got.get("state"), got.get("phase")) != ("idle", state.get("phase")):
        said = (got.get("state"), got.get("phase"), got.get("text")) if isinstance(got, dict) else got
        return False, f"at protocol rest in a world that agrees with it, the step answered {said!r}, not idle in phase {state.get('phase')!r}"
    return True, f"the restored state reads whole and calls for nothing: idle in phase {state.get('phase')!r}"


CHECKS = {"handler": check_handler, "step": check_step, "read": check_read, "rest": check_rest}


def main(argv):
    folder, check, given, verdict = argv
    close_network()
    time.sleep = no_wait                               # before the target is imported: its defaults bind this
    sys.path.insert(0, folder)
    try:
        ok, why = CHECKS[check](json.loads(Path(given).read_text()))
    except BaseException as failed:  # noqa: BLE001 - whatever the target raised fails the check, said by its type
        ok, why = False, f"the target raised {type(failed).__name__}: {str(failed)[:300]}"
    Path(verdict).write_text(json.dumps({"ok": bool(ok) and not TRAPS, "why": why, "traps": TRAPS}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
