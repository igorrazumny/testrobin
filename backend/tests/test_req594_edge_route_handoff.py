"""REQ-594 step 6 part 5: the edge tool's handoffs (deploy/aws/edge_route.py; its contract v .4, section 3; its code
design v3, section 4): one route intent fenced in ONE TransactWriteItems with its receipt and the coordinator's
history, one wire request; positive evidence before any negative conclusion; the cancellation's reasons by position;
a new attempt (the next sequence, the same coordinator version) only after a definitively unapplied one. The owner's
REAL owner_world.wanted_of reads what a handoff wrote. TC-REQ-594-93."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("edge_route_record_suite", HERE / "test_req594_edge_route_record.py")
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
route, edge_table, BOUND, item, table = suite.route, suite.edge_table, suite.BOUND, suite.item, suite.table      # noqa: F811 (the fixture)
world_spec = importlib.util.spec_from_file_location("owner_world_for_handoffs", HERE.parents[1] / "deploy" / "aws" / "lifecycle" / "owner_world.py")
owner_world = importlib.util.module_from_spec(world_spec)
world_spec.loader.exec_module(owner_world)
TOKEN = {"epoch": "e1", "gen": 0, "seq": 1, "task": "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "1" * 32, "start": "s1",
         "definition": "testrobin:66", "address": "18.117.5.1", "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C9"}}


def at_origin(t):
    return route.change(route.acquire("origin", BOUND, "igor", 1000.0), "origin", 1001.0, ("claimed",))


def plain(t, pk):
    got = t.items.get(pk)
    return {k: route.rec.plain(v) for k, v in got.items()} if got else None


def test_a_handoff_writes_the_intent_its_receipt_and_the_coordinators_history_in_one_transaction(table):
    op = at_origin(table)
    seq = route.handoff(op, "direct", "e1", 0, 1002.12345, "igor", ("origin",))
    live, coord = plain(table, "intent#live"), item(table)
    receipt = coord["handoffs"][0]["receipt"]
    assert seq == 1 and live["seq"] == 1 and (live["op"]["kind"], live["op"]["seq"], live["op"]["id"], live["op"]["at"]) == ("direct", 1, receipt, 1002.123)
    assert plain(table, f"receipt#{receipt}")["seq"] == 1 and coord["version"] == op.version == 3 and coord["handoffs"][0]["seq"] == 1
    assert len(table.transactions) == 1 and len(table.transactions[0]) == 3
    whats = [line["what"] for line in op.record.lines()]
    assert whats.index("handoff") < whats.index("handoff attempt") < whats.index("handoff outcome")
    want = owner_world.wanted_of(live, 1010.0, route.Unreadable)                   # the owner's own reading of it
    assert want["route"] == {"kind": "direct", "seq": 1, "epoch": "e1", "gen": 0, "old": False}


def test_a_commit_carries_its_tokens_direct_and_the_owner_reads_it_whole(table):
    op = at_origin(table)
    route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    seq = route.handoff(op, "commit", "e1", 0, 1003.0, "igor", ("origin",), token=TOKEN)
    want = owner_world.wanted_of(plain(table, "intent#live"), 1010.0, route.Unreadable)
    assert seq == 2 and want["route"] == {"kind": "commit", "seq": 2, "epoch": "e1", "gen": 0, "old": False, "for": 1, "token": TOKEN}


def test_another_operators_write_first_gives_a_new_attempt_with_the_next_sequence_and_the_same_version(table):
    op = at_origin(table)
    version = op.version

    def other(t):
        t.items["intent#live"] = {"pk": {"S": "intent#live"}, "seq": {"N": "5"}, "op": route.rec.typed({"kind": "wake", "seq": 5, "at": 999.0, "by": "x", "id": "d" * 32})}
    table.other, table.tx_script = other, ["intervene"]
    seq = route.handoff(op, "leave", "e1", 0, 1002.0, "igor", ("origin",))
    coord = item(table)
    assert seq == 6 and len(table.transactions) == 2 and coord["version"] == version + 1 and [h["seq"] for h in coord["handoffs"]] == [6]
    frozen = [json.loads(json.dumps(tx[2]["Update"]["ExpressionAttributeValues"][":v"])) for tx in table.transactions]
    assert frozen == [route.rec.typed(version)] * 2                               # the same coordinator version both times


def test_a_coordinator_that_moved_fences_the_handoff_and_nothing_is_applied(table):
    op = at_origin(table)
    table.other = lambda t: t.items["edge#route"].update(version={"N": str(op.version + 1)})
    table.tx_script = ["intervene"]
    with pytest.raises(route.Busy, match="fenced"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    assert plain(table, "intent#live") is None and not [k for k in table.items if k.startswith("receipt#")]


@pytest.mark.parametrize("script", [["lost-applied"], ["lost-applied", "refused"], ["late", "ok"]])
def test_a_lost_committed_answer_is_delivered_by_its_positive_evidence_whatever_follows(table, script):
    op = at_origin(table)
    table.tx_script = list(script)
    seq = route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    coord = item(table)
    assert seq == 1 and plain(table, "intent#live")["seq"] == 1 and len(coord["handoffs"]) == 1 and coord["version"] == op.version
    assert len([k for k in table.items if k.startswith("receipt#")]) == 1


def test_an_unknown_attempt_is_fenced_only_by_a_later_version_without_its_payload(table):
    op = at_origin(table)
    table.other = lambda t: t.items["edge#route"].update(version={"N": str(op.version + 1)})
    table.tx_script = ["lost-intervene"]
    with pytest.raises(route.Busy, match="moved past this attempt's version"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))


def test_an_attempt_that_stays_unknown_is_unresolved_and_never_rebuilt(table):
    op = at_origin(table)
    table.tx_script = ["lost"] * route.TRIES
    with pytest.raises(route.Unreadable, match="without a known outcome"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    paths = {line.get("path") for line in op.record.lines() if line["what"] == "handoff attempt"}
    assert len(paths) == 1 and len(table.transactions) == route.TRIES and all(tx == table.transactions[0] for tx in table.transactions)


def test_a_refusal_without_a_lost_answer_before_it_is_not_applied(table):
    op = at_origin(table)
    table.tx_script = ["refused"]
    with pytest.raises(route.Refused, match="refused the handoff"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    assert plain(table, "intent#live") is None


def test_a_resumed_payload_is_settled_by_its_frozen_attempt_with_the_same_receipt(table):
    op = at_origin(table)
    table.tx_script = ["lost"] * route.TRIES
    with pytest.raises(route.Unreadable, match="without a known outcome"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    pending = route.pending_handoffs(op)
    assert len(pending) == 1 and plain(table, "intent#live") is None
    again = route.resume(op.ident, BOUND)                                         # a later run of the same operation
    assert route.handoff(again, None, None, None, None, None, ("origin",), logical=pending[0]) == 1
    assert item(table)["handoffs"][0]["receipt"] == pending[0]["receipt"] and route.pending_handoffs(again) == []
    assert len(table.transactions) == route.TRIES + 1 and all(tx == table.transactions[0] for tx in table.transactions)   # never rebuilt


def test_a_receipt_of_another_intent_under_the_same_id_is_never_a_delivery(table):
    intent = {"kind": "direct", "at": 1002.0, "by": "igor", "id": "a" * 32, "epoch": "e1", "gen": 0}
    pk = "receipt#" + "a" * 32
    table.items[pk] = {k: route.rec.typed(v) for k, v in dict(intent, kind="leave", pk=pk, mode="live", item="intent#live", seq=3).items()}
    with pytest.raises(route.Refused, match="holds another intent"):
        route.receipt_of(intent)
    table.items[pk] = {k: route.rec.typed(v) for k, v in dict(intent, pk=pk, mode="live", item="intent#live", seq=3).items()}
    assert route.receipt_of(intent) == 3


def test_pending_payloads_leave_out_the_delivered_and_the_fenced(table):
    op = at_origin(table)
    route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    op.record.add(what="handoff", logical={"receipt": "f" * 32, "kind": "commit", "at": 1003.0, "by": "igor", "epoch": "e1", "gen": 0})
    assert [p["receipt"] for p in route.pending_handoffs(op)] == ["f" * 32]
    op.record.add(what="handoff fenced", receipt="f" * 32, kind="commit", version=op.version)
    assert route.pending_handoffs(op) == []


@pytest.mark.parametrize("err, want", [
    ("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: x [None, ConditionalCheckFailed, None]", "cancelled"),
    ("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: x [None, ConditionalCheckFailed]", "unknown"),
    ("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: x [None, Bogus, None]", "unknown"),
    ("An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: no reasons", "unknown"),
    ("An error occurred (AccessDeniedException) when calling the TransactWriteItems operation: no", "refused"),
    ("Connection reset", "unknown")])
def test_the_cancellations_reasons_are_read_only_as_exactly_three_known_ones(monkeypatch, tmp_path, err, want):
    monkeypatch.setattr(route.origin_, "once", lambda *a: (254, "", "\naws: [ERROR]: " + err + "\n"))
    assert route.sent(tmp_path / "tx.json")[0] == want
