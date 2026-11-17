"""REQ-481: migration 006 adds runs.evidence, runs.owner and runs.heartbeat_at without touching a row.

Every schema a deployed database can be in is started twice through the app's own init_db: versioned at 002, 003 or
005 with a run in it, and made by create_all without a version. Old runs keep NULL in all three columns, which is
what tells a run from before REQ-481 from one whose evidence could not be saved.
"""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from backend import db
from backend.db.models import Base, Organization, Run

ROOT = Path(__file__).resolve().parents[2]
NEW = {"evidence", "owner", "heartbeat_at"}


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


def seed(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO organizations (id,name,slug) VALUES ('org','Org','org')"))
        c.execute(text("INSERT INTO applications (id,org_id,name) VALUES ('app','org','Application')"))
        c.execute(text("INSERT INTO test_cases (id,org_id,app_id,title) VALUES ('case','org','app','Keep me')"))
        c.execute(text("INSERT INTO runs (id,org_id,app_id,test_case_id,status,result_summary,tokens_consumed) "
                       "VALUES ('run','org','app','case','completed','{\"passed\": 3}',41)"))


def columns(engine):
    return {c["name"]: c for c in inspect(engine).get_columns("runs")}


@pytest.mark.parametrize("state", ["002", "003", "005", "create-all"])
def test_an_existing_database_gets_the_columns_once_and_keeps_its_runs(database, state):
    engine = create_engine(database)
    if state == "create-all":
        Base.metadata.create_all(engine)
    else:
        command.upgrade(config(database), state)
        assert not NEW & set(columns(engine)), "the old schema has none of them"
    seed(engine)
    for _ in range(2):   # two starts: the second finds nothing to do
        db.init_db()
        found = columns(engine)
        assert NEW <= set(found) and all(found[name]["nullable"] for name in NEW)
        with engine.connect() as c:
            assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "006"
            row = c.execute(text("SELECT status, result_summary, tokens_consumed, test_case_id, evidence, owner, "
                                 "heartbeat_at FROM runs WHERE id='run'")).one()
            assert tuple(row) == ("completed", '{"passed": 3}', 41, "case", None, None, None)
            assert c.execute(text("SELECT count(*) FROM runs")).scalar_one() == 1
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    engine.dispose()


def test_a_new_run_has_no_mark_unless_it_is_given_one(database):
    db.init_db()
    session = next(db.get_db())
    try:
        org = Organization(name="Fresh", slug="fresh")
        session.add(org)
        session.flush()
        plain, marked = Run(org_id=org.id), Run(org_id=org.id, evidence="durable-v1", owner="arn:aws:ecs:x:1:task/t#p1")
        session.add_all([plain, marked])
        session.commit()
        assert (plain.evidence, plain.owner, plain.heartbeat_at) == (None, None, None)   # no default writes the mark
        assert (marked.evidence, marked.owner) == ("durable-v1", "arn:aws:ecs:x:1:task/t#p1")
        assert "evidence" not in plain.to_dict()                                         # the API's answer is unchanged
    finally:
        session.close()


def test_the_way_back_drops_only_the_three_columns(database):
    engine = create_engine(database)
    command.upgrade(config(database), "005")
    seed(engine)
    before = set(columns(engine))
    command.upgrade(config(database), "006")
    command.downgrade(config(database), "005")
    assert set(columns(engine)) == before
    with engine.connect() as c:
        assert c.execute(text("SELECT status, tokens_consumed FROM runs WHERE id='run'")).one() == ("completed", 41)
    engine.dispose()
