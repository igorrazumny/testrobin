"""REQ-594 step 6 part 5: the route's failure traces 18 to 46 (the owner's contract, section 4b, v .18), the owner's part
of each on the owner suite's own world (backend/tests/test_req594_owner.py). The edge tool's part of a trace (its
writes, receipts and CloudFront) is its own suite's; here the edge tool is the writer of the intents, and `w.alb` says
where it has put the edge. deploy/aws/lifecycle/owner.py is loaded as it is. TC-REQ-594-92."""
import copy
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_traces", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
owner, World, run, phase = suite.owner, suite.World, suite.run, suite.phase
leave, back, return_to_alb, late, unanswered = suite.leave, suite.back, suite.return_to_alb, suite.late, suite.unanswered
WORLD_FILE = HERE.parents[1] / "deploy" / "aws" / "lifecycle" / "owner_world.py"


def activated(w):
    """The activation's shape (the adapter's section 9): route alb and none of 4b's other members; the edge at the
    load balancer."""
    for key in ("route_gen", "prepared"):
        w.state.pop(key, None)
    w.state["route"], w.alb = "alb", True
    return w


def intent(w, kind, seq, gen=None, epoch="e1", **more):
    """The edge tool's route intent of the new form, of the owner's current generation unless another is given."""
    w.want["route"] = {"kind": kind, "seq": seq, "epoch": epoch, "gen": w.state.get("route_gen", 0) if gen is None else gen, "old": False, **more}


def prepared(w, d=1):
    """From the activation's alb: a direct D taken and its preparation completed (route prepared, a token)."""
    intent(w, "direct", d)
    run(w)
    assert w.state["route"] == "prepared" and w.state["prepared"]["seq"] == d and phase(w) == "awake", (phase(w), w.state.get("why"))
    return w


def committed(w, c=2):
    """From prepared: the edge moved to the origin, then the commit of the owner's own token taken and completed."""
    w.alb = False
    intent(w, "commit", c, token=copy.deepcopy(w.state["prepared"]), **{"for": w.state["prepared"]["seq"]})
    run(w)
    assert w.state["route"] == "direct" and phase(w) == "awake", (phase(w), w.state.get("why"))
    return w


def routed(w):
    return owner.route_state(copy.deepcopy(w.state))


def shape(w):
    """The route's members and the goal, as the owner reads them."""
    return {key: routed(w).get(key) for key in ROUTE}


def last(w):
    return w.state["done"][-1]["what"]


ROUTE = ("route", "route_gen", "route_work", "prepared", "leaving", "left", "goal")


def test_18_a_sleep_under_a_completed_preparation_is_refused_and_nothing_is_closed_parked_or_stopped():
    w = prepared(activated(World()))
    calls = len(w.calls)
    w.want["sleep"] = 1
    run(w)
    assert phase(w) == "awake" and last(w) == "sleep refused" and w.state["sleep_seen"] == 1 and w.calls[calls:] == [] and not w.app["closed"]


def test_19_a_replacement_under_prepared_is_published_proved_and_opened_and_only_the_new_tokens_commit_is_taken():
    w = prepared(activated(World()))
    old = copy.deepcopy(w.state["prepared"])
    w.replace()
    run(w)
    token = w.state["prepared"]
    assert w.state["route"] == "prepared" and (token["task"], token["start"], token["seq"]) == (w.task["arn"], w.task["start"], 1) and w.name == ("live", w.task["address"])
    assert any(d["what"] == "prepared" for d in w.state["done"]) and not w.app["closed"]
    intent(w, "commit", 2, token=old, **{"for": 1})
    run(w)
    assert last(w) == "commit refused" and w.state["route"] == "prepared"
    committed(w, 3)
    assert w.state["commit_seen"] == 3 and w.state["prepared"] == token


@pytest.mark.parametrize("route", ["prepared", "direct"])
def test_20_a_back_with_no_completed_current_leave_is_refused_and_a_valid_return_refuses_the_stale_commit(route):
    w = prepared(activated(World()))
    if route == "direct":
        committed(w)
    before = shape(w)
    intent(w, "back", 5, leave=1)
    run(w)
    assert last(w) == "back refused" and w.state["back_seen"] == 5 and shape(w) == before
    if route == "prepared":                              # a valid return while the commit is outstanding (never delivered: the leave is the latest)
        stale = copy.deepcopy(w.state["prepared"])
        return_to_alb(w, 6, 7)
        intent(w, "commit", 8, token=stale, **{"for": 1})
        run(w)
        assert last(w) == "commit refused" and w.state["route"] == "alb" and w.state["back_done"]["seq"] == 7


