"""REQ-594 step 6 part 5: the rehearsal's commands end to end (the edge contract v .6, section 12; edge_commands.py and
edge_executor.py with --rehearsal). The command suite's rig (test_req594_edge_route_commands.Rig) with the REAL owner.step
on the owner suite's World; the table's stand-in plays the THROWAWAY as its one distribution, while production's edge
stays at the load balancer for the owner's World (its public read keeps going through it). TC-REQ-594-94."""
import copy
import importlib.util
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("edge_commands_suite_for_rehearsal", HERE / "test_req594_edge_route_commands.py")
plan = load("edge_rehearsal_suite_for_commands", HERE / "test_req594_edge_rehearsal.py")
cmd, x, route, traces, suite = base.cmd, base.x, base.route, base.traces, base.suite
THROW, RUN = plan.THROW, plan.RUN


class RRig(base.Rig):
    """The rig with the rehearsal's binding: the stand-in's distribution is the throwaway, read and classified by its
    profile; production's binding is still there for production's commands."""

    def __init__(self, monkeypatch, tmp_path, world):
        super().__init__(monkeypatch, tmp_path, world)
        state = plan.record()
        self.profile = route.rehearsal_.Profile(state, route.shapes)
        self.t.dist = {"id": THROW, "arn": self.profile.arn, "domain": self.profile.domain, "etag": "E1", "status": "Deployed",
                       "config": copy.deepcopy(self.profile.alb)}
        view, production = route.Rehearsal(self.profile), dict(base.BOUND)
        self.rbound = dict(production, distribution=THROW, rehearsal=RUN, profile=self.profile.digest)

        def binding(identify=None, rehearsal=False):
            if rehearsal:
                route.PROFILE["now"] = view
                return dict(self.rbound)
            route.PROFILE["now"] = route.Production()
            return dict(production)
        monkeypatch.setattr(route, "binding", binding)
        monkeypatch.setitem(route.PROFILE, "now", route.Production())
        world.alb = True

    def wait(self, seconds):                     # production's edge never moves in a rehearsal
        self.clock += seconds
        self.w.clock += seconds
        self.w.alb = True
        if self.before_step:
            self.before_step()
        suite.run(self.w)

    def shape(self):
        return self.profile.classify(self.t.dist["config"])

    def inhibitor(self):
        return self.plain("edge#inhibit")


@pytest.fixture
def rig(monkeypatch, tmp_path):
    return RRig(monkeypatch, tmp_path, traces.activated(suite.World()))


def test_the_rehearsal_moves_the_throwaway_both_ways_with_the_real_owner_and_the_inhibitor_set_then_cleared(rig):
    r = rig
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    first = r.item()
    assert first["phase"] == "done" and first["bound"]["rehearsal"] == RUN and r.kinds() == ["direct", "commit"] and r.shape() == "origin"
    assert r.w.state["route"] == "direct" and r.inhibitor()["inhibit"] is True and r.inhibitor()["operation"] == first["id"]
    assert r.said("DONE: the route is direct")
    assert r.main("--to-alb", "--rehearsal") == 0, r.lines
    back = r.item()
    assert back["phase"] == "done" and back["id"] != first["id"] and r.kinds() == ["leave", "back"] and r.shape() == "alb"
    assert r.w.state["route"] == "alb" and r.w.state["back_done"]["seq"] == back["handoffs"][1]["seq"]
    i = r.inhibitor()
    assert i["inhibit"] is False and i["cleared_by"] == back["id"] and i["w"] == back["w"] and r.said("the inhibitor is CLEARED")
    assert [sent[1]["Origins"]["Quantity"] for sent in r.t.cf_sent] == [3, 2]      # the stand-in's one distribution, the throwaway, both ways
    assert all(t[0]["Update"]["Key"]["pk"]["S"] == "edge#route" for t in r.t.transactions if len(t) == 2)


def production_reads(monkeypatch):
    """Production's own distribution, at the alb shape: the stand-in plays the throwaway, so production reads its own."""
    monkeypatch.setattr(route.edge_check, "read", lambda d: ("Deployed", "E9", base.check_suite.config()))


