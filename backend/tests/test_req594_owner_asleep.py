"""REQ-594 step 6 part 4 (d): the owner acknowledges a sleep asked while it is asleep (TC-REQ-594-79).

deploy/aws/lifecycle/owner.py as it is, on the owner suite's own world (backend/tests/test_req594_owner.py). The case is
the contract's trace 41 (the step 6 owner design, v .14, sections 4 and 5; the wake
commands' contract, the step 6 wake commands design v .4, section 6). make sleep tells an
achieved goal from a pending one by it: a sleep asked of an app that is asleep is consumed once, as "already asleep",
and only when no wake, way back or recovery is due, which start a task first. A file of its own because the owner's
suite is near the size a code file may have.
"""
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load_suite():
    spec = importlib.util.spec_from_file_location("owner_suite_for_asleep", HERE / "test_req594_owner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = load_suite()
owner, run, phase, asleep_world = suite.owner, suite.run, suite.phase, suite.asleep_world
QUIET = ("sleep_seen", "done")                           # what the acknowledgement may change; everything else stays


def without(state, keys=QUIET):
    return {key: value for key, value in state.items() if key not in keys}


@pytest.mark.parametrize("asked", [2, 5])
def test_a_sleep_asked_while_asleep_is_acknowledged_once_and_nothing_else_changes(asked):
    w = asleep_world()
    before, calls, version = dict(w.state), list(w.calls), w.version
    assert before["sleep_seen"] == 1
    w.want["sleep"] = asked                              # the latest sleep intent; earlier ones were never read by this owner
    seen, got = run(w)
    assert seen == ["progress"] and got["again"] is False and got["phase"] == "asleep" and "already asleep" in got["text"]
    assert w.version == version + 1 and w.calls == calls                     # one write, and nothing is sent
    assert w.state["sleep_seen"] == asked and w.state["done"][-1] == {"what": "already asleep", "seq": asked, "at": w.clock}
    assert w.state["done"][:-1] == before["done"] and without(w.state) == without(before)
    seen, got = run(w)                                   # the same sleep read again changes nothing
    assert seen == ["idle"] and w.version == version + 1 and w.calls == calls and w.state["done"][-1]["seq"] == asked


def test_a_sleep_that_is_not_newer_than_the_one_consumed_is_not_acknowledged():
    w = asleep_world()
    version = w.version
    seen, got = run(w)                                   # the sleep that put it to sleep is still wanted: nothing to acknowledge
    assert seen == ["idle"] and w.version == version and all(d["what"] != "already asleep" for d in w.state["done"])


@pytest.mark.parametrize("due", ["wake", "leave", "goal"])
def test_a_sleep_wanted_with_a_due_wake_leave_or_goal_is_not_acknowledged_while_asleep(due):
    """P2: the start comes first and nothing is acknowledged while asleep; the sleep, still wanted, is taken by the
    awake branch afterwards: begun after a wake or a recovery, refused while a leave is in force (4b, v .17: the
    way back begins with a leave, latched in any phase; a sleep is taken only under route direct, rule 1)."""
    w = asleep_world()
    w.want["sleep"] = 2
    if due == "wake":
        w.want["wake"] = 1
    elif due == "leave":
        suite.leave(w, 1)
    else:
        w.state["goal"] = {"kind": "recover", "since": w.clock}              # a recovery the app is still owed (I10)
    starts = w.calls.count(("scale", 1))
    run(w)                                               # the start first: the invocation ends at the confirmed open
    assert w.calls.count(("scale", 1)) == starts + 1 and phase(w) == "awake" and w.state["done"][-1]["what"] == "awake"
    assert w.state["sleep_seen"] == 1 and all(d["what"] != "already asleep" for d in w.state["done"])
    w.clock += 61
    run(w)                                               # the next run: the sleep, still wanted, is the awake branch's
    assert all(d["what"] != "already asleep" for d in w.state["done"])
    if due == "leave":
        assert w.state["route"] == "leaving" and w.state["left"]["seq"] == 1
        assert phase(w) == "awake" and w.state["done"][-1]["what"] == "sleep refused" and w.state["done"][-1]["seq"] == 2 and w.state["sleep_seen"] == 2
    else:
        assert phase(w) == "waiting" and w.state["cycle"]["kind"] == "sleep" and w.state["cycle"]["seq"] == 2
