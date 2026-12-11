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


# --- v .7, section 12.7: the direct is tied to the sequence its admission read ----------

def legacy_sleep(tmp_path, seq=0, ident="c" * 32):
    path = tmp_path / f"legacy-{ident[:4]}.json"
    path.write_text(route.json.dumps(route.commands.transaction({"kind": "sleep", "at": 5000.0, "by": "old", "id": ident, "force": False}, seq, None, live=True)))
    return path


def after_the_admission(monkeypatch, act):
    """act(n) runs right after the n-th admission reading that found no unseen sleep: between that read and the direct."""
    read, passed = route.unseen_sleep, []

    def then_act(state, now):
        why, seq = read(state, now)
        if why is None:
            passed.append(seq)
            act(len(passed))
        return why, seq
    monkeypatch.setattr(route, "unseen_sleep", then_act)
    return passed


def voids(r):
    return [line for line in route.Record(r.item()["id"]).lines() if line["what"] == "handoff void"]


def test_a_legacy_sleep_landing_between_the_admission_and_the_direct_cancels_that_direct_and_is_seen_first(rig, tmp_path, monkeypatch):
    """The direct read the sequence again, overwrote the sleep and committed, and the owner
    stood at direct with sleep_seen 0 beside a successful sleep receipt."""
    r, path, sent = rig, legacy_sleep(tmp_path), []
    r.w.clock = 5000.0                                     # the owner's clock and the tool's agree: the sleep is within its window for both
    passed = after_the_admission(monkeypatch, lambda n: sent.append(route.sent(path, 2)[0]) if n == 1 else None)
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    assert sent == ["committed"] and r.plain("receipt#" + "c" * 32)["seq"] == 1
    whats = [d.get("what") for d in r.w.state["done"]]
    assert "sleep refused" in whats and whats.index("sleep refused") < whats.index("direct taken")      # seen and refused at alb, before any direct
    assert r.w.state["route"] == "direct" and r.w.state["sleep_seen"] == 1
    closed = voids(r)
    assert len(closed) == 1 and closed[0]["tied"] == 0 and r.said("tied to the intent#live sequence 0") and passed[0] == 0 and passed[-1] >= 1
    direct = [h for h in r.item()["handoffs"] if h["kind"] == "direct"]
    assert len(direct) == 1 and direct[0]["receipt"] != closed[0]["receipt"] and direct[0]["seq"] == passed[-1] + 1       # a fresh receipt, at the sequence judged
    assert len(route.attempts_of(route.Record(r.item()["id"]).lines(), closed[0]["receipt"])) == 1      # one transaction, never rebuilt


def test_a_direct_whose_answer_was_lost_and_that_applied_is_delivered_by_its_receipt_and_nothing_is_closed(rig, monkeypatch):
    r = rig
    after_the_admission(monkeypatch, lambda n: setattr(r.t, "tx_script", ["lost-applied"]) if n == 1 else None)
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    assert voids(r) == [] and r.kinds() == ["direct", "commit"] and r.w.state["route"] == "direct"


def test_a_direct_whose_answer_was_lost_and_that_was_overtaken_is_closed_only_after_its_receipt_was_looked_for(rig, tmp_path, monkeypatch):
    r, path = rig, legacy_sleep(tmp_path)
    r.w.clock = 5000.0

    def overtaken(n):
        if n == 1:
            assert route.sent(path, 2)[0] == "committed"       # the sleep lands; then the direct's own send gets no answer and applies nothing
            r.t.tx_script = ["lost"]
    after_the_admission(monkeypatch, overtaken)
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    closed = voids(r)
    lines = route.Record(r.item()["id"]).lines()
    outcomes = [line["outcome"] for line in lines if line["what"] == "handoff outcome" and line["receipt"] == closed[0]["receipt"]]
    assert len(closed) == 1 and outcomes[0] not in ("committed", "cancelled") and outcomes[-1] == "cancelled"
    assert len(route.attempts_of(lines, closed[0]["receipt"])) == 1 and r.w.state["route"] == "direct" and r.w.state["sleep_seen"] == 1