def test_productions_to_origin_waits_while_the_inhibitor_is_set_and_writes_nothing(rig, monkeypatch):
    r = rig
    production_reads(monkeypatch)
    op = route.acquire("origin", dict(r.rbound), "igor", 1.0)
    route.change(op, "cancelled", 2.0, ("claimed",))                         # a rehearsal cancelled before its D: the inhibitor stays
    before = copy.deepcopy(r.t.items)
    stand_in = route.aws_.aws

    def reads_only(*args):                       # any write fails here at once: a missed refusal never runs on into a long watch
        assert not {"update-item", "put-item", "delete-item", "transact-write-items", "update-distribution"} & set(args), args[:3]
        return stand_in(*args)
    monkeypatch.setattr(route.aws_, "aws", reads_only)
    assert r.main("--to-origin") == 1 and r.said("inhibited by the rehearsal of run a1b2c3d4") and r.t.items == before, r.lines


def test_the_quiet_alb_no_op_of_to_alb_rehearsal_is_the_one_no_op_that_clears(rig):
    r = rig
    op = route.acquire("origin", dict(r.rbound), "igor", 1.0)
    route.change(op, "cancelled", 2.0, ("claimed",))
    assert r.inhibitor()["inhibit"] is True
    assert r.main("--to-alb", "--rehearsal") == 0, r.lines
    assert r.item()["handoffs"] == [] and r.t.cf_sent == [] and r.said("already at the load balancer") and r.inhibitor()["inhibit"] is False


def test_after_the_rehearsals_to_origin_productions_paths_leave_the_inhibitor_set(rig, monkeypatch):
    r = rig
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    held = r.inhibitor()
    production_reads(monkeypatch)
    assert r.main("--to-origin") == 1 and r.said("cannot take a direct"), r.lines      # the owner's route is the rehearsal's direct
    for passed in route.PAIRED:                                               # nothing of a production path is paired
        assert all(route.unresolved(route.Record(p.stem), passed) is None for p in route.STATE.glob("*.jsonl"))

    class Names:
        def load(self):
            return 20, {"open": None, "published": {"rev": 9, "address": r.w.task["address"]}}
    route.route_status(r.lines.append, Names())
    assert r.said("inhibitor: SET by the rehearsal of run a1b2c3d4") and r.inhibitor() == held


def test_a_rehearsal_begins_only_at_a_quiet_alb_and_otherwise_writes_nothing(rig):
    r = rig
    r.w.state["goal"] = {"kind": "wake", "seq": 1, "since": 1.0}
    assert r.main("--to-origin", "--rehearsal") == 1 and r.item() is None and r.inhibitor() is None


def test_an_unseen_sleep_is_refused_by_the_owner_at_alb_before_the_rehearsals_direct(rig):
    r = rig
    now = 5000.0
    r.w.clock = now
    r.t.items["intent#live"] = {"pk": {"S": "intent#live"}, "seq": {"N": "1"}, "wake_pending": {"N": "0"},
                                "op": route.rec.typed({"kind": "sleep", "at": now, "by": "igor", "id": "f" * 32, "force": False, "seq": 1})}
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    whats = [d.get("what") for d in r.w.state["done"]]
    assert "sleep refused" in whats and whats.index("sleep refused") < whats.index("direct taken")
    assert r.said("is not seen by the owner yet") and r.w.state["route"] == "direct" and r.w.state["sleep_seen"] == 1


def test_without_owner_never_goes_with_rehearsal(rig):
    assert rig.main("--to-alb", "--without-owner", "new", "--approved", "igor", "--rehearsal") == 1 and rig.item() is None


