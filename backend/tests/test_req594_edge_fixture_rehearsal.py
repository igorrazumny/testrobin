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


# --- v .7, section 12.7 -------------------------------------------------------

@pytest.mark.parametrize("entry", [("--remove",), ("--waive", "1"), ("--create", "--rehearsal")])
@pytest.mark.parametrize("machine", ["cd" * 32, None])
def test_a_record_of_another_machine_or_of_none_is_refused_before_anything_is_read_of_aws(world, edge, capsys, monkeypatch, entry, machine):
    """A copied record removed the distribution under the second machine's locks only."""
    made(world, capsys, edge)
    if machine is None:
        world.state.write_text(json.dumps({k: v for k, v in suite.record(world).items() if k != "machine"}))
    else:
        monkeypatch.setattr(edge, "machine", lambda: machine)
    before, calls = world.state.read_text(), len(world.calls)
    code, out = go(world, capsys, *entry)
    assert code == 1 and "another machine" in out and "nothing was read of AWS" in out
    assert len(world.calls) == calls and world.state.read_text() == before and len(world.mine()["dists"]) == 1


def test_a_resumed_removal_on_another_machine_is_refused_too_and_status_says_whose_record_it_is(world, edge, capsys, monkeypatch):
    made(world, capsys, edge)
    world.fail["cloudfront update-distribution"] = [suite.said("AccessDenied", "UpdateDistribution")]
    assert go(world, capsys, "--remove")[0] == 1 and suite.record(world)["retiring"]
    monkeypatch.setattr(edge, "machine", lambda: "cd" * 32)
    before, mark = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "another machine" in out and world.state.read_text() == before and changes_after(world, mark) == []
    code, out = go(world, capsys, "--status")
    assert code == 0 and "THIS RECORD IS OF ANOTHER MACHINE" in out


def drift_after_disable(world, monkeypatch, change):
    read, changed = run.distribution, []

    def after_disable(ident):
        d = world.dists.get(ident)
        if d and not changed and not d["config"]["Enabled"]:
            change(d)
            d["etag"] = "E77"
            changed.append(ident)
        return read(ident)
    monkeypatch.setattr(run, "distribution", after_disable)
    return changed


@pytest.mark.parametrize("change", [lambda d: d["config"].update(Comment="Changed by another operator"),
                                    lambda d: d["config"].update(Aliases={"Quantity": 1, "Items": ["x.example.com"]})])
def test_a_change_after_the_disable_is_drift_and_the_fresh_etag_deletes_nothing(world, edge, capsys, monkeypatch, change):
    """The polling read checked only Deployed and disabled, and its ETag then deleted."""
    state = made(world, capsys, edge)
    changed = drift_after_disable(world, monkeypatch, change)
    code, out = go(world, capsys, "--remove")
    ident = state["resources"]["distribution"]["id"]
    assert code == 1 and "drift during the teardown" in out and changed == [ident] and world.mine()["dists"] == [ident]
    assert not [c for c in world.changes() if c[1] == "delete-distribution"]


def test_a_reading_that_names_another_id_supplies_no_delete(world, edge, capsys, monkeypatch):
    state = made(world, capsys, edge)
    read = run.distribution

    def another_id(ident):
        got = read(ident)
        return got if got is None or got[2].get("Enabled") else got[:5] + ("EOTHER",)
    monkeypatch.setattr(run, "distribution", another_id)
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "drift during the teardown" in out and len(world.mine()["dists"]) == 1


@pytest.mark.parametrize("cut", [("distribution",), ("distribution", "arn"), ("distribution", "domain"), ("distribution", "arn", "domain")])
def test_a_create_interrupted_before_its_identity_was_journaled_is_established_first_and_then_removed(world, edge, capsys, cut):
    """Both interruption points (before the id, and between the id and its ARN and
    domain): the removal journaled retiring, then raised KeyError, and --create refused the retiring record."""
    state = made(world, capsys, edge)
    whole = dict(state["resources"]["distribution"])
    del state["created"]
    if cut == ("distribution",):
        del state["resources"]["distribution"]
    else:
        for member in cut[1:]:
            del state["resources"]["distribution"][member]
    world.state.write_text(json.dumps(state))
    world.fail["cloudfront update-distribution"] = [suite.said("AccessDenied", "UpdateDistribution")]      # stop right after retiring
    code, out = go(world, capsys, "--remove")
    kept = suite.record(world)
    assert code == 1 and kept["retiring"] and {k: kept["resources"]["distribution"][k] for k in ("id", "arn", "domain", "reference")} == {k: whole[k] for k in ("id", "arn", "domain", "reference")}
    code, out = go(world, capsys, "--remove")
    assert code == 0 and "REMOVED" in out and world.mine()["dists"] == []


