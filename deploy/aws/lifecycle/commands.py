"""REQ-594 phase 2, step 3: the operator commands, in dry run.

Plan: the operator plan, revision 4, sections 1 to 4, 9 to 11 and 16. deploy/aws/lifecycle.sh runs it for make lifecycle-status, wake,
hold and sleep, with the operator's own AWS credentials. In step 3 every command writes the operators' dry-run item
`intent#dry-run`, never `intent#live` and never the lifecycle item `app`; the reconciler's dry run reads it and records
what it would do (deploy/aws/lifecycle/reconciler.py).

- One operator write is one transaction bound to the version it read (section 3): the operators' item, updated only
  while its sequence is still the one read, and a receipt `receipt#<id>`, put only if absent, that names the mode, the
  intent and the sequence it was given, and ends a day later (the table's time to live, on `expires`).
- When the transaction is cancelled, or its answer is lost, the receipt decides, read consistently: this command's
  receipt means the intent was recorded and is never sent again; another's stops the command; none means another write
  came first, and the command starts again from the new version, at most five rounds and within RETRY_SECONDS of its
  first attempt, far below the receipt's day, so a command that was suspended never sends its intent again once its
  receipt could be gone. A receipt read that fails is unknown, never absence. Only failed conditions and transaction
  conflicts are contention; a validation or authorization failure stops.
- The command's id, its time, a hold's asked end and the mode never change across its retries.
- make sleep first asks the reconciler for a fresh record, as the deploy guard does (deploy/aws/deploy_guard.py), and
  writes the sleep only on a positive answer: one attributable task, quiescence answered 200 and no work; or asleep.
  With work, or unknown, it lists what it saw and writes nothing. ARGS=--force needs a terminal and a typed
  confirmation, and asks again when another operator's intent came in between.
- After writing, each command invokes the reconciler once and says what its record holds of the intent; when that run
  does not act, the intent waits for the next scheduled run, within a minute.

Usage: commands.py status | wake | hold HOURS | sleep [--force]. Standard library only; it calls the aws command, for
which the tests put a stand-in on PATH.
"""
import importlib.util
import json
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load("deploy_guard", HERE.parent / "deploy_guard.py")    # the look at the reconciler's record
rec = guard.reconciler()                                           # DynamoDB's typed values; the judgement of no work

PROJECT, REGION = "testrobin", "us-east-2"
TABLE = FUNCTION = f"{PROJECT}-lifecycle"
ITEM = "intent#dry-run"         # step 3 writes only the dry-run item; only step 6's live mode writes intent#live
MODE = "dry-run"
RECEIPT_SECONDS = 24 * 60 * 60  # a receipt's life (operator plan, section 3), through the table's time to live
RETRY_ROUNDS = 5
RETRY_SECONDS = 300             # the retries end within this, by the clock and not only by count, far below a day
HOURS = range(1, 73)            # make hold HOURS=n, n from 1 to 72 (section 4)
CONFIRM = "end runs"            # what --force asks the operator to type
CONTENTION = {"None", "ConditionalCheckFailed", "TransactionConflict"}
REFUSED = re.compile(r"\((AccessDenied\w*|UnrecognizedClient\w*|ValidationException|ResourceNotFoundException|"
                     r"InvalidSignature\w*|ExpiredToken\w*|IncompleteSignature\w*|MissingAuthenticationToken\w*)\)")


class Stop(Exception):
    """The command stops and says why."""


