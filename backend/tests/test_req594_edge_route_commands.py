"""REQ-594 step 6 part 5: the edge tool's route commands end to end (deploy/aws/edge_commands.py and edge_executor.py; the
contract v .4, sections 7, 8, 8a and 9; the code design v3, section 7). The table's stand-in (backend/tests/edge_table.py)
holds edge#route, intent#live and the receipts, and plays the one distribution. The owner is the REAL owner.step on the
owner suite's World, whose wanted() reads intent#live through the REAL owner_world.wanted_of; every wait of the tool
steps the owner to rest, and the World's edge follows the distribution's shape. TC-REQ-594-93."""
import copy
import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import edge_table  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cmd = load("edge_commands_suite", HERE.parents[1] / "deploy" / "aws" / "edge_commands.py")
x, route = cmd.x, cmd.route
traces = load("owner_traces_for_edge_commands", HERE / "test_req594_owner_route_traces.py")
check_suite = load("edge_check_suite_for_edge_commands", HERE / "test_req594_edge_check.py")
owner_world = load("owner_world_for_edge_commands", HERE.parents[1] / "deploy" / "aws" / "lifecycle" / "owner_world.py")
suite = traces.suite
DIST = "EXAMPLEDIST001"
BOUND = {"account": "123456789012", "region": "us-east-2", "table": "testrobin-lifecycle", "distribution": DIST,
         "machine": hashlib.sha256(b"6A1B2C3D-0000-4000-8000-00000000ABCD").hexdigest()}


class Rig:
    """The stand-ins of one case: the table with the distribution, the owner's World, the tool's clock and its words."""

    def __init__(self, monkeypatch, tmp_path, world):
        self.t, self.w, self.clock, self.lines, self.nudges, self.unreadable, self.before_step, self.checks = edge_table.Table(), world, 0.0, [], 0, 0, None, 0
        config = check_suite.config()
        self.t.dist = {"id": DIST, "etag": "E1", "status": "Deployed", "config": config if world.alb else route.shapes.to_origin(config)}
        world.wanted = self.wanted
        m = monkeypatch
        m.setattr(route, "STATE", tmp_path / "edge_routes")
        m.setattr(route.aws_, "aws", self.t)                        # every read and once() of the tool
        m.setattr(route.commands.guard, "aws", self.trap)          # commands' own entry: never reached
        m.setattr(route, "owner_state", self.owner_state)
        m.setattr(route, "name_current", self.name_current)
        m.setattr(route, "door_problem", lambda: None)
        m.setattr(route, "wake_page", lambda get=None: None)
        m.setattr(route.origin_.served_, "check", self.served)
        m.setattr(route.edge_check, "find", lambda: DIST)
        m.setattr(route.edge_check, "load", lambda: {"open": None, "added": None, "done": []})
        m.setattr(route, "binding", lambda identify=None: dict(BOUND))
        m.setattr(route.commands, "nudge", self.nudge)

    def trap(self, *args):
        raise AssertionError(f"an AWS call outside the stand-ins: {args[:3]}")

    def nudge(self):
        self.nudges += 1

    def wanted(self):
        return owner_world.wanted_of(self.plain("intent#live") or {}, self.w.clock, traces.owner.Unreadable)

    def plain(self, pk):
        got = self.t.items.get(pk)
        return {k: route.rec.plain(v) for k, v in got.items()} if got else None

    def owner_state(self):
        if self.unreadable:
            raise route.Unreadable("the item app could not be read")
        return self.w.version, copy.deepcopy(self.w.state)

    def name_current(self, name, address, world=None):
        live = self.w.name == ("live", address) and (name or {}).get("revision") == self.w.name_rev
        return None if live else f"the name is {self.w.name} at revision {self.w.name_rev}, not live at {address} by {name}"

    def served(self, seen, guard=None):
        self.checks += 1
        if guard:                                                  # the real check guards each of its calls (v .5)
            guard()
        if self.on_served:
            self.on_served(self.checks)
        if guard:
            guard()
        seen.update(task=self.seen_task or self.w.task["arn"], address=self.w.task["address"])
        return 0

    on_served, seen_task = None, None

    def wait(self, seconds):
        self.clock += seconds
        self.w.clock += seconds
        self.w.alb = route.shapes.classify(self.t.dist["config"]) == "alb"
        if self.before_step:
            self.before_step()
        suite.run(self.w)

    def main(self, *argv):
        run = x.Run(by="igor", clock=lambda: 5000.0 + self.clock, steady=lambda: self.clock, wait=self.wait, out=self.lines.append)
        return cmd.main(list(argv), run=run)

    def item(self):
        return self.plain("edge#route")

    def kinds(self):
        return [h["kind"] for h in self.item()["handoffs"]]

    def shape(self):
        return route.shapes.classify(self.t.dist["config"])

    def said(self, text):
        return any(text in line for line in self.lines)