def test_21_a_direct_overtaken_by_a_leave_at_a_quiet_alb_is_never_taken_and_one_taken_first_is_voided_by_the_latch():
    w = activated(World())
    run(w)
    intent(w, "leave", 2)                                # (a) the tool's chain wrote D 1 and then L 2: only L is the latest
    run(w)
    assert last(w) == "nothing to leave" and w.state["leave_seen"] == 2 and routed(w)["route_gen"] == 0 and routed(w)["route_work"] is None
    w.save_mode = ["conflict"]                           # a step that read D before L was saved: its write fails its condition
    intent(w, "direct", 1)
    assert owner.step(w)["state"] == "conflict" and routed(w)["route_work"] is None
    w = activated(World())                               # (b) D taken first, its work under way; then L
    intent(w, "direct", 1)
    assert owner.step(w)["state"] == "progress" and w.state["route_work"]["purpose"] == "prepare"
    leave(w, 2)
    run(w)
    assert w.state["route"] == "leaving" and w.state["left"]["seq"] == 2 and w.state["prepared"] is None
    back(w, 3)
    run(w)
    assert w.state["route"] == "alb" and w.state["back_done"]["seq"] == 3


def drive_to(at):
    """A world in the phase `at` of a sleep (or asleep), from which a leave is latched."""
    if at == "waiting":
        return suite.waiting_world()
    if at == "stopping":
        return suite.stopping_world()
    if at == "asleep":
        return suite.asleep_world()
    w = World()
    w.want["sleep"] = 1
    if at == "closing":
        w.gate_mode = ["lost-before"]                    # the close is sent and not answered: still closing
    elif at == "reopening":
        w.app["work"]["run_tasks"] = 1                   # a busy close; the reopen is sent and not answered
        w.gate_mode = ["ok", "lost-before"]
    elif at == "parking":
        w.mover_script = ["pending"]
    run(w)
    assert phase(w) == at, phase(w)
    return w


@pytest.mark.parametrize("at", ["closing", "reopening", "parking", "waiting", "stopping", "asleep"])
def test_22_a_leave_over_each_phase_of_a_sleep_ends_in_the_witness_only_after_the_app_is_up_and_a_sleep_is_then_refused(at):
    w = drive_to(at)
    leave(w, 2)
    run(w)
    if at == "stopping":
        assert phase(w) == "stopping" and w.state["left"] is None
        w.stop_task()                                    # the accepted stop finishes on its STOPPED and empty evidence, then the way up
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 2 and w.state["left"]["task"] == w.task["arn"] and w.state["left"]["start"] == w.task["start"]
    assert not w.app["closed"] and w.name == ("live", w.task["address"]) and w.desired == 1
    w.want["sleep"] += 1
    run(w)
    assert last(w) == "sleep refused" and phase(w) == "awake"


def test_22_a_leave_over_an_unknown_stop_latches_keeps_the_barrier_and_writes_no_witness_until_the_stop_is_known():
    w = unanswered(0)
    leave(w, 2)
    run(w)
    assert w.state["route"] == "leaving" and phase(w) == "unresolved" and w.state["left"] is None and w.calls.count(("scale", 1)) == 0
    assert owner.step(w, receipt=late(w, "accepted"))["state"] == "recorded"
    run(w)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 2 and w.calls.count(("scale", 1)) == 1


@pytest.mark.parametrize("kind", ["leave", "direct", "commit", "back"])
def test_23_the_same_handoff_delivered_again_is_seen_and_has_no_second_effect(kind):
    w = activated(World()) if kind in ("direct", "commit") else World()
    if kind == "direct":
        intent(w, "direct", 1)
    elif kind == "commit":
        prepared(w)
        w.alb = False
        intent(w, "commit", 2, token=copy.deepcopy(w.state["prepared"]), **{"for": 1})
    elif kind == "leave":
        leave(w, 1)
    else:
        leave(w, 1)
        run(w)
        w.alb = True
        back(w, 2)
    run(w)
    state, calls = copy.deepcopy(w.state), list(w.calls)
    run(w)                                               # the same intent, with its same sequence, read again
    assert w.state == state and w.calls == calls


def test_24_after_a_failed_window_the_earlier_direct_stays_cancelled_and_a_new_one_prepares_and_commits():
    w = World()
    return_to_alb(w, 1, 2)
    gen = w.state["route_gen"]
    intent(w, "direct", 3, gen=0)                        # the earlier window's direct, of its generation
    run(w)
    assert last(w) == "direct refused" and w.state["route"] == "alb"
    committed(prepared(w, 4), 5)
    assert w.state["prepared"]["gen"] == gen and w.state["route_gen"] == gen