def get(pk, sending):
    """The item as plain Python, or None when DynamoDB answers that it does not exist. A read that fails or answers
    another shape stops the command: before sending, nothing was sent; after, the outcome is unknown."""
    rc, out, err = guard.aws("dynamodb", "get-item", "--table-name", TABLE, "--region", REGION,
                             "--key", json.dumps({"pk": {"S": pk}}), "--consistent-read", "--output", "json")
    after = "the write's outcome is unknown: read make lifecycle-status before running it again"
    if rc != 0:
        raise Stop(f"could not read {pk} ({guard.first_line(err)}); " + ("nothing was sent" if not sending else after))
    if not out.strip():   # the AWS CLI prints nothing when the item does not exist
        return None
    try:
        item = json.loads(out).get("Item")
        return None if not item else {k: rec.plain(v) for k, v in item.items()}
    except (ValueError, TypeError, AttributeError, KeyError):
        raise Stop(f"{pk} answered in another shape; " + ("nothing was sent" if not sending else after)) from None


def version():
    """(seq, hold_until, op) of the operators' dry-run item as read now; (0, None, None) when it does not exist."""
    item = get(ITEM, sending=False)
    if item is None:
        return 0, None, None
    seq, hold, op = item.get("seq"), item.get("hold_until"), item.get("op")
    if not (rec._whole(seq) and seq >= 1) or (hold is not None and not guard.finite(hold)):
        raise Stop(f"{ITEM} holds a sequence or a hold of another shape; nothing was sent")
    return seq, hold, op if isinstance(op, dict) else None


def intent(kind, by, now, force=False, hours=None):
    """The intent, fixed for every retry of this command: its id, its time, a hold's asked end, whether a sleep may
    end work (sections 3 and 4)."""
    now = round(now, 3)   # as typed() stores it, so a hold's until and hold_until are one value
    op = {"kind": kind, "at": now, "by": by, "id": uuid.uuid4().hex}
    if kind == "sleep":
        op["force"] = bool(force)
    if kind == "hold":
        op["until"] = round(now + hours * 3600, 3)
    return op


def transaction(op, seq, hold):
    """The two writes of section 3 for the version (seq, hold) read: the operators' item, only while its sequence is
    still seq, and the receipt, only if absent. Every attribute goes through an expression attribute name."""
    new = seq + 1
    names, values = {"#seq": "seq", "#op": "op"}, {":new": rec.typed(new), ":op": rec.typed(dict(op, seq=new))}
    update = "SET #seq = :new, #op = :op"
    if op["kind"] == "hold":            # a hold never shortens another: the later end against the version read
        names["#hold"], values[":hold"] = "hold_until", rec.typed(op["until"] if hold is None else max(hold, op["until"]))
        update += ", #hold = :hold"
    elif op["kind"] == "sleep":         # a sleep ends the hold
        names["#hold"] = "hold_until"
        update += " REMOVE #hold"
    if seq == 0:
        names["#pk"], condition = "pk", "attribute_not_exists(#pk)"
    else:
        values[":seq"], condition = rec.typed(seq), "#seq = :seq"
    receipt = {"pk": f"receipt#{op['id']}", "mode": MODE, "item": ITEM, "seq": new, **op,
               "expires": int(op["at"]) + RECEIPT_SECONDS}
    return [{"Update": {"TableName": TABLE, "Key": {"pk": {"S": ITEM}}, "UpdateExpression": update,
                        "ConditionExpression": condition, "ExpressionAttributeNames": names,
                        "ExpressionAttributeValues": values}},
            {"Put": {"TableName": TABLE, "Item": {k: rec.typed(v) for k, v in receipt.items()},
                     "ConditionExpression": "attribute_not_exists(#pk)", "ExpressionAttributeNames": {"#pk": "pk"}}}]


def send(items, folder):
    """("committed" | "cancelled" | "refused" | "unknown", detail) of one TransactWriteItems."""
    path = Path(folder) / "transaction.json"
    path.write_text(json.dumps(items))
    rc, _, err = guard.aws("dynamodb", "transact-write-items", "--region", REGION, "--transact-items", f"file://{path}")
    if rc == 0:
        return "committed", None
    cancelled = re.search(r"\(TransactionCanceledException\).*?\[([^\]]*)\]", err, re.S)
    if cancelled:
        return "cancelled", [r.strip() for r in cancelled.group(1).split(",")]
    if REFUSED.search(err):
        return "refused", guard.first_line(err)
    return "unknown", guard.first_line(err)     # a lost answer, a timeout, a reset: it may have been applied