@pytest.fixture
def at_alb(monkeypatch, tmp_path):
    """The activation's shape: the owner awake at a quiet alb, the edge at the load balancer."""
    return Rig(monkeypatch, tmp_path, traces.activated(suite.World()))


@pytest.fixture
def at_direct(monkeypatch, tmp_path):
    """The owner committed to route direct with its token, the edge at the origin shape."""
    return Rig(monkeypatch, tmp_path, suite.World())


def test_to_origin_moves_the_edge_between_the_direct_and_the_commit_and_ends_done_at_route_direct(at_alb):
    r = at_alb
    assert r.main("--to-origin") == 0, r.lines
    c = r.item()
    assert c["phase"] == "done" and r.kinds() == ["direct", "commit"] and r.shape() == "origin" and len(r.t.cf_sent) == 1
    direct, commit = c["handoffs"]
    assert r.w.state["route"] == "direct" and r.w.state["prepared"]["seq"] == direct["seq"] == commit["for"] and commit["token"]["task"] == r.w.task["arn"]
    assert r.nudges == 2 and r.checks == 2 and r.said("DONE: the route is direct")      # a fresh served check before the move and before the commit


def test_to_alb_from_direct_returns_by_the_leave_its_witness_the_back_and_back_done(at_direct):
    r = at_direct
    assert r.main("--to-alb") == 0, r.lines
    c = r.item()
    assert c["phase"] == "done" and r.kinds() == ["leave", "back"] and r.shape() == "alb"
    leave, back = c["handoffs"]
    assert back["leave"] == leave["seq"] and back["gen"] == leave["gen"] + 1
    done = r.w.state["back_done"]
    assert r.w.state["route"] == "alb" and done["seq"] == back["seq"] and done["gen"] == r.w.state["route_gen"] == leave["gen"] + 2


def test_to_alb_at_a_quiet_alb_with_the_alb_shape_is_a_no_op_under_its_claim(at_alb):
    assert at_alb.main("--to-alb") == 0 and at_alb.item()["phase"] == "done" and at_alb.item()["handoffs"] == [] and at_alb.t.cf_sent == []
    assert at_alb.said("already at the load balancer")


def test_to_alb_at_a_quiet_alb_with_the_distribution_at_the_origin_shape_is_no_no_op_and_moves_it_back(at_alb):
    r = at_alb
    r.t.dist["config"] = route.shapes.to_origin(r.t.dist["config"])
    assert r.main("--to-alb") == 0, r.lines
    assert r.kinds() == ["leave"] and r.shape() == "alb" and r.said("at a quiet alb")


def test_to_origin_when_committed_with_the_origin_shape_is_a_no_op_under_its_claim(at_direct):
    assert at_direct.main("--to-origin") == 0 and at_direct.item()["phase"] == "done" and at_direct.item()["handoffs"] == [] and at_direct.t.cf_sent == []
    assert at_direct.said("already at the origin")


def test_a_start_the_owner_cannot_take_writes_nothing_at_all(at_alb):
    at_alb.w.state["phase"] = "halted"
    assert at_alb.main("--to-origin") == 1 and at_alb.item() is None and at_alb.said("cannot take a direct")


def test_a_start_from_another_shape_than_the_alb_one_writes_nothing_at_all(at_direct):
    at_direct.w.state.update(route="alb", prepared=None)       # the owner at alb, the edge at the origin shape
    assert at_direct.main("--to-origin") == 1 and at_direct.item() is None and at_direct.said("not the alb shape")


