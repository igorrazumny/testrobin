"""REQ-594 phase 2, step 3: the operator commands in dry run (deploy/aws/lifecycle.sh and lifecycle/commands.py;
the operator plan, revision 4, sections 3, 4 and 11; TC-REQ-594-38).

The commands run against a stand-in aws on PATH that keeps the table in a state file, applies TransactWriteItems with
its conditions and answers a cancelled one with its cancellation reasons, as the AWS CLI prints them. Each test
scripts what happens to each transaction (applied, its answer lost, another operator's write first, refused) and to
each invocation of the reconciler (its run, throttled, failed), so the receipts' rule and every refusal can be seen.
"""
import itertools
import json
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.tests.test_req594_deploy_guard import IDLE, observation

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "aws" / "lifecycle.sh"
sys.path.insert(0, str(ROOT / "deploy" / "aws" / "lifecycle"))
import commands as cmd  # noqa: E402  - the module under test, as lifecycle.sh runs it

rec = cmd.rec
CALLER = "arn:aws:iam::123456789012:user/operator"

_FAKE = r'''#!/usr/bin/env python3
import json, os, re, sys, time
D = os.environ["FAKE_DIR"]; a = sys.argv[1:]; cmd = " ".join(a[:2])
sys.path.insert(0, os.environ["FAKE_LIB"])
from reconciler import plain, typed
P = os.path.join(D, "state.json"); S = json.load(open(P))
def save(): json.dump(S, open(P, "w"))
def arg(f): return a[a.index(f) + 1] if f in a else None
def fail(msg): sys.stderr.write("\n" + msg + "\n"); sys.exit(254)
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\n")
items = S["items"]   # pk: the item as DynamoDB holds it (typed)
def nxt(key):
    queue = S.get(key) or []
    v = queue.pop(0) if queue else S.get(key + "_default", "ok"); save(); return v
if cmd == "sts get-caller-identity":
    if not S.get("caller"): fail("Unable to locate credentials. You can configure credentials by running aws configure.")
    print(S["caller"])
elif cmd == "dynamodb get-item":
    pk = json.loads(arg("--key"))["pk"]["S"]
    reads = S.setdefault("reads", {}); reads[pk] = reads.get(pk, 0) + 1; save()
    late = S.get("unreadable_after", {})   # pk: how many reads of it are answered before it fails (the mode's read first)
    if any(pk.startswith(u) for u in S.get("unreadable", [])) or (pk in late and reads[pk] > late[pk]):
        fail("An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation")
    item = items.get(pk)
    script = S.get("app_script")          # live: the owner's state at each read of app, in turn (the last repeats)
    if pk == "app" and script:
        owner = script[min(reads[pk], len(script)) - 1]
        epoch = owner.get("epoch", "e" * 32) if isinstance(owner, dict) else "e" * 32
        item = {"pk": {"S": "app"}, "owner": {"S": json.dumps(owner)}, "owner_version": {"N": str(6 + reads[pk])},
                "origin_journal": {"S": json.dumps({"active": {"epoch": epoch}})}, "origin_version": {"N": "3"}}
        if owner is None:                     # no owner and no activation at this read: a positive "none"
            item = {"pk": {"S": "app"}}
        bump = S.get("later_at_app_read")     # another operator's later sleep lands at that read of app
        if bump and reads[pk] == bump and "intent#live" in items:
            it = items["intent#live"]; seq = int(plain(it["seq"])) + 1; it["seq"] = typed(seq)
            it["op"] = typed({"kind": "sleep", "seq": seq, "at": time.time(), "force": False, "by": "arn:aws:iam::123456789012:user/other", "id": "later%d" % seq})
            save()
    if pk == "intent#live" and S.get("live_unreadable_after") is not None and reads[pk] > S["live_unreadable_after"]:
        fail("An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation")
    if item and arg("--projection-expression"):
        item = {k: v for k, v in item.items() if k == arg("--projection-expression")}
    if item: print(json.dumps({"Item": item}))   # the AWS CLI prints nothing at all for a missing item
elif cmd == "dynamodb transact-write-items":
    tx = json.load(open(arg("--transact-items")[len("file://"):]))
    with open(os.path.join(D, "transactions.jsonl"), "a") as f: f.write(json.dumps(tx) + "\n")
    what = nxt("tx")
    if what == "refuse": fail("An error occurred (AccessDeniedException) when calling the TransactWriteItems operation: no")
    if what == "validation": fail("An error occurred (ValidationException) when calling the TransactWriteItems operation: bad")
    if what == "cancel-validation":
        fail("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: "
             "Transaction cancelled, please refer cancellation reasons for specific reasons [None, ValidationError]")
    if what == "lost-unapplied-then-intervene":   # not applied, the answer lost, and another operator's wake lands
        it = items.setdefault("intent#dry-run", {"pk": {"S": "intent#dry-run"}, "seq": {"N": "0"}})
        seq = int(plain(it["seq"])) + 1; it["seq"] = typed(seq)
        it["op"] = typed({"kind": "wake", "seq": seq, "at": time.time(), "by": "arn:aws:iam::123456789012:user/other", "id": "other%d" % seq})
        save(); what = "lost-unapplied"
    if what == "lost-unapplied": fail("Connection was closed before we received a valid response from endpoint URL")
    if what == "intervene-sleep":   # another operator's sleep lands first, ending the hold
        it = items["intent#dry-run"]; seq = int(plain(it["seq"])) + 1; it["seq"] = typed(seq); it.pop("hold_until", None)
        it["op"] = typed({"kind": "sleep", "seq": seq, "at": time.time(), "force": False, "by": "arn:aws:iam::123456789012:user/other", "id": "other%d" % seq})
        save()
    if what == "intervene":   # another operator's wake lands first
        it = items.setdefault("intent#dry-run", {"pk": {"S": "intent#dry-run"}, "seq": {"N": "0"}})
        seq = int(plain(it["seq"])) + 1
        it["seq"] = typed(seq)
        it["op"] = typed({"kind": "wake", "seq": seq, "at": time.time(), "by": "arn:aws:iam::123456789012:user/other", "id": "other%d" % seq})
        save()
    sent_n = sum(1 for _ in open(os.path.join(D, "transactions.jsonl")))   # this transaction's number, from 1
    landing = (S.get("inhibit_at_tx") or {}).get(str(sent_n))   # the edge tool's inhibitor written between this command's read and its send (v .6)
    if landing is not None:
        items["edge#inhibit"] = landing; save()
    reasons = []
    for w in tx:
        (kind, body), = w.items()
        pk = body["Item"]["pk"]["S"] if kind == "Put" else body["Key"]["pk"]["S"]
        cur = items.get(pk); cond = body["ConditionExpression"]; vals = body.get("ExpressionAttributeValues", {})
        names = body.get("ExpressionAttributeNames", {})
        assert all(n.startswith("#") for n in names) and set(re.findall(r"#\w+", cond + body.get("UpdateExpression", ""))) <= set(names)
        if cond == "attribute_not_exists(#pk)": ok = cur is None
        elif cond == "attribute_not_exists(#seq)": ok = cur is None or "seq" not in cur      # live: a wake-only item is valid
        elif cond == "#seq = :seq": ok = cur is not None and "seq" in cur and plain(cur["seq"]) == plain(vals[":seq"])
        elif cond == "#version = :c_v AND #inhibit = :c_f":    # the sleep's fence on the inhibitor read clear (v .6)
            ok = cur is not None and plain(cur["version"]) == plain(vals[":c_v"]) and plain(cur["inhibit"]) is False
        else: raise SystemExit("unknown condition " + cond)
        reasons.append("None" if ok else "ConditionalCheckFailed")
    if any(r != "None" for r in reasons):
        fail("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: "
             "Transaction cancelled, please refer cancellation reasons for specific reasons [" + ", ".join(reasons) + "]")
    for w in tx:
        (kind, body), = w.items()
        if kind == "ConditionCheck": continue                  # a condition only: it writes nothing
        if kind == "Put": items[body["Item"]["pk"]["S"]] = body["Item"]; continue
        pk = body["Key"]["pk"]["S"]; it = items.setdefault(pk, {"pk": {"S": pk}})
        names, vals = body["ExpressionAttributeNames"], body["ExpressionAttributeValues"]
        expr = body["UpdateExpression"]
        sets, _, removes = expr.partition(" REMOVE ")
        sets, _, adds = sets.partition(" ADD ")
        for part in sets[len("SET "):].split(", "):
            n, v = part.split(" = "); it[names[n]] = vals[v]
        for n in filter(None, removes.split(", ")): it.pop(names[n], None)
        for part in filter(None, adds.split(", ")):
            n, v = part.split(" "); it[names[n]] = typed(int(plain(it.get(names[n], {"N": "0"}))) + int(plain(vals[v])))
    after = (S.get("inhibit_after_tx") or {}).get(str(sent_n))   # the inhibitor written right after this transaction applied (v .6)
    if after is not None:
        items["edge#inhibit"] = after
    save()
    if what == "lost-then-intervene":   # applied, the answer lost, and another operator's wake lands after it
        it = items["intent#dry-run"]; seq = int(plain(it["seq"])) + 1; it["seq"] = typed(seq)
        it["op"] = typed({"kind": "wake", "seq": seq, "at": time.time(), "by": "arn:aws:iam::123456789012:user/other", "id": "other%d" % seq})
        save(); what = "lost"
    if what == "lost": fail("Read timeout on endpoint URL: \"https://dynamodb.us-east-2.amazonaws.com/\"")
elif cmd == "lambda invoke" and arg("--function-name") == "testrobin-owner":   # live: the nudge
    if nxt("owner_invoke") == "throttle": fail("An error occurred (TooManyRequestsException) when calling the Invoke operation: Rate exceeded")
    open(a[a.index("--cli-binary-format") + 2], "w").write("")
    print("202")
elif cmd == "lambda invoke":
    what = nxt("invoke")
    if what == "throttle": fail("An error occurred (TooManyRequestsException) when calling the Invoke operation: Rate exceeded")
    open(a[a.index("--cli-binary-format") + 2], "w").write("{}")
    if S.get("next") is not None:
        record = json.loads(json.dumps(S["next"]))
        intent = items.get("intent#dry-run")
        if intent and record.get("pending") == "LAST":   # the run sees the last intent and keeps it pending
            op = plain(intent["op"]); record["pending"] = {"seq": op["seq"], "kind": op["kind"], "outcome": "started", "why": "it would " + record["would"]}
        if intent and record.get("resolved") == "LAST":
            op = plain(intent["op"]); record["resolved"] = [{"seq": op["seq"], "kind": op["kind"], "outcome": "done", "why": "awake"}]
            record["marks"] = {"op_handled": op["seq"]}
        app = items.setdefault("app", {"pk": {"S": "app"}})
        app["dry_run"] = typed(dict(record, at=time.time() + S.get("lambda_offset", 0))); save()
    print("None")
else: fail("unexpected aws call: " + cmd)
'''


