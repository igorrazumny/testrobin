"""REQ-594 step 6 part 5: the edge tool's request groups (deploy/aws/edge_route.py; its contract v .4, section 5; its code
design v3, section 5): one group per ETag in the coordinator; a stored artifact, written once and durable,
its digest verified before every send; each attempt authorized before its dispatch; a group closed only by another ETag or
when every member was refused; a rerun at the same ETag replays the STORED request in the source shape and waits in the
wanted one. CloudFront is the table stand-in's one distribution, shaped as edge-check's suite reads it. TC-REQ-594-93."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("edge_route_record_suite_g", HERE / "test_req594_edge_route_record.py")
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
route, BOUND, item, table = suite.route, suite.BOUND, suite.item, suite.table      # noqa: F811 (the fixture)
check_spec = importlib.util.spec_from_file_location("edge_check_suite_g", HERE / "test_req594_edge_check.py")
check_suite = importlib.util.module_from_spec(check_spec)
check_spec.loader.exec_module(check_suite)
DIST = "EXAMPLEDIST001"
handoff_spec = importlib.util.spec_from_file_location("edge_route_handoff_suite_g", HERE / "test_req594_edge_route_handoff.py")
handoff_suite = importlib.util.module_from_spec(handoff_spec)
handoff_spec.loader.exec_module(handoff_suite)


@pytest.fixture
def cloud(table):
    table.dist = {"id": DIST, "etag": "E1", "status": "Deployed", "config": check_suite.config()}
    return table


def operation(phase="origin"):
    return route.change(route.acquire(phase if phase != "held" else "other:build", BOUND, "igor", 1000.0), phase, 1001.0, ("claimed",))


def run_to(op, wanted, passes=6):
    seen = []
    for _ in range(passes):
        state, text = route.move(op, DIST, wanted, 1002.0)
        seen.append(state)
        if state in ("done",):
            return seen
    return seen


def test_the_move_to_the_origin_shape_is_one_authorized_stored_request_then_its_group_closes_and_it_is_deployed(cloud):
    op = operation()
    assert run_to(op, "origin")[-1] == "done"
    assert route.shapes.classify(cloud.dist["config"]) == "origin" and len(cloud.cf_sent) == 1
    groups = route.groups_of(item(cloud)["groups"])
    assert len(groups) == 1 and groups[0]["etag"] == "E1" and groups[0]["closed"].startswith("another ETag read") and groups[0]["members"][0]["outcome"] == "accepted"
    artifact = Path(groups[0]["members"][0]["artifact"])
    assert oct(os.stat(artifact).st_mode & 0o777) == "0o600" and json.loads(artifact.read_text()) == cloud.cf_sent[0][1]
    kinds = [e["kind"] for e in item(cloud)["groups"]]
    assert kinds == ["attempt", "outcome", "closed"]                       # authorized before the dispatch, its outcome after
    op_back = route.change(route.resume(op.ident, BOUND), "alb", 1003.0, ("origin",))
    assert run_to(op_back, "alb")[-1] == "done" and cloud.dist["config"] == check_suite.config()


def test_a_request_lost_before_it_applied_is_sent_again_from_its_stored_bytes_not_from_a_changed_checkout(cloud, monkeypatch):
    op = operation()
    cloud.cf_script = ["lost"]
    assert route.move(op, DIST, "origin", 1002.0)[0] == "progress" and cloud.dist["etag"] == "E1"
    stored = json.loads(Path(route.groups_of(item(cloud)["groups"])[0]["members"][0]["artifact"]).read_text())
    monkeypatch.setattr(route.shapes, "to_origin", lambda config: {"a": "changed checkout"})      # never used again for this group
    assert run_to(op, "origin")[-1] == "done"
    assert [sent[1] for sent in cloud.cf_sent] == [stored, stored] and route.shapes.classify(cloud.dist["config"]) == "origin"
    members = route.groups_of(item(cloud)["groups"])[0]["members"]
    assert [m["n"] for m in members] == [1, 2] and [m["outcome"] for m in members] == ["unknown", "accepted"]


def test_the_check_before_a_send_runs_before_a_new_request_and_before_a_replay_and_a_refusal_sends_nothing(cloud):
    op = operation()
    asked = []

    def refuse():
        asked.append(len(cloud.cf_sent))
        raise route.Refused("the preflight refused")
    with pytest.raises(route.Refused, match="preflight refused"):
        route.move(op, DIST, "origin", 1002.0, before_send=refuse)
    assert cloud.cf_sent == [] and item(cloud)["groups"] == [] and not (route.STATE / op.ident).exists()     # no artifact either
    cloud.cf_script = ["lost"]
    route.move(op, DIST, "origin", 1003.0, before_send=lambda: asked.append(len(cloud.cf_sent)))
    with pytest.raises(route.Refused, match="preflight refused"):
        route.move(op, DIST, "origin", 1004.0, before_send=refuse)                # the replay keeps its preflight
    assert asked == [0, 0, 1] and len(cloud.cf_sent) == 1


def test_a_group_with_an_unknown_member_stays_open_after_a_later_member_is_refused(cloud):
    op = operation()
    cloud.cf_script = ["lost", "refused"]
    route.move(op, DIST, "origin", 1002.0)                                         # 1: unknown
    route.move(op, DIST, "origin", 1003.0)                                         # 2: its stored request again, refused
    group = route.groups_of(item(cloud)["groups"])[0]
    assert [m["outcome"] for m in group["members"]] == ["unknown", "refused"] and not route.settled_group(group)
    route.move(op, DIST, "origin", 1004.0)                                         # 3: still that group, the same stored request
    groups = route.groups_of(item(cloud)["groups"])
    assert len(groups) == 1 and [m["artifact"] for m in groups[0]["members"]] == [groups[0]["members"][0]["artifact"]] * 3
    assert [m["n"] for m in groups[0]["members"]] == [1, 2, 3]          # v .5: every member above the ones before it, a replay's too


@pytest.mark.parametrize("wanted", ["origin", "alb"])
def test_a_distribution_in_progress_is_waited_for_in_either_shape_and_nothing_is_sent(cloud, wanted):
    op = operation()
    source, target = (check_suite.config(), route.shapes.to_origin(check_suite.config()))[:: 1 if wanted == "origin" else -1]
    cloud.dist.update(config=source, status="InProgress")
    assert route.move(op, DIST, wanted, 1002.0)[0] == "pending" and cloud.cf_sent == []
    cloud.dist.update(config=target, status="InProgress")
    assert route.move(op, DIST, wanted, 1003.0)[0] == "pending"
    assert route.move(op, DIST, wanted, 1004.0) == ("done", "E1") and cloud.cf_sent == []      # Deployed at this reading


def test_settle_only_settles_the_open_group_and_never_starts_a_new_one(cloud):
    op = operation()
    assert route.move(op, DIST, "origin", 1002.0, settle_only=True) == ("settled", "E1") and cloud.cf_sent == []
    cloud.cf_script = ["lost-applied"]
    route.move(op, DIST, "origin", 1003.0)
    assert route.move(op, DIST, "alb", 1004.0, settle_only=True)[0] == "progress"   # another ETag read: closed
    assert route.move(op, DIST, "alb", 1005.0, settle_only=True)[0] == "settled" and len(cloud.cf_sent) == 1


def test_a_request_applied_with_its_answer_lost_is_closed_by_the_next_etag_and_nothing_is_sent_again(cloud):
    op = operation()
    cloud.cf_script = ["lost-applied"]
    assert run_to(op, "origin")[-1] == "done" and len(cloud.cf_sent) == 1


def test_a_late_request_shows_at_the_next_read_and_the_group_waits_for_it_then_closes(cloud):
    op = operation()
    cloud.cf_script = ["late"]
    assert run_to(op, "origin")[-1] == "done" and len(cloud.cf_sent) == 1


def test_a_stored_request_changed_on_disk_is_never_sent(cloud):
    op = operation()
    cloud.cf_script = ["lost"]
    route.move(op, DIST, "origin", 1002.0)
    artifact = Path(route.groups_of(item(cloud)["groups"])[0]["members"][0]["artifact"])
    artifact.write_text(artifact.read_text().replace("TestRobin", "Changed"))
    with pytest.raises(route.Refused, match="digest differs"):
        route.move(op, DIST, "origin", 1003.0)
    assert len(cloud.cf_sent) == 1


def test_a_group_refused_whole_is_settled_and_a_new_request_at_the_same_etag_takes_a_new_number(cloud):
    op = operation()
    cloud.cf_script = ["refused"]
    route.move(op, DIST, "origin", 1002.0)
    group = route.groups_of(item(cloud)["groups"])[0]
    assert route.settled_group(group) and group["members"][0]["outcome"] == "refused"
    assert run_to(op, "origin")[-1] == "done" and [m["n"] for m in route.groups_of(item(cloud)["groups"])[0]["members"]] == [1, 2]


def test_the_wanted_shape_at_the_same_etag_with_a_member_unresolved_waits_and_never_closes(cloud):
    op = operation()
    cloud.cf_script = ["lost"]
    route.move(op, DIST, "origin", 1002.0)
    cloud.dist["config"] = route.shapes.to_origin(cloud.dist["config"])     # the wanted shape, the SAME ETag
    assert route.move(op, DIST, "origin", 1003.0)[0] == "pending" and not route.settled_group(route.groups_of(item(cloud)["groups"])[0])


def test_a_distribution_in_neither_shape_is_refused_and_nothing_is_sent(cloud):
    op = operation()
    cloud.dist["config"]["Comment"] = "by hand"
    with pytest.raises(route.Refused, match="neither of this tool's shapes"):
        route.move(op, DIST, "origin", 1002.0)
    assert cloud.cf_sent == []


def test_a_held_paths_unknown_update_keeps_it_held_until_another_etag_closes_its_group(cloud):
    op = operation("held")
    cloud.cf_script = ["lost"]
    route.move(op, DIST, "origin", 1002.0)                                  # the held path's own update, unresolved
    with pytest.raises(route.Busy, match="not settled .ETag E1"):
        route.release(op.ident, BOUND, 1003.0)
    cloud.dist.update(etag="E9", config=route.shapes.to_origin(cloud.dist["config"]))      # a later ETag
    assert route.move(route.resume(op.ident, BOUND), DIST, "origin", 1004.0)[0] == "progress"
    route.release(op.ident, BOUND, 1005.0)
    assert item(cloud)["phase"] == "released"


def test_an_artifact_stored_and_never_authorized_is_left_as_it_is_and_the_rerun_takes_the_next_number(cloud, monkeypatch):
    """v .5: a crash after the store and before the authorization; the rerun never meets the orphan's name."""
    op, real = operation(), route.attempt

    def stopped(*args):
        raise OSError("stopped after the store, before the authorization")
    monkeypatch.setattr(route, "attempt", stopped)
    with pytest.raises(OSError, match="before the authorization"):
        route.move(op, DIST, "origin", 1002.0)
    monkeypatch.setattr(route, "attempt", real)
    orphan = route.STATE / op.ident / "E1-1.json"
    kept = orphan.read_bytes()
    assert item(cloud)["groups"] == [] and cloud.cf_sent == []
    assert run_to(route.resume(op.ident, BOUND), "origin")[-1] == "done" and len(cloud.cf_sent) == 1
    members = route.groups_of(item(cloud)["groups"])[0]["members"]
    assert [m["n"] for m in members] == [2] and members[0]["artifact"].endswith("E1-2.json") and orphan.read_bytes() == kept