def test_pending_at_the_owners_bound_names_the_id_the_cancel_is_refused_and_the_same_id_completes(at_alb):
    r = at_alb
    r.w.service_fails = 10 ** 6                                 # the owner reads nothing, and takes nothing
    assert r.main("--to-origin") == 2
    ident = r.item()["id"]
    assert r.item()["phase"] == "origin" and r.kinds() == ["direct"] and r.said(f"--to-origin --id {ident}")
    assert cmd.x.WATCH_SECONDS - cmd.x.WATCH_EVERY <= r.clock < cmd.x.WATCH_SECONDS          # no wait begins that would end at the bound
    assert r.main("--cancel", ident) == 1 and r.said("never cancelled")
    r.w.service_fails = 0
    assert r.main("--to-origin", "--id", ident) == 0, r.lines
    assert r.item()["phase"] == "done" and r.kinds() == ["direct", "commit"] and r.w.state["route"] == "direct"


def test_a_lost_handoff_is_settled_by_the_rerun_with_the_same_payload_and_receipt(at_alb):
    r = at_alb
    r.t.tx_script = ["lost"] * route.TRIES
    assert r.main("--to-origin") == 1 and r.said("without a known outcome") and r.plain("intent#live") is None
    ident = r.item()["id"]
    first = [line["logical"]["receipt"] for line in route.Record(ident).lines() if line["what"] == "handoff"]
    assert r.main("--to-origin", "--id", ident) == 0, r.lines
    direct = r.item()["handoffs"][0]
    assert direct["receipt"] == first[0] and len(first) == 1 and r.kinds() == ["direct", "commit"]
    assert len([k for k in r.t.items if k.startswith("receipt#")]) == 2               # the direct's one receipt, and the commit's


def test_a_route_that_leaves_prepared_before_the_commit_is_taken_runs_the_compensating_leg(at_alb):
    r = at_alb

    def owner_changes(n):
        if n == 2:                                               # during the token's validation before the commit
            r.w.state.update(route="alb", prepared=None)
    r.on_served = owner_changes
    assert r.main("--to-origin") == 1, r.lines
    c = r.item()
    assert c["phase"] == "done" and r.kinds() == ["direct", "commit", "leave"] and r.shape() == "alb"
    assert r.said("compensating leg") and r.said("--to-origin did NOT complete") and r.w.state["route"] == "alb"
    assert r.w.state["commit_seen"] == c["handoffs"][1]["seq"]                          # the owner refused the commit itself


def test_a_commit_for_a_replaced_process_is_refused_by_the_owner_and_a_fresh_commit_for_the_new_token_follows(at_alb):
    r = at_alb
    replaced = []

    def replace():
        op = (r.plain("intent#live") or {}).get("op") or {}
        if op.get("kind") == "commit" and not replaced:
            replaced.append(r.w.task["arn"])
            r.w.replace()                                        # ECS replaces the task before the owner reads the commit
    r.before_step = replace
    assert r.main("--to-origin") == 0, r.lines
    commits = [h for h in r.item()["handoffs"] if h["kind"] == "commit"]
    assert r.kinds() == ["direct", "commit", "commit"] and commits[0]["token"]["task"] == replaced[0] != commits[1]["token"]["task"] == r.w.task["arn"]
    assert r.w.state["route"] == "direct" and r.w.state["prepared"]["task"] == r.w.task["arn"]


def test_a_served_check_that_saw_another_task_before_the_commit_is_pending_and_nothing_is_committed(at_alb):
    r = at_alb
    r.on_served = lambda n: setattr(r, "seen_task", "arn:aws:ecs:us-east-2:123456789012:task/testrobin/other") if n == 2 else None
    assert r.main("--to-origin") == 2 and r.said("cannot be validated now") and r.said("--to-alb --id")
    assert r.kinds() == ["direct"] and r.shape() == "origin" and r.w.state["route"] == "prepared"      # nothing sleeps under prepared
    assert r.said("the owner, read again after the check: phase awake, route prepared")              # v .5: read AFTER the check


def test_a_validation_whose_bound_passes_is_pending_and_says_the_owner_was_not_read_again(at_alb):
    """v .5 (section 7 step 4): the token's validation is bounded; past its bound nothing more is read."""
    r = at_alb
    r.on_served = lambda n: setattr(r, "clock", r.clock + x.WATCH_SECONDS) if n == 2 else None
    assert r.main("--to-origin") == 2 and r.said("its validation did not complete") and r.said("the owner was not read again after the check")
    assert r.kinds() == ["direct"] and not r.said("read again after the check: phase")