@pytest.mark.parametrize("member, value", [("arn", "arn:aws:cloudfront::000000000000:distribution/EOTHER"), ("domain", "dother.cloudfront.net")])
def test_a_conflicting_identity_leaves_the_retirement_unstarted_and_the_creates_recovery_available(world, edge, capsys, member, value):
    state = made(world, capsys, edge)
    state["resources"]["distribution"][member] = value
    world.state.write_text(json.dumps(state))
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and f"its {member}" in out and not suite.record(world).get("retiring") and changes_after(world, mark) == []


def test_an_answered_create_whose_distribution_is_not_listed_is_never_taken_for_never_created(world, edge, capsys):
    state = made(world, capsys, edge)
    ident = state["resources"]["distribution"]["id"]
    del state["created"], state["resources"]["distribution"]
    world.state.write_text(json.dumps(state))
    gone = world.dists.pop(ident)
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "not taken for never created" in out and not suite.record(world).get("retiring") and changes_after(world, mark) == []
    world.dists[ident] = gone
    assert go(world, capsys, "--create", "--rehearsal")[0] == 0                # not retiring: the create's own recovery still works


def test_a_recorded_id_that_does_not_read_and_the_other_evidence_that_does_not_fit_start_no_retirement(world, edge, capsys):
    state = made(world, capsys, edge)
    ident = state["resources"]["distribution"]["id"]
    world.dists[ident]["config"]["CallerReference"] = "another"
    code, out = go(world, capsys, "--remove")
    assert code == 1 and not suite.record(world).get("retiring")
    del world.dists[ident]
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "does not read" in out and not suite.record(world).get("retiring")


def test_an_unanswered_create_that_made_nothing_yet_starts_no_retirement_and_once_waived_its_late_distribution_is_still_removed(world, edge, capsys):
    """An unanswered create and the fixture's waiver rules together: while the create can still arrive the run is not retiring; an operator's
    waiver lets the removal start (never created, never bound); the distribution it then makes late has no recorded id
    and goes by the fixture's own rule, not by a KeyError."""
    world.fail["cloudfront create-distribution"] = ["late"]
    assert go(world, capsys, "--create", "--rehearsal")[0] == 1 and world.mine()["dists"] == []
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "is unanswered and what it makes is not there" in out and "not retiring" in out and not suite.record(world).get("retiring")
    seq = [o["seq"] for o in suite.record(world)["ops"] if o["resource"] == "distribution" and o["kind"] == "create"][0]
    world.clock += run.WAIVE_AFTER + 1
    assert go(world, capsys, "--waive", str(seq))[0] == 0
    world.fail["lambda remove-permission"] = [suite.said("AccessDeniedException", "RemovePermission")]
    world.fail["lambda delete-function-url-config"] = [suite.said("AccessDeniedException", "DeleteFunctionUrlConfig")]
    code, out = go(world, capsys, "--remove")                      # retiring (never created); stopped behind the distribution's step
    assert suite.record(world)["retiring"] and "distribution" not in suite.record(world)["resources"]
    world.land()                                                     # the waived create arrives now
    assert len(world.mine()["dists"]) == 1
    for _ in range(3):
        code, out = go(world, capsys, "--remove")
    assert world.mine()["dists"] == [] and "KeyError" not in out


# --- v .8 -----------------------------------------------------------------------------

def retiring_with_a_late_distribution(world, capsys):
    """A waived create that arrives after the retirement began: (the late distribution's id)."""
    world.fail["cloudfront create-distribution"] = ["late"]
    assert go(world, capsys, "--create", "--rehearsal")[0] == 1
    seq = next(o["seq"] for o in suite.record(world)["ops"] if o["operation"] == "CreateDistribution")
    world.clock += run.WAIVE_AFTER + 1
    assert go(world, capsys, "--waive", str(seq))[0] == 0
    world.fail["lambda delete-function-url-config"] = [suite.said("AccessDeniedException", "DeleteFunctionUrlConfig")]
    assert go(world, capsys, "--remove")[0] == 1 and suite.record(world)["retiring"] and "distribution" not in suite.record(world)["resources"]
    world.land()
    late_id, = world.mine()["dists"]
    return late_id


def test_a_late_made_distributions_identity_is_recorded_before_any_change_and_a_change_after_its_disable_deletes_nothing(world, edge, capsys, monkeypatch):
    """With no recorded id the teardown's checks were skipped, and a fresh ETag of an
    edited distribution deleted it."""
    late_id = retiring_with_a_late_distribution(world, capsys)
    changed = drift_after_disable(world, monkeypatch, lambda d: d["config"].update(Comment="edited after disable"))
    durable, journal, mark = run.save_durable, [], len(world.changes())

    def journaled(state):                          # whole and fsynced, with the identity in it, before the first change
        journal.append((state["resources"].get("distribution", {}).get("id"), len(world.changes()) - mark))
        return durable(state)
    monkeypatch.setattr(run, "save_durable", journaled)
    code, out = go(world, capsys, "--remove")
    assert journal[:1] == [(late_id, 0)]
    kept = suite.record(world)["resources"]["distribution"]
    assert code == 1 and "drift during the teardown" in out and changed == [late_id] and late_id in world.dists
    assert kept["id"] == late_id and kept["arn"].endswith(late_id) and kept["reference"] == run.names(suite.record(world)["run"])["reference"]
    assert "made late by a waived create" in out and not [c for c in world.changes() if c[1] == "delete-distribution"]


