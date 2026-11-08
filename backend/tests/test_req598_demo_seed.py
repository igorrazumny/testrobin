"""REQ-598 clause 5: the demo's content lives in the repo; seed_demo() creates or restores it and
`make demo-seed` (backend.demo.main) runs it against the database DATABASE_URL names. The seeder
runs against a real SQLite database here.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import demo

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
SHOP, FORM = demo.APPS[0]["script"], demo.APPS[1]["script"]
SOME_HASH = "$2b$12$" + "x" * 53  # the shape of a bcrypt hash, never a real one


@pytest.fixture
def sqlite_db():
    from backend.db.models import Base
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()
    engine.dispose()


def test_the_seed_is_idempotent_and_restores_the_content(sqlite_db):
    from backend.db.models import Application, Organization, User
    db = sqlite_db
    other = Organization(name="Other", slug="other")
    db.add(other)
    db.commit()
    theirs = Application(org_id=other.id, name="Practice shop (Swag Labs)", draft_script="theirs")
    db.add(theirs)
    db.commit()

    org, user, apps = demo.seed_demo(db)
    demo.seed_demo(db)
    assert db.query(Organization).filter_by(slug=demo.ORG_SLUG).count() == 1
    assert db.query(User).filter_by(email=demo.EMAIL).count() == 1
    assert (user.org_id, user.role, user.is_active) == (org.id, "demo", True)
    assert user.password_hash is None  # no password login exists for the demo
    assert db.query(Application).filter_by(org_id=org.id).count() == len(demo.APPS)
    assert [(a.name, a.draft_title, a.url) for a in apps] == [(s["name"], s["title"], s["url"]) for s in demo.APPS]
    assert [demo.normalize(a.draft_script) for a in apps] == [demo.normalize(s["script"]) for s in demo.APPS]
    assert db.query(Application).filter_by(id=theirs.id).one().draft_script == "theirs"  # another organization's

    ids = [a.id for a in apps]
    apps[0].draft_script, apps[0].draft_title, apps[1].is_active = "changed by someone", "x", False
    user.role, user.is_active = "admin", False
    user.password_hash = SOME_HASH
    db.commit()
    _, user2, apps2 = demo.seed_demo(db)
    assert [a.id for a in apps2] == ids
    assert demo.normalize(apps2[0].draft_script) == demo.normalize(SHOP) and apps2[0].draft_title == demo.APPS[0]["title"]
    assert apps2[1].is_active is True
    assert (user2.id, user2.role, user2.is_active) == (user.id, "demo", True)
    assert user2.password_hash is None
    assert demo.demo_org_id(db) == org.id
    assert demo.demo_apps(db, org.id) == {
        aid: {"script": spec["script"], "title": spec["title"], "prepared": None}
        for aid, spec in zip(ids, demo.APPS)}


def test_the_seed_never_touches_a_foreign_account_with_the_demos_address(sqlite_db, monkeypatch, capsys):
    from backend.db.models import Application, Organization, User
    db = sqlite_db
    customer = Organization(name="A customer", slug="customer")
    db.add(customer)
    db.commit()
    theirs = User(org_id=customer.id, email=demo.EMAIL, name="Their admin", role="admin", is_active=True)
    theirs.password_hash = SOME_HASH
    db.add(theirs)
    db.commit()
    with pytest.raises(demo.DemoSeedError, match="outside the demo organization"):
        demo.seed_demo(db)
    db.expire_all()
    again = db.query(User).filter_by(email=demo.EMAIL).one()
    assert (again.id, again.org_id, again.role, again.is_active) == (theirs.id, customer.id, "admin", True)
    assert again.password_hash == SOME_HASH
    assert db.query(Organization).filter_by(slug=demo.ORG_SLUG).count() == 0
    assert db.query(Application).count() == 0
    # make demo-seed says so and exits non-zero; the app's start logs it and goes on without a demo
    import backend.db as bdb
    monkeypatch.setattr(bdb, "_get_db_url", lambda: "sqlite://")
    monkeypatch.setattr(bdb, "init_db", lambda: None)
    monkeypatch.setattr(bdb, "get_db", lambda: iter([db]))
    with pytest.raises(SystemExit) as stop:
        demo.main()
    assert "outside the demo organization" in str(stop.value) and "in place" not in capsys.readouterr().out


def test_prepared_steps_are_kept_with_the_application_and_follow_its_script(sqlite_db):
    from backend.db.models import Application
    db = sqlite_db
    org, _, apps = demo.seed_demo(db)
    shop = apps[0].id
    assert demo.demo_apps(db, org.id)[shop]["prepared"] is None
    steps = [{"step_number": 1, "action_type": "navigate", "target": "https://www.saucedemo.com/"}]
    demo.store_prepared(db, shop, SHOP, steps)
    db.expire_all()
    assert demo.demo_apps(db, org.id)[shop]["prepared"] == steps
    assert db.query(Application).filter_by(id=shop).one().settings[demo.PREPARED]["hash"] == demo.script_hash(SHOP)
    demo.seed_demo(db)  # a seed keeps the preparation: the script is the same
    assert demo.demo_apps(db, org.id)[shop]["prepared"] == steps
    app = db.query(Application).filter_by(id=shop).one()
    app.draft_script = SHOP + "\nClick 'Logout'"  # a changed script is prepared again
    db.commit()
    assert demo.demo_apps(db, org.id)[shop]["prepared"] is None
    with pytest.raises(LookupError):
        demo.store_prepared(db, "no-such-app", SHOP, steps)


def test_run_times_are_the_newest_of_the_demo_only(sqlite_db):
    from backend.db.models import Organization, Run
    db = sqlite_db
    org, _, apps = demo.seed_demo(db)
    other = Organization(name="Other", slug="other")
    db.add(other)
    db.commit()
    for i in range(15):
        db.add(Run(org_id=org.id, app_id=apps[0].id, status="completed",
                   created_at=NOW.replace(tzinfo=None) - timedelta(minutes=i)))
    db.add(Run(org_id=other.id, status="completed", created_at=NOW.replace(tzinfo=None)))
    db.commit()
    times = demo.run_times(db, org.id)
    assert len(times) == demo.DAILY and times == sorted(times, reverse=True)
    assert times[0] == NOW and all(t.tzinfo is not None for t in times)
    assert demo.run_times(db, other.id) == [NOW]


def test_make_demo_seed_seeds_the_named_database_and_hides_its_password(sqlite_db, monkeypatch, capsys):
    import backend.db as db
    monkeypatch.setattr(db, "_get_db_url", lambda: "postgresql://runrobin:hunter2@db.example:5432/runrobin")
    monkeypatch.setattr(db, "init_db", lambda: None)
    monkeypatch.setattr(db, "get_db", lambda: iter([sqlite_db]))
    demo.main()
    out = capsys.readouterr().out
    assert "db.example" in out and "hunter2" not in out and demo.EMAIL in out
    assert "13 steps" in out and "8 steps" in out
    from backend.db.models import User
    assert sqlite_db.query(User).filter_by(email=demo.EMAIL).one().role == "demo"


def test_the_scripts_are_the_baseline_practice_tests():
    assert [a["name"] for a in demo.APPS[:2]] == ["Practice shop (Swag Labs)", "Practice web form (Selenium)"]
    assert SHOP.startswith("Open https://www.saucedemo.com/") and SHOP.endswith("'Thank you for your order!'")
    assert FORM.startswith("Open https://www.selenium.dev/selenium/web/web-form.html") and FORM.endswith("'Form submitted'")
    assert demo.normalize("  a \n\n b\n") == "a\nb" and demo.normalize(None) == ""


def test_req606_demo_folders_cases_are_stable_and_keep_legacy_content(sqlite_db):
    from backend.db.models import TestCase as Case, TestFolder as Folder
    db = sqlite_db
    org, _user, apps = demo.seed_demo(db)
    cases = db.query(Case).filter_by(org_id=org.id, source="demo").all()
    assert len(cases) == 4
    before = {c.app_id: c.id for c in cases}
    roots = db.query(Folder).filter_by(org_id=org.id, parent_id=None).all()
    assert {f.name for f in roots} == {"Proprietary solutions", "External solutions"}
    groups = {f.name: f.id for f in roots}
    for case in cases:
        index = [a.id for a in apps].index(case.app_id)
        assert case.folder_id == groups[demo.APPS[index].get("group", "External solutions")]
        assert case.steps == demo.parsed_steps(demo.APPS[index]["script"])
    old = Folder(org_id=org.id, name="Historical folder")
    db.add(old); db.flush()
    legacy = Case(org_id=org.id, app_id=apps[0].id, folder_id=old.id, title="Historical case")
    db.add(legacy); db.commit()
    demo.seed_demo(db)
    db.refresh(old); db.refresh(legacy)
    assert old.parent_id == groups["External solutions"] and legacy.folder_id == old.id
    assert {c.app_id: c.id for c in db.query(Case).filter_by(org_id=org.id, source="demo")} == before
    assert db.query(Case).filter_by(id=legacy.id).one().title == "Historical case"


def test_req606_entry_correction_reseeds_once_without_rewriting_failed_evidence(sqlite_db, monkeypatch):
    monkeypatch.setattr(demo.demo_visitors, "purge_stored", lambda db, org_id: None)  # REQ-612's clean-up has its own test
    """A revised fixture invalidates its old preparation, not the result that exposed it."""
    from copy import deepcopy
    from backend.db.models import Run, RunStep, TestCase as Case

    db = sqlite_db
    current = deepcopy(demo.APPS)
    previous = deepcopy(current)
    glass_spec = next(s for s in previous if s["name"] == "GlassHood")
    glass_spec["script"] = "\n".join([
        "Open https://app.glasshood.ai/demo", "Click 'Live demo'",
        "Check that the page shows 'Read-only' and 'All systems'"])
    with monkeypatch.context() as old:
        old.setattr(demo, "APPS", previous)
        org, _, apps = demo.seed_demo(db)
    app = next(a for a in apps if a.name == "GlassHood")
    case = db.query(Case).filter_by(app_id=app.id, source="demo").one()
    old_steps = demo.parsed_steps(glass_spec["script"])
    case.compiled_actions, case.status = old_steps, "compiled"
    demo.store_prepared(db, app.id, glass_spec["script"], old_steps)
    failed = Run(org_id=org.id, app_id=app.id, test_case_id=case.id, status="failed",
                 result_summary={"failed": 1, "script": glass_spec["script"]})
    db.add(failed); db.flush()
    evidence = RunStep(run_id=failed.id, step_order=2, action_type="click", status="failed",
                       action_detail={"user_text": "Click 'Live demo'"},
                       result={"summary": "Live demo was not visible; workspace already open"})
    db.add(evidence); db.commit()
    case_id, folder_id, version = case.id, case.folder_id, case.version
    original = (deepcopy(failed.result_summary), deepcopy(evidence.action_detail), deepcopy(evidence.result))
    neighbors = {c.id: (deepcopy(c.steps), c.version) for c in db.query(Case) if c.id != case.id}

    demo.seed_demo(db)
    demo.seed_demo(db)
    db.expire_all()
    revised = next(s for s in current if s["name"] == "GlassHood")["script"]
    assert case.id == case_id and case.folder_id == folder_id and case.version == version + 1
    assert case.steps == demo.parsed_steps(revised) and app.draft_script == revised
    assert case.compiled_actions is None and case.status == "draft"
    assert demo.demo_apps(db, org.id)[app.id]["prepared"] is None
    assert failed.status == evidence.status == "failed"
    assert (failed.result_summary, evidence.action_detail, evidence.result) == original
    assert {c.id: (c.steps, c.version) for c in db.query(Case) if c.id != case.id} == neighbors


def test_req606_the_seed_renames_our_solutions_and_keeps_the_folder(sqlite_db):
    from backend.db.models import TestCase as Case, TestFolder as Folder
    db = sqlite_db
    org, _user, _apps = demo.seed_demo(db)
    own = db.query(Folder).filter_by(org_id=org.id, name="Proprietary solutions").one()
    before_id, before_cases = own.id, {c.id for c in db.query(Case).filter_by(org_id=org.id, folder_id=own.id)}
    own.name = "Our solutions"; db.commit()
    demo.seed_demo(db)
    db.refresh(own)
    assert own.name == "Proprietary solutions" and own.id == before_id
    assert {c.id for c in db.query(Case).filter_by(org_id=org.id, folder_id=own.id)} == before_cases and before_cases
    assert db.query(Folder).filter_by(org_id=org.id, name="Our solutions").count() == 0