def test_the_cloudfront_passes_neither_authorize_nor_send_after_a_check_that_used_their_bound(at_alb):
    r = at_alb
    op = route.change(route.acquire("origin", BOUND, "test", 1000.0), "origin", 1001.0, ("claimed",))
    run = x.Run("test", clock=lambda: r.clock, steady=lambda: r.clock, wait=r.wait, out=r.lines.append)
    with pytest.raises(x.Pending, match="nothing more was read, authorized or sent"):
        x.cloudfront(run, op, DIST, "origin", before_send=lambda: setattr(r, "clock", float(x.DEPLOY_SECONDS)))
    assert r.t.cf_sent == [] and r.item()["groups"] == []


def test_the_decision_watch_begins_no_second_owner_read_at_its_bound(monkeypatch, tmp_path):
    w = suite.World()
    traces.leave(w, 5)
    traces.run(w)
    r = Rig(monkeypatch, tmp_path, w)
    op = route.change(route.acquire("alb", BOUND, "test", 1000.0), "alb", 1001.0, ("claimed",))
    calls, real = [], route.owner_state

    def read():
        calls.append(r.clock)
        got = real()
        r.clock = float(x.WATCH_SECONDS)
        return got
    monkeypatch.setattr(route, "owner_state", read)
    run = x.Run("test", clock=lambda: r.clock, steady=lambda: r.clock, wait=r.wait, out=r.lines.append)
    with pytest.raises(x.Pending, match="nothing more was read or asked"):
        run.until("the witness", lambda: x.decide(op, 5, 0, "e1"))
    assert calls == [0.0]


def test_a_direct_the_owner_refuses_runs_the_compensating_leg(at_alb):
    r = at_alb

    def reactivated():
        if ((r.plain("intent#live") or {}).get("op") or {}).get("kind") == "direct":
            r.w.state["epoch"] = "e2"                            # the owner was activated again before it read the direct
    r.before_step = reactivated
    assert r.main("--to-origin") == 1, r.lines
    assert r.kinds() == ["direct", "leave"] and r.item()["handoffs"][1]["epoch"] == "e2" and r.said("does not take it")
    assert r.item()["phase"] == "done" and r.w.state["route"] == "alb" and r.shape() == "alb"


@pytest.mark.parametrize("when", ["before the send", "before the back"])
def test_a_witness_that_goes_stale_holds_the_send_and_the_back_until_the_refreshed_one_is_current(at_direct, monkeypatch, when):
    r, sent_with, flipped = at_direct, [], []
    real_send, real_move = route.edge_check.send, route.move

    def send(distribution, etag, path):
        leave = [h for h in r.item()["handoffs"] if h["kind"] == "leave"][-1]
        sent_with.append(route.witness_problem(r.w.state, leave["seq"]))
        return real_send(distribution, etag, path)

    def flip():
        flipped.append(1)
        r.w.replace()                                            # ECS replaces the task, and the owner's next step rebinds:
        traces.owner.step(r.w)                                   # the witness of the old process is void

    def move(op, distribution, wanted, now, before_send=None, settle_only=False):
        if wanted == "alb" and not settle_only and not flipped and when == "before the send":
            flip()
        got = real_move(op, distribution, wanted, now, before_send, settle_only)
        if wanted == "alb" and not settle_only and not flipped and when == "before the back" and got[0] == "done":
            flip()
        return got
    monkeypatch.setattr(route.edge_check, "send", send)
    monkeypatch.setattr(route, "move", move)
    assert r.main("--to-alb") == 0, r.lines
    assert flipped and sent_with == [None] and r.kinds() == ["leave", "back"]
    assert r.w.state["back_done"]["seq"] == r.item()["handoffs"][1]["seq"] and r.w.state["back_done"]["task"] == r.w.task["arn"]


def test_a_halt_under_its_leave_is_pending_naming_retry_and_the_explicit_retry_completes_the_return(monkeypatch, tmp_path):
    w = suite.asleep_world()                                     # asleep under direct; the edge at the origin shape
    w.scale_mode = ["refused"]                                   # the leave's way up: its start is refused
    r = Rig(monkeypatch, tmp_path, w)
    assert r.main("--to-alb") == 2
    ident = r.item()["id"]
    assert r.w.state["phase"] == "halted" and r.w.state["halt"]["kind"] == "count-refused" and r.said(f"--to-alb --retry --id {ident}") and r.kinds() == ["leave"]
    assert r.main("--to-alb", "--id", ident) == 2 and r.kinds() == ["leave"]           # a plain rerun writes nothing new
    assert r.main("--to-alb", "--retry", "--id", ident) == 0, r.lines
    leave, retry, back = r.item()["handoffs"]
    assert r.kinds() == ["leave", "retry", "back"] and retry["leave"] == leave["seq"] and back["leave"] == leave["seq"]
    assert r.w.state["route"] == "alb" and r.w.state["back_done"]["seq"] == back["seq"] and r.w.state["leaving"] is None and r.shape() == "alb"