@pytest.mark.parametrize("steps", [1, 2, 3])
def test_25_a_first_preparation_overtaken_by_a_leave_at_each_phase_is_voided(steps):
    w = activated(World())
    intent(w, "direct", 1)
    for _ in range(steps):                               # publishing, proving, opening
        owner.step(w)
    assert phase(w) in ("publishing", "proving", "opening") and w.state["route_work"]["purpose"] == "prepare"
    leave(w, 2)
    run(w)
    assert w.state["route"] == "leaving" and w.state["prepared"] is None and w.state["left"]["seq"] == 2
    assert not any(d["what"] == "prepared" for d in w.state["done"])


def test_26_a_late_re_preparation_after_a_back_is_voided_and_the_route_stays_alb():
    w = prepared(activated(World()))
    w.replace()
    owner.step(w)
    assert w.state["route_work"]["purpose"] == "reprepare" and phase(w) == "publishing"
    return_to_alb(w, 2, 3)
    assert w.state["route"] == "alb" and w.state["prepared"] is None and routed(w)["route_work"] is None


@pytest.mark.parametrize("kind", ["direct", "commit", "reprepare", "leave"])
def test_27_a_refused_intent_of_a_stale_generation_with_a_higher_sequence_does_not_disturb_valid_work(kind):
    w = World()
    if kind == "leave":
        leave(w, 3)                                      # from direct: latched, generation 1
        owner.step(w)
    else:
        return_to_alb(w, 1, 2)                           # generation 2 at alb
    if kind == "direct":
        intent(w, "direct", 3)
        owner.step(w)
    elif kind == "commit":
        prepared(w, 3)
        w.alb = False
        intent(w, "commit", 4, token=copy.deepcopy(w.state["prepared"]), **{"for": 3})
        owner.step(w)
    elif kind == "reprepare":
        prepared(w, 3)
        w.replace()
        owner.step(w)
    work = copy.deepcopy(w.state["route_work"])
    assert work is not None, kind
    intent(w, "direct", 9, gen=0)
    owner.step(w)
    assert last(w) == "direct refused" and w.state["route_work"] == work
    run(w)
    assert phase(w) == "awake" and w.state["route"] == {"direct": "prepared", "commit": "direct", "reprepare": "prepared", "leave": "leaving"}[kind]


@pytest.mark.parametrize("old", ["gen", "leave"])
def test_28_an_old_back_callback_with_a_new_sequence_is_refused_and_the_route_is_unchanged(old):
    w = World()
    return_to_alb(w, 1, 2)
    before = shape(w)
    intent(w, "back", 5, gen=1 if old == "gen" else None, leave=1 if old == "gen" else 4)
    run(w)
    assert last(w) == "back refused" and w.state["back_seen"] == 5 and shape(w) == before


def test_29_after_a_back_the_old_witness_names_an_earlier_generation_than_the_route():
    w = World()
    return_to_alb(w, 1, 2)
    prepared(w, 3)
    assert w.state["left"]["gen"] < w.state["route_gen"]                # the edge tool moves nothing on it (rule 7)


def test_30_a_leave_at_a_quiet_alb_after_a_replacement_with_the_name_on_the_old_task_is_nothing_to_leave():
    w = activated(World())
    w.replace()
    run(w)
    assert phase(w) == "awake" and w.state["task"] == w.task["arn"] and w.name != ("live", w.task["address"])      # under alb the name is left alone
    leave(w, 1)
    run(w)
    assert last(w) == "nothing to leave" and w.state["left"] is None and routed(w)["route_gen"] == 0 and w.state["route"] == "alb"


def test_31_a_duplicate_or_an_older_leave_is_seen_and_does_nothing():
    w = World()
    leave(w, 3)
    run(w)
    state = copy.deepcopy(w.state)
    for seq in (3, 2):
        leave(w, seq)
        w.want["route"]["gen"] = 0
        run(w)
        assert w.state == state, seq


def test_32_a_replacement_while_leaving_clears_the_witness_and_refreshes_it_for_the_same_leave():
    w = World()
    leave(w, 3)
    run(w)
    first = w.state["left"]
    w.replace()
    owner.step(w)
    assert w.state["left"] is None and w.state["route_work"] == {"purpose": "leave", "seq": 3, "gen": 1, "epoch": "e1"}
    run(w)
    assert w.state["left"]["seq"] == 3 and w.state["left"]["gen"] == 1 and w.state["left"]["start"] == w.task["start"] != first["start"]


def test_33_a_back_accepted_whose_way_back_is_blocked_has_no_back_done():
    w = World()
    leave(w, 1)
    run(w)
    w.alb, w.pending = True, 1                           # the service is between tasks: the way back cannot be proved
    back(w, 2)
    run(w)
    assert w.state["back_seen"] == 2 and w.state["route"] == "alb" and w.state["goal"]["kind"] == "back" and w.state["back_done"] is None