def test_a_request_authorized_and_never_sent_is_sent_from_its_stored_bytes_on_the_rerun(cloud, monkeypatch):
    op, real = operation(), route.edge_check.send

    def stopped(*args):
        raise OSError("stopped after the authorization, before the send")
    monkeypatch.setattr(route.edge_check, "send", stopped)
    with pytest.raises(OSError, match="before the send"):
        route.move(op, DIST, "origin", 1002.0)
    monkeypatch.setattr(route.edge_check, "send", real)
    stored = json.loads((route.STATE / op.ident / "E1-1.json").read_text())
    assert cloud.cf_sent == [] and [e["kind"] for e in item(cloud)["groups"]] == ["attempt"]
    assert run_to(route.resume(op.ident, BOUND), "origin")[-1] == "done"
    assert [sent[1] for sent in cloud.cf_sent] == [stored] and [m["n"] for m in route.groups_of(item(cloud)["groups"])[0]["members"]] == [1, 2]


def test_a_send_begun_before_the_bound_has_its_outcome_recorded_after_it_and_nothing_new_begins(cloud, monkeypatch):
    """v .5: recording a request already sent is exempt; the next read is not."""
    op, now, real = operation(), {"t": 0.0}, route.edge_check.send

    def send(*args):
        got = real(*args)
        now["t"] = 5.0                                       # the bound passes while the request is out
        return got
    monkeypatch.setattr(route.edge_check, "send", send)
    with route.bound(5.0, lambda: now["t"], "the CloudFront passes"):
        assert route.move(op, DIST, "origin", 1002.0)[0] == "progress"
        with pytest.raises(route.Bound):
            route.move(op, DIST, "origin", 1003.0)
    assert [e["kind"] for e in item(cloud)["groups"]] == ["attempt", "outcome"] and len(cloud.cf_sent) == 1