def test_a_retry_is_refused_without_a_definitive_halt_and_nothing_is_written(at_direct):
    r = at_direct
    assert r.main("--to-alb") == 0
    ident = r.item()["id"]
    assert r.main("--to-alb", "--retry", "--id", ident) == 1 and r.said("for a return leg") and r.kinds() == ["leave", "back"]


def test_without_the_owner_the_edge_returns_with_the_approval_recorded_and_the_recovery_completes_later(at_direct):
    r = at_direct
    r.unreadable = 1
    assert r.main("--to-alb", "--without-owner", "new", "--approved", "Owner, 2026-12-06") == 2, r.lines
    c = r.item()
    ident = c["id"]
    assert c["phase"] == "returned-without-owner" and c["approval"]["reference"] == "Owner, 2026-12-06" and c["handoffs"] == []
    assert r.shape() == "alb" and r.said("no back was written") and r.said(f"--to-alb --id {ident}")
    whats = [line["what"] for line in route.Record(ident).lines()]
    assert whats.index("approval") < whats.index("phase alb asked")                    # recorded before any effect
    assert r.main("--to-alb", "--id", ident) == 2 and r.said("still blocked")         # the owner still unreadable: nothing written
    r.unreadable = 0
    assert r.main("--to-alb", "--id", ident) == 0, r.lines
    assert r.kinds() == ["leave", "back"] and r.w.state["route"] == "alb" and r.w.state["back_done"]["seq"] == r.item()["handoffs"][1]["seq"]


def test_without_the_owner_is_refused_while_the_owner_can_take_the_leave(at_direct):
    assert at_direct.main("--to-alb", "--without-owner", "new", "--approved", "Owner") == 1 and at_direct.item() is None
    assert at_direct.said("the owner can take the leave now")


def test_an_adopted_interrupted_direct_is_fenced_and_the_leave_fences_the_rest(at_alb):
    r = at_alb
    r.t.tx_script = ["lost"] * route.TRIES
    assert r.main("--to-origin") == 1
    ident = r.item()["id"]
    assert r.main("--to-alb", "--id", ident) == 0, r.lines
    lines = route.Record(ident).lines()
    assert [line["kind"] for line in lines if line["what"] == "handoff fenced"] == ["direct"] and r.kinds() == ["leave"]
    assert r.item()["phase"] == "done" and r.plain("intent#live")["op"]["kind"] == "leave" and r.said("at a quiet alb")


class Crash(Exception):
    """A stop of the process between two durable steps."""


def crash_after_back(r, monkeypatch, then=None):
    """--to-alb until its back B is delivered, the owner's `then` (one step, or to rest), then a crash: the id."""
    real = x.deliver

    def interrupted(run, op, kind, epoch, gen, token=None, leave=None):
        got = real(run, op, kind, epoch, gen, token=token, leave=leave)
        if kind == "back":
            r.w.alb = r.shape() == "alb"
            if then:
                then(r.w)
            raise Crash("after the back")
        return got
    monkeypatch.setattr(x, "deliver", interrupted)
    with pytest.raises(Crash):
        r.main("--to-alb")
    monkeypatch.setattr(x, "deliver", real)
    return r.item()["id"]


@pytest.mark.parametrize("after", ["accepted", "completed"])
def test_a_rerun_after_its_back_was_accepted_or_completed_ends_by_back_done_with_no_new_handoff(at_direct, monkeypatch, after):
    """v .5, section 8 step 1a: the delivered back is read before any decision on the leave."""
    r = at_direct
    ident = crash_after_back(r, monkeypatch, traces.owner.step if after == "accepted" else suite.run)
    kinds = r.kinds()
    assert kinds == ["leave", "back"] and r.w.state["back_seen"] == r.item()["handoffs"][1]["seq"] and r.w.state["route"] == "alb"
    assert r.main("--to-alb", "--id", ident) == 0, r.lines
    assert r.item()["phase"] == "done" and r.kinds() == kinds and r.said(f"back_done {r.item()['handoffs'][1]['seq']}")


