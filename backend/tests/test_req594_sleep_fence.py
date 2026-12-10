"""REQ-594 step 6 part 5: make sleep's fence on the edge tool's inhibitor (the edge contract v .6, section 12.3;
deploy/aws/lifecycle/commands.py: inhibit_fence() before every live sleep attempt and the third item of its
transaction, the inhibitor's ConditionCheck). On the live commands' stand-in (test_req594_commands_live.py over the
operator commands' aws, which evaluates the ConditionCheck and can land the inhibitor before or after a chosen
transaction). TC-REQ-594-94."""
import json

import pytest

from backend.tests.test_req594_commands_live import active, entry, owner, quick  # noqa: F401
from backend.tests.test_req594_operator_commands import calls, cmd, main, state, table, transactions, world, written  # noqa: F401


def inhibitor(inhibit, version=1, run="a1b2c3d4"):
    return {"pk": {"S": "edge#inhibit"}, "inhibit": {"BOOL": inhibit}, "version": {"N": str(version)}, "run": {"S": run},
            "operation": {"S": "f" * 32}, "w": {"S": "e" * 32}, "set_at": {"N": "1.0"}}


def fence_of(tx):
    checks = [w["ConditionCheck"] for w in tx if "ConditionCheck" in w]
    return checks[0] if len(checks) == 1 and "ConditionCheck" in tx[2] else None


def asleep_ack():
    return owner("asleep"), owner("asleep", done=[entry("already asleep", seq=1)])


def test_with_no_inhibitor_the_sleep_carries_its_absence_and_writes_nothing_of_it(world, capsys):
    active(world, *asleep_ack())
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    tx, = transactions(world)
    check = fence_of(tx)
    assert check["Key"] == {"pk": {"S": "edge#inhibit"}} and check["ConditionExpression"] == "attribute_not_exists(#pk)"
    assert "edge#inhibit" not in written(world) and "edge#inhibit" not in table(world)


def test_with_a_clear_inhibitor_the_sleep_carries_its_version_and_clear(world, capsys):
    state(world, items={"edge#inhibit": inhibitor(False, version=3)})
    active(world, *asleep_ack())
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    check = fence_of(transactions(world)[0])
    assert check["ConditionExpression"] == "#version = :c_v AND #inhibit = :c_f"
    assert check["ExpressionAttributeValues"] == {":c_v": {"N": "3"}, ":c_f": {"BOOL": False}}


def test_a_set_inhibitor_refuses_before_any_send(world, capsys):
    state(world, items={"edge#inhibit": inhibitor(True)})
    active(world, owner("awake"))
    code, out, err = main(capsys, "sleep")
    assert code == 1 and "inhibited by the edge tool's rehearsal of run a1b2c3d4" in err and "nothing was written" in err
    assert transactions(world) == []


@pytest.mark.parametrize("how", ["malformed", "unreadable"])
def test_an_inhibitor_that_cannot_be_read_as_one_refuses_with_nothing_written(world, capsys, how):
    if how == "malformed":
        bad = inhibitor(False)
        bad["inhibit"] = {"S": "no"}
        state(world, items={"edge#inhibit": bad})
    else:
        state(world, unreadable=["edge#inhibit"])
    active(world, owner("awake"))
    code, out, err = main(capsys, "sleep")
    assert code == 1 and ("not of the edge tool's form" in err or "could not read edge#inhibit" in err) and transactions(world) == []


def test_a_sleep_paused_before_its_send_while_the_rehearsal_sets_the_inhibitor_is_refused_by_its_fence(world, capsys):
    """R1's schedule: the sleep read no inhibitor; the rehearsal's acquisition lands before its send."""
    state(world, inhibit_at_tx={"1": inhibitor(True)})
    active(world, owner("awake"))
    code, out, err = main(capsys, "sleep")
    assert code == 1 and "inhibited by the edge tool's rehearsal" in err and "nothing was written" in err
    assert len(transactions(world)) == 1 and "intent#live" not in table(world)          # cancelled whole by its third item


def test_a_version_change_between_the_read_and_the_send_is_contention_and_asked_again(world, capsys):
    state(world, items={"edge#inhibit": inhibitor(False, version=3)}, inhibit_at_tx={"1": inhibitor(False, version=5)})
    active(world, *asleep_ack())
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    first, second = transactions(world)
    assert fence_of(first)["ExpressionAttributeValues"][":c_v"] == {"N": "3"} and fence_of(second)["ExpressionAttributeValues"][":c_v"] == {"N": "5"}
    assert table(world)["intent#live"]["seq"] == 1


