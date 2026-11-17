"""REQ-606: old/current/fresh schemas preserve data and acquire folders once."""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from backend import db
from backend.db.models import Base, Organization, Application, TestCase as Case

ROOT = Path(__file__).resolve().parents[2]


def config(url):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture
def database(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "migration.db")
    monkeypatch.setenv("DATABASE_URL", url)
    db.reset_engine()
    yield url
    db.reset_engine()


def seed_old(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO organizations (id,name,slug) VALUES ('org','Org','org')"))
        c.execute(text("INSERT INTO users (id,org_id,email,name) VALUES ('user','org','u@example.test','User')"))
        c.execute(text("INSERT INTO applications (id,org_id,name) VALUES ('app','org','Application')"))
        c.execute(text("INSERT INTO test_cases (id,org_id,app_id,title) VALUES ('case','org','app','Keep me')"))
        c.execute(text("INSERT INTO runs (id,org_id,app_id,test_case_id) VALUES ('run','org','app','case')"))


@pytest.mark.parametrize("state", ["002", "003", "003-with-drafts", "create-all"])
def test_existing_data_and_folders_survive_two_startups(database, state):
    engine = create_engine(database)
    if state == "create-all":
        Base.metadata.create_all(engine)
    else:
        command.upgrade(config(database), "002" if state == "002" else "003")
    seed_old(engine)
    if state == "003-with-drafts":
        with engine.begin() as c:
            c.execute(text("ALTER TABLE applications ADD COLUMN draft_script TEXT"))
            c.execute(text("ALTER TABLE applications ADD COLUMN draft_title VARCHAR(255)"))
            c.execute(text("ALTER TABLE applications ADD COLUMN draft_updated_at DATETIME"))
            c.execute(text("UPDATE applications SET draft_script='Keep this draft'"))
    db.init_db()
    with engine.connect() as c:
        first = c.execute(text("SELECT folder_id FROM test_cases WHERE id='case'")).scalar_one()
        assert first
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "006"
    db.init_db()
    with engine.connect() as c:
        assert c.execute(text("SELECT folder_id FROM test_cases WHERE id='case'")).scalar_one() == first
        assert c.execute(text("SELECT count(*) FROM test_folders")).scalar_one() == 1
        assert c.execute(text("SELECT title FROM test_cases WHERE id='case'")).scalar_one() == "Keep me"
        assert c.execute(text("SELECT id FROM users")).scalar_one() == "user"
        assert c.execute(text("SELECT test_case_id FROM runs")).scalar_one() == "case"
        assert c.execute(text("PRAGMA foreign_key_check")).all() == []
        if state == "003-with-drafts":
            assert c.execute(text("SELECT draft_script FROM applications")).scalar_one() == "Keep this draft"
    engine.dispose()


def test_fresh_start_and_new_case_defaults(database):
    db.init_db()
    db.init_db()
    session = next(db.get_db())
    try:
        org = Organization(name="Fresh", slug="fresh")
        session.add(org); session.flush()
        app = Application(org_id=org.id, name="App")
        session.add(app); session.flush()
        a, b = Case(org_id=org.id, app_id=app.id, title="A"), Case(org_id=org.id, app_id=app.id, title="B")
        other = Case(org_id=org.id, title="Unassigned application")
        session.add_all([a, b, other]); session.commit()
        assert a.folder_id == b.folder_id and a.folder_id != other.folder_id
        assert all([a.folder_id, b.folder_id, other.folder_id])
    finally:
        session.close()


def test_unknown_revision_is_not_stamped_away(database, capfd):
    engine = create_engine(database)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        c.execute(text("INSERT INTO alembic_version VALUES ('unknown-revision')"))
    db.init_db()
    with engine.connect() as c:
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "unknown-revision"
    assert "Alembic upgrade failed" in capfd.readouterr().err
    assert "test_cases" not in inspect(engine).get_table_names()
    engine.dispose()