def test_after_back_done_a_distribution_that_left_the_alb_shape_is_refused_and_nothing_is_sent(at_direct, monkeypatch):
    """v .5, section 8 step 1a: done only with every group closed and the alb shape Deployed in one reading; the edge
    never moves the distribution after a back."""
    r = at_direct
    ident = crash_after_back(r, monkeypatch, suite.run)
    r.t.dist.update(etag="E9", config=route.shapes.to_origin(r.t.dist["config"]))          # changed by hand after the back
    sent = len(r.t.cf_sent)
    assert r.main("--to-alb", "--id", ident) == 1 and r.said("nothing is sent after a back")
    assert len(r.t.cf_sent) == sent and r.item()["phase"] == "alb"


def test_a_refused_back_is_read_first_then_the_witness_again_and_a_fresh_back_completes(at_direct, monkeypatch):
    r, real, replaced = at_direct, x.deliver, []

    def deliver(run, op, kind, epoch, gen, token=None, leave=None):
        if kind == "back" and not replaced:              # a replacement after the witness was read: the owner's witness is void
            replaced.append(1)
            r.w.replace()
            traces.owner.step(r.w)
        return real(run, op, kind, epoch, gen, token=token, leave=leave)
    monkeypatch.setattr(x, "deliver", deliver)
    assert r.main("--to-alb") == 0, r.lines
    backs = [h for h in r.item()["handoffs"] if h["kind"] == "back"]
    assert len(backs) == 2 and r.said(f"the owner refused the back {backs[0]['seq']}") and r.w.state["back_done"]["seq"] == backs[1]["seq"]
    assert [h["kind"] for h in r.item()["handoffs"]] == ["leave", "back", "back"]


def test_a_delivered_back_whose_owner_is_now_of_another_epoch_is_pending_and_nothing_is_written(at_direct, monkeypatch):
    r = at_direct
    ident = crash_after_back(r, monkeypatch)
    r.w.state["epoch"], kinds = "e9", r.kinds()
    assert r.main("--to-alb", "--id", ident) == 2 and r.said("not the back") and r.kinds() == kinds and r.item()["phase"] == "alb"


def lost_first_origin_request(r, monkeypatch):
    """--to-origin until its first request toward the origin shape is sent and lost (the distribution still at the alb
    shape, ETag E1, the group open), then a crash: the operation's id."""
    r.t.cf_script, real = ["lost"], route.move

    def interrupted(*args, **kwargs):
        got = real(*args, **kwargs)
        if r.t.cf_sent:
            raise Crash("the first request toward the origin shape is unknown")
        return got
    monkeypatch.setattr(route, "move", interrupted)
    with pytest.raises(Crash):
        r.main("--to-origin")
    monkeypatch.setattr(route, "move", real)
    assert r.w.state["route"] == "prepared" and r.shape() == "alb" and len(r.t.cf_sent) == 1
    return r.item()["id"]


def test_an_adoption_over_a_lost_request_toward_the_origin_sends_it_again_in_its_own_leg_then_returns(at_alb, monkeypatch):
    """v .5, section 4: the open group settled in the leg that authorized it, before the adopting write."""
    r = at_alb
    ident = lost_first_origin_request(r, monkeypatch)
    assert r.main("--to-alb", "--id", ident) == 0, r.lines
    assert [route.shapes.classify(sent[1]) for sent in r.t.cf_sent] == ["origin", "origin", "alb"] and r.kinds() == ["direct", "leave", "back"]
    whats = [line["what"] for line in route.Record(ident).lines()]
    assert whats.index("group attempt", whats.index("group attempt") + 1) < whats.index("phase alb asked")
    assert r.item()["phase"] == "done" and r.shape() == "alb"


def test_the_compensating_leg_over_a_lost_request_toward_the_origin_sends_it_again_in_its_own_leg_first(at_alb, monkeypatch):
    r = at_alb
    ident = lost_first_origin_request(r, monkeypatch)
    monkeypatch.setattr(cmd, "token_of", lambda D, g, e: (("compensate", "the owner does not take the direct (the test's)"), ""))
    assert r.main("--to-origin", "--id", ident) == 1 and r.said("--to-origin did NOT complete")
    whats = [line["what"] for line in route.Record(ident).lines()]
    assert whats.index("group attempt", whats.index("group attempt") + 1) < whats.index("phase alb asked")
    assert [route.shapes.classify(sent[1]) for sent in r.t.cf_sent] == ["origin", "origin", "alb"] and r.shape() == "alb"