def test_a_restart_between_the_cancellations_outcome_and_the_closing_line_closes_the_payload_and_never_rebuilds_it(rig, tmp_path, monkeypatch):
    """resolve() answers ("live", None) there, and the ordinary path would rebuild the same
    payload at a newer sequence."""
    r, path = rig, legacy_sleep(tmp_path)
    r.w.clock = 5000.0
    after_the_admission(monkeypatch, lambda n: route.sent(path, 2) if n == 1 else None)
    real = route.closed

    def crash(op, logical, tied):
        raise KeyboardInterrupt("the process ends before the closing line")
    monkeypatch.setattr(route, "closed", crash)
    with pytest.raises(KeyboardInterrupt):
        r.main("--to-origin", "--rehearsal")
    ident = r.item()["id"]
    lines = route.Record(ident).lines()
    old = [line["logical"]["receipt"] for line in lines if line["what"] == "handoff"]
    assert len(old) == 1 and not [line for line in lines if line["what"] == "handoff void"] and route.tied_of(route.Record(ident), old[0]) == 0
    monkeypatch.setattr(route, "closed", real)
    assert r.main("--to-origin", "--id", ident, "--rehearsal") == 0, r.lines
    lines = route.Record(ident).lines()
    assert [line["receipt"] for line in lines if line["what"] == "handoff void"] == old and len(route.attempts_of(lines, old[0])) == 1
    direct = [h for h in r.item()["handoffs"] if h["kind"] == "direct"]
    assert len(direct) == 1 and direct[0]["receipt"] != old[0] and r.w.state["route"] == "direct" and r.w.state["sleep_seen"] == 1


def wake_at(r, tmp_path, n):
    seq = (r.plain("intent#live") or {}).get("seq", 0)
    path = tmp_path / f"wake-{n}.json"
    path.write_text(route.json.dumps(route.commands.transaction({"kind": "wake", "at": 5000.0 + r.clock, "by": "igor", "id": f"{n:032x}"}, seq, None, live=True)))
    assert route.sent(path, 2)[0] == "committed"


def test_other_intents_landing_twice_in_between_are_each_read_again_and_then_the_direct_goes(rig, tmp_path, monkeypatch):
    r = rig
    passed = after_the_admission(monkeypatch, lambda n: wake_at(r, tmp_path, n) if n <= 2 else None)
    assert r.main("--to-origin", "--rehearsal") == 0, r.lines
    assert len(voids(r)) == 2 and [v["tied"] for v in voids(r)] == passed[:2] and r.w.state["route"] == "direct"
    assert len({v["receipt"] for v in voids(r)} | {h["receipt"] for h in r.item()["handoffs"]}) == 4       # every payload its own receipt


def test_contention_without_end_stops_at_the_one_deadline_of_the_run(rig, tmp_path, monkeypatch):
    r = rig

    def always(n):
        assert n <= 30, "the run's one deadline never came"
        r.clock += 100.0                               # each round takes its time; the bound is the run's, not the round's
        r.w.clock += 100.0
        wake_at(r, tmp_path, n)
    passed = after_the_admission(monkeypatch, always)
    assert r.main("--to-origin", "--rehearsal") != 0
    assert r.said("PENDING") and r.clock <= x.WATCH_SECONDS + 100.0 and len(passed) <= x.WATCH_SECONDS / 100.0 + 1
    assert r.kinds() == [] and r.w.state["route"] != "direct" and len(passed) - 1 <= len(voids(r)) <= len(passed) and len(voids(r)) >= 5


def test_productions_direct_is_not_tied_and_keeps_its_successor_at_a_new_sequence(monkeypatch, tmp_path):
    rig, seen = base.Rig(monkeypatch, tmp_path, traces.activated(suite.World())), []
    real = route.handoff

    def watched(*args, **kwargs):
        seen.append(kwargs.get("at_seq"))
        return real(*args, **kwargs)
    monkeypatch.setattr(route, "handoff", watched)
    assert rig.main("--to-origin") == 0, rig.lines
    assert seen and all(s is None for s in seen)


# --- v .7, section 12.7: every printed command selects its binding ------