def receipt(op):
    """The sequence this command's intent was given when its receipt exists, None when DynamoDB says it does not. A
    receipt of another intent under the same id stops the command (an id collision is never a success)."""
    found = get(f"receipt#{op['id']}", sending=True)
    if found is None:
        return None
    mine = all(found.get(k) == v for k, v in op.items()) and found.get("mode") == MODE and found.get("item") == ITEM
    if not mine or not rec._whole(found.get("seq")):
        raise Stop(f"receipt#{op['id']} holds another intent; this one's outcome is unknown and it is not sent again")
    return found["seq"]


def write(op, confirm_again=None, confirmed=None, clock=time.time, steady=time.monotonic):
    """The intent written once (section 3); returns the sequence it was given. confirm_again(seq, current op) is asked
    before a forced sleep goes on over a version other than confirmed, the sequence read before the operator was asked
    (The typing window is far longer than a transaction's)."""
    started, steady_start = clock(), steady()
    lost = 0
    look = (f"before running it again, read its receipt: aws dynamodb get-item --table-name {TABLE} --region {REGION} "
            f"--key '{{\"pk\": {{\"S\": \"receipt#{op['id']}\"}}}}' (an empty answer is no receipt yet)")
    with tempfile.TemporaryDirectory() as folder:
        for _ in range(RETRY_ROUNDS):
            elapsed = max(clock() - started, steady() - steady_start)
            if elapsed > RETRY_SECONDS or clock() < started:
                raise Stop(f"the write's outcome is unresolved after {elapsed:.0f} s: it is not sent again; {look}")
            try:
                seq, hold, current = version()
                if confirm_again:
                    if confirmed is None:
                        confirmed = seq
                    elif seq != confirmed:
                        confirm_again(seq, current)   # raises Stop unless the operator confirms again
                        confirmed = seq
            except Stop as exc:   # after a lost answer, no exit may say nothing was sent
                if not lost:
                    raise
                raise Stop(f"{str(exc).split(';')[0]}; an earlier attempt's outcome is unresolved: {look}") from None
            elapsed = max(clock() - started, steady() - steady_start)   # again after the read and any prompt
            if elapsed > RETRY_SECONDS or clock() < started:
                raise Stop(f"{elapsed:.0f} s passed before the write could be sent, so it is not sent"
                           + (f"; an earlier attempt's outcome is unresolved: {look}" if lost else "; nothing was written"))
            outcome, detail = send(transaction(op, seq, hold), folder)
            lost += outcome == "unknown"
            if outcome == "committed":
                return seq + 1
            unresolved = f"; an earlier attempt's outcome is unresolved: {look}" if lost else \
                "; nothing was written"   # a refusal does not settle an earlier lost answer
            if outcome == "refused":
                raise Stop(f"the write was refused ({detail}){unresolved}")
            if outcome == "cancelled" and not set(detail) <= CONTENTION:
                raise Stop(f"the write was refused ({', '.join(r for r in detail if r not in CONTENTION)})"
                           + unresolved)
            given = receipt(op)               # cancelled by contention, or the answer lost: the receipt decides
            if given is not None:
                print(f"recorded by an earlier attempt of this command, as intent {given}; not sent again")
                return given
        if lost:   # an answer was lost: the outcome is unresolved, not another operator's write
            raise Stop(f"the write's outcome is unresolved after {RETRY_ROUNDS} attempts ({lost} answers lost): it is "
                       f"not sent again; {look}")
        raise Stop(f"{RETRY_ROUNDS} writes in a row met another operator's write first; nothing was written: run it again")