def test_an_adoption_whose_origin_preflight_does_not_hold_is_pending_in_the_origin_leg_and_to_origin_resumes(at_alb, monkeypatch):
    r = at_alb
    ident = lost_first_origin_request(r, monkeypatch)
    monkeypatch.setattr(route, "door_problem", lambda: "the task's security group does not hold exactly the origin door for 8443")
    assert r.main("--to-alb", "--id", ident) == 2 and r.said("stays in its origin leg")
    assert r.item()["phase"] == "origin" and r.kinds() == ["direct"] and len(r.t.cf_sent) == 1
    monkeypatch.setattr(route, "door_problem", lambda: None)
    assert r.main("--to-origin", "--id", ident) == 0, r.lines
    assert r.item()["phase"] == "done" and r.shape() == "origin" and r.kinds() == ["direct", "commit"]


def test_without_the_owner_over_a_lost_request_toward_the_origin_is_pending_and_only_observes_its_closure(at_alb, monkeypatch):
    r = at_alb
    ident = lost_first_origin_request(r, monkeypatch)
    r.unreadable = 1
    args = ("--to-alb", "--without-owner", ident, "--approved", "Owner, 2026-12-06")
    assert r.main(*args) == 2 and r.said("not sent again without an owner to prove its token")
    assert r.item()["phase"] == "origin" and len(r.t.cf_sent) == 1
    r.t.dist.update(etag="E7", config=route.shapes.to_origin(r.t.dist["config"]))    # the lost request applied late: another ETag
    assert r.main(*args) == 2 and r.item()["phase"] == "returned-without-owner" and r.shape() == "alb"
    assert [route.shapes.classify(sent[1]) for sent in r.t.cf_sent] == ["origin", "alb"]


def test_a_leave_hidden_by_a_later_intent_before_the_owner_read_it_is_pending_said_as_such(at_direct):
    r = at_direct

    def wake_over_the_leave():
        live = r.plain("intent#live") or {}
        if (live.get("op") or {}).get("kind") == "leave":       # make wake writes before the owner reads the leave
            seq = live["seq"] + 1
            r.t.items["intent#live"] = dict(r.t.items["intent#live"], seq={"N": str(seq)}, wake_pending={"N": "1"},
                                            op=route.rec.typed({"kind": "wake", "seq": seq, "at": 5000.0, "by": "igor", "id": "e" * 32}))
    r.before_step = wake_over_the_leave
    assert r.main("--to-alb") == 2 and r.said("was written after it") and r.kinds() == ["leave"]
    assert r.w.state["route"] == "direct"                                              # never latched, never inferred


def test_a_second_executor_is_refused_while_the_lock_is_held(at_alb):
    held = route.take_lock()
    try:
        assert at_alb.main("--to-origin") == 1 and at_alb.said("another edge operation runs") and at_alb.item() is None
    finally:
        os.close(held)


@pytest.mark.parametrize("argv", [["--to-origin"], ["--to-alb", "--retry", "--id", "a" * 32], ["--to-alb", "--without-owner", "new", "--approved", "Owner, 2026-12-06"],
                                  ["--cancel", "b" * 32], ["--route-status"]])
def test_setup_edge_hands_every_route_form_whole_to_the_tool_before_it_reads_anything(tmp_path, argv):
    fake = tmp_path / "python3"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    fake.chmod(0o755)
    script = HERE.parents[1] / "deploy" / "aws" / "setup-edge.sh"
    got = subprocess.run(["bash", str(script), *argv], capture_output=True, text=True, timeout=30, env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)})
    assert got.returncode == 0 and got.stdout.splitlines() == ["-I", str(script.parent / "edge_commands.py"), *argv], got.stderr


@pytest.mark.parametrize("argv", [[], ["--to-alb", "--retry"], ["--to-origin", "--id"], ["--to-alb", "--without-owner", "new"],
                                  ["--to-alb", "--without-owner", "new", "--approved", " "], ["--cancel"], ["--status"]])
def test_any_other_form_is_refused_before_anything_is_read(at_alb, argv, capsys):
    assert at_alb.main(*argv) == 1 and at_alb.t.calls == [] and "usage:" in capsys.readouterr().out
