"""REQ-594 step 6 part 4 (b), b2.1c: the function that runs the owner, its loop and its Lambda entry.
Its contract is the step 6 adapter design, sections 5 and 6 (v .9).

owner.step decides; owner_store and owner_world give it its env for one step. This module only loops: it begins a step
when the invocation's remaining time covers what a step is allowed, hands receipts in first, waits where the contract
says a result is waited for, and keeps what a step learned and the table would not take. It decides nothing about the
lifecycle. Its rules:

- ONE long invocation, and no invocation of itself. An invocation steps while the owner says "again"; a result that is
  waited for during a transition, a step that could not read during a transition, and a receipt the table would not
  take are each taken again after 2 s. Every other result ends the invocation, and a later tick goes on.
- No step is begun while a change the world went on without has not returned (owner_world.settle), and the check that
  admits a step is the last thing before it: what answered late is taken and written first.
- EVERY invocation ends the same way, whether its stepping returned or raised (invoke): one last wait, the drain of
  what has answered, the answer line, and then, where nothing before it can skip it, the decision: the process is
  ended when a changing worker still lives. A normal return cancels nothing, and a worker of a frozen execution
  environment could send its request later. An ERROR of an invocation ends no process: the runtime reports it and may
  take the next invocation, with the receipts still held.
- The reserve is the sum of named allowances (step_reserve), and its last part, R, is the ONE number the world keeps
  back before a change's deadline. They are allowances and no bounds: a call of the state item's store is not bounded
  by this function, and nothing it promises rests on such a call returning in time.
- The terminal answer of a change (accepted, refused) is written to the log by the worker that received it (note),
  BEFORE the owner or the mover has it: no store call stands between an answer and its recovery copy. When that line
  cannot be written the step does not get the answer at all (owner_world.Unlogged), and the receipt is held here.
- What a step hands back, and what the world gives for a change that answered late, are receipts the function HOLDS,
  a list. Each has its line in the log, whole and ONCE, before it is handed in: that line is its recovery copy. They
  are handed in, one per step and first thing, until the owner's answer is final: "recorded" lets go of a receipt;
  "stale" lets go of it only after its own line in the log; every other answer keeps it. If a line cannot be written
  the invocation fails with an error that carries the whole receipt and never says that it was kept.
- A receipt an operator hands in with the event (make owner ARGS="--receipt FILE") is validated, comes first, and is
  never retained: it is the operator's, and what the owner answered for it is in the invocation's answer.
- A receipt the owner held itself and let go as stale (`released`) is nobody's any more, so its record is RETAINED
  before its line is tried (the receipt whole, the owner's text, the epoch and the request id of that moment) and the
  answer names it. A line that fails fails the invocation with that record whole in its error (LineLost); the line
  stays owed, with what it was to say, before any further step, until its write returned. It is never handed in.
"""
import json
import os
import sys
import threading
import time

CONNECT_SECONDS, SOCKET_SECONDS = 2, 3            # the clients' socket times: a connect, and each single wait for bytes
STORE_SECONDS = CONNECT_SECONDS + SOCKET_SECONDS  # S: what ONE call of the store is allowed in the sums; an allowance and no bound (a call can take longer and succeed)
LOG_SECONDS, MARGIN_SECONDS = 1, 2
RECEIPT_SECONDS = 4 * STORE_SECONDS + LOG_SECONDS + MARGIN_SECONDS      # R: kept back behind a change's deadline, an allowance for a receipt's save, read-back and second save, an owner's save of a held one, a line, a margin
LAST_SECONDS = 1.0                                # the one last wait for a changing worker at an invocation's end; inside the margin
WAIT_SECONDS = 2.0                                # between two looks at a result that is waited for
SETTLE_SECONDS = 5.0                              # the wait for a change the world went on without, before a step
STEPS_AT_ONCE = 200                               # steps one invocation takes; then it ends and a later tick goes on
TRANSITION = ("closing", "reopening", "parking", "stopping", "starting", "publishing", "proving", "opening")
HAND_IN = 'make owner ARGS="--receipt FILE"'
COUNT_OUTCOMES, NAME_OUTCOMES = ("accepted", "refused", "unsent", "unknown"), ("accepted", "unanswered", "refused")
TIME_UP = "the invocation's time is used up; a later tick goes on"


