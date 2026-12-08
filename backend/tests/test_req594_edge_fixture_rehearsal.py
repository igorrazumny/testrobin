"""REQ-594 step 6 part 5: make edge-fixture's REHEARSAL run (the edge contract v .6, sections 12.1 and 12.4;
deploy/aws/edge_fixture_run.py --create --rehearsal, its --remove and --waive under the edge tool's lock, the trials'
refusal). On the fixture suite's stand-in aws (test_req594_edge_fixture_run.Aws) and a stand-in of the edge tool's
pieces (its lock, the machine, the reconciliation and the joint reading). TC-REQ-594-94."""
import copy
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

from backend.tests import test_req594_edge_fixture_run as suite
from backend.tests.test_req594_edge_fixture_run import world  # noqa: F401  - the suite's stand-in, as a fixture here

run = suite.run
ROOT = Path(__file__).resolve().parents[2]
MACHINE = "ab" * 32
_spec = importlib.util.spec_from_file_location("edge_shapes_for_fixture_rehearsal", ROOT / "deploy" / "aws" / "edge_shapes.py")
shapes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shapes)


class Edge:
    """The edge tool's pieces a rehearsal run asks for."""
    TERMINAL = ("released", "done", "cancelled")

    class Unreadable(Exception):
        pass

    class Refused(Exception):
        pass

    class Busy(Exception):
        pass

    def __init__(self):
        self.locks, self.route, self.inhibit, self.reconciled, self.other_holds, self.unsettled = [], None, None, 0, False, False

    def machine(self):
        return MACHINE

    def take_lock(self):
        if self.other_holds:
            raise self.Busy("another edge operation runs on this machine (its lock is held); nothing was changed")
        self.locks.append("taken")
        return os.open(os.devnull, os.O_RDONLY)

    def reconcile(self):
        self.reconciled += 1
        if self.unsettled:
            raise self.Unreadable("the acquisition stays without a known outcome")
        return []

    def joint(self):
        return (1 if self.route else 0, self.route), (1 if self.inhibit else 0, self.inhibit)


@pytest.fixture
def edge(monkeypatch):
    e = Edge()
    monkeypatch.setattr(run, "_EDGE", [e])
    return e


def go(world, capsys, *argv):
    return suite.go(world, capsys, *argv)


def made(world, capsys, edge):
    code, out = go(world, capsys, "--create", "--rehearsal")
    assert code == 0, out
    return suite.record(world)


def changes_after(world, mark):
    return world.changes()[mark:]


def test_create_rehearsal_makes_the_exact_profile_with_the_runs_own_header_recorded_once(world, capsys, edge):
    state = made(world, capsys, edge)
    assert state["kind"] == "rehearsal" and state["machine"] == MACHINE and re.fullmatch(r"[0-9a-f]{40}", state["header"]) and state["created"]
    res, n = state["resources"], run.names(state["run"])
    d = world.dists[res["distribution"]["id"]]["config"]
    wanted = run.shape_.rehearsal_intended(n, res["url"]["host"], res["oac"]["id"], state["header"])
    assert run.shape_.rehearsal_differs(wanted, d) == [] and d["Aliases"] == {"Quantity": 0} and d["WebACLId"] == ""
    origins = {o["Id"]: o for o in d["Origins"]["Items"]}
    assert origins["testrobin-alb"]["DomainName"] == res["url"]["host"] and origins["testrobin-alb"]["CustomHeaders"]["Items"][0]["HeaderValue"] == state["header"]
    assert origins["testrobin-wake"]["OriginAccessControlId"] == res["oac"]["id"]
    code, out = go(world, capsys, "--create", "--rehearsal")            # a rerun resumes the same run with the same header
    assert code == 0 and suite.record(world)["header"] == state["header"] and suite.record(world)["run"] == state["run"]


def test_each_create_refuses_a_record_of_the_other_kind(world, capsys, edge):
    made(world, capsys, edge)
    code, out = go(world, capsys, "--create")
    assert code == 1 and "is of a rehearsal run" in out
    world.state.write_text(json.dumps(dict(suite.record(world), kind="fixture")))
    code, out = go(world, capsys, "--create", "--rehearsal")
    assert code == 1 and "is of a fixture run" in out