def test_a_lost_answer_then_the_inhibitor_says_the_earlier_outcome_is_unresolved(world, capsys):
    state(world, tx=["lost-unapplied"], inhibit_at_tx={"2": inhibitor(True)})
    active(world, owner("awake"))
    code, out, err = main(capsys, "sleep")
    assert code == 1 and "inhibited by the edge tool's rehearsal" in err and "an earlier attempt's outcome is unresolved" in err
    assert len(transactions(world)) == 2 and "intent#live" not in table(world)


def test_a_sleep_that_applied_before_the_inhibitor_is_recorded_by_its_receipt_first(world, capsys):
    """Positive evidence first: the first attempt applied (its answer lost) just before the rehearsal's SET."""
    state(world, tx=["lost"], inhibit_after_tx={"1": inhibitor(True)})
    active(world, *asleep_ack())
    code, out, err = main(capsys, "sleep")
    assert code == 0, err
    assert "recorded by an earlier attempt of this command" in out and len(transactions(world)) == 1 and table(world)["intent#live"]["seq"] == 1


def test_a_wake_and_the_edge_tools_handoffs_carry_no_fence(world, capsys):
    state(world, items={"edge#inhibit": inhibitor(True)})
    active(world, owner("awake", served=0), owner("awake", served=1, pending=1))
    code, out, err = main(capsys, "wake")
    assert code == 0, err
    assert fence_of(transactions(world)[0]) is None and len(transactions(world)[0]) == 2
    route_intent = {"kind": "direct", "at": 1.0, "by": "x", "id": "d" * 32, "epoch": "e" * 32, "gen": 0}
    assert len(cmd.transaction(route_intent, 4, None, live=True)) == 2


# --- v .7, section 12.7: ONE rule for the inhibitor's form ---------------------------

GOOD = {"inhibit": False, "version": 1, "run": "a1b2c3d4", "operation": "f" * 32, "w": "e" * 32}
BAD = [("inhibit", "no"), ("inhibit", None), ("version", 0), ("version", True), ("version", "1"), ("version", None), ("run", "invalid"), ("run", None),
       ("run", 7), ("operation", None), ("operation", "f" * 31), ("operation", 5), ("w", None), ("w", "E" * 32), ("w", 3)]


@pytest.mark.parametrize("inhibit", [False, True])
@pytest.mark.parametrize("member, value", BAD)
def test_an_inhibitor_of_another_form_clear_or_set_is_refused_by_the_one_rule_both_callers_use(monkeypatch, inhibit, member, value):
    """A clear item with a malformed run and no operation or mark was accepted here."""
    from backend.tests.test_req594_edge_rehearsal import route
    item = dict(GOOD, inhibit=inhibit)
    if value is None:
        del item[member]
    else:
        item[member] = value
    if member == "inhibit" and value == "no":
        item["inhibit"] = "no"
    assert route.inhibit_form(item) and cmd.inhibit_form(item)                     # the coordinator's judgement and make sleep's are one
    monkeypatch.setattr(cmd, "get", lambda *args, **kwargs: item)
    with pytest.raises(cmd.Stop, match="not of the edge tool's form; nothing was written"):
        cmd.inhibit_fence()


def test_a_well_formed_inhibitor_reads_the_same_to_both_callers(monkeypatch):
    from backend.tests.test_req594_edge_rehearsal import route
    assert route.inhibit_form(dict(GOOD)) is None and cmd.inhibit_form(dict(GOOD)) is None
    monkeypatch.setattr(cmd, "get", lambda *args, **kwargs: dict(GOOD, version=4))
    assert cmd.inhibit_fence() == ("clear", 4)
    monkeypatch.setattr(cmd, "get", lambda *args, **kwargs: dict(GOOD, inhibit=True))
    with pytest.raises(cmd.Stop, match="inhibited by the edge tool's rehearsal of run a1b2c3d4"):
        cmd.inhibit_fence()
    assert route.inhibit_form.__doc__ and route.commands.inhibit_form(dict(GOOD, run="invalid"))