def step_reserve(world):
    """What ONE step is allowed, from the named numbers (the contract's section 5): a step is begun only with this much
    of the invocation left. `world` is the owner_world module, whose numbers these are. The world's are bounds on its
    own clock; the store's (S) and what is kept back for a receipt (R) are allowances, so a step that was admitted can
    still take longer, and then no further one is begun."""
    return (STORE_SECONDS + 6 * world.READ_SECONDS                              # the owner's load, what is wanted, the snapshot's five reads
            + 2 * STORE_SECONDS + 2 * world.READ_SECONDS                        # the mover's load and its claim's write, the listing and the mark
            + max(world.CHANGE_SECONDS, world.READ_SECONDS + world.HTTP_SECONDS)   # one change; or the credential's read and a gate command
            + RECEIPT_SECONDS)


def text(value):
    return isinstance(value, str) and bool(value)


def out(line):
    """One line to the function's log: the line and its end in ONE write, flushed. A write that returned is all this
    function observes of it; that the log service stored it is not confirmed here."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def copy_line(receipt, epoch, request):
    """A receipt's recovery copy: the receipt whole, its id, the owner's epoch, the request id, how to hand it in."""
    return json.dumps({"owner_receipt": receipt, "id": receipt.get("op") or receipt.get("claim") or receipt.get("stop"), "epoch": epoch, "request": request, "hand_in": HAND_IN}, sort_keys=True)


def stale_line(receipt, text, epoch, request):
    """The one line of a receipt that is let go as stale: the receipt whole, the owner's text, the epoch, the request id."""
    return json.dumps({"owner_receipt_stale": receipt, "text": text, "epoch": epoch, "request": request}, sort_keys=True)


class LineLost(OSError):
    """A line of this function's own could not be written to the log, and what it was to say is in this error, whole."""


def receipt_of(event, seen):
    """The receipt an event hands in, or None when it carries none. `seen` is the owner's own check of an observation
    of tasks seen while a stop completed. One that is none of the three kinds is a ValueError: the invocation fails,
    and nothing was handed in."""
    if not isinstance(event, dict) or "receipt" not in event:
        return None
    r = event["receipt"]
    count = isinstance(r, dict) and set(r) == {"op", "kind", "outcome", "detail"} and r["kind"] == "scale" and text(r["op"]) and r["outcome"] in COUNT_OUTCOMES
    name = isinstance(r, dict) and set(r) == {"claim", "outcome", "detail"} and text(r["claim"]) and r["outcome"] in NAME_OUTCOMES
    if not (count or name or seen(r)):
        raise ValueError("the event's receipt is neither a task-count receipt (op, kind, outcome, detail), nor a receipt of the name (claim, outcome, detail), "
                         "nor an observation of tasks seen while a stop completed (stop, kind, tasks)")
    return r


