"""REQ-594 step 6 part 5: the edge tool's held paths (deploy/aws/edge_commands.py's --hold, --held-update, --release,
--back-guard and --shape-of; the contract v .4, section 2; the code design v3, section 8): setup-edge.sh's
build, --switch, --without-wake and the legacy DNS --back hold edge#route for their whole run under the shell's own
lock on fd 9, and send their update of the distribution as an attempt of that record. The table's stand-in holds the
coordinator and plays the distribution; the shell's side is test_req574_edge_script.py's. TC-REQ-594-93."""
import contextlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("edge_route_commands_suite_h", HERE / "test_req594_edge_route_commands.py")
commands_suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(commands_suite)
cmd, route, Rig, traces, suite, check_suite = (commands_suite.cmd, commands_suite.route, commands_suite.Rig, commands_suite.traces,
                                               commands_suite.suite, commands_suite.check_suite)
DIST, BOUND = commands_suite.DIST, commands_suite.BOUND


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path, traces.activated(suite.World()))


@contextlib.contextmanager
def under_the_shells_lock():
    """fd 9 open on the edge lock and locked, as setup-edge.sh's edge_lock leaves it for its helpers; whatever this
    process had on fd 9 (pytest's own capture may) is kept aside and put back."""
    try:
        saved = os.dup(9)
    except OSError:
        saved = None
    fd = route.take_lock()
    os.dup2(fd, 9)
    os.close(fd)
    try:
        yield
    finally:
        if saved is None:
            os.close(9)
        else:
            os.dup2(saved, 9)
            os.close(saved)


def built(rig, tmp_path, comment="TestRobin app edge (REQ-574 phase A), rebuilt"):
    """setup-edge.sh's dist.json: the configuration as read with one field changed."""
    config = dict(rig.t.dist["config"], Comment=comment)
    path = tmp_path / f"dist-{len(comment)}.json"
    path.write_text(json.dumps(config))
    return path, config


def test_a_hold_is_one_fresh_held_record_named_by_its_selector_and_a_rerun_takes_the_same_one(rig):
    ident = cmd.hold("build", BOUND, "igor", 1000.0)
    item, sel = rig.item(), route.STATE / "hold-build.id"
    assert (item["id"], item["phase"], item["direction"]) == (ident, "held", "held: build") and sel.read_text() == ident
    assert oct(os.stat(sel).st_mode & 0o777) == "0o600" and not list(route.STATE.glob("hold-build.id.*.part"))
    assert cmd.hold("build", BOUND, "igor", 1001.0) == ident and rig.item()["version"] == item["version"]      # the same record
    with pytest.raises(route.Busy, match=f"held by operation {ident}"):
        cmd.hold("back", BOUND, "igor", 1002.0)                     # another path's hold is refused, never adopted
    with pytest.raises(route.Refused, match="no held path's name"):
        cmd.hold("../x", BOUND, "igor", 1003.0)


def test_a_hold_is_refused_while_a_route_operation_holds_the_coordinator(rig):
    op = route.acquire("origin", BOUND, "igor", 1004.0)
    with pytest.raises(route.Busy, match=f"held by operation {op.ident}"):
        cmd.hold("build", BOUND, "igor", 1005.0)


def test_a_held_update_is_one_stored_authorized_request_and_the_release_closes_its_group_by_reading(rig, tmp_path):
    ident = cmd.hold("build", BOUND, "igor", 1000.0)
    path, config = built(rig, tmp_path)
    assert cmd.held_update(ident, DIST, "E1", str(path), BOUND, 1001.0)[0] == "accepted"
    member = route.groups_of(rig.item()["groups"])[0]["members"][0]
    assert rig.t.cf_sent == [("E1", config)] and json.loads(Path(member["artifact"]).read_text()) == config
    assert cmd.release_held(ident, BOUND, 1002.0).item["phase"] == "released" and rig.item()["phase"] == "released"
    assert route.groups_of(rig.item()["groups"])[0]["closed"].startswith("another ETag read")


def test_a_held_update_against_a_moved_etag_is_refused_and_nothing_is_sent(rig, tmp_path):
    ident = cmd.hold("build", BOUND, "igor", 1000.0)
    path, _ = built(rig, tmp_path)
    outcome, detail = cmd.held_update(ident, DIST, "E0", str(path), BOUND, 1001.0)
    assert outcome == "refused" and "not E0" in detail and rig.t.cf_sent == [] and rig.item()["groups"] == []