def test_34_the_deployed_state_migrates_through_the_real_wanted_of_and_an_old_form_commit_is_refused_once():
    spec = importlib.util.spec_from_file_location("owner_world_for_traces", WORLD_FILE)
    world = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(world)
    w = activated(World())
    for key in ("back_seen", "sleep_seen"):
        w.state[key] = 0
    now = 1_800_000_000.0
    item = {"seq": 4, "op": {"kind": "commit", "seq": 4, "at": now - 30, "by": "arn:aws:iam::123456789012:user/igor", "id": "0" * 32,
                             "token": copy.deepcopy(suite.World().state["prepared"]), "for": 3}, "wake_pending": 1}
    wanted = world.wanted_of(item, now, owner.Unreadable)
    assert wanted["route"] == {"kind": "commit", "seq": 4, "old": True}
    w.want = dict(wanted)
    run(w)
    assert w.state["commit_seen"] == 4 and any(d["what"] == "commit refused" for d in w.state["done"]) and w.state["wake"] == {"pending": 1, "served": 1}
    item = {"seq": 5, "op": {"kind": "direct", "seq": 5, "at": now - 20, "by": "arn:aws:iam::123456789012:user/igor", "id": "1" * 32, "epoch": "e1", "gen": 0}, "wake_pending": 1}
    w.want = dict(world.wanted_of(item, now, owner.Unreadable))
    run(w)
    assert w.state["route"] == "prepared" and w.state["direct_seen"] == 5 and w.state["route_gen"] == 0


# --- v .17: the exits from a halt (traces 35 to 46) -----------------------------------------------------------------

def retry(w, seq, leave_seq, gen=None, epoch="e1"):
    """The edge tool's --to-alb --retry: R for the leave L under way (rule 9)."""
    intent(w, "retry", seq, gen=gen, epoch=epoch, leave=leave_seq)


def halted_leaving():
    """From asleep under direct: the leave 1 latched, its start refused: halted (count-refused, count 1), no goal."""
    w = suite.asleep_world()
    w.scale_mode = ["refused"]
    leave(w, 1)
    run(w)
    assert phase(w) == "halted" and w.state["halt"]["kind"] == "count-refused" and w.state["goal"] is None and w.state["route"] == "leaving"
    return w


def test_35_a_leave_at_a_halted_alb_latches_and_completes_only_through_the_normal_proof():
    w = activated(World())
    w.unadoptable = "an entry point of its own"
    w.replace()                                          # a task that may not be adopted: halted under alb, closed
    run(w)
    assert phase(w) == "halted" and w.state["halt"]["kind"] == "not-adoptable" and w.state["route"] == "alb"
    w.stop_task()
    w.desired, w.unadoptable = 0, None                   # it is taken away: an empty service
    leave(w, 1)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1 and w.state["halt"] is None and w.calls.count(("scale", 1)) == 1
    assert w.name == ("live", w.task["address"]) and not w.app["closed"] and w.state["left"]["start"] == w.task["start"]
    back(w, 2)
    run(w)
    assert w.state["route"] == "alb" and w.state["back_done"]["seq"] == 2 and phase(w) == "awake"


@pytest.mark.parametrize("goal", ["recover", "wake"])
def test_35_a_leave_at_an_awake_alb_that_owes_a_recovery_or_a_wake_is_latched(goal):
    w = activated(World())
    w.state["goal"] = {"kind": goal, "since": w.clock}
    leave(w, 1)
    owner.step(w)
    assert w.state["route"] == "leaving" and w.state["leave_seen"] == 1 and w.state["goal"]["kind"] == "leave" and w.state["route_gen"] == 1


def test_36_two_definitive_refusals_are_taken_up_only_by_two_explicit_retries_each_goal_keeping_the_latchs_time():
    w = halted_leaving()
    since, w.scale_mode = w.state["leaving"]["since"], ["refused"]
    w.clock += 100
    retry(w, 2, 1)
    owner.step(w)
    assert last(w) == "retry" and w.state["goal"] == {"kind": "leave", "seq": 1, "since": since} and w.state["leaving"]["retry"] == 2
    run(w)
    assert phase(w) == "halted" and w.state["halt"]["after"] == 2 and w.calls.count(("scale", 1)) == 2
    state = copy.deepcopy(w.state)
    run(w)                                               # R1 replayed: seen, nothing
    assert w.state == state
    retry(w, 3, 1)
    owner.step(w)
    assert w.state["goal"]["since"] == since
    run(w)
    assert phase(w) == "awake" and (w.state["left"]["seq"], w.state["left"]["gen"]) == (1, w.state["route_gen"]) and w.calls.count(("scale", 1)) == 3


