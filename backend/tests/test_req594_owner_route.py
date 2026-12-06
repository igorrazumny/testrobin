"""REQ-594 step 6 part 5: the owner's route (the owner's contract section 4b, v .17), on the owner suite's own world
(backend/tests/test_req594_owner.py, which is near the size a code file may have): the leave, its way up and its
witness, the back, the retry. deploy/aws/lifecycle/owner.py is loaded as it is."""
import copy
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_route", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
owner, World, run, phase, bare = suite.owner, suite.World, suite.run, suite.phase, suite.bare
leave, back, return_to_alb = suite.leave, suite.back, suite.return_to_alb


def test_the_way_back_asked_of_an_app_that_is_awake_and_unchanged_is_still_proved_and_opened():
    """A leave and a back are taken from awake too, also when the bound task is still the one that runs: each proves and
    opens it again (v .17)."""
    w = World()
    return_to_alb(w, 3, 3)
    gates = [c for c in w.calls if c[0] == "gate"]
    assert phase(w) == "awake" and w.state["back_seen"] == 3 and w.state["route"] == "alb" and w.state["goal"] is None
    assert [g[1] for g in gates] == ["open", "open"] and gates[0][2] > 1 and not [c for c in w.calls if c[0] == "scale"]
    calls = len(w.calls)
    assert run(w)[1]["state"] == "idle" and len(w.calls) == calls      # asked once, done once


@pytest.mark.parametrize("task, desired", [(True, 0), (True, 2), (False, 2)])
def test_the_way_back_stops_like_every_task_phase_when_the_service_wants_another_count(task, desired):
    """The desired count belongs to the way up's checks too: with a task there the service must want one, and a task
    is started only when none is there and none is wanted. v .17: the leave is latched at once (2b, before the service
    is read); after that nothing is written or sent while the count is another."""
    w = World()
    if not task:
        w.task = None
    leave(w, 3)
    w.desired = desired
    owner.step(w)
    assert w.state["route"] == "leaving" and w.calls == []
    before = copy.deepcopy(w.state)
    for _ in range(3):
        got = owner.step(w)
        assert got["state"] == "stopped" and "somebody else changed it" in got["text"] and w.state == before and w.calls == []
    w.desired = 1 if task else 0
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 3 and not w.app["closed"]


def commit(w, seq, token):
    """The edge tool's commit C of the owner's current generation, for the direct its token names (rule 3)."""
    w.want["route"] = {"kind": "commit", "seq": seq, "epoch": "e1", "gen": w.state.get("route_gen", 0), "for": token["seq"], "token": token, "old": False}


@pytest.mark.parametrize("own", [True, False])
def test_a_commit_under_route_direct_is_seen_for_the_owners_own_token_and_refused_for_another(own):
    """Rule 3 (v .18): under direct nothing waits. A commit of the owner's own token is seen, and nothing happens; one
    that names another token is refused. Either way its watermark moves, so no commit stays unseen, and nothing is sent
    or bound."""
    w = World()
    token = copy.deepcopy(w.state["prepared"]) if own else dict(copy.deepcopy(w.state["prepared"]), start="s9")
    commit(w, 4, token)
    before = owner.route_state(copy.deepcopy(w.state))
    run(w)
    assert w.calls == [] and w.state["commit_seen"] == 4 and w.state["done"][-1]["what"] == ("commit seen" if own else "commit refused")
    assert {k: v for k, v in w.state.items() if k not in ("commit_seen", "done")} == {k: v for k, v in before.items() if k not in ("commit_seen", "done")}


@pytest.mark.parametrize("route", ["alb", "leaving"])
def test_a_commit_under_route_alb_or_leaving_is_refused_and_its_watermark_moves(route):
    """Rule 3: a commit that arrives under alb or leaving is seen and refused; it never waits there."""
    w = World()
    token = copy.deepcopy(w.state["prepared"])
    if route == "leaving":
        leave(w, 1)
        run(w)
    else:
        w.state.update(route="alb", prepared=None)
    commit(w, 4, token)
    run(w)
    assert w.state["commit_seen"] == 4 and w.state["done"][-1]["what"] == "commit refused" and w.state["route"] == route


def test_a_first_preparation_from_alb_publishes_the_origin_name_for_the_bound_task():
    """D2 (v .17): under alb the origin name is left alone, but a direct's first preparation publishes it for the bound
    task before it proves and opens; the token then names that process."""
    w = World()
    w.state.update(route="alb", prepared=None)
    w.alb, w.name = True, ("parked", None)
    w.want["route"] = {"kind": "direct", "seq": 1, "epoch": "e1", "gen": 0, "old": False}
    run(w)
    assert w.state["route"] == "prepared" and w.name == ("live", w.task["address"]) and ("mover", ("live", w.task["address"]), False) in w.calls
    assert (w.state["prepared"]["task"], w.state["prepared"]["start"]) == (w.task["arn"], w.task["start"])


