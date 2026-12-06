"""REQ-594 step 6 part 5: the edge tool's preflights (deploy/aws/edge_route.py; its contract v .4, section 6; its code
design v3, section 6 and E4): the name read only and CURRENT (the whole journal with no change open, the proof's
revision, claim and id, Route 53's pair as published, INSYNC), the owner's token, a fresh served-certificate check, the
door, the waking page, the distribution; the owner and the name read again before the CloudFront attempt. The tools it
asks (the mover's journal, the served check, the door) have their own suites; here they are stand-ins. TC-REQ-594-93."""
import copy
import functools
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("edge_route_record_suite_p", HERE / "test_req594_edge_route_record.py")
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
route = suite.route
served_spec = importlib.util.spec_from_file_location("check_served_suite_p", HERE / "test_req594_check_served.py")
served_suite = importlib.util.module_from_spec(served_spec)
served_spec.loader.exec_module(served_suite)
NAME = {"revision": 9, "claim": "c" * 32, "id": "/change/C9"}
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "1" * 32
TOKEN = {"epoch": "e1", "gen": 0, "seq": 1, "task": TASK, "start": "s1", "definition": "testrobin:66", "address": "18.117.5.1", "name": NAME}
STATE = {"epoch": "e1", "phase": "awake", "task": TASK, "start": "s1", "definition": "testrobin:66", "address": "18.117.5.1", "route": "prepared",
         "route_gen": 0, "back_seen": 0, "sleep_seen": 0, "prepared": TOKEN}


class Journal:
    """The mover's env as the preflight reads it: the journal, Route 53's listing, a change's status."""
    name = "origin.app.testrobin.ai"

    def __init__(self, **published):
        self.journal = {"open": None, "published": dict({"rev": 9, "claim": "c" * 32, "id": "/change/C9", "address": "18.117.5.1", "txt": "rev 9 live"}, **published)}
        self.pair, self.status = {"txt": "rev 9 live", "address": "18.117.5.1"}, "INSYNC"

    def load(self):
        return 20, self.journal

    def listing(self):
        return ["the record sets"]

    def change_status(self, change):
        return self.status


@pytest.fixture
def mover(monkeypatch):
    unsound = {"why": None}
    monkeypatch.setattr(route.origin_.mover, "unsound", lambda env, version, journal, like=None: unsound["why"])
    monkeypatch.setattr(route.origin_.mover, "canonical", lambda name, sets: dict(Journal.current))
    Journal.current = {"txt": "rev 9 live", "address": "18.117.5.1"}
    return unsound


def test_the_name_is_current_only_by_the_whole_journal_the_proof_the_current_pair_and_insync(mover):
    assert route.name_current(NAME, "18.117.5.1", Journal()) is None
    mover["why"] = "a fence that is not this mover's"
    assert "not whole" in route.name_current(NAME, "18.117.5.1", Journal())
    mover["why"] = None
    opened = Journal()
    opened.journal["open"] = {"seq": 10}
    assert "open change" in route.name_current(NAME, "18.117.5.1", opened)
    for key, value in (("revision", 8), ("claim", "d" * 32), ("id", "/change/C8")):
        assert "not the proof's" in route.name_current(dict(NAME, **{key: value}), "18.117.5.1", Journal())
    assert "not live at 18.117.5.7" in route.name_current(NAME, "18.117.5.7", Journal())
    stale = Journal()
    Journal.current = {"txt": "rev 10 parked", "address": None}               # the old id still INSYNC, the pair changed since
    assert "drift" in route.name_current(NAME, "18.117.5.1", stale)
    Journal.current = {"txt": "rev 9 live", "address": "18.117.5.1"}
    pending = Journal()
    pending.status = "PENDING"
    assert "not INSYNC" in route.name_current(NAME, "18.117.5.1", pending)


@pytest.mark.parametrize("change, why", [
    (lambda s: s.update(route="direct"), "at route direct"),
    (lambda s: s.update(phase="proving"), "proving"),
    (lambda s: s.update(route_work={"purpose": "reprepare", "seq": 1, "gen": 0, "epoch": "e1"}), "route work under way"),
    (lambda s: s["prepared"].update(task="arn:other"), "bound process"),
    (lambda s: s["prepared"].update(gen=1), "generation"),
    (lambda s: s["prepared"].pop("seq"), "not of its form"),
    (lambda s: s.update(prepared=None), "no token")])
def test_the_token_is_offered_only_by_an_awake_owner_at_route_prepared_for_its_bound_process(change, why):
    assert route.token_problem(copy.deepcopy(STATE)) is None and "no owner" in route.token_problem(None)
    state = copy.deepcopy(STATE)
    change(state)
    assert why in route.token_problem(state)