def caller():
    rc, out, err = guard.aws("sts", "get-caller-identity", "--query", "Arn", "--output", "text")
    if rc != 0 or not out.strip().startswith("arn:"):
        raise Stop(f"no AWS credentials ({guard.first_line(err)}); nothing was sent")
    return out.strip()


def named(op):
    if not isinstance(op, dict):
        return "an intent of another shape"
    extra = (" (forced)" if op.get("force") else "") if op.get("kind") == "sleep" else ""
    until = f" until {rec._when(op['until'])}" if op.get("kind") == "hold" and guard.finite(op.get("until")) else ""
    at = rec._when(op["at"]) if guard.finite(op.get("at")) else "an unreadable time"
    return f"intent {op.get('seq')}: {op.get('kind')}{extra}{until}, at {at}, by {op.get('by')}"


def outcome_of(seq):
    """What the reconciler's latest record holds of intent seq, after this command invoked it once."""
    try:
        before, record, sent, received = guard.fetch(PROJECT, REGION)
        stale = guard.fresh(before, record, sent, received)   # a run that stored nothing new did not act (A6)
        if stale:
            raise guard.Unknown(stale[1])
        acted = "the reconciler's run recorded"
    except guard.Unknown as exc:
        print(f"the reconciler's run did not act now ({exc}); the intent waits for the next scheduled run, within a "
              "minute")
        try:
            item = get("app", sending=False)
        except Stop as exc:   # the intent is written; only its outcome is unread
            return (f"intent {seq} was written; its outcome could not be read ({str(exc).split(';')[0]}): read make "
                    "lifecycle-status")
        record = (item or {}).get("dry_run")
        acted = "the latest record says"
    if not isinstance(record, dict):
        return f"{acted} nothing yet of intent {seq}"
    pending = record.get("pending") if isinstance(record.get("pending"), dict) else None
    if pending and pending.get("seq") == seq:
        return f"{acted}: intent {seq} {pending.get('outcome')} ({pending.get('why')}); it would {record.get('would')}"
    for entry in reversed(record.get("resolved") or []):
        if isinstance(entry, dict) and entry.get("seq") == seq:
            return f"{acted}: intent {seq} {entry.get('outcome')} ({entry.get('why')})"
    marks = record.get("marks") if isinstance(record.get("marks"), dict) else {}
    if rec._whole(marks.get("op_handled")) and marks["op_handled"] > seq:
        return f"{acted}: intent {seq} superseded by a later one"
    return f"{acted} nothing yet of intent {seq}"


def sleep_check():
    """(verdict, why): the reconciler's fresh record judged as the deploy guard judges it, plus asleep (section 4)."""
    try:
        before, after, sent, received = guard.fetch(PROJECT, REGION)
    except guard.Unknown as exc:
        return "unknown", str(exc)
    at = after.get("at") if isinstance(after, dict) else None
    previous = before.get("at") if isinstance(before, dict) else None
    new = guard.finite(at) and not (guard.finite(previous) and at <= previous)   # fresh()'s own order
    if new and not sent - guard.CLOCK_SKEW <= at <= received + guard.CLOCK_SKEW:
        # this machine's clock and Lambda's disagree: the sleep's own time could not be trusted (section 3), so make
        # sleep refuses, --force included
        return "clock", (f"the record's time is {at - received:+.0f} s from this machine's clock, more than "
                         f"{guard.CLOCK_SKEW} s: check this machine's clock")
    verdict, why = guard.judge(before, after, sent, received)
    if verdict == "unknown" and not guard.fresh(before, after, sent, received):
        service, tasks = after["observed"]["service"], after["observed"].get("tasks")
        if service.get("desired") == 0 and service.get("pending") == 0 and tasks == []:
            return "asleep", "no task, nothing pending, desired count 0"
    return verdict, why


