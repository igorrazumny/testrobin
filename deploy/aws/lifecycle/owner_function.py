"""REQ-594 step 6 part 4 (b), b2.1c: the function that runs the owner, its loop and its Lambda entry.
Its contract is the step 6 adapter design, sections 5 and 6 (v .6).

owner.step decides; owner_store and owner_world give it its env for one step. This module only loops: it begins a step
when the invocation's remaining time covers the longest path a step can take, hands receipts in first, waits where the
contract says a result is waited for, and keeps what a step learned and the table would not take. It decides nothing
about the lifecycle. Its rules:

- ONE long invocation, and no invocation of itself. An invocation steps while the owner says "again"; a result that is
  waited for during a transition, a step that could not read during a transition, and a receipt the table would not
  take are each taken again after 2 s. Every other result ends the invocation, and a later tick goes on.
- No step is begun while a change the world went on without has not returned (owner_world.settle).
- The reserve is computed from named bounds (step_reserve), never guessed.
- A receipt a step hands back is held for the container's life and written whole to the log at once, ONCE, before
  anything else is tried with it: that line is its recovery copy. It is handed in again, first thing, at every further
  step, and let go only when the owner answers "recorded" for it. If the line cannot be written the invocation fails
  with an error that carries the whole receipt and never says that it was kept.
- A receipt an operator hands in with the event (make owner ARGS="--receipt FILE") is validated and comes first.
"""
import json
import time

CONNECT_SECONDS, SOCKET_SECONDS = 2, 3            # the clients' socket bounds; with one attempt, one call of the store is their sum
STORE_SECONDS = CONNECT_SECONDS + SOCKET_SECONDS
LOG_SECONDS = 1
RECEIPT_SECONDS = 3 * STORE_SECONDS + LOG_SECONDS    # a receipt's path: save, read-back, second save, the log line
WAIT_SECONDS = 2.0                                # between two looks at a result that is waited for
SETTLE_SECONDS = 5.0                              # the wait for a change the world went on without, before a step
STEPS_AT_ONCE = 200                               # steps one invocation takes; then it ends and a later tick goes on
TRANSITION = ("closing", "reopening", "parking", "stopping", "starting", "publishing", "proving", "opening")
HAND_IN = 'make owner ARGS="--receipt FILE"'
COUNT_OUTCOMES, NAME_OUTCOMES = ("accepted", "refused", "unsent", "unknown"), ("accepted", "unanswered", "refused")


def step_reserve(world):
    """The longest path ONE step can take, from the named bounds (the contract's section 5): a step is begun only with
    this much of the invocation left. `world` is the owner_world module, whose bounds these are."""
    return (STORE_SECONDS + 6 * world.READ_SECONDS                              # the owner's load, what is wanted, the snapshot's five reads
            + 2 * STORE_SECONDS + 2 * world.READ_SECONDS                        # the mover's load and its claim's write, the listing and the mark
            + max(world.CHANGE_SECONDS, world.READ_SECONDS + world.HTTP_SECONDS)   # one change; or the credential's read and a gate command
            + RECEIPT_SECONDS)


def text(value):
    return isinstance(value, str) and bool(value)


def receipt_of(event):
    """The receipt an event hands in, or None when it carries none. One that is neither a task-count receipt nor a
    receipt of the name is a ValueError: the invocation fails, and nothing was handed in."""
    if not isinstance(event, dict) or "receipt" not in event:
        return None
    r = event["receipt"]
    count = isinstance(r, dict) and set(r) == {"op", "kind", "outcome", "detail"} and r["kind"] == "scale" and text(r["op"]) and r["outcome"] in COUNT_OUTCOMES
    name = isinstance(r, dict) and set(r) == {"claim", "outcome", "detail"} and text(r["claim"]) and r["outcome"] in NAME_OUTCOMES
    if not (count or name):
        raise ValueError("the event's receipt is neither a task-count receipt (op, kind, outcome, detail) nor a receipt of the name (claim, outcome, detail)")
    return r