def test_the_bound_passing_during_the_authorization_sends_nothing(cloud, monkeypatch):
    """v .5: a group's authorization and its send are each a request of their own."""
    op, now, real = operation(), {"t": 0.0}, route.note_group

    def note(op_, entry, at):
        real(op_, entry, at)
        if entry["kind"] == "attempt":
            now["t"] = 5.0                                   # the bound passes while the authorization is written
    monkeypatch.setattr(route, "note_group", note)
    with route.bound(5.0, lambda: now["t"], "the CloudFront passes"):
        with pytest.raises(route.Bound):
            route.move(op, DIST, "origin", 1002.0)
    assert [e["kind"] for e in item(cloud)["groups"]] == ["attempt"] and cloud.cf_sent == []


def test_an_authorization_does_not_start_after_its_own_local_note_used_the_bound(cloud, monkeypatch):
    """The bound is checked at the coordinator request itself, after the durable note before it."""
    op, now, asked, real, add = operation(), {"t": 0.0}, [], route.origin_.once, None
    add = op.record.add

    def noted(**line):
        add(**line)
        if line["what"] == "group attempt asked":
            now["t"] = 5.0                                   # the note's fsync used the rest of the bound
    monkeypatch.setattr(op.record, "add", noted)
    monkeypatch.setattr(route.origin_, "once", lambda *args: asked.append(args[:2]) or real(*args))
    with route.bound(5.0, lambda: now["t"], "the CloudFront passes"):
        with pytest.raises(route.Bound):
            route.move(op, DIST, "origin", 1002.0)
    assert asked == [] and item(cloud)["groups"] == [] and cloud.cf_sent == []