def ask(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def status():
    item = get("app", sending=False) or {}
    intents = get(ITEM, sending=False) or {}
    record = item.get("dry_run") if isinstance(item.get("dry_run"), dict) else None
    print("lifecycle: dry run (step 3); no live state is kept yet")
    hold = intents.get("hold_until")
    print(f"operators' dry-run item: sequence {intents.get('seq', 0)}; last {named(intents['op']) if 'op' in intents else 'none'}")
    print("hold: " + (f"in force until {rec._when(hold)}" if guard.finite(hold) and hold > time.time() else
                      f"ended {rec._when(hold)}" if guard.finite(hold) else "none"))
    if record is None:
        print("record: none yet")
        return 0
    print(f"record of {rec._when(record.get('at')) if guard.finite(record.get('at')) else 'an unreadable time'}: "
          f"would {record.get('would')}: {record.get('why')}")
    print(f"pending: {json.dumps(record.get('pending'))}; mark: {json.dumps(record.get('marks'))}")
    for entry in (record.get("resolved") or [])[-5:]:
        print(f"  resolved: {json.dumps(entry)}")
    observed = record.get("observed") if isinstance(record.get("observed"), dict) else {}
    print(f"service: {json.dumps(observed.get('service'))}")
    for task in observed.get("tasks") or []:
        print(f"  task: {json.dumps(task)}")
    print(f"app: {json.dumps(observed.get('app'))}")
    print(f"awake: {json.dumps(record.get('awake'))}")
    return 0


def main(argv):
    if not argv or argv[0] not in ("status", "wake", "hold", "sleep"):
        raise Stop("usage: lifecycle.sh status | wake | hold HOURS | sleep [--force]")
    command, rest = argv[0], argv[1:]
    if command == "status":
        if rest:
            raise Stop("status takes no argument")
        return status()
    if command in ("wake",) and rest:
        raise Stop("wake takes no argument")
    if command == "hold" and not (len(rest) == 1 and rest[0].isdigit() and int(rest[0]) in HOURS):
        raise Stop("make hold needs HOURS=n, a whole number from 1 to 72")
    if command == "sleep" and rest not in ([], ["--force"]):
        raise Stop("make sleep takes only ARGS=--force")
    force = rest == ["--force"]
    if force and not sys.stdin.isatty():
        raise Stop("--force needs a terminal: no script answers for a person; nothing was sent")
    by = caller()
    if command == "sleep":
        verdict, why = sleep_check()
        if verdict == "clock":
            raise Stop(f"{why}; nothing was written")
        if not force and verdict not in ("go", "asleep"):
            saw = f"a run is in progress ({why})" if verdict == "work" else f"unknown: work may be in progress ({why})"
            print(f"make sleep: {saw}. Nothing was written. make sleep ARGS=--force puts the app to sleep and ends it.")
            return 1
        if force:
            confirmed = version()[0]   # the state the operator confirms is the one read before asking
            saw = {"go": "no work seen", "asleep": "the app is asleep",
                   "work": f"a run is in progress ({why}), and it would be ended"}.get(
                verdict, f"unknown ({why}): work may be in progress, and it would be ended")
            print(f"make sleep --force: {saw}.")
            if ask(f"Type '{CONFIRM}' to write a sleep that ends any run in progress: ") != CONFIRM:
                raise Stop("not confirmed; nothing was written")
    hours = int(rest[0]) if command == "hold" else None
    op = intent(command, by, time.time(), force=force, hours=hours)

    def again(seq, current):
        print(f"another operator's write came in before this one: {named(current)} (sequence {seq}).")
        if ask(f"Type '{CONFIRM}' to write the forced sleep after it: ") != CONFIRM:
            raise Stop("not confirmed again; nothing was written")

    seq = write(op, confirm_again=again if force else None, confirmed=confirmed if force else None)
    print(f"written: {named(dict(op, seq=seq))}")
    print(outcome_of(seq))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Stop as exc:
        print(f"lifecycle: {exc}", file=sys.stderr)
        sys.exit(1)