def printed(lines):
    """Every make setup-edge command in the tool's words, as its own parser reads it."""
    import re
    import shlex
    found = [m.group(1) for line in lines for m in re.finditer(r'make setup-edge ARGS="([^"]*)"', line)]
    return [(text, cmd.parse(shlex.split(text))) for text in found]


def interrupted_both_ways(r, flag):
    """--to-origin and --to-alb, each stopped once by an owner that stops reading (PENDING with its resume), then the
    wrong direction asked of the return leg, then finished: every command the tool printed on the way."""
    said, flags = [], list(flag)

    def blind():
        r.unreadable = 1
    r.before_step = blind
    assert r.main("--to-origin", *flags) != 0 and r.said("PENDING") and r.said("resume: make setup-edge"), r.lines
    ident = r.item()["id"]
    said += printed(r.lines)
    r.before_step, r.unreadable, r.lines[:] = None, 0, []
    assert r.main("--to-origin", "--id", ident, *flags) == 0, r.lines
    said += printed(r.lines)
    r.before_step, r.lines[:] = blind, []
    assert r.main("--to-alb", *flags) != 0 and r.said("PENDING") and r.said("resume: make setup-edge"), r.lines
    back = r.item()["id"]
    said += printed(r.lines)
    r.before_step, r.unreadable, r.lines[:] = None, 0, []
    assert r.main("--to-origin", "--id", back, *flags) == 1 and r.said("is on its return leg"), r.lines
    said += printed(r.lines)
    r.lines[:] = []
    assert r.main("--to-alb", "--id", back, *flags) == 0, r.lines
    return said + printed(r.lines), {ident, back}


def test_every_command_a_rehearsal_prints_selects_the_rehearsal_binding_when_parsed_again(rig):
    """PENDING printed a resume without --rehearsal, which selects production, whose binding
    then refuses the operation."""
    said, ids = interrupted_both_ways(rig, ("--rehearsal",))
    assert len(said) >= 3 and all(form.get("rehearsal") is True for _, form in said), said
    assert {form["command"] for _, form in said} >= {"to-origin", "to-alb"} and {form["id"] for _, form in said if form.get("id")} <= ids


def test_every_command_production_prints_selects_production(monkeypatch, tmp_path):
    said, ids = interrupted_both_ways(base.Rig(monkeypatch, tmp_path, traces.activated(suite.World())), ())
    assert len(said) >= 3 and not any(form.get("rehearsal") for _, form in said), said


def test_an_instruction_follows_the_operations_own_binding_and_a_rehearsal_is_never_sent_without_the_owner(rig):
    class Op:
        def __init__(self, bound):
            self.item, self.ident = {"bound": bound}, "a" * 32
    ours, production = Op(dict(rig.rbound)), Op(dict(base.BOUND))
    assert x.instruct("--to-alb --id " + "a" * 32, ours).endswith('--rehearsal"') and "--rehearsal" not in x.instruct("--to-alb --id " + "a" * 32, production)
    assert "--without-owner" not in x.no_owner_way("a" * 32, ours) and "a rehearsal never goes without the owner" in x.no_owner_way("a" * 32, ours)
    assert all(form.get("rehearsal") for _, form in printed([x.no_owner_way("a" * 32, ours), x.no_owner_way("new", ours)]))
    assert printed([x.no_owner_way("a" * 32, production)])[0][1]["command"] == "without-owner"


# --- v .8 -----------------------------------------------------------------------------

def test_no_direct_is_sent_once_the_runs_one_deadline_passed_during_the_last_admission(rig, tmp_path, monkeypatch):
    """The deadline bound only the admission's watch, and a direct went out after it."""
    r = rig

    def after_read(n):
        if n == 1:
            wake_at(r, tmp_path, n)
        elif n == 2:
            r.clock += x.WATCH_SECONDS + 1
            r.w.clock += x.WATCH_SECONDS + 1
    passed = after_the_admission(monkeypatch, after_read)
    sends = len(r.t.transactions)
    assert r.main("--to-origin", "--rehearsal") == 2 and r.said("PENDING") and r.said("--rehearsal"), r.lines
    assert len(passed) == 2 and r.clock > x.WATCH_SECONDS and "direct" not in r.kinds() and r.w.state["route"] != "direct"
    lines = route.Record(r.item()["id"]).lines()
    assert len([line for line in lines if line["what"] == "handoff"]) == 1            # the closed one only: no new payload after the deadline


