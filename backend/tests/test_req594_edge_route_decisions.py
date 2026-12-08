"""REQ-594 step 6 part 5: the owner's decisions the edge tool's return reads (deploy/aws/edge_route.py; its contract v .4,
section 8 step 4 and section 6's witness): pure functions of the owner's state, on states made by the REAL owner on the
owner suite's own world. TC-REQ-594-93."""
import copy
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("edge_route_record_suite_d", HERE / "test_req594_edge_route_record.py")
record_suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(record_suite)
route = record_suite.route
traces_spec = importlib.util.spec_from_file_location("owner_traces_for_edge", HERE / "test_req594_owner_route_traces.py")
traces = importlib.util.module_from_spec(traces_spec)
traces_spec.loader.exec_module(traces)
World, run, leave, activated = traces.World, traces.run, traces.leave, traces.activated


def test_a_leave_latched_and_completed_is_latched_with_a_current_witness():
    w = World()                                          # route direct with a token
    leave(w, 5)
    run(w)
    assert route.leave_decision(w.state, 5, 0, "e1") == "latched" and route.witness_problem(w.state, 5) is None
    assert route.leave_decision(w.state, 6, 0, "e1") == "neither" and "not 6" in route.witness_problem(w.state, 6)


def test_a_leave_seen_at_a_genuinely_quiet_alb_is_quiet_and_nothing_else_is():
    w = activated(World())
    run(w)
    leave(w, 3)
    run(w)
    assert traces.last(w) == "nothing to leave" and route.leave_decision(w.state, 3, 0, "e1") == "quiet"
    assert route.leave_decision(w.state, 4, 0, "e1") == "neither"              # not read yet
    assert route.leave_decision(w.state, 3, 1, "e1") == "neither"              # another generation
    assert route.leave_decision(w.state, 3, 0, "e2") == "neither"              # another epoch
    goal = copy.deepcopy(w.state)
    goal["goal"] = {"kind": "wake", "since": 1.0}
    assert route.leave_decision(goal, 3, 0, "e1") == "neither"                 # a goal of any kind is no quiet alb
    opened = copy.deepcopy(w.state)
    opened["open"] = {"id": "op", "kind": "gate", "commands": [{"task": "t", "start": "s", "admission": "open", "seq": 9}]}
    assert route.leave_decision(opened, 3, 0, "e1") == "neither"


def test_a_definitive_halt_under_its_leaving_is_halted_and_an_unknown_one_is_not():
    w = traces.halted_leaving()
    assert route.leave_decision(w.state, 1, 0, "e1") == "halted" and "no witness" in route.witness_problem(w.state, 1)     # a halt has none
    unknown = copy.deepcopy(w.state)
    unknown["halt"] = None                               # halted, with no halt member: an operation's outcome unknown
    assert route.leave_decision(unknown, 1, 0, "e1") == "unknown"


@pytest.mark.parametrize("change, why", [
    (lambda s: s["left"].update(start="s9"), "another process"),
    (lambda s: s["left"].update(gen=0), "of generation 0"),
    (lambda s: s.update(route="alb", leaving=None, left=None), "no witness")])
def test_a_witness_that_is_not_current_says_why(change, why):
    w = World()
    leave(w, 5)
    run(w)
    state = copy.deepcopy(w.state)
    change(state)
    assert why in route.witness_problem(state, 5)


def test_a_state_of_another_form_is_neither_and_never_a_decision():
    w = World()
    state = copy.deepcopy(w.state)
    state["prepared"] = {"gen": 0}
    assert route.leave_decision(state, 1, 0, "e1") == "neither" and "not of its form" in route.witness_problem(state, 1)


class Names:
    name = "origin.app.testrobin.ai"

    def __init__(self, journal):
        self.journal = journal

    def load(self):
        return 20, self.journal


def test_route_status_reads_every_part_and_says_the_tokens_evidence_is_historical(monkeypatch):
    w = World()
    lines = []
    monkeypatch.setattr(route, "coordinator", lambda: (0, None))
    monkeypatch.setattr(route.edge_check, "find", lambda: "EXAMPLEDIST001")
    monkeypatch.setattr(route.edge_check, "read", lambda d: ("Deployed", "E1", {}))
    monkeypatch.setattr(route.shapes, "classify", lambda c: "origin")
    monkeypatch.setattr(route, "owner_state", lambda: (5, copy.deepcopy(w.state)))
    monkeypatch.setattr(route, "inhibitor", lambda: None)               # v .6: the inhibitor is said too
    code = route.route_status(lines.append, Names({"open": None, "published": {"rev": 12, "address": "18.117.5.1"}}))
    text = "\n".join(lines)
    assert code == 0 and "coordinator: none" in text and "shape origin, Deployed, ETag E1" in text and "route direct" in text
    assert "inhibitor: none (edge#inhibit does not exist)" in text
    assert "HISTORICAL (revision 8" in text and "the name now: published revision 12 at 18.117.5.1" in text


def test_route_status_says_a_part_it_cannot_read_unreadable_and_ends_with_1(monkeypatch):
    lines = []

    def broken():
        raise route.Unreadable("edge#route could not be read")
    monkeypatch.setattr(route, "coordinator", broken)
    monkeypatch.setattr(route.edge_check, "find", lambda: "EXAMPLEDIST001")
    monkeypatch.setattr(route.edge_check, "read", lambda d: ("Deployed", "E1", {}))
    monkeypatch.setattr(route.shapes, "classify", lambda c: "alb")
    bad = copy.deepcopy(World().state)
    bad["prepared"] = {"gen": 0}
    monkeypatch.setattr(route, "owner_state", lambda: (5, bad))
    assert route.route_status(lines.append, Names({"open": None, "published": {}})) == 1
    assert "coordinator: UNREADABLE" in "\n".join(lines) and "owner: UNREADABLE" in "\n".join(lines)