@pytest.mark.parametrize("how", ["another form", "no host"])
def test_a_late_made_distribution_that_cannot_be_verified_is_kept_and_nothing_is_mutated(world, edge, capsys, how):
    late_id = retiring_with_a_late_distribution(world, capsys)
    if how == "another form":
        world.dists[late_id]["config"]["Origins"]["Items"][0]["CustomHeaders"]["Items"][0]["HeaderValue"] = "f" * 40
    else:
        state = suite.record(world)
        del state["resources"]["url"]["host"]
        world.state.write_text(json.dumps(state))
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "it is kept, nothing was mutated" in out and changes_after(world, mark) == [] and late_id in world.dists
    assert "distribution" not in suite.record(world)["resources"]


@pytest.mark.parametrize("member, value", [("reference", "different-recorded-reference"), ("id", "EOTHER")])
def test_a_recorded_identity_member_that_conflicts_is_never_replaced_by_the_live_one(world, edge, capsys, member, value):
    """A conflicting recorded caller reference was overwritten and the run retired."""
    state = made(world, capsys, edge)
    real = state["resources"]["distribution"]["id"]
    state["resources"]["distribution"][member] = value
    world.state.write_text(json.dumps(state))
    before, mark = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and world.state.read_text() == before and changes_after(world, mark) == [] and real in world.dists
    assert not suite.record(world).get("retiring")


def test_a_live_caller_reference_that_is_not_the_runs_is_named_even_when_the_record_holds_none_yet(world, edge, capsys):
    state = made(world, capsys, edge)
    ident = state["resources"]["distribution"]["id"]
    del state["resources"]["distribution"]["reference"]
    world.state.write_text(json.dumps(state))
    world.dists[ident]["config"]["CallerReference"] = "another"
    code, out = go(world, capsys, "--remove")
    assert code == 1 and "(its reference)" in out and not suite.record(world).get("retiring")


# --- v .9: an identity only from a complete reading -------------------------------------------

def incomplete(monkeypatch, member, value):
    read = run.read

    def reading(operation, missing, *args):
        answer = read(operation, missing, *args)
        if operation == "GetDistribution" and answer is not None:
            if member == "ETag":
                answer["ETag"] = value
            else:
                answer["Distribution"][member] = value
        return answer
    monkeypatch.setattr(run, "read", reading)


@pytest.mark.parametrize("member, value", [("DomainName", None), ("DomainName", ""), ("ARN", None), ("ARN", 7), ("Status", None), ("ETag", ""), ("DistributionConfig", None), ("Id", "")])
def test_a_late_made_distribution_read_incompletely_is_kept_and_nothing_is_adopted(world, edge, capsys, monkeypatch, member, value):
    """A null domain was journaled, matched null against null, and the distribution deleted."""
    ident = retiring_with_a_late_distribution(world, capsys)
    incomplete(monkeypatch, member, value)
    before, mark = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert (code, ident in world.dists, len(world.changes()) - mark) == (1, True, 0) and world.state.read_text() == before


@pytest.mark.parametrize("member, value", [("DomainName", None), ("ARN", "")])
@pytest.mark.parametrize("cut", [(), ("arn", "domain")])
def test_a_removal_starts_no_retirement_and_fills_nothing_from_an_incomplete_reading(world, edge, capsys, monkeypatch, member, value, cut):
    state = made(world, capsys, edge)
    for k in cut:
        del state["resources"]["distribution"][k]
    world.state.write_text(json.dumps(state))
    incomplete(monkeypatch, member, value)
    before, mark = world.state.read_text(), len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and world.state.read_text() == before and changes_after(world, mark) == [] and len(world.mine()["dists"]) == 1


def test_an_incomplete_reading_during_the_teardown_deletes_nothing(world, edge, capsys, monkeypatch):
    state = made(world, capsys, edge)
    world.fail["cloudfront delete-distribution"] = [suite.said("AccessDenied", "DeleteDistribution")]
    assert go(world, capsys, "--remove")[0] == 1 and suite.record(world)["retiring"]
    incomplete(monkeypatch, "DomainName", None)
    mark = len(world.changes())
    code, out = go(world, capsys, "--remove")
    assert code == 1 and changes_after(world, mark) == [] and len(world.mine()["dists"]) == 1