def test_a_direct_whose_outcome_stays_unknown_ends_pending_with_a_resume_that_settles_it(rig, monkeypatch):
    """UNREADABLE, 'run the same command again', and that command then refused."""
    r = rig
    after_the_admission(monkeypatch, lambda n: setattr(r.t, "tx_script", ["lost"] * route.TRIES) if n == 1 else None)
    assert r.main("--to-origin", "--rehearsal") == 2, r.lines
    ident = r.item()["id"]
    assert r.said("PENDING") and not r.said("UNREADABLE") and r.inhibitor()["inhibit"] and r.item()["phase"] == "origin"
    said = [form for text, form in printed(r.lines) if form.get("id") == ident]
    assert said and all(form == {"command": "to-origin", "id": ident, "rehearsal": True} for form in said)
    attempts = [line for line in route.Record(ident).lines() if line["what"] == "handoff attempt"]
    r.lines[:] = []
    assert r.main("--to-origin", "--id", ident, "--rehearsal") == 0, r.lines            # the printed command: the frozen transaction settled first
    lines = route.Record(ident).lines()
    assert [line["path"] for line in lines if line["what"] in ("handoff attempt", "handoff attempt again")][:1] == [attempts[0]["path"]]
    assert len({line["path"] for line in lines if line["what"] in ("handoff attempt", "handoff attempt again") and line["receipt"] == attempts[0]["receipt"]}) == 1
    assert r.kinds() == ["direct", "commit"] and r.w.state["route"] == "direct"


def test_a_resumed_rehearsal_whose_direct_stays_unknown_is_pending_again(rig, monkeypatch):
    r = rig
    after_the_admission(monkeypatch, lambda n: setattr(r.t, "tx_script", ["lost"] * (2 * route.TRIES)) if n == 1 else None)
    assert r.main("--to-origin", "--rehearsal") == 2
    ident = r.item()["id"]
    r.lines[:] = []
    assert r.main("--to-origin", "--id", ident, "--rehearsal") == 2 and r.said("PENDING") and not r.said("UNREADABLE"), r.lines


# --- v .9 -----------------------------------------------------------------------------

def test_a_resumed_direct_is_not_sent_again_once_its_invocations_deadline_passed_while_it_was_resolved(rig, monkeypatch):
    """settle() resent the frozen direct before the command had made its deadline."""
    r = rig
    after_the_admission(monkeypatch, lambda n: setattr(r.t, "tx_script", ["lost"] * route.TRIES) if n == 1 else None)
    assert r.main("--to-origin", "--rehearsal") == 2
    ident, start, resolve = r.item()["id"], r.clock, route.resolve

    def slow_resolution(op, logical):
        outcome = resolve(op, logical)
        if logical["kind"] == "direct":
            assert outcome[0] == "live"
            r.clock += x.WATCH_SECONDS + 1
            r.w.clock += x.WATCH_SECONDS + 1
        return outcome
    monkeypatch.setattr(route, "resolve", slow_resolution)
    sent_before = len(r.t.transactions)
    r.lines[:] = []
    code = r.main("--to-origin", "--id", ident, "--rehearsal")
    assert r.clock > start + x.WATCH_SECONDS and (code, len(r.t.transactions) - sent_before, r.kinds()) == (2, 0, [])
    assert r.said("PENDING") and {"command": "to-origin", "id": ident, "rehearsal": True} in [form for _, form in printed(r.lines)]


def lose_the_leave(r, monkeypatch, times):
    original = route.handoff

    def lose_leave(op, kind, *args, **kwargs):
        if kind == "leave":
            r.t.tx_script = ["lost"] * times
        return original(op, kind, *args, **kwargs)
    monkeypatch.setattr(route, "handoff", lose_leave)