def test_a_replacement_during_a_first_preparation_from_alb_is_published_before_it_is_proved():
    """route_after (v .17, D2): under alb with route work under way, the way up of a new process publishes first; the
    name is the new process's before the token names it."""
    w = World()
    w.state.update(route="alb", prepared=None)
    w.alb, w.name = True, ("parked", None)
    w.want["route"] = {"kind": "direct", "seq": 1, "epoch": "e1", "gen": 0, "old": False}
    assert owner.step(w)["state"] == "progress" and phase(w) == "publishing" and w.name == ("parked", None)
    w.replace()
    run(w)
    assert w.state["route"] == "prepared" and w.state["prepared"]["task"] == w.task["arn"] and w.name == ("live", w.task["address"])


MALFORMED = {   # 4b, the migration (v .17): an ABSENT member reads as its default; a PRESENT one that is malformed is Unreadable
    "a leaving without its since": {"route": "leaving", "route_gen": 1, "prepared": None, "leaving": {"seq": 1, "gen": 1, "epoch": "e1", "retry": 0}},
    "a leaving whose since is a boolean": {"route": "leaving", "route_gen": 1, "prepared": None, "leaving": {"seq": 1, "gen": 1, "epoch": "e1", "since": True, "retry": 0}},
    "a leaving without its retry": {"route": "leaving", "route_gen": 1, "prepared": None, "leaving": {"seq": 1, "gen": 1, "epoch": "e1", "since": 1.0}},
    "a leaving outside route leaving": {"leaving": {"seq": 1, "gen": 1, "epoch": "e1", "since": 1.0, "retry": 0}},
    "route leaving without its leaving": {"route": "leaving", "prepared": None},
    "a token under alb": {"route": "alb"},
    "a halt outside phase halted": {"halt": {"kind": "count-refused", "count": 1, "op": "op1", "at": 1.0, "after": 0}},
    "a route work of another purpose": {"route_work": {"purpose": "dance", "seq": 1, "gen": 0, "epoch": "e1"}},
    "a route of another name": {"route": "sideways"},
    "a generation that is no whole number": {"route_gen": -1},
}


PROOF = {"target": ["live", "18.117.5.1"], "revision": 9, "claim": "c" * 32, "id": "/change/C9", "confirmed": "insync", "version": 20}


@pytest.mark.parametrize("stored", ["none", "another address", "not confirmed in sync"])
def test_v19_no_token_or_witness_is_written_without_the_movers_whole_proof_for_the_bound_address(stored):
    """v .19: the awake that ends a way up writes a token or the witness only with the name's evidence for the bound
    address (name_proof's rules); a preparation without it is voided; a CURRENT leave without it stays owed, its work kept."""
    w = World()
    name = {"none": None, "another address": dict(PROOF, target=["live", "18.117.5.9"]), "not confirmed in sync": dict(PROOF, confirmed="sent")}[stored]
    base = dict(owner.route_state(dict(w.state, route="alb", prepared=None)), phase="opening", name=name)
    work = {"purpose": "prepare", "seq": 3, "gen": 0, "epoch": "e1"}
    voided = owner.arrive(dict(base, route_work=work), 1000.0)
    assert voided["route"] == "alb" and voided["prepared"] is None and voided["route_work"] is None and voided["done"][-1]["what"] == "route work voided"
    assert owner.arrive(dict(base, route_work=work, name=PROOF), 1000.0)["prepared"]["name"] == {"revision": 9, "claim": "c" * 32, "id": "/change/C9"}
    leaving = dict(base, route="leaving", route_gen=1, leaving={"seq": 4, "gen": 1, "epoch": "e1", "since": 900.0, "retry": 0}, goal={"kind": "leave", "seq": 4, "since": 900.0},
                   route_work={"purpose": "leave", "seq": 4, "gen": 1, "epoch": "e1"})
    owed = owner.arrive(leaving, 1000.0)
    assert owed["left"] is None and owed["route_work"] == leaving["route_work"] and owed["done"][-1]["what"] == "leave owed"
    assert owner.arrive(dict(leaving, name=PROOF), 1000.0)["left"]["name"] == {"revision": 9, "claim": "c" * 32, "id": "/change/C9"}


@pytest.mark.parametrize("what", list(MALFORMED))
def test_a_route_member_of_another_form_stops_the_step_before_anything_is_written_or_sent(what):
    w = World()
    w.state.update(MALFORMED[what])
    w.want["sleep"] = 1
    state, version = copy.deepcopy(w.state), w.version
    got = owner.step(w)
    assert got["state"] == "stopped" and (w.state, w.version, w.calls) == (state, version, []), what


def test_the_way_backs_goal_keeps_its_beginning_when_it_is_taken_up_again():
    """v .17: a leave's goal keeps the latch's time (leaving.since) across starts that were never launched."""
    w = World()
    w.want["sleep"] = 5
    run(w)
    assert phase(w) == "waiting"
    leave(w, 1)
    w.task, w.desired, w.scale_mode = None, 0, ["unsent", "unsent"]
    run(w)
    first = w.state["goal"]["since"]
    assert bare(w.state["goal"]) == {"kind": "leave", "seq": 1} and first == w.clock == w.state["leaving"]["since"] and phase(w) == "waiting"
    w.clock += 40
    run(w)                                               # taken up again by its goal; the start is never launched a second time
    assert w.state["goal"]["since"] == first and ("scale", 1) not in w.calls
    run(w)
    assert phase(w) == "awake" and w.state["goal"] is None and w.calls.count(("scale", 1)) == 1