def test_37_a_retry_delivered_twice_is_taken_once():
    w = halted_leaving()
    retry(w, 2, 1)
    run(w)
    retry(w, 2, 1)                                       # the tool's re-run after a lost answer: the same R
    run(w)
    assert [d["what"] for d in w.state["done"]].count("retry") == 1 and w.state["leaving"]["retry"] == 2 and w.calls.count(("scale", 1)) == 2


def test_38_a_higher_retry_while_the_taken_ones_way_up_runs_is_refused_and_that_way_up_completes():
    w = halted_leaving()
    retry(w, 2, 1)
    owner.step(w)
    owner.step(w)                                        # the start of the taken retry's way up is sent
    assert phase(w) == "starting" and w.state["goal"]["kind"] == "leave"
    work = copy.deepcopy(w.state["route_work"])
    retry(w, 3, 1)
    owner.step(w)
    assert last(w) == "retry refused" and w.state["retry_seen"] == 3 and w.state["route_work"] == work and w.state["leaving"]["retry"] == 2
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1


def test_39_an_unknown_name_keeps_its_barrier_and_a_definitive_name_refusal_halts_until_a_retry():
    w = World()
    w.mover_script = ["unresolved"]
    leave(w, 1)
    run(w)
    assert phase(w) == "publishing" and w.state["left"] is None
    calls = len(w.calls)
    retry(w, 2, 1)
    owner.step(w)
    assert last(w) == "retry refused" and w.calls[calls:] == [] and phase(w) == "publishing"      # not halted: refused, nothing sent
    w.mover_script = [{"state": "refused", "text": "AccessDenied", "claim": "c" * 32}]
    run(w)
    assert phase(w) == "halted" and w.state["halt"]["kind"] == "name-refused" and w.state["left"] is None
    retry(w, 3, 1)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1 and w.name == ("live", w.task["address"])


@pytest.mark.parametrize("bad", ["epoch", "gen", "leave", "route"])
def test_40_a_retry_of_another_epoch_generation_or_leave_or_under_another_route_is_refused(bad):
    w = World() if bad == "route" else halted_leaving()
    before, halt = shape(w), w.state.get("halt")
    retry(w, 5, 9 if bad == "leave" else 1, gen=0 if bad == "gen" else None, epoch="e0" if bad == "epoch" else "e1")
    owner.step(w)
    assert last(w) == "retry refused" and w.state["retry_seen"] == 5 and shape(w) == before
    assert w.state.get("halt") == halt


def test_41_a_replacement_under_direct_rebuilds_the_token_keeps_direct_and_a_leave_over_it_voids_it():
    w = World()
    token = copy.deepcopy(w.state["prepared"])
    w.replace()
    owner.step(w)
    assert w.state["route"] == "direct" and w.state["prepared"] is None
    assert w.state["route_work"] == {"purpose": "reprepare-direct", "seq": token["seq"], "gen": token["gen"], "epoch": token["epoch"]}
    run(w)
    new = w.state["prepared"]
    assert w.state["route"] == "direct" and (new["task"], new["start"], new["seq"], new["gen"]) == (w.task["arn"], w.task["start"], token["seq"], 0)
    count = [d["what"] for d in w.state["done"]].count("prepared")
    w.replace()
    owner.step(w)
    leave(w, 5)
    run(w)
    assert w.state["route"] == "leaving" and w.state["prepared"] is None and w.state["left"]["seq"] == 5
    assert [d["what"] for d in w.state["done"]].count("prepared") == count      # the voided re-preparation set no token


def test_42_a_replacement_after_a_completed_leave_refreshes_the_witness_for_the_original_leave():
    w = World()
    leave(w, 1)
    run(w)
    since = w.state["leaving"]["since"]
    w.clock += 50
    leave(w, 4)                                          # a later leave under leaving: seen only
    run(w)
    assert w.state["leave_seen"] == 4 and w.state["leaving"]["seq"] == 1
    w.replace()
    owner.step(w)
    assert w.state["left"] is None and w.state["route_work"]["seq"] == 1 and w.state["goal"] == {"kind": "leave", "seq": 1, "since": since}
    run(w)
    assert w.state["left"]["seq"] == 1 and w.state["left"]["start"] == w.task["start"]


def test_43_a_back_replaced_by_a_later_leave_before_its_way_back_completed_writes_no_back_done():
    w = World()
    leave(w, 1)
    run(w)
    w.alb, w.pending = True, 1                           # the way back is blocked: the service is between tasks
    back(w, 2)
    run(w)
    assert w.state["goal"]["kind"] == "back" and w.state["back_done"] is None
    leave(w, 3)
    run(w)
    w.pending = 0
    run(w)
    assert w.state["route"] == "leaving" and w.state["left"]["seq"] == 3 and w.state["back_done"] is None