class Function:
    """What ONE container keeps between its invocations: the world, and the receipts the table would not take."""

    def __init__(self, world, owner, bounds, log=print, sleep=time.sleep):
        self.world, self.owner, self.bounds, self.log, self.sleep = world, owner, bounds, log, sleep
        self.receipts, self.logged, self.owed = [], [], []      # to hand in, in order; those with their recovery copy; those still owed one

    def keep(self, receipt, epoch, request):
        """Hold a receipt, and write its recovery copy to the log before anything else is tried with it."""
        if receipt not in self.receipts:
            self.receipts.append(receipt)
        if receipt not in self.logged and all(receipt != waiting for waiting, _ in self.owed):
            self.owed.append((receipt, epoch))
        self.copy(request)

    def copy(self, request):
        """Write the recovery copy of every receipt that has none yet. A line that cannot be written fails the
        invocation with the whole receipt in its error; the copy stays owed and is the first thing the next one does."""
        while self.owed:
            receipt, epoch = self.owed[0]
            line = json.dumps({"owner_receipt": receipt, "id": receipt.get("op") or receipt.get("claim"), "epoch": epoch, "request": request, "hand_in": HAND_IN}, sort_keys=True)
            try:
                self.log(line)
            except Exception as failed:  # noqa: BLE001 - whatever stopped the line: the receipt itself must reach somebody
                raise RuntimeError(f"A RECEIPT COULD NOT BE WRITTEN TO THE LOG ({type(failed).__name__}) AND IS NOT IN THE STATE ITEM. This is it, whole: "
                                   f"{json.dumps(receipt, sort_keys=True)} Hand it in with {HAND_IN}") from None
            self.logged.append(receipt)
            self.owed.pop(0)

    def invoke(self, event, remaining, request=None):
        """One invocation: step until nothing is to be done at once, and answer what was done."""
        world, handed = self.world, receipt_of(event)
        if handed is not None and handed not in self.receipts:
            self.receipts.insert(0, handed)             # the operator's comes first
        self.copy(request)                              # a recovery copy still owed comes before any hand-in
        world.remaining, world.reserve = remaining, RECEIPT_SECONDS
        world.fresh()
        need, steps, phase, got, ended = step_reserve(self.bounds), 0, None, None, None
        while ended is None:
            if remaining() < need:
                ended = "the invocation's time is used up; a later tick goes on"
            elif world.settle(max(0.0, min(SETTLE_SECONDS, remaining() - need))):
                ended = "a change an earlier step went on without has not returned; no step is begun until it has"
            elif steps >= STEPS_AT_ONCE:
                ended = f"{STEPS_AT_ONCE} steps were taken at once; a later tick goes on"
            if ended is not None:
                break
            receipt, env = (self.receipts[0] if self.receipts else None), world.step()
            got = self.owner.step(env, receipt=receipt)
            steps += 1
            seen = got.get("phase")
            phase = seen if seen in self.owner.PHASES else phase
            if got.get("receipt") is not None:
                self.keep(got["receipt"], (env.item.state or {}).get("epoch"), request)
            elif receipt is not None and got["state"] == "recorded":
                self.receipts.remove(receipt)
                self.logged = [kept for kept in self.logged if kept != receipt]
            if got.get("again"):
                continue
            state = got["state"]
            waited = (state == "receipt-unsaved" or (state in ("pending", "unresolved") and seen in TRANSITION)
                      or (state == "stopped" and (phase if seen is None else seen) in TRANSITION))
            if not waited:
                ended = "the owner has nothing to do at once"
            elif remaining() < need + WAIT_SECONDS:
                ended = "the invocation's time is used up; a later tick goes on"
            else:
                self.sleep(WAIT_SECONDS)
        answer = {"phase": phase, "state": got and got["state"], "text": got and got["text"], "steps": steps, "ended": ended}
        if self.receipts:
            answer["receipts"] = list(self.receipts)    # still held: a synchronous caller gets them whole
        self.log(json.dumps({"owner": answer}, sort_keys=True))
        return answer


_FUNCTION = None


def handler(event, context):
    """The Lambda entry. The clients and the world are made once per container, each client with exactly one attempt."""
    global _FUNCTION
    if _FUNCTION is None:
        import boto3                                  # provided by the Lambda runtime
        from botocore.config import Config
        import origin_mover
        import owner
        import owner_store
        import owner_world
        once = Config(retries={"total_max_attempts": 1}, connect_timeout=CONNECT_SECONDS, read_timeout=SOCKET_SECONDS)
        clients = {name: boto3.client(name, config=once) for name in ("ecs", "ec2", "dynamodb", "ssm", "route53")}
        world = owner_world.World(clients, owner_world.config(), owner, origin_mover, owner_store, remaining=lambda: 0.0, reserve=RECEIPT_SECONDS)
        _FUNCTION = Function(world, owner, owner_world)
    return _FUNCTION.invoke(event, lambda: context.get_remaining_time_in_millis() / 1000.0, getattr(context, "aws_request_id", None))