def test_an_unsettled_leave_is_pending_on_the_return_and_on_its_named_resume_with_the_operations_command(rig, monkeypatch):
    """--to-alb --id --rehearsal ended UNREADABLE with no command naming the operation."""
    r = rig
    assert r.main("--to-origin", "--rehearsal") == 0
    lose_the_leave(r, monkeypatch, 2 * route.TRIES)
    r.lines[:] = []
    assert r.main("--to-alb", "--rehearsal") == 2 and r.said("PENDING") and not r.said("UNREADABLE"), r.lines
    ident = r.item()["id"]
    assert r.item()["phase"] == "alb" and r.inhibitor()["inhibit"]
    assert {"command": "to-alb", "id": ident, "rehearsal": True} in [form for _, form in printed(r.lines)]
    assert [h["kind"] for h in route.pending_handoffs(route.resume(ident, r.rbound))] == ["leave"]
    r.lines[:] = []
    assert r.main("--to-alb", "--id", ident, "--rehearsal") == 2 and r.said("PENDING") and not r.said("UNREADABLE"), r.lines
    assert {"command": "to-alb", "id": ident, "rehearsal": True} in [form for _, form in printed(r.lines)]
    r.lines[:] = []
    assert r.main("--to-alb", "--id", ident, "--rehearsal") == 0, r.lines           # the answers come again: the same leave, settled as it was
    assert r.kinds().count("leave") == 1 and r.inhibitor()["inhibit"] is False


def test_productions_uncertain_handoff_keeps_its_own_result(monkeypatch, tmp_path):
    r = base.Rig(monkeypatch, tmp_path, traces.activated(suite.World()))
    original = route.handoff

    def lose_direct(op, kind, *args, **kwargs):
        if kind == "direct":
            r.t.tx_script = ["lost"] * route.TRIES
        return original(op, kind, *args, **kwargs)
    monkeypatch.setattr(route, "handoff", lose_direct)
    assert r.main("--to-origin") == 1 and r.said("UNREADABLE") and not r.said("PENDING"), r.lines


# --- v .10: a printed recovery command can settle what is outstanding ---------------------------

def halted_return(make, monkeypatch, tmp_path):
    """A return whose leave latched and halted, its retry taken, and the run stopped right before its frozen back is sent."""
    owner = suite.asleep_world()
    owner.scale_mode = ["refused"]
    r = make(monkeypatch, tmp_path, owner)
    return r, owner


def interrupted_before_the_back(r, monkeypatch, retry):
    send = route.sent

    def interrupt_back(path, *args):
        put = next((i["Put"] for i in route.json.loads(Path(path).read_text()) if "Put" in i), {})
        if put.get("Item", {}).get("kind", {}).get("S") == "back":
            raise KeyboardInterrupt
        return send(path, *args)
    monkeypatch.setattr(route, "sent", interrupt_back)
    with pytest.raises(KeyboardInterrupt):
        r.main(*retry)
    monkeypatch.setattr(route, "sent", send)


def test_a_retry_restarted_with_its_back_frozen_and_unsent_goes_on_through_the_return_and_settles_that_back(monkeypatch, tmp_path):
    """The restarted retry ended PENDING with the retry command again, which never sends a back."""
    r, owner = halted_return(RRig, monkeypatch, tmp_path)
    r.t.dist["config"] = copy.deepcopy(r.profile.origin)
    assert r.main("--to-alb", "--rehearsal") == 2
    ident = r.item()["id"]
    retry = ("--to-alb", "--retry", "--id", ident, "--rehearsal")
    assert r.said("--retry") and r.kinds() == ["leave"]
    interrupted_before_the_back(r, monkeypatch, retry)
    assert r.kinds() == ["leave", "retry"]
    frozen = [line["path"] for line in route.Record(ident).lines() if line["what"] == "handoff attempt"][-1]
    assert [h["kind"] for h in route.pending_handoffs(route.resume(ident, r.rbound))] == ["back"]
    r.lines[:] = []
    assert r.main(*retry) == 0, r.lines
    assert r.kinds() == ["leave", "retry", "back"] and r.inhibitor()["inhibit"] is False and r.said("goes on through the return")
    again = [line["path"] for line in route.Record(ident).lines() if line["what"] == "handoff attempt again"]
    assert again and set(again) == {frozen}                                   # the frozen back itself: no fresh retry, no new payload
    assert len([line for line in route.Record(ident).lines() if line["what"] == "handoff"]) == 3