def test_a_rerun_after_a_lost_update_sends_the_stored_request_again_not_the_changed_checkout(rig, tmp_path):
    ident = cmd.hold("build", BOUND, "igor", 1000.0)
    first, config = built(rig, tmp_path)
    rig.t.cf_script = ["lost"]
    assert cmd.held_update(ident, DIST, "E1", str(first), BOUND, 1001.0)[0] == "unknown"
    with pytest.raises(route.Busy, match="not settled"):
        cmd.release_held(ident, BOUND, 1002.0)                       # the same ETag: the group stays open, the hold too
    changed, _ = built(rig, tmp_path, comment="a checkout changed between the runs")
    assert cmd.held_update(ident, DIST, "E1", str(changed), BOUND, 1003.0)[0] == "replayed"
    assert [sent[1] for sent in rig.t.cf_sent] == [config, config]  # the stored bytes, both times
    assert cmd.release_held(ident, BOUND, 1004.0).item["phase"] == "released"


def test_a_release_is_only_a_held_paths(rig):
    op = route.change(route.acquire("origin", BOUND, "igor", 1000.0), "origin", 1001.0, ("claimed",))
    with pytest.raises(route.Busy, match="not a held path's"):
        cmd.release_held(op.ident, BOUND, 1002.0)
    with pytest.raises(route.Refused, match="not a held path's"):
        cmd.held_update(op.ident, DIST, "E1", "/nonexistent", BOUND, 1003.0)


def test_the_legacy_back_is_allowed_without_an_owner_or_with_a_quiet_alb_and_the_alb_shape_only(rig, monkeypatch):
    assert cmd.back_guard(DIST) is None                              # quiet alb, the alb shape, Deployed
    rig.t.dist["config"] = route.shapes.to_origin(rig.t.dist["config"])
    assert "make setup-edge ARGS=--to-alb" in cmd.back_guard(DIST)
    rig.t.dist["config"] = check_suite.config()
    rig.w.state.update(route="direct", route_gen=0, prepared=None)
    assert "route direct" in cmd.back_guard(DIST)
    monkeypatch.setattr(route, "owner_state", lambda: (None, None))
    assert cmd.back_guard(DIST) is None                              # no active owner: the --back's own checks


def test_the_forms_run_only_under_the_shells_lock_and_a_release_on_its_own_takes_the_lock_itself(rig, capsys):
    assert rig.main("--hold", "build") == 1 and rig.said("only under the shell's edge lock")
    with under_the_shells_lock():
        assert rig.main("--hold", "build") == 0
        ident = capsys.readouterr().out.strip()
        assert rig.item()["id"] == ident and rig.item()["phase"] == "held"
        assert rig.main("--back-guard") == 0
    assert rig.main("--release", ident) == 0 and rig.item()["phase"] == "released"
    held = route.take_lock()
    try:
        assert rig.main("--release", ident) == 1 and rig.said("another edge operation runs")
    finally:
        os.close(held)


def test_the_shape_of_a_configuration_file_is_read_without_a_lock(rig, tmp_path, capsys):
    for config, shape in ((check_suite.config(), "alb"), (route.shapes.to_origin(check_suite.config()), "origin"), ({"x": 1}, "other")):
        (tmp_path / "c.json").write_text(json.dumps(config))
        assert rig.main("--shape-of", str(tmp_path / "c.json")) == 0 and capsys.readouterr().out.strip() == shape
    assert rig.main("--shape-of", str(tmp_path / "absent.json")) == 0 and capsys.readouterr().out.strip() == "other"


def test_a_released_hold_is_never_taken_again_and_a_later_build_closes_the_earlier_group_by_reading(rig, tmp_path):
    first = cmd.hold("build", BOUND, "igor", 1000.0)
    path, _ = built(rig, tmp_path)
    assert cmd.held_update(first, DIST, "E1", str(path), BOUND, 1001.0)[0] == "accepted"
    again, config = built(rig, tmp_path, comment="the next build")
    etag = rig.t.dist["etag"]
    assert cmd.held_update(first, DIST, etag, str(again), BOUND, 1002.0)[0] == "accepted"            # the first group closed by reading
    groups = route.groups_of(rig.item()["groups"])
    assert [g["etag"] for g in groups] == ["E1", etag] and groups[0]["closed"].startswith("another ETag read") and rig.t.cf_sent[-1] == (etag, config)
    cmd.release_held(first, BOUND, 1003.0)
    second = cmd.hold("build", BOUND, "igor", 1004.0)
    assert second != first and rig.item()["id"] == second and rig.item()["phase"] == "held"