def test_44_an_updating_owner_stops_before_any_receipt_and_any_route_write():
    w = halted_leaving()
    w.state = dict(w.state, phase="updating", updating={"from": "halted", "attempt": "f" * 32, "target": "SHA=", "at": w.clock})
    state, version, calls = copy.deepcopy(w.state), w.version, list(w.calls)
    retry(w, 2, 1)
    assert owner.step(w)["state"] == "stopped" and (w.state, w.version) == (state, version)
    got = owner.step(w, receipt={"op": "op9", "kind": "scale", "outcome": "accepted", "detail": "late"})
    assert got["state"] == "stopped" and got["receipt"]["op"] == "op9" and (w.state, w.version) == (state, version)
    leave(w, 5)
    assert owner.step(w)["state"] == "stopped" and (w.state, w.version, w.calls) == (state, version, calls)


def test_45_a_stop_refused_late_under_a_latched_leave_halts_and_a_retry_brings_back_the_task_it_left():
    w = unanswered(0, applied=False)
    leave(w, 1)
    run(w)
    assert w.state["route"] == "leaving" and phase(w) == "unresolved" and w.state["left"] is None
    assert owner.step(w, receipt=late(w, "refused", "AccessDeniedException"))["state"] == "recorded"
    halt = w.state["halt"]
    assert phase(w) == "halted" and (halt["kind"], halt["count"], halt["after"]) == ("count-refused", 0, 0) and w.state["goal"] is None
    assert w.state["leaving"]["seq"] == 1 and w.state["route_work"]["purpose"] == "leave"
    run(w)
    assert phase(w) == "halted"
    retry(w, 2, 1)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1 and w.state["left"]["task"] == w.task["arn"] and ("scale", 1) not in w.calls
    assert not w.app["closed"] and w.name == ("live", w.task["address"])
    w.alb = True
    back(w, 3)
    run(w)
    assert w.state["route"] == "alb" and w.state["back_done"]["seq"] == 3


def test_46_the_taken_retry_outlives_the_bounded_history_and_a_later_halt_names_it():
    w = halted_leaving()
    retry(w, 2, 1)
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1 and w.state["leaving"]["retry"] == 2
    for seq in range(3, 3 + owner.KEEP):                 # legitimate refusals under leaving: backs that name no current witness
        intent(w, "back", seq, leave=99)
        run(w)
    assert not any(d["what"] == "retry" for d in w.state["done"]) and w.state["leaving"]["retry"] == 2
    w.unadoptable = "a command of its own"
    w.replace()                                          # a replacement that may not be adopted
    run(w)
    halt = w.state["halt"]
    assert phase(w) == "halted" and halt["kind"] == "not-adoptable" and halt["after"] == 2
    assert w.state["left"] is None and w.state["route_work"] == {"purpose": "leave", "seq": 1, "gen": 1, "epoch": "e1"} and w.state["goal"] is None
    state = copy.deepcopy(w.state)
    retry(w, 2, 1)                                       # R replayed on resume: seen, nothing
    run(w)
    assert w.state == state
    w.unadoptable = None
    w.replace()
    retry(w, 22 + owner.KEEP, 1)                         # the producer reads leaving.retry = halt.after = R and makes R'
    run(w)
    assert phase(w) == "awake" and w.state["left"]["seq"] == 1 and w.state["left"]["start"] == w.task["start"]


# --- further cases ----------------------------------------

def evidence_of(w):
    """The name's evidence as a token or a witness carries it: the mover's proof that the owner keeps as `name`."""
    return {key: w.state["name"][key] for key in ("revision", "claim", "id")}


@pytest.mark.parametrize("since", ["activation", "a return"])
@pytest.mark.parametrize("at", ["proving", "opening"])
def test_v19_a_leave_over_an_alb_way_up_completes_only_after_the_name_is_published_for_the_bound_process(at, since):
    w = activated(World())
    if since == "a return":                              # the owner keeps the name's proof for the OLD address from that return's leave
        w = World()
        return_to_alb(w, 1, 2)
        assert w.state["name"]["target"] == ["live", "18.117.5.1"]
    w.replace()                                          # task 2: proved through the public name; the origin name stays on task 1
    owner.step(w)
    if at == "opening":
        owner.step(w)
    assert phase(w) == at and w.name == ("live", "18.117.5.1")
    calls = len(w.calls)
    leave(w, 5)
    run(w)
    left = w.state["left"]
    assert phase(w) == "awake" and w.state["route"] == "leaving" and w.state["route_work"] is None and w.state["goal"] is None
    assert w.name == ("live", w.task["address"]) and w.state["name"]["target"] == ["live", w.task["address"]]
    assert (left["seq"], left["task"], left["address"]) == (5, w.task["arn"], w.task["address"]) and left["name"] == evidence_of(w)
    assert [d["what"] for d in w.state["done"]].count("leave owed") == 1    # the alb way up's own end completed no leave
    gates = [c for c in w.calls[calls:] if c[0] == "gate"]       # I3: the alb way up's open is confirmed first; the leave's own open is a higher number after the publish
    assert w.calls[calls:] == [gates[0], ("mover", ("live", w.task["address"]), False), gates[1]] and gates[0][1] == gates[1][1] == "open" and gates[0][2] < gates[1][2]


