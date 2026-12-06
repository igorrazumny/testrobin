"""REQ-594 step 6 part 5: the edge tool's handoffs (deploy/aws/edge_route.py; its contract v .4, section 3; its code
design v3, section 4): one route intent fenced in ONE TransactWriteItems with its receipt and the coordinator's
history, one wire request; positive evidence before any negative conclusion; the cancellation's reasons by position;
a new attempt (the next sequence, the same coordinator version) only after a definitively unapplied one. The owner's
REAL owner_world.wanted_of reads what a handoff wrote. TC-REQ-594-93."""
import importlib.util
import json
import os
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


def versions(t):
    return [tx[2]["Update"]["ExpressionAttributeValues"][":v"]["N"] for tx in t.transactions]


def test_a_payload_fenced_at_its_old_version_is_recorded_and_never_sent_at_the_new_one(table):
    """v .5: every attempt unknown at version v, then a later write moves the coordinator (as --without-owner's
    phase writes do): the payload is fenced, recorded, never rebased; the stage issues a FRESH logical handoff."""
    op = at_origin(table)
    table.tx_script = ["lost"] * route.TRIES
    with pytest.raises(route.Unreadable, match="without a known outcome"):
        route.handoff(op, "leave", "e1", 0, 1002.0, "igor", ("origin",))
    frozen, (old,) = str(op.version), route.pending_handoffs(op)
    moved = route.change(route.resume(op.ident, BOUND), "alb", 1003.0, ("origin",))
    with pytest.raises(route.Fenced, match="is fenced"):
        route.handoff(moved, None, None, None, None, None, ("alb",), logical=old)
    assert versions(table) == [frozen] * route.TRIES and route.pending_handoffs(moved) == []
    assert [line["what"] for line in moved.record.lines() if line.get("receipt") == old["receipt"]][-1] == "handoff fenced"
    assert route.handoff(moved, "leave", "e1", 0, 1004.0, "igor", ("alb",)) == 1            # a fresh payload, at the version now
    assert versions(table) == [frozen] * route.TRIES + [str(moved.version - 1)] and item(table)["handoffs"][0]["receipt"] != old["receipt"]