def test_a_new_operation_folder_is_named_durably_in_its_parent_before_the_request_is_sent(cloud, monkeypatch):
    """At CloudFront's boundary: the artifact's new folder named durably in the state folder first."""
    op, real = operation(), route.edge_check.send
    check = handoff_suite.made_then_synced(monkeypatch, route.STATE / op.ident, route.STATE)
    monkeypatch.setattr(route.edge_check, "send", lambda *args: check() or real(*args))
    assert route.move(op, DIST, "origin", 1002.0)[0] == "progress" and len(cloud.cf_sent) == 1


def test_a_check_before_a_send_that_ends_at_the_bound_authorizes_and_sends_nothing(cloud):
    op, now = operation(), {"t": 0.0}
    with route.bound(900.0, lambda: now["t"], "the CloudFront passes"):
        with pytest.raises(route.Bound):
            route.move(op, DIST, "origin", 1002.0, before_send=lambda: now.update(t=900.0))
    assert item(cloud)["groups"] == [] and cloud.cf_sent == []


def test_a_coordinator_that_moved_before_the_authorization_sends_nothing(cloud):
    op = operation()
    cloud.items["edge#route"]["version"] = {"N": str(op.version + 1)}
    with pytest.raises(route.Busy, match="before its request group's attempt"):
        route.move(op, DIST, "origin", 1002.0)
    assert cloud.cf_sent == []
