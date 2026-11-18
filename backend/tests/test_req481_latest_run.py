"""REQ-481 clause 8, the server's part: each test case in a suite's listing names its newest stored run."""
from datetime import datetime, timedelta

from backend import db, demo_visitors
from backend.db.models import Run
from backend.tests.test_req606_folders import environment, create  # noqa: F401 - the shared fixture

T0 = datetime(2026, 11, 18, 12, 0, 0)


def runs(*rows):
    session = next(db.get_db())
    for run_id, case, minutes, more in rows:
        session.add(Run(id=run_id, org_id=more.get("org", "o1"), test_case_id=case, status=more.get("status", "completed"),
                        created_at=T0 + timedelta(minutes=minutes), finished_at=more.get("finished"),
                        heartbeat_at=more.get("beat")))
    session.commit(); session.close()


def listing(client, suite, **more):
    cases = client.get(f"/folders/{suite}/cases", **more).json()["test_cases"]
    return {c["id"]: c["latest_run"] for c in cases}


def suite_with_both(client):
    suite = create(client, "Suite")
    for case in ("c1", "c2"):
        assert client.put(f"/test-cases/{case}/folder", json={"folder_id": suite}).status_code == 200
    return suite


def test_a_case_names_its_newest_run_and_a_case_never_run_names_none(environment):
    suite = suite_with_both(environment)
    runs(("r-old", "c1", 0, {}), ("r-new", "c1", 5, {}), ("r-mid", "c1", 3, {}))
    assert listing(environment, suite) == {"c1": "r-new", "c2": None}


def test_newest_is_by_creation_never_by_when_a_run_ended_or_was_last_heard_of(environment):
    suite = suite_with_both(environment)
    late = T0 + timedelta(hours=3)
    runs(("r-first", "c1", 0, {"finished": late, "beat": late, "status": "failed"}), ("r-second", "c1", 5, {"status": "running"}))
    assert listing(environment, suite) == {"c1": "r-second", "c2": None}


def test_another_organizations_run_is_never_named(environment):
    suite = suite_with_both(environment)
    runs(("r-theirs", "c1", 9, {"org": "o2"}), ("r-ours", "c1", 1, {}))
    assert listing(environment, suite) == {"c1": "r-ours", "c2": None}
    session = next(db.get_db()); session.query(Run).filter_by(id="r-ours").delete(); session.commit(); session.close()
    assert listing(environment, suite) == {"c1": None, "c2": None}


def demo_login(visitor):
    """A demo visitor's real login, as POST /demo/enter gives it; the route reads the visitor from it."""
    from backend import auth_local
    return "Bearer " + auth_local.create_access_token("u", "o1", "e", "demo", extra={"visitor": visitor} if visitor else None)


def test_a_demo_visitor_is_named_only_the_runs_of_their_own_session(environment, monkeypatch):
    from types import SimpleNamespace
    from backend import auth_local
    suite = suite_with_both(environment)
    runs(("r-signed-in", "c1", 9, {}), ("r-mine", "c1", 5, {}), ("r-other-visitor", "c1", 7, {}), ("r-mine-older", "c1", 1, {}))
    monkeypatch.setattr(demo_visitors, "RUN_OWNER", {"r-mine": "me", "r-mine-older": "me", "r-other-visitor": "them"})
    monkeypatch.setattr(demo_visitors, "known", lambda visitor: visitor in ("me", "them"))
    plain = auth_local.get_current_user
    monkeypatch.setattr(auth_local, "get_current_user", lambda authorization: SimpleNamespace(
        id="u", org_id="o1", role="demo", email="demo@example.test") if str(authorization).startswith("Bearer ") else plain(authorization))
    assert demo_visitors.CURRENT.get() is None                                   # nothing sets the request's context here,
    assert listing(environment, suite, headers={"Authorization": demo_login("me")}) == {"c1": "r-mine", "c2": None}
    assert listing(environment, suite, headers={"Authorization": demo_login("them")}) == {"c1": "r-other-visitor", "c2": None}
    assert listing(environment, suite, headers={"Authorization": demo_login("gone")}) == {"c1": None, "c2": None}   # an ended session
    assert listing(environment, suite, headers={"Authorization": demo_login(None)}) == {"c1": None, "c2": None}     # no visitor named
    assert listing(environment, suite) == {"c1": "r-signed-in", "c2": None}      # a visitor's run is closed to all others