def test_a_delayed_legacy_two_item_sleep_after_the_direct_cannot_apply(rig, tmp_path):
    """The rollout's one case (section 12.3): an old producer's sleep without the fence, read before the rehearsal and
    arriving after its direct. Every intent advances intent#live's one sequence, so it fails its condition; before the
    direct it is the unseen sleep the owner refuses at alb (test_an_unseen_sleep_is_refused_by_the_owner_at_alb...)."""
    r = rig
    legacy = route.commands.transaction({"kind": "sleep", "at": 5000.0, "by": "old", "id": "c" * 32, "force": False}, 0, None, live=True)
    assert len(legacy) == 2                                                  # the two-item form, without the inhibitor's check
    path = tmp_path / "legacy.json"
    path.write_text(route.json.dumps(legacy))
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    outcome, detail = route.sent(path, 2)
    assert outcome == "cancelled" and detail == ["ConditionalCheckFailed", "None"]
    assert r.plain("intent#live")["op"]["kind"] == "commit" and r.w.state["route"] == "direct" and r.w.state["sleep_seen"] == 0


def test_productions_edge_check_trace_does_not_stop_a_rehearsal(rig, monkeypatch):
    monkeypatch.setattr(route.edge_check, "load", lambda: {"open": {"id": "x"}, "added": None, "done": []})
    assert rig.main("--to-origin", "--rehearsal") == 0, rig.lines


def test_a_rehearsal_does_not_begin_from_a_prepared_route(rig, monkeypatch):
    state = {"phase": "awake", "goal": None, "open": None, "carried": None}
    r = {"route": "prepared", "route_work": None, "leaving": None, "route_gen": 0}
    monkeypatch.setattr(cmd, "read_owner", lambda: (state, r))
    monkeypatch.setattr(cmd, "edge", lambda d: ("alb", "Deployed", "E1"))
    monkeypatch.setitem(route.PROFILE, "now", route.Rehearsal(rig.profile))
    verdict, why = cmd.origin_start(THROW)
    assert verdict == "no" and "begins only at the owner's quiet alb" in why


def test_rehearsal_goes_with_the_route_commands_and_never_with_without_owner():
    assert cmd.parse(["--to-origin", "--rehearsal"]) == {"command": "to-origin", "id": None, "rehearsal": True}
    assert cmd.parse(["--to-alb", "--retry", "--id", "a" * 32, "--rehearsal"])["rehearsal"] is True
    assert cmd.parse(["--route-status", "--rehearsal"]) == {"command": "status", "rehearsal": True}
    for argv in (["--to-alb", "--without-owner", "new", "--approved", "igor", "--rehearsal"], ["--hold", "x", "--rehearsal"], ["--rehearsal"]):
        with pytest.raises(ValueError):
            cmd.parse(argv)


def test_the_rehearsals_compensating_leg_settles_its_lost_request_by_the_profile_and_clears_at_its_end(rig, monkeypatch):
    """A rehearsal --to-origin whose first request is lost, then a token definitively not the direct's: the same record
    goes to its return leg, settles the open request toward the origin shape first (direction_of by the throwaway's
    profile), returns, and its done at a quiet alb clears the inhibitor with the id that set it."""
    r = rig
    r.t.cf_script, real = ["lost"], route.move

    def interrupted(*args, **kwargs):
        got = real(*args, **kwargs)
        if r.t.cf_sent:
            raise base.Crash("the first request toward the origin shape is unknown")
        return got
    monkeypatch.setattr(route, "move", interrupted)
    with pytest.raises(base.Crash):
        r.main("--to-origin", "--rehearsal")
    monkeypatch.setattr(route, "move", real)
    ident = r.item()["id"]
    assert r.w.state["route"] == "prepared" and r.shape() == "alb" and len(r.t.cf_sent) == 1
    monkeypatch.setattr(cmd, "token_of", lambda D, g, e: (("compensate", "the owner does not take the direct (the test's)"), ""))
    assert r.main("--to-origin", "--id", ident, "--rehearsal") == 1 and r.said("--to-origin did NOT complete")
    assert [r.profile.classify(sent[1]) for sent in r.t.cf_sent] == ["origin", "origin", "alb"] and r.shape() == "alb"
    assert r.item()["phase"] == "done" and r.inhibitor()["inhibit"] is False and r.inhibitor()["cleared_by"] == ident