@pytest.fixture
def world(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    (d / "bin").mkdir(parents=True)
    (d / "bin" / "aws").write_text(_FAKE)
    (d / "bin" / "aws").chmod(0o755)
    monkeypatch.setenv("FAKE_DIR", str(d))
    monkeypatch.setenv("FAKE_LIB", str(ROOT / "deploy" / "aws" / "lifecycle"))
    monkeypatch.setenv("PATH", f"{d / 'bin'}:{os.environ['PATH']}")
    state(d, items={}, caller=CALLER, next=awake())
    return d


def awake(work=None, **kw):
    """The reconciler's record when awake: positive no-work by default."""
    return dict(observation(work=work, **kw), pending=None, resolved=[], marks={"op_handled": 0})


def asleep():
    record = observation()
    record["awake"] = {"identity": None, "routing": None, "public_ready": None, "proven": False, "why": "no task"}
    record["observed"]["service"] = {"desired": 0, "running": 0, "pending": 0, "task_definition": None, "deployments": 1}
    record["observed"]["app"] = {"asked": False, "error": None, "quiescence_status": None, "work": None}
    return dict(record, pending=None, resolved=[], marks={"op_handled": 0})


def state(d, **changes):
    path = d / "state.json"
    s = json.loads(path.read_text()) if path.exists() else {}
    s.update(changes)
    path.write_text(json.dumps(s))
    return s


def table(d):
    return {pk: rec.plain({"M": item}) for pk, item in json.loads((d / "state.json").read_text())["items"].items()}


def calls(d, name=None):
    path = d / "calls.jsonl"
    every = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return [c for c in every if name is None or " ".join(c[:2]) == name]


def transactions(d):
    path = d / "transactions.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def written(d):
    """Every pk any transaction touched."""
    return {(w.get("Update") or w.get("Put"))["Key" if "Update" in w else "Item"]["pk"]["S"]
            for tx in transactions(d) for w in tx if "ConditionCheck" not in w}


def main(capsys, *argv):
    try:
        code = cmd.main(list(argv))
    except cmd.Stop as exc:
        code, out = 1, capsys.readouterr()
        return code, out.out, out.err + f"lifecycle: {exc}"
    out = capsys.readouterr()
    return code, out.out, out.err


# --- the writes (section 3) --------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, argv", [("wake", ["wake"]), ("hold", ["hold", "3"]), ("sleep", ["sleep"])])
def test_each_command_writes_one_transaction_to_the_dry_run_item_and_its_receipt(world, capsys, kind, argv):
    code, out, err = main(capsys, *argv)
    assert code == 0, err
    t = table(world)
    item = t["intent#dry-run"]
    assert item["seq"] == 1 and item["op"]["kind"] == kind and item["op"]["seq"] == 1 and item["op"]["by"] == CALLER
    [receipt] = [v for k, v in t.items() if k.startswith("receipt#")]
    assert receipt["pk"] == f"receipt#{item['op']['id']}" and receipt["mode"] == "dry-run" and receipt["item"] == "intent#dry-run"
    assert receipt["seq"] == 1 and receipt["expires"] == int(item["op"]["at"]) + 86400
    assert written(world) == {"intent#dry-run", receipt["pk"]}          # never intent#live, never app
    assert "app" not in t or set(t["app"]) <= {"pk", "dry_run"}          # only the reconciler's stand-in run wrote app
    if kind == "hold":
        assert item["hold_until"] == item["op"]["until"] == pytest.approx(item["op"]["at"] + 3 * 3600)
    else:
        assert "hold_until" not in item
    assert f"written: intent 1: {kind}" in out
    assert len(calls(world, "lambda invoke")) == (2 if kind == "sleep" else 1)


def test_a_hold_never_shortens_another_and_a_sleep_ends_the_hold(world, capsys):
    assert main(capsys, "hold", "5")[0] == 0
    long = table(world)["intent#dry-run"]["hold_until"]
    assert main(capsys, "hold", "1")[0] == 0
    item = table(world)["intent#dry-run"]
    assert item["seq"] == 2 and item["hold_until"] == long and item["op"]["until"] < long
    assert main(capsys, "wake")[0] == 0
    assert table(world)["intent#dry-run"]["hold_until"] == long          # a wake keeps the hold
    assert main(capsys, "sleep")[0] == 0
    assert "hold_until" not in table(world)["intent#dry-run"]


def test_a_hold_and_its_hold_until_are_one_value_as_stored(world, capsys):
    """typed() rounds to 3 decimals, so both are written from one rounded value; the
    reconciler's read_intents would take a hold_until below the hold's end as malformed."""
    op = cmd.intent("hold", CALLER, 1_731_260_000.123456789, hours=2)
    assert op["until"] == round(op["at"] + 7200, 3) and rec.plain(rec.typed(op["until"])) == op["until"]
    [update, _] = cmd.transaction(op, 0, None)
    v = update["Update"]["ExpressionAttributeValues"]
    assert rec.plain(v[":hold"]) == rec.plain(v[":op"])["until"]


def test_every_expression_names_its_attributes(world, capsys):
    for argv in (["wake"], ["hold", "2"], ["sleep"]):
        assert main(capsys, *argv)[0] == 0
    for tx in transactions(world):
        for w in tx:
            body = w.get("Update") or w["Put"]
            text = body["ConditionExpression"] + " " + body.get("UpdateExpression", "")
            words = {x for x in text.replace("(", " ").replace(")", " ").replace(",", " ").split()}
            assert words <= {"SET", "REMOVE", "=", "attribute_not_exists"} | set(body["ExpressionAttributeNames"]) \
                | set(body.get("ExpressionAttributeValues", {})), text


def test_a_lost_answer_then_an_intervening_command_the_retry_finds_its_receipt_and_is_never_sent_again(world, capsys,
                                                                                                        monkeypatch):
    """The plan's test: R1 and P4. The first write is applied but its answer is lost; another operator's wake comes
    next; the retry reads its own receipt and stops, so the forced sleep is never sent over the wake."""
    state(world, tx=["lost-then-intervene"])
    prompts = _typed(monkeypatch, "end runs")
    code, out, err = main(capsys, "sleep", "--force")
    assert code == 0 and "recorded by an earlier attempt of this command, as intent 1; not sent again" in out, err
    assert len(transactions(world)) == 1 and len(prompts) == 1
    item = table(world)["intent#dry-run"]
    assert item["seq"] == 2 and item["op"]["kind"] == "wake"   # the wake stands; the forced sleep is not sent over it


def test_a_lost_answer_that_was_not_applied_is_written_again_from_the_new_version(world, capsys):
    state(world, tx=["lost-unapplied"])
    assert main(capsys, "wake")[0] == 0
    assert len(transactions(world)) == 2 and table(world)["intent#dry-run"]["seq"] == 1


def test_a_sleep_landing_between_a_holds_read_and_write_cancels_the_hold_which_starts_again(world, capsys):
    """R2 and P5: the hold's transaction is cancelled and starts again from the new version; a hold is then in
    force, never lost to the other write."""
    assert main(capsys, "hold", "1")[0] == 0              # a hold in force, read by the next hold
    state(world, tx=["intervene-sleep"])                   # a sleep lands between that read and the write
    code, out, err = main(capsys, "hold", "2")
    assert code == 0, err
    item = table(world)["intent#dry-run"]
    assert item["seq"] == 3 and item["op"]["kind"] == "hold" and item["hold_until"] == item["op"]["until"]
    [_, cancelled, applied] = transactions(world)
    assert "REMOVE" not in cancelled[0]["Update"]["UpdateExpression"]
    assert rec.plain(applied[0]["Update"]["ExpressionAttributeValues"][":seq"]) == 2   # started again from the sleep


def test_five_intervening_writes_in_a_row_stop_the_command(world, capsys):
    state(world, tx=["intervene"] * 5)
    code, _, err = main(capsys, "wake")
    assert code == 1 and "5 writes in a row met another operator's write first; nothing was written" in err
    assert not any(k.startswith("receipt#") and v["by"] == CALLER for k, v in table(world).items())


@pytest.mark.parametrize("what, said", [("refuse", "AccessDeniedException"), ("validation", "ValidationException")])
def test_a_refused_write_stops_and_is_not_contention(world, capsys, what, said):
    state(world, tx=[what])
    code, _, err = main(capsys, "wake")
    assert code == 1 and said in err and "nothing was written" in err and len(transactions(world)) == 1


def test_a_receipt_that_cannot_be_read_is_unknown_never_absence(world, capsys):
    state(world, tx=["lost"], unreadable=["receipt#"])
    code, _, err = main(capsys, "wake")
    assert code == 1 and "could not read receipt#" in err and "the write's outcome is unknown" in err, err
    assert len(transactions(world)) == 1


def test_a_receipt_of_another_intent_under_the_same_id_stops_and_is_never_success(world, capsys, monkeypatch):
    monkeypatch.setattr(cmd.uuid, "uuid4", lambda: type("U", (), {"hex": "fixedid"})())
    state(world, tx=["lost-unapplied"], items={"receipt#fixedid": rec.typed({"pk": "receipt#fixedid", "kind": "hold"})["M"]})
    code, _, err = main(capsys, "wake")
    assert code == 1 and "receipt#fixedid holds another intent" in err


def test_a_cancellation_reason_outside_contention_stops(world, capsys):
    state(world, tx=["cancel-validation"])
    code, _, err = main(capsys, "wake")
    assert code == 1 and "the write was refused (ValidationError); nothing was written" in err
    assert len(transactions(world)) == 1


def test_five_lost_answers_are_unresolved_never_another_operators_write(world, capsys):
    """The network down is not contention."""
    state(world, tx=["lost-unapplied"] * 5)
    code, _, err = main(capsys, "wake")
    assert code == 1 and "outcome is unresolved after 5 attempts (5 answers lost)" in err
    assert "another operator" not in err


def test_a_clock_running_backwards_stops_the_retries(world, capsys):
    ticks = iter([100.0, 99.0, 99.0])
    with pytest.raises(cmd.Stop, match="unresolved"):
        cmd.write(cmd.intent("wake", CALLER, time.time()), clock=lambda: next(ticks), steady=lambda: 0.0)
    assert transactions(world) == []


def test_a_first_command_on_an_empty_table_writes_and_status_reads(world, capsys):
    """The CLI prints nothing for a missing item, which is absence, never another shape."""
    state(world, next=None)
    assert main(capsys, "status")[0] == 0
    code, out, err = main(capsys, "wake")
    assert code == 0 and "written: intent 1: wake" in out, err


def test_an_unread_outcome_after_writing_never_says_nothing_was_sent(world, capsys):
    """Regression case."""
    state(world, invoke=["throttle"], unreadable_after={"app": 1})    # the mode's read of app is answered; the outcome's is not
    code, out, err = main(capsys, "wake")
    assert code == 0 and "written: intent 1: wake" in out and "was written; its outcome could not be read" in out
    assert "nothing was sent" not in out + err


def test_force_asks_again_when_an_intent_lands_while_the_operator_types(world, capsys, monkeypatch):
    """The confirmation is bound to the state read before asking, not to the first read after."""
    state(world, next=awake())
    given = iter(["end runs", "no"])
    prompts = []

    def typed(p):
        prompts.append(p)
        if len(prompts) == 1:   # another operator's wake lands while this one types
            assert main.__module__ and cmd.write(cmd.intent("wake", "arn:aws:iam::123456789012:user/other", time.time())) == 1
        return next(given)
    monkeypatch.setattr(sys, "stdin", type("T", (), {"isatty": staticmethod(lambda: True)})())
    monkeypatch.setattr("builtins.input", typed)
    code, out, err = main(capsys, "sleep", "--force")
    assert code == 1 and len(prompts) == 2 and "another operator's write came in before this one: intent 1: wake" in out
    assert table(world)["intent#dry-run"]["op"]["kind"] == "wake"


def test_force_refuses_when_the_clock_is_off(world, capsys, monkeypatch):
    """The plan's clock check has no exception for --force."""
    state(world, next=awake(), lambda_offset=300)
    _typed(monkeypatch, "end runs")
    code, _, err = main(capsys, "sleep", "--force")
    assert code == 1 and "from this machine's clock, more than 30 s" in err and transactions(world) == []


def test_the_retries_end_by_the_clock_too(world, capsys):
    ticks = itertools.chain([0.0] * 5, itertools.repeat(301.0))
    state(world, tx=["lost-unapplied"] * 5)
    with pytest.raises(cmd.Stop, match="unresolved after 301 s: it is not sent again"):
        cmd.write(cmd.intent("wake", CALLER, time.time()), clock=lambda: next(ticks), steady=lambda: 0.0)
    assert len(transactions(world)) == 1


def test_no_credentials_stop_before_anything_is_sent(world, capsys):
    state(world, caller=None)
    code, _, err = main(capsys, "wake")
    assert code == 1 and "no AWS credentials" in err and "nothing was sent" in err and transactions(world) == []


# --- what the command says after writing (section 4, A6) -----------------------------------------------------

def test_the_command_says_what_the_reconciler_recorded_of_its_intent(world, capsys):
    state(world, next=dict(awake(), resolved="LAST"))
    code, out, _ = main(capsys, "wake")
    assert code == 0 and "the reconciler's run recorded: intent 1 done (awake)" in out


@pytest.mark.parametrize("throttled", [["throttle"], ["ok"]])
def test_an_invocation_that_does_not_act_says_the_intent_waits_for_the_next_run(world, capsys, throttled):
    if throttled == ["ok"]:
        state(world, next=None)   # the run stores nothing: another run held it, or it was overtaken
    else:
        state(world, invoke=throttled)
    code, out, _ = main(capsys, "wake")
    assert code == 0 and "the intent waits for the next scheduled run, within a minute" in out


# --- make sleep (section 4) ------------------------------------------------------------------------------------

@pytest.mark.parametrize("record, said", [
    (awake(work=dict(IDLE, run_tasks=1)), "a run is in progress (run_tasks 1)"),
    (awake(status=403), "unknown: work may be in progress"),
    (awake(identity=None), "unknown: work may be in progress"),
    (awake(work={"admission_held": False}), "unknown: work may be in progress (the work counts are missing or malformed)"),
])
def test_make_sleep_with_work_or_unknown_lists_what_it_saw_and_writes_nothing(world, capsys, record, said):
    state(world, next=record)
    code, out, _ = main(capsys, "sleep")
    assert code == 1 and said in out and "Nothing was written" in out and "ARGS=--force" in out
    assert transactions(world) == []


def test_make_sleep_on_a_sleeping_app_writes_the_sleep_and_never_points_to_force(world, capsys):
    """P1: asleep is a positive answer."""
    state(world, next=asleep())
    code, out, _ = main(capsys, "sleep")
    assert code == 0 and "written: intent 1: sleep" in out and "--force" not in out


def test_make_sleep_refuses_a_record_timed_outside_its_own_send_and_receive(world, capsys):
    state(world, next=awake(), lambda_offset=31)
    code, _, err = main(capsys, "sleep")
    assert code == 1 and "from this machine's clock, more than 30 s" in err and transactions(world) == []
    state(world, lambda_offset=29, items={})   # the 31 s record is gone; a record must also be newer than the last
    assert main(capsys, "sleep")[0] == 0


def test_force_without_a_terminal_refuses_before_anything(world, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    code, _, err = main(capsys, "sleep", "--force")
    assert code == 1 and "--force needs a terminal" in err and calls(world) == []


def _typed(monkeypatch, *answers):
    monkeypatch.setattr(sys, "stdin", type("T", (), {"isatty": staticmethod(lambda: True)})())
    given = iter(answers)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or next(given))
    return prompts


def test_force_names_what_it_saw_asks_typed_and_writes_a_forced_sleep(world, capsys, monkeypatch):
    state(world, next=awake(status=403))
    prompts = _typed(monkeypatch, "end runs")
    code, out, _ = main(capsys, "sleep", "--force")
    assert code == 0 and "unknown (" in out and "work may be in progress, and it would be ended" in out
    assert len(prompts) == 1 and table(world)["intent#dry-run"]["op"]["force"] is True


def test_force_not_confirmed_writes_nothing(world, capsys, monkeypatch):
    _typed(monkeypatch, "yes")
    code, _, err = main(capsys, "sleep", "--force")
    assert code == 1 and "not confirmed" in err and transactions(world) == []


def test_force_asks_again_when_another_operators_intent_came_in_between(world, capsys, monkeypatch):
    """Confirmed for the state before; it shows the new intent and asks again."""
    state(world, tx=["intervene"])
    prompts = _typed(monkeypatch, "end runs", "no")
    code, out, err = main(capsys, "sleep", "--force")
    assert code == 1 and "another operator's write came in before this one: intent 1: wake" in out
    assert "not confirmed again" in err and len(prompts) == 2 and len(transactions(world)) == 1


def test_force_through_lifecycle_sh_under_a_real_terminal(world):
    """The whole command as make runs it, on a pseudo-terminal: the prompt is seen there before it is answered."""
    master, slave = pty.openpty()
    p = subprocess.Popen(["bash", str(SCRIPT), "sleep", "--force"], stdin=slave, stdout=slave, stderr=slave,
                         env=dict(os.environ))
    os.close(slave)
    seen, deadline = b"", time.time() + 60
    while b"Type 'end runs'" not in seen and time.time() < deadline:
        if select.select([master], [], [], 1)[0]:
            seen += os.read(master, 4096)
    assert b"Type 'end runs'" in seen, seen
    os.write(master, b"end runs\n")
    while b"written: intent" not in seen and p.poll() is None and time.time() < deadline + 60:
        if select.select([master], [], [], 1)[0]:
            try:
                seen += os.read(master, 4096)
            except OSError:   # the terminal closed with the child
                break
    p.wait(timeout=60)
    os.close(master)
    assert p.returncode == 0, seen
    assert b"written: intent 1: sleep (forced)" in seen and table(world)["intent#dry-run"]["op"]["force"] is True


def test_force_through_lifecycle_sh_without_a_terminal_refuses(world):
    r = subprocess.run(["bash", str(SCRIPT), "sleep", "--force"], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 1 and "--force needs a terminal" in r.stderr and calls(world) == []


# --- arguments and status ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [[], ["reboot"], ["hold"], ["hold", "0"], ["hold", "73"], ["hold", "1.5"],
                                  ["hold", ""], ["wake", "now"], ["sleep", "--now"], ["status", "x"]])
