"""REQ-609: suite counts, a new test case in a suite, and a test case prepared and saved as itself."""
from backend import db
from backend.db.models import TestCase as Case
from backend.routes import test_cases
from backend.tests.test_req606_folders import environment, create  # noqa: F401 - the shared fixture


def row(case_id):
    session = next(db.get_db())
    try:
        return session.query(Case).filter_by(id=case_id).one()
    finally:
        session.close()


def test_a_suite_counts_its_test_cases_with_its_subsuites(environment):
    c = environment
    parent, child = create(c, "Parent"), None
    child = create(c, "Child", parent)
    for case in ("c1", "c2"):
        assert c.put(f"/test-cases/{case}/folder", json={"folder_id": child if case == "c1" else parent}).status_code == 200
    counts = {f["id"]: f["test_count"] for f in c.get("/folders").json()["folders"]}
    assert counts[parent] == 2 and counts[child] == 1


def test_the_case_answer_names_its_system_and_revision(environment):
    data = environment.get("/test-cases/c1").json()
    assert data["application_name"] == "A" and data["version"] in (1, None) and data["steps"] == [{"description": "Keep me"}]


def test_a_new_case_lands_in_the_suite_for_a_system_of_the_organization(environment):
    c = environment
    suite = create(c, "Suite")
    made = c.post(f"/folders/{suite}/cases", json={"title": "Fresh", "app_id": "a1"})
    assert made.status_code == 200 and made.json()["folder_id"] == suite and made.json()["app_id"] == "a1" and made.json()["steps"] == []
    assert c.post(f"/folders/{suite}/cases", json={"title": "No", "app_id": "a3"}).status_code == 404  # another organization's system
    assert c.post(f"/folders/{suite}/cases", json={"title": "No", "app_id": "a1"}, headers={"Authorization": "demo"}).status_code == 403


def test_prepare_compiles_only_this_case_and_never_creates_another(environment, monkeypatch):
    calls = []
    monkeypatch.setattr(test_cases, "compile_steps", lambda steps: calls.append(steps) or [{"intent": "compiled"}])
    c = environment
    session = next(db.get_db()); before = session.query(Case).count(); session.close()
    r = c.post("/test-cases/c1/prepare")
    assert r.status_code == 200 and r.json()["steps"] == [{"intent": "compiled"}] and calls == [[{"description": "Keep me"}]]
    assert c.post("/test-cases/c1/prepare").status_code == 200 and len(calls) == 1  # the compilation is kept
    session = next(db.get_db()); assert session.query(Case).count() == before; session.close()
    assert c.post("/test-cases/c3/prepare").status_code == 404  # another organization's case
    assert c.post("/test-cases/c2/prepare").status_code == 400  # no test steps yet


def test_saving_changed_steps_touches_only_this_case_and_never_runs_the_old_compilation(environment, monkeypatch):
    monkeypatch.setattr(test_cases, "compile_steps", lambda steps: [{"intent": steps[0]["description"]}])
    c = environment
    c.post("/test-cases/c1/prepare")
    assert row("c1").compiled_actions == [{"intent": "Keep me"}]
    before = row("c2")
    saved = c.put("/test-cases/c1", json={"title": "First", "steps": [{"step_number": 1, "description": "Changed"}]}).json()
    assert saved["compiled_actions"] is None
    assert c.post("/test-cases/c1/prepare").json()["steps"] == [{"intent": "Changed"}]
    after = row("c2")
    assert (after.title, after.steps, after.version) == (before.title, before.steps, before.version)


def test_a_compilation_is_never_published_over_a_newer_revision(environment, monkeypatch):
    c = environment
    def edit_during_compile(steps):
        assert c.put("/test-cases/c1", json={"steps": [{"step_number": 1, "description": "New"}]}).status_code == 200
        return [{"intent": steps[0]["description"]}]
    monkeypatch.setattr(test_cases, "compile_steps", edit_during_compile)
    r = c.post("/test-cases/c1/prepare")
    assert r.status_code == 409 and "changed" in r.json()["error"]
    assert row("c1").compiled_actions is None and row("c1").steps[0]["description"] == "New"
    monkeypatch.setattr(test_cases, "compile_steps", lambda steps: [{"intent": steps[0]["description"]}])
    assert c.post("/test-cases/c1/prepare").json()["steps"] == [{"intent": "New"}]