def test_remove_holds_the_edge_lock_settles_reads_the_snapshot_journals_retiring_first_then_removes(world, capsys, edge):
    state = made(world, capsys, edge)
    world.fail["cloudfront update-distribution"] = [suite.said("AccessDenied", "UpdateDistribution")]    # the first mutation fails
    code, out = go(world, capsys, "--remove")
    assert code == 1 and edge.locks == ["taken"] and edge.reconciled == 1
    assert suite.record(world)["retiring"]                                   # journaled before the first mutation
    code, out = go(world, capsys, "--remove")                               # resumed: no admission again, the recorded teardown states
    assert code == 0 and "REMOVED" in out and "resumes its removal" in out and edge.reconciled == 1 and edge.locks == ["taken", "taken"]
    assert world.mine()["dists"] == [] and suite.record(world)["removed"]


@pytest.mark.parametrize("blocker, said", [("inhibit", "inhibitor is set for this run"), ("route", "held by operation"), ("unsettled", "does not read settled"),
                                           ("origin shape", "not exactly the recorded alb configuration"), ("lock", "another edge operation runs")])
def test_a_removal_does_not_start_while_the_rehearsal_may_still_need_it(world, capsys, edge, blocker, said):
    state = made(world, capsys, edge)
    if blocker == "inhibit":
        edge.inhibit = {"inhibit": True, "run": state["run"], "operation": "f" * 32}
    elif blocker == "route":
        edge.route = {"phase": "alb", "id": "a" * 32, "bound": {"rehearsal": state["run"]}}
    elif blocker == "unsettled":
        edge.unsettled = True
    elif blocker == "lock":
        edge.other_holds = True
    else:                                                                    # left at the origin shape by the rehearsal
        dist = world.dists[state["resources"]["distribution"]["id"]]
        dist["config"] = shapes.to_origin(copy.deepcopy(dist["config"]))
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and said in out and changes_after(world, mark) == [] and not suite.record(world).get("retiring")


def test_another_runs_inhibitor_or_operation_does_not_stop_this_runs_removal(world, capsys, edge):
    made(world, capsys, edge)
    edge.inhibit = {"inhibit": True, "run": "ffffffff", "operation": "f" * 32}
    edge.route = {"phase": "alb", "id": "a" * 32, "bound": {"rehearsal": "ffffffff"}}
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "REMOVED" in out


def test_a_removal_resumed_after_the_delete_finishes_and_one_after_a_drift_mutates_nothing(world, capsys, edge):
    state = made(world, capsys, edge)
    world.fail["lambda remove-permission"] = [suite.said("AccessDeniedException", "RemovePermission")]     # refused: definitive
    code, out = go(world, capsys, "--remove")
    assert code == 1 and suite.record(world)["retiring"] and world.mine()["dists"] == []          # the distribution was deleted already
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "REMOVED" in out


def test_a_drift_during_the_teardown_is_refused_and_nothing_is_mutated(world, capsys, edge):
    state = made(world, capsys, edge)
    world.fail["cloudfront delete-distribution"] = [suite.said("AccessDenied", "DeleteDistribution")]       # refused: definitive
    code, out = go(world, capsys, "--remove")
    assert code == 1 and suite.record(world)["retiring"]
    dist = world.dists[state["resources"]["distribution"]["id"]]
    assert dist["config"]["Enabled"] is False
    dist["config"]["Origins"]["Items"][0]["CustomHeaders"]["Items"][0]["HeaderValue"] = "f" * 40       # changed elsewhere
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "drift during the teardown" in out and changes_after(world, mark) == []


def test_waive_of_a_rehearsal_run_holds_the_edge_lock_too(world, capsys, edge):
    made(world, capsys, edge)
    code, out = go(world, capsys, "--waive", "1")
    assert code == 1 and edge.locks == ["taken"]                          # refused (no such open request), under both locks


def test_the_trials_refuse_a_rehearsal_run(world, capsys, edge, monkeypatch):
    made(world, capsys, edge)
    spec = importlib.util.spec_from_file_location("edge_fixture_trials_for_rehearsal", ROOT / "deploy" / "aws" / "edge_fixture_trials.py")
    trials = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trials)
    monkeypatch.setattr(trials.run_, "STATE", world.state)
    monkeypatch.setattr(trials.run_.aws_, "aws", world.aws)
    for argv in (["--unmapped"], ["--map"]):                                # each refuses on its own
        assert trials.main(argv) == 1, argv
        assert "REHEARSAL run" in capsys.readouterr().out, argv