def test_wrong_arguments_stop_before_any_aws_call(world, capsys, argv):
    code, _, err = main(capsys, *argv)
    assert code == 1 and calls(world) == []


def test_make_targets_run_the_script(world):
    for target, args in (("lifecycle-status", []), ("wake", []), ("hold", ["HOURS=2"]), ("sleep", ["ARGS=--force"])):
        r = subprocess.run(["make", "-n", "-C", str(ROOT), target, *args], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "bash deploy/aws/lifecycle.sh" in r.stdout, (target, r.stdout)
    assert 'lifecycle.sh hold "2"' in subprocess.run(["make", "-n", "-C", str(ROOT), "hold", "HOURS=2"],
                                                    capture_output=True, text=True, timeout=60).stdout


def test_status_only_reads_and_shows_the_hold_the_pending_intent_and_the_record(world, capsys):
    assert main(capsys, "hold", "2")[0] == 0
    state(world, next=dict(awake(), pending="LAST"))
    assert main(capsys, "wake")[0] == 0
    before = len(calls(world))
    code, out, _ = main(capsys, "status")
    assert code == 0 and "lifecycle: dry run (step 3)" in out and "sequence 2" in out and "hold: in force until" in out
    assert '"seq": 2' in out and "would nothing" in out
    assert {" ".join(c[:2]) for c in calls(world)[before:]} == {"dynamodb get-item"}


def test_a_clock_jump_during_the_read_stops_before_sending(world, capsys, monkeypatch):
    """A laptop suspended during version() or a prompt resumes past the bound, so the
    deadline is checked again just before the send."""
    now = [1000.0]
    original = cmd.version

    def suspended(live=False):
        now[0] += 90000
        return original(live)
    monkeypatch.setattr(cmd, "version", suspended)
    with pytest.raises(cmd.Stop, match="passed before the write could be sent, so it is not sent; nothing was written"):
        cmd.write(cmd.intent("wake", CALLER, time.time()), clock=lambda: now[0], steady=lambda: 0.0)
    assert transactions(world) == []


def test_a_refusal_after_a_lost_answer_says_unresolved_and_names_the_receipt(world, capsys):
    """A later refusal does not settle an earlier lost answer."""
    state(world, tx=["lost-unapplied", "refuse"])
    code, _, err = main(capsys, "wake")
    assert code == 1 and "an earlier attempt's outcome is unresolved" in err and "receipt#" in err
    assert "nothing was written" not in err


def test_a_reconciler_that_stores_nothing_is_never_called_a_clock_fault(world, capsys, monkeypatch):
    """An old record and a run that stores nothing is "no new record", and --force may
    go on with that unknown."""
    old = dict(awake(), at=time.time() - 45)
    s = state(world, next=None)
    s["items"]["app"] = {"pk": {"S": "app"}, "dry_run": rec.typed(old)}
    state(world, items=s["items"])
    code, out, err = main(capsys, "sleep")
    assert code == 1 and "stored no new record" in out and "clock" not in out + err
    _typed(monkeypatch, "end runs")
    code, out, err = main(capsys, "sleep", "--force")
    assert code == 0 and "written: intent 1: sleep (forced)" in out, err


@pytest.mark.parametrize("second", ["unreadable", "declined"])
def test_after_a_lost_answer_every_exit_says_unresolved(world, capsys, monkeypatch, second):
    """A failed read of the next version, or a declined second confirmation, after a
    lost answer never says nothing was sent; it names the receipt."""
    if second == "unreadable":
        original = cmd.version
        calls_made = []

        def version(live=False):
            calls_made.append(1)
            if len(calls_made) > 1:
                raise cmd.Stop("could not read intent#dry-run (ProvisionedThroughputExceededException); nothing was sent")
            return original(live)
        monkeypatch.setattr(cmd, "version", version)
        state(world, tx=["lost-unapplied"])
        code, _, err = main(capsys, "wake")
    else:
        state(world, tx=["lost-unapplied-then-intervene"], next=awake())
        _typed(monkeypatch, "end runs", "no")
        code, _, err = main(capsys, "sleep", "--force")
    assert code == 1 and "an earlier attempt's outcome is unresolved" in err and "receipt#" in err, err
    assert "nothing was sent" not in err and "nothing was written" not in err