@pytest.mark.parametrize("at", ["proving", "opening"])
def test_v19_a_replacement_during_a_commit_voids_it_and_prepares_a_token_for_the_new_process_before_any_commit(at):
    w = prepared(activated(World()))
    old = copy.deepcopy(w.state["prepared"])
    w.alb = False
    intent(w, "commit", 2, token=old, **{"for": 1})
    owner.step(w)
    if at == "opening":
        owner.step(w)
    assert phase(w) == at and w.state["route_work"]["purpose"] == "commit"
    w.replace()
    owner.step(w)                                        # rule 6: the commit's authority is void; the preparation is pinned again from the token
    assert w.state["prepared"] is None and w.state["route_work"] == {"purpose": "reprepare", "seq": 1, "gen": 0, "epoch": "e1"}
    run(w)
    token = w.state["prepared"]
    assert phase(w) == "awake" and w.state["route"] == "prepared" and w.state["route_work"] is None
    assert (token["task"], token["start"], token["address"], token["seq"], token["name"]) == (w.task["arn"], w.task["start"], w.task["address"], 1, evidence_of(w))
    intent(w, "commit", 3, token=old, **{"for": 1})      # the old token's commit is refused; only the new one's is taken
    run(w)
    assert last(w) == "commit refused" and w.state["route"] == "prepared"
    committed(w, 4)


def test_v19_a_replacement_while_a_newer_preparation_runs_keeps_it_clears_the_old_token_and_ends_with_the_newer_token():
    w = prepared(activated(World()))                     # D1 prepared
    intent(w, "direct", 2)
    owner.step(w)                                        # D2 taken: its preparation runs
    assert phase(w) == "publishing" and w.state["route_work"]["seq"] == 2 and w.state["prepared"]["seq"] == 1
    w.replace()
    owner.step(w)
    assert w.state["prepared"] is None and w.state["route_work"] == {"purpose": "prepare", "seq": 2, "gen": 0, "epoch": "e1"}
    run(w)
    token = w.state["prepared"]
    assert w.state["route"] == "prepared" and (token["seq"], token["task"], token["address"]) == (2, w.task["arn"], w.task["address"])


@pytest.mark.parametrize("adoptable", [True, False])
def test_v19_a_wake_under_direct_rebinds_the_started_task_so_that_no_token_of_the_stopped_process_stays(adoptable):
    w = suite.asleep_world()                             # under direct: the token of task 1 stays while nothing runs
    old = copy.deepcopy(w.state["prepared"])
    assert w.state["route"] == "direct" and old["task"] == suite.ARN.format(1)
    w.unadoptable = None if adoptable else "a command of its own"
    w.want["wake"] = 1
    run(w)
    if not adoptable:                                    # rule 6 before the halt (step 5): no token of the stopped process stays
        assert phase(w) == "halted" and w.state["prepared"] is None
        assert w.state["route_work"] == {"purpose": "reprepare-direct", "seq": old["seq"], "gen": old["gen"], "epoch": old["epoch"]}
        return
    token = w.state["prepared"]
    assert phase(w) == "awake" and w.state["route"] == "direct" and w.state["route_work"] is None and w.name == ("live", w.task["address"])
    assert (token["task"], token["start"], token["address"], token["seq"], token["name"]) == (w.task["arn"], w.task["start"], w.task["address"], old["seq"], evidence_of(w))


@pytest.mark.parametrize("route", ["prepared", "leaving"])
def test_v19_a_changed_address_under_the_same_task_refreshes_the_token_or_the_witness(route):
    w = prepared(activated(World())) if route == "prepared" else World()
    if route == "leaving":
        leave(w, 5)
        run(w)
    arn, seq = w.task["arn"], (w.state["prepared"] or w.state["left"])["seq"]
    w.task["address"] = "18.117.99.7"                    # the same task ARN, another address: another binding (bound())
    run(w)
    proof = w.state["prepared"] if route == "prepared" else w.state["left"]
    assert phase(w) == "awake" and w.state["route"] == route and (w.state["task"], w.state["address"]) == (arn, "18.117.99.7")
    assert (proof["task"], proof["address"], proof["seq"], proof["name"]) == (arn, "18.117.99.7", seq, evidence_of(w)) and w.name == ("live", "18.117.99.7")