def test_a_payload_whose_transaction_file_has_no_attempt_line_is_void_and_its_name_is_never_used_again(table, monkeypatch):
    op = at_origin(table)
    real = route.publish

    def stopped(path, data):
        real(path, data)
        raise OSError("stopped after the file, before its line")
    monkeypatch.setattr(route, "publish", stopped)
    with pytest.raises(OSError, match="before its line"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    monkeypatch.setattr(route, "publish", real)
    (orphan,) = (route.STATE / op.ident).glob("handoff-*.json")
    kept, again = orphan.read_bytes(), route.resume(op.ident, BOUND)
    with pytest.raises(route.Fenced, match="is void"):
        route.handoff(again, None, None, None, None, None, ("origin",), logical=route.pending_handoffs(again)[0])
    assert table.transactions == [] and route.pending_handoffs(again) == []
    assert route.handoff(again, "direct", "e1", 0, 1003.0, "igor", ("origin",)) == 1           # its own receipt and its own file
    assert orphan.read_bytes() == kept and len(list((route.STATE / op.ident).glob("handoff-*.json"))) == 2


def test_a_resumed_payload_after_another_operators_write_makes_its_next_attempt_at_the_same_version(table, monkeypatch):
    op = at_origin(table)
    version, real, made = str(op.version), route.publish, []

    def other(t):
        t.items["intent#live"] = {"pk": {"S": "intent#live"}, "seq": {"N": "5"}, "op": route.rec.typed({"kind": "wake", "seq": 5, "at": 999.0, "by": "x", "id": "d" * 32})}

    def second_stops(path, data):
        made.append(real(path, data))
        if len(made) == 2:
            raise OSError("stopped after the second attempt's file")
        return made[-1]
    table.other, table.tx_script = other, ["intervene"]
    monkeypatch.setattr(route, "publish", second_stops)
    with pytest.raises(OSError, match="second attempt"):
        route.handoff(op, "leave", "e1", 0, 1002.0, "igor", ("origin",))
    monkeypatch.setattr(route, "publish", real)
    again = route.resume(op.ident, BOUND)
    assert route.handoff(again, None, None, None, None, None, ("origin",), logical=route.pending_handoffs(again)[0]) == 6
    assert versions(table) == [version, version] and made[1].exists()                  # the orphan of the second attempt stays
    delivered = [line["path"] for line in again.record.lines() if line["what"] == "handoff attempt"][-1]
    assert delivered.endswith("-2.json") and len(list((route.STATE / op.ident).glob("handoff-*.json"))) == 3


def test_the_frozen_transaction_and_its_folder_are_durable_before_its_send(table, monkeypatch):
    op, synced, real_fsync, real_sent = at_origin(table), [], os.fsync, route.sent

    def fsync(fd):
        st = os.fstat(fd)
        real_fsync(fd)
        synced.append((st.st_dev, st.st_ino))

    def sent(path):
        file, folder = ((st.st_dev, st.st_ino) for st in (Path(path).stat(), Path(path).parent.stat()))
        assert file in synced and folder in synced[synced.index(file) + 1:], f"{path}, or its name in its folder, was sent before it was durable"
        return real_sent(path)
    monkeypatch.setattr(route.os, "fsync", fsync)
    monkeypatch.setattr(route, "sent", sent)
    assert route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",)) == 1


def test_a_folder_sync_that_fails_stops_before_the_attempt_and_the_rerun_syncs_it_again(table, monkeypatch):
    op = at_origin(table)
    folder, real, synced = route.STATE / op.ident, route._fsync_folder, []

    def failing(path):
        if Path(path) == folder:
            raise OSError("the folder's sync failed")
        return real(path)
    monkeypatch.setattr(route, "_fsync_folder", failing)
    with pytest.raises(OSError, match="sync failed"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    assert table.transactions == [] and not [line for line in op.record.lines() if line["what"] == "handoff attempt"]
    monkeypatch.setattr(route, "_fsync_folder", lambda path: synced.append(Path(path)) or real(path))
    again = route.resume(op.ident, BOUND)
    with pytest.raises(route.Fenced, match="is void"):
        route.handoff(again, None, None, None, None, None, ("origin",), logical=route.pending_handoffs(again)[0])
    assert route.handoff(again, "direct", "e1", 0, 1003.0, "igor", ("origin",)) == 1 and folder in synced


def test_a_lost_answer_settled_across_the_bound_is_recorded_and_its_transaction_is_not_sent_again(table, monkeypatch):
    """v .5: the reads that settle a sent attempt's answer run past the bound; a resend is a new request."""
    op, now, real = at_origin(table), {"t": 0.0}, route.sent

    def sent(path):
        got = real(path)
        now["t"] = 5.0                                       # the bound passes while the answer is lost
        return got
    monkeypatch.setattr(route, "sent", sent)
    table.tx_script = ["lost"]
    with route.bound(5.0, lambda: now["t"], "the owner watch"):
        with pytest.raises(route.Bound):
            route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    outcomes = [line for line in op.record.lines() if line["what"] == "handoff outcome"]
    assert len(table.transactions) == 1 and [o["outcome"] for o in outcomes] == ["unknown"] and route.pending_handoffs(op)


def made_then_synced(monkeypatch, folder, parent):
    """Records every folder made and every fsync; returns a check that `parent` was synced after `folder` was made."""
    events, real_mkdir, real_fsync = [], os.mkdir, os.fsync

    def mkdir(path, *args, **kwargs):
        got = real_mkdir(path, *args, **kwargs)
        events.append(("made", Path(path)))
        return got

    def fsync(fd):
        st = os.fstat(fd)
        real_fsync(fd)
        events.append(("synced", st.st_dev, st.st_ino))
    monkeypatch.setattr(route.os, "mkdir", mkdir)
    monkeypatch.setattr(route.os, "fsync", fsync)

    def check():
        st = parent.stat()
        assert ("synced", st.st_dev, st.st_ino) in events[events.index(("made", folder)) + 1:], f"{folder}'s name in {parent} was not durable before the send"
    return check


def test_a_new_operation_folder_is_named_durably_in_its_parent_before_the_handoff_is_sent(table, monkeypatch):
    """The state folder was synced before the operation's folder existed; it is synced again after it."""
    op, real = at_origin(table), route.sent
    check = made_then_synced(monkeypatch, route.STATE / op.ident, route.STATE)
    monkeypatch.setattr(route, "sent", lambda path: check() or real(path))
    assert route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",)) == 1


def test_a_parent_sync_that_fails_after_a_folder_is_made_is_done_again_by_the_rerun(table, monkeypatch):
    op, real, failed, synced = at_origin(table), route._fsync_folder, [], []

    def once_failing(path):
        if Path(path) == route.STATE and (route.STATE / op.ident).exists() and not failed:
            failed.append(path)
            raise OSError("the state folder's sync failed")
        return real(path)
    monkeypatch.setattr(route, "_fsync_folder", once_failing)
    with pytest.raises(OSError, match="sync failed"):
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",))
    assert table.transactions == [] and route.STATE not in route._durable
    monkeypatch.setattr(route, "_fsync_folder", lambda path: synced.append(Path(path)) or real(path))
    again = route.resume(op.ident, BOUND)
    with pytest.raises(route.Fenced, match="is void"):
        route.handoff(again, None, None, None, None, None, ("origin",), logical=route.pending_handoffs(again)[0])
    assert route.handoff(again, "direct", "e1", 0, 1003.0, "igor", ("origin",)) == 1 and route.STATE in synced


def test_a_cancellation_not_by_intent_lives_condition_alone_resends_the_same_transaction_and_keeps_an_earlier_unknown_open(table, monkeypatch):
    """Only intent#live's own condition starts a successor attempt; a conflict says nothing of an earlier one."""
    op, real, paths = at_origin(table), route.sent, []

    def sent(path):
        paths.append(Path(path))
        if len(paths) == 1:
            table.tx_script = ["late"]                       # the first request's answer is lost, and it may still apply
            return real(path)
        return "cancelled", ["TransactionConflict", "None", "None"]
    monkeypatch.setattr(route, "sent", sent)
    with pytest.raises(route.Unreadable, match="without a known outcome") as stopped:
        route.handoff(op, "direct", "e1", 0, 1002.0, "igor", ("origin",), attempts=2)
    assert "nothing of it was applied" not in str(stopped.value) and len(set(paths)) == 1 and len(paths) == route.TRIES
    state, frozen = route.resolve(op, route.pending_handoffs(op)[0])
    assert state == "live" and frozen is not None and Path(frozen["path"]) == paths[0]
    table.pending()                                          # the first request applies late, as it could
    assert plain(table, "intent#live")["op"]["kind"] == "direct"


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