def preflight(monkeypatch, states, seen=None, door=None, page=200, shape="alb", status="Deployed"):
    reads = iter(states)
    calls = []
    monkeypatch.setattr(route, "owner_state", lambda: (5, next(reads)))
    monkeypatch.setattr(route, "name_current", lambda name, address, world=None: calls.append("name") or None)
    monkeypatch.setattr(route, "door_problem", lambda: calls.append("door") or door)
    monkeypatch.setattr(route.edge_check, "read", lambda d: calls.append("read") or (status, "E1", {"shape": shape}))
    monkeypatch.setattr(route.edge_check, "found", lambda c: (None, None, []))
    monkeypatch.setattr(route.edge_check, "load", lambda: {"open": None, "added": None, "done": []})
    monkeypatch.setattr(route.shapes, "classify", lambda c: c["shape"])

    def check(seen, guard=None):
        calls.append("served")
        seen.update(seen_ if (seen_ := seen_by) else {"task": TASK, "address": "18.117.5.1"})
    seen_by = seen
    token = route.preflight_origin("EXAMPLEDIST001", check=check, get=lambda url: calls.append("page") or page)
    return token, calls


def test_the_preflight_reads_in_its_order_and_reads_the_owner_and_the_name_again_at_its_end(monkeypatch):
    token, calls = preflight(monkeypatch, [copy.deepcopy(STATE), copy.deepcopy(STATE)])
    assert token == TOKEN and calls == ["name", "served", "door", "page", "read", "name"]


@pytest.mark.parametrize("what, kwargs, why", [
    ("the check saw another task", {"seen": {"task": "arn:other", "address": "18.117.5.1"}}, "not the token's"),
    ("no exact door", {"door": "no door"}, "no door"),
    ("the waking page fails", {"page": 503}, "answered 503"),
    ("the distribution is not the alb shape", {"shape": "origin"}, "not exactly the alb shape"),
    ("the distribution is still deploying", {"status": "InProgress"}, "not exactly the alb shape")])
def test_any_failed_preflight_refuses_and_nothing_is_changed(monkeypatch, what, kwargs, why):
    with pytest.raises(route.Refused, match=why):
        preflight(monkeypatch, [copy.deepcopy(STATE), copy.deepcopy(STATE)], **kwargs)


def test_a_token_that_changed_during_the_preflight_refuses(monkeypatch):
    later = copy.deepcopy(STATE)
    later["prepared"] = dict(TOKEN, start="s2")
    later["start"] = "s2"
    with pytest.raises(route.Refused, match="changed during the preflight"):
        preflight(monkeypatch, [copy.deepcopy(STATE), later])


def test_a_served_check_that_stays_open_stops_the_preflight(monkeypatch):
    monkeypatch.setattr(route, "owner_state", lambda: (5, copy.deepcopy(STATE)))
    monkeypatch.setattr(route, "name_current", lambda name, address, world=None: None)

    def still_open(seen, guard=None):
        raise route.Refused("STILL OPEN: the rule sgr-1 for this machine on 8443")
    with pytest.raises(route.Refused, match="STILL OPEN"):
        route.preflight_origin("EXAMPLEDIST001", check=still_open)


# --- the bound reaches into the served-certificate check's own calls (v .5) ----------------------------------
def real_check(monkeypatch, at, now):
    """The REAL served-certificate check on its suite's World; the bound passes at the call `at`."""
    w = served_suite.World()

    def aws(*args):
        if list(args[:2]) == at:
            now["t"] = 900.0
        return w.aws(*args)
    monkeypatch.setattr(route.origin_.served_.aws_, "aws", aws)
    monkeypatch.setattr(route.origin_.served_, "authorize_once", aws)
    monkeypatch.setattr(route, "owner_state", lambda: (5, copy.deepcopy(STATE)))
    monkeypatch.setattr(route, "name_current", lambda name, address, world=None: None)
    return w, functools.partial(route.origin_.served_.check, connect=w.connect, mine=lambda: served_suite.ME, pause=w.sleep, clock=lambda: w.now)


def test_a_served_checks_own_read_past_the_bound_stops_it_before_its_rule_is_made(monkeypatch):
    now = {"t": 0.0}
    w, check = real_check(monkeypatch, ["ecs", "describe-tasks"], now)
    with route.bound(900.0, lambda: now["t"], "the CloudFront passes"):
        with pytest.raises(route.Bound):
            route.preflight_origin("EXAMPLEDIST001", check=check)
    assert w.changes() == [] and w.connects == 0 and w.calls[-1][:2] == ["ecs", "describe-tasks"]


@pytest.mark.parametrize("revoke, said_", [("ok", "the rule is removed again"), ("denied", "STILL OPEN")])
def test_the_bound_passing_after_the_rule_was_made_still_removes_it_and_nothing_more_is_read_or_sent(monkeypatch, capsys, revoke, said_):
    now, after = {"t": 0.0}, []
    w, check = real_check(monkeypatch, ["ec2", "authorize-security-group-ingress"], now)
    w.revoke_by_id = revoke
    monkeypatch.setattr(route.edge_check, "read", lambda d: after.append("read") or ("Deployed", "E1", {}))
    monkeypatch.setattr(route, "door_problem", lambda: after.append("door"))
    with route.bound(900.0, lambda: now["t"], "the CloudFront passes"):
        with pytest.raises(route.Bound):
            route.preflight_origin("EXAMPLEDIST001", check=check)
    assert said_ in capsys.readouterr().out and w.connects == 0 and after == [] and (w.rules == {}) == (revoke == "ok")