class Function:
    """What ONE runtime keeps between its invocations: the world, and the receipts the table would not take."""

    def __init__(self, world, owner, bounds, log=out, sleep=time.sleep, exit=os._exit):
        self.world, self.owner, self.bounds, self.log, self.sleep, self.exit = world, owner, bounds, log, sleep, exit
        self.receipts, self.logged, self.owed = [], [], []      # to hand in, in order; those whose recovery copy is written; (receipt, epoch, request) still owed one
        self.disposed = []                              # (receipt, text, epoch, request): let go by the owner itself, each owed its one line; the handler's thread alone has this list
        self.epoch, self.request = None, None           # the owner's epoch as the last step read it, and this invocation's request id, for the lines
        self.writer, self.book = threading.Lock(), threading.Lock()      # one whole line at a time; the three lists. A thread takes writer, then book, never the reverse
        world.note = self.note                          # a change's worker writes the copy of its terminal answer through this

    def note(self, receipt, epoch, request):
        """A change's worker has its terminal answer: its recovery copy, written by THAT thread before the answer is
        anybody's (the contract's section 6). The receipt is retained first, with its line owed, so that a line that
        fails here is still the handler's to write and to report; and when it fails the receipt is held, to be handed
        in. True when the copy is written. It never raises, and it is not called under any lock of its caller."""
        with self.writer:                               # a worker may wait for the writer: the handler never joins a worker while it has it
            with self.book:                             # nobody has this receipt before its worker: retained here, its line owed
                self.owed.append((receipt, epoch, request))
            try:
                self.log(copy_line(receipt, epoch, request))
            except Exception:  # noqa: BLE001 - whatever stopped the line: the copy is not there, and that is the answer
                with self.book:
                    self.receipts.append(receipt)       # held from here on: handed in, and its line written, by the handler
                return False
            with self.book:                             # counted as written only after the write returned
                self.owed[:] = [entry for entry in self.owed if entry[0] != receipt]
                self.logged.append(receipt)
            return True

    def hold(self, receipt):
        """Hold a receipt and owe it its recovery copy; nothing is written here, and copy() writes no line twice."""
        with self.book:
            if receipt not in self.receipts:
                self.receipts.append(receipt)
            if all(receipt != waiting for waiting, _, _ in self.owed):
                self.owed.append((receipt, self.epoch, self.request))

    def take_late(self):
        """Take from the world the receipts of changes that answered after it went on without them. The WHOLE batch is
        held before the first recovery line is written, so that a line that fails loses none of them."""
        for receipt in self.world.late():
            self.hold(receipt)
        self.copy()

    def keep(self, receipt):
        """Hold a receipt a step handed back, and write its recovery copy before anything else is tried with it."""
        self.hold(receipt)
        self.copy()

    def unwritten(self, receipt, why):
        return RuntimeError(f"A RECEIPT COULD NOT BE WRITTEN TO THE LOG ({why}) AND IS NOT CONFIRMED RECORDED. This is it, whole: "
                            f"{json.dumps(receipt, sort_keys=True)} Hand it in with {HAND_IN}")

    def dispose(self, receipt, text, told):
        """A receipt the owner let go by itself (`released`): the owner has cleared it, so nothing else holds it. Its
        record is retained and named in the invocation's answer BEFORE its line is tried, with the owner's text, the
        epoch and the request id of this moment; copy() writes the line, before any further step and at the
        invocation's end, and lets go of the record only then. It never enters the receipts that are handed in (the
        contract's section 6, point 6)."""
        self.disposed.append((receipt, text, self.epoch, self.request))
        told["stale"].append(receipt)

    def unrecorded(self, record, why):
        return LineLost(f"THE RECORD OF A RECEIPT THE OWNER LET GO AS STALE COULD NOT BE WRITTEN TO THE LOG ({why}). The receipt is not held and is not to be "
                        f"handed in. This is its record, whole: {stale_line(*record)}")

    def copy(self):
        """Write the recovery copy of every receipt that is owed one, then the line of every disposition that is owed
        its own. A line that cannot be written fails the invocation with the whole receipt, or the whole record, in
        its error; it stays owed and is the first thing the next copy does. The log's writer is waited for at most
        LOG_SECONDS: a worker that is writing has it."""
        while True:
            with self.book:
                if not self.owed:
                    break
                receipt, epoch, request = self.owed[0]
            if not self.writer.acquire(timeout=LOG_SECONDS):
                raise self.unwritten(receipt, "the log's writer is occupied")
            try:
                with self.book:
                    written = receipt in self.logged    # a worker wrote it while this thread waited for the writer
                if not written:
                    try:
                        self.log(copy_line(receipt, epoch, request))
                    except Exception as failed:  # noqa: BLE001 - whatever stopped the line: the receipt itself must reach somebody
                        raise self.unwritten(receipt, type(failed).__name__) from None
                with self.book:
                    if not written:
                        self.logged.append(receipt)
                    self.owed[:] = [entry for entry in self.owed if entry[0] != receipt]
            finally:
                self.writer.release()
        while self.disposed:
            record = self.disposed[0]                   # with what it was to say when the owner let go of it, whichever invocation writes it
            if not self.writer.acquire(timeout=LOG_SECONDS):
                raise self.unrecorded(record, "the log's writer is occupied")
            try:
                try:
                    self.log(stale_line(*record))
                except Exception as failed:  # noqa: BLE001 - whatever stopped the line: the record itself must reach somebody
                    raise self.unrecorded(record, type(failed).__name__) from None
                self.disposed.pop(0)                    # that record and no other: two holders of one receipt are two records
            finally:
                self.writer.release()

    def say(self, line):
        """One line of the handler's own, whole. The log's writer is waited for at most LOG_SECONDS."""
        if not self.writer.acquire(timeout=LOG_SECONDS):
            raise RuntimeError("a line could not be written to the log: its writer is occupied")
        try:
            self.log(line)
        finally:
            self.writer.release()

    def invoke(self, event, remaining, request=None):
        """One invocation: step until nothing is to be done at once, and answer what was done. Whatever the stepping
        did, a return and an exception alike, the invocation ends through close() and then through the decision below,
        which no failure before it can skip: the process is ended when a changing worker lives."""
        told = {"phase": None, "got": None, "steps": 0, "ended": None, "said": None, "stale": [], "carried": list(self.disposed)}
        self.request = self.world.request = request
        living, answer = None, None
        try:
            try:
                self.stepping(event, remaining, told)
            except BaseException as failed:
                told["ended"] = f"the invocation failed ({type(failed).__name__})"
                raise
            finally:
                living, answer = self.close(remaining, told)
        finally:                                        # the drain's verdict when it was reached; else a look that takes nothing, writes nothing and waits for nothing
            if living or (living is None and self.world.alive()):
                self.end()
        return answer

    def stepping(self, event, remaining, told):
        """The steps of one invocation. What it has to tell is written into `told` as it goes, so that the invocation's
        end can answer it also when this raises."""
        world, handed = self.world, receipt_of(event, self.owner.seen_receipt)      # the operator's comes first, and is never retained
        world.remaining, world.reserve = remaining, RECEIPT_SECONDS
        world.fresh()
        need, request = step_reserve(self.bounds), self.request
        while told["ended"] is None:
            if world.settle(max(0.0, min(SETTLE_SECONDS, remaining() - need))):
                told["ended"] = "a change an earlier step went on without has not returned; no step is begun until it has"
            elif told["steps"] >= STEPS_AT_ONCE:
                told["ended"] = f"{STEPS_AT_ONCE} steps were taken at once; a later tick goes on"
            if told["ended"] is not None:
                break
            self.take_late()                            # what answered late is a receipt like any other: held and logged before the step
            if remaining() < need:                      # the admission, and the LAST thing before a step: the wait and the lines above took time
                told["ended"] = TIME_UP
                break
            mine = handed is not None
            receipt, env = (handed if mine else self.receipts[0] if self.receipts else None), world.step()
            got = told["got"] = self.owner.step(env, receipt=receipt)
            told["steps"] += 1
            seen = got.get("phase")
            phase = told["phase"] = seen if seen in self.owner.PHASES else told["phase"]
            self.epoch = (env.item.state or {}).get("epoch") or self.epoch
            final = receipt is not None and got["state"] in ("recorded", "stale")
            if got.get("released") is not None:         # a receipt the owner held itself and let go as stale: its record is kept and named
                self.dispose(got["released"], got["text"], told)        # before its line is tried; never handed in again (section 6, point 6)
            if mine:                                    # the operator's: answered, never held by this runtime
                told["said"] = {"state": got["state"], "text": got["text"]}
                handed = None if final else handed
            elif got.get("receipt") is not None:
                self.keep(got["receipt"])
            elif final:
                if got["state"] == "stale":             # nothing can apply it: its own line first, then it is let go
                    self.say(stale_line(receipt, got["text"], self.epoch, request))
                    told["stale"].append(receipt)
                with self.book:
                    self.receipts.remove(receipt)
            if got.get("again"):
                continue
            state = got["state"]
            waited = (state == "receipt-unsaved" or (state in ("pending", "unresolved") and seen in TRANSITION)
                      or (state == "stopped" and (phase if seen is None else seen) in TRANSITION))
            if not waited:
                told["ended"] = "the owner has nothing to do at once"
            elif remaining() < need + WAIT_SECONDS:
                told["ended"] = TIME_UP
            else:
                self.sleep(WAIT_SECONDS)

    def drain(self):
        """Take, hold and log what has answered, until nothing is behind or a changing worker is alive; whether one is.
        A worker that finished after the last look is taken by the next turn, so that this never says "none alive"
        while a result that came is not taken."""
        while True:
            self.take_late()
            if self.world.alive():
                return True
            if not self.world.behind:
                return False

    def close(self, remaining, told):
        """The end every invocation goes through (the contract's section 5): one last wait for the changes the world
        went on without, the drain, and the answer line, built AFTER the drain so that it names every receipt still
        held. A drain that fails (a recovery line could not be written) does not skip the answer line, which names
        that receipt whole; its failure is raised after it. (whether a changing worker lives, the answer)."""
        self.world.settle(max(0.0, min(LAST_SECONDS, remaining() - LOG_SECONDS)))
        living, failed, got = None, None, told["got"]
        try:
            living = self.drain()
        except BaseException as error:  # noqa: BLE001 - raised below, after the answer line was tried
            failed = error
        ended = told["ended"] if failed is None else f"the invocation failed ({type(failed).__name__})"      # the failure this invocation ends with
        answer = {"phase": told["phase"], "state": got and got["state"], "text": got and got["text"], "steps": told["steps"], "ended": ended}
        with self.book:
            held = list(self.receipts)
        if held:
            answer["receipts"] = held                   # still held: a synchronous caller gets them whole
        if told["said"] is not None:
            answer["handed"] = told["said"]             # what the owner answered last for the event's receipt
        waiting = [record[0] for record in told["carried"] if any(record is still for still in self.disposed)]
        if told["stale"] or waiting:
            answer["stale"] = told["stale"] + waiting       # let go in this invocation; and let go in an earlier one, their line still owed
        try:
            self.say(json.dumps({"owner": answer}, sort_keys=True))
        except BaseException:  # noqa: BLE001 - the first failure is the one that is raised
            if failed is None:
                raise
        if failed is not None:
            raise failed
        if not living:                                  # a copy's record is kept only while its receipt is held: nothing grows from one invocation to the next
            with self.book:
                self.logged[:] = [kept for kept in self.logged if kept in self.receipts]
        return living, answer

    def end(self):
        """The process's end: a changing worker lives, and a later invocation must not find it alive. One line says so,
        only if the log's writer is free at once, and nothing of that line can prevent the exit. Nothing of this
        runtime runs after it."""
        try:
            if self.writer.acquire(blocking=False):
                try:
                    self.log(json.dumps({"owner": "the process is ended: a change this function sent has not returned, and a later invocation must not find its worker alive; "
                                                  "the change stays not answered in the journals"}, sort_keys=True))
                finally:
                    self.writer.release()
        finally:
            self.exit(1)


_FUNCTION = None


def handler(event, context):
    """The Lambda entry. The clients and the world are made once per runtime, each client with exactly one attempt."""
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