DELETE = object()


def base_of(w, base):
    """A whole route state of each shape, on the owner suite's world: its token under direct (the world's own), a
    completed leave, a halt under it, a back done under alb."""
    left = {"seq": 5, "gen": 1, "epoch": "e1", "task": w.task["arn"], "start": "s1", "definition": "testrobin:66", "address": "18.117.5.1",
            "name": {"revision": 9, "claim": "c9", "id": "n9"}, "at": 990.0}
    leaving = dict(route="leaving", route_gen=1, prepared=None, leave_seen=5, left=left, leaving={"seq": 5, "gen": 1, "epoch": "e1", "since": 900.0, "retry": 0})
    shapes = {"direct": {}, "leaving": leaving,
              "halted": dict(leaving, phase="halted", left=None, route_work={"purpose": "leave", "seq": 5, "gen": 1, "epoch": "e1"},
                             halt={"kind": "count-refused", "count": 1, "op": "op1", "at": 950.0, "after": 0}),
              "alb": dict(route="alb", route_gen=2, prepared=None, back_done={"seq": 6, "gen": 2, "epoch": "e1", "task": w.task["arn"], "start": "s1", "at": 980.0})}
    return dict(copy.deepcopy(w.state), **copy.deepcopy(shapes[base]))


def changed(state, path, value):
    state = copy.deepcopy(state)
    *outer, key = path
    holder = state
    for part in outer:
        holder = holder[part]
    if value is DELETE:
        holder.pop(key, None)
    else:
        holder[key] = value
    return state


NAN, INF, HUGE = float("nan"), float("inf"), 10 ** 400        # what JSON text can hold: NaN, Infinity, an int too large for a float
MALFORMED = [("direct", ("prepared", "seq"), DELETE), ("direct", ("prepared", "task"), DELETE), ("direct", ("prepared", "name"), DELETE),
             ("direct", ("prepared", "seq"), True), ("direct", ("prepared", "seq"), 0), ("direct", ("prepared", "gen"), NAN),
             ("direct", ("prepared", "name", "revision"), True), ("direct", ("prepared", "address"), ""),
             ("leaving", ("left", "at"), HUGE), ("leaving", ("left", "at"), INF), ("leaving", ("left", "name"), DELETE), ("leaving", ("left", "address"), DELETE),
             ("leaving", ("leaving", "since"), HUGE), ("leaving", ("leaving", "since"), NAN), ("leaving", ("leaving", "retry"), True),
             ("leaving", ("goal",), {"kind": "leave", "seq": 5, "since": INF}), ("halted", ("halt", "at"), NAN), ("halted", ("halt", "count"), True),
             ("halted", ("halt", "count"), 2), ("halted", ("halt", "after"), -1), ("alb", ("back_done", "at"), INF), ("alb", ("back_done", "seq"), True)]


@pytest.mark.parametrize("base, path, value", MALFORMED, ids=[f"{b}-{'.'.join(p)}-{'deleted' if v is DELETE else repr(v)[:12]}" for b, p, v in MALFORMED])
def test_v19_a_malformed_present_route_member_stops_the_owner_before_anything_is_written_or_sent(base, path, value):
    w = World()
    owner.route_state(base_of(w, base))                  # the shape itself is whole
    w.state = changed(base_of(w, base), path, value)
    w.want["sleep"] = 1
    before = (copy.deepcopy(w.state), w.version)
    assert owner.step(w)["state"] == "stopped" and (w.state, w.version) == before and w.calls == []


WEIRD = [True, False, None, "", "x", -1, 0, 1, 1.5, NAN, INF, -INF, HUGE, [], {}]


@pytest.mark.parametrize("base", ["direct", "leaving", "halted", "alb"])
def test_v19_reading_the_route_is_a_total_predicate_it_is_whole_or_unreadable_and_never_another_exception(base):
    whole = base_of(World(), base)
    paths = [(key,) for key in (*owner.ROUTE_MEMBERS, *owner.WATERMARKS.values(), "route", "goal")] + [(key, inner) for key in ("prepared", "left", "leaving", "halt", "back_done", "route_work", "goal")
                                                                         if isinstance(whole.get(key), dict) for inner in whole[key]]
    paths += [(key, "name", inner) for key in ("prepared", "left") if isinstance(whole.get(key), dict) for inner in ("revision", "claim", "id")]
    for path in paths:
        for value in WEIRD + [DELETE]:
            try:
                owner.route_state(changed(whole, path, value))
            except owner.Unreadable:
                pass
