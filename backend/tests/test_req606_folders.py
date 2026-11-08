"""REQ-606: folder CRUD, tenant boundaries and rolling old-writer compatibility."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend import db, auth_local, folders
from backend.db.models import Organization, Application, TestCase as Case
from backend.main import app


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "folders.db"))
    monkeypatch.setenv("RUNROBIN_USE_DB", "true")
    db.reset_engine(); db.init_db()
    session = next(db.get_db())
    session.add_all([Organization(id="o1", name="One", slug="one"), Organization(id="o2", name="Two", slug="two")])
    session.flush()
    session.add_all([Application(id="a1", org_id="o1", name="A"), Application(id="a2", org_id="o1", name="B"),
                     Application(id="a3", org_id="o2", name="Other")])
    session.flush()
    session.add_all([Case(id="c1", org_id="o1", app_id="a1", title="First", steps=[{"description": "Keep me"}]),
                     Case(id="c2", org_id="o1", app_id="a2", title="Second"), Case(id="c3", org_id="o2", app_id="a3", title="Private")])
    session.commit(); session.close()
    def user(authorization):
        if authorization not in ("one", "two", "demo"):
            raise HTTPException(401, "Sign in")
        return SimpleNamespace(id="u", org_id="o2" if authorization == "two" else "o1",
                               role="demo" if authorization == "demo" else "admin", email="test@example.test")
    monkeypatch.setattr(auth_local, "get_current_user", user)
    yield TestClient(app, headers={"Authorization": "one"})
    db.reset_engine()


def create(client, name, parent=None):
    r = client.post("/folders", json={"name": name, "parent_id": parent})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_nested_folders_move_cases_without_changing_application(environment):
    c = environment
    root = create(c, "Regression")
    child = create(c, "Inside", root)
    assert c.put("/test-cases/c1/folder", json={"folder_id": root}).json()["app_id"] == "a1"
    moved = c.put("/test-cases/c2/folder", json={"folder_id": child}).json()
    assert moved["app_id"] == "a2" and moved["folder_id"] == child
    assert c.put("/folders/"+child, json={"name": "Renamed"}).json()["name"] == "Renamed"
    with folders.organization_db("one") as (session, user):
        selected = folders.snapshot(session, user.org_id, root)
    assert [x["id"] for x in selected] == ["c1", "c2"]
    assert selected[0]["steps"] == [{"description": "Keep me"}]


def test_every_folder_path_refuses_other_organization_and_cycles(environment):
    c = environment
    one = create(c, "One")
    c.headers["Authorization"] = "two"
    two = create(c, "Other private folder")
    c.headers["Authorization"] = "one"
    for response in [
        c.post("/folders", json={"name": "X", "parent_id": two}),
        c.put("/folders/"+one, json={"parent_id": two}),
        c.put("/test-cases/c1/folder", json={"folder_id": two}),
        c.put("/test-cases/c3/folder", json={"folder_id": one}),
        c.get("/folders/"+two+"/cases"), c.delete("/folders/"+two),
    ]:
        assert response.status_code == 404
    child = create(c, "Child", one)
    assert c.put("/folders/"+one, json={"parent_id": child}).status_code == 409
    assert c.put("/folders/"+one, json={"parent_id": one}).status_code == 409
    assert "Other private folder" not in c.get("/folders").text
    c.headers.pop("Authorization")
    assert c.get("/folders").status_code == 401


def test_removing_parent_and_unfiled_preserves_cases_and_children(environment):
    c = environment
    root = create(c, "Root")
    child = create(c, "Child", root)
    c.put("/test-cases/c1/folder", json={"folder_id": root})
    result = c.delete("/folders/"+root)
    assert result.status_code == 200
    fallback = result.json()["cases_moved_to"]
    rows = c.get("/folders").json()["folders"]
    assert next(x for x in rows if x["id"] == child)["parent_id"] is None
    assert c.get("/folders/"+fallback+"/cases").json()["test_cases"][0]["id"] == "c1"
    replacement = c.delete("/folders/"+fallback).json()["cases_moved_to"]
    assert replacement != fallback
    assert c.get("/folders/"+replacement+"/cases").json()["test_cases"][0]["id"] == "c1"
    assert c.get("/test-cases/c1").json()["app_id"] == "a1"


def test_old_task_insert_without_folder_is_visible_and_assigned_once(environment):
    c = environment
    engine = db._get_engine()
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO test_cases (id,org_id,app_id,title) VALUES ('old-writer','o1','a1','Rolling overlap')"))
    first = c.get("/folders").json()["folders"]
    with engine.connect() as connection:
        assigned = connection.execute(text("SELECT folder_id FROM test_cases WHERE id='old-writer'")).scalar_one()
    assert assigned and any(f["id"] == assigned for f in first)
    assert any(x["id"] == "old-writer" for x in c.get("/folders/"+assigned+"/cases").json()["test_cases"])
    c.get("/folders")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT folder_id FROM test_cases WHERE id='old-writer'")).scalar_one() == assigned


def test_demo_cannot_edit_folders_or_move_cases(environment):
    c = environment
    fid = create(c, "Read only for demo")
    c.headers["Authorization"] = "demo"
    assert c.get("/folders").status_code == 200
    for response in [c.post("/folders", json={"name": "No"}), c.put("/folders/"+fid, json={"name": "No"}),
                     c.delete("/folders/"+fid), c.put("/test-cases/c1/folder", json={"folder_id": fid})]:
        assert response.status_code == 403
