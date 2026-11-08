"""REQ-606 real PostgreSQL compatibility. Set REQ606_TEST_POSTGRES_URL to a disposable local server."""
import os
import uuid

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from backend import db, folders
from backend.db.models import Base
from backend.tests.test_req606_migration import config, seed_old


@pytest.fixture
def postgres(monkeypatch):
    admin_url = os.getenv("REQ606_TEST_POSTGRES_URL")
    if not admin_url:
        pytest.skip("REQ606_TEST_POSTGRES_URL not set; real PostgreSQL checks require an isolated server")
    name = "req606_" + uuid.uuid4().hex
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text('CREATE DATABASE "' + name + '"'))
    url = make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url)
    db.reset_engine()
    try:
        yield url
    finally:
        db.reset_engine()
        with admin.connect() as c:
            c.execute(text('DROP DATABASE "' + name + '" WITH (FORCE)'))
        admin.dispose()


@pytest.mark.parametrize("state", ["002", "003", "003-with-drafts", "create-all"])
def test_postgres_migration_twice_and_old_writer_overlap(postgres, state):
    engine = create_engine(postgres)
    if state == "create-all":
        Base.metadata.create_all(engine)
    else:
        command.upgrade(config(postgres), "002" if state == "002" else "003")
    seed_old(engine)
    if state == "003-with-drafts":
        command.upgrade(config(postgres), "004")
        with engine.begin() as c:
            c.execute(text("UPDATE applications SET draft_script='Keep production draft'"))
        command.stamp(config(postgres), "003")  # the exact known historical drift, only in this fixture
    db.init_db()
    with engine.connect() as c:
        first = c.execute(text("SELECT folder_id FROM test_cases WHERE id='case'")).scalar_one()
        assert first
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "005"
    # The old task's SQL still works during rollout and after a code rollback.
    with engine.begin() as c:
        c.execute(text("INSERT INTO test_cases (id,org_id,app_id,title) VALUES ('overlap','org','app','Old task')"))
        c.execute(text("UPDATE test_cases SET title='Old task updated' WHERE id='overlap'"))
    session = next(db.get_db())
    try:
        folders.assign_missing(session, "org")
        session.commit()
    finally:
        session.close()
    db.init_db()
    with engine.connect() as c:
        rows = c.execute(text("SELECT id,folder_id FROM test_cases ORDER BY id")).all()
        assert rows == [("case", first), ("overlap", first)]
        assert c.execute(text("SELECT count(*) FROM test_folders")).scalar_one() == 1
        assert c.execute(text("SELECT id FROM users")).scalar_one() == "user"
        assert c.execute(text("SELECT test_case_id FROM runs")).scalar_one() == "case"
        if state == "003-with-drafts":
            assert c.execute(text("SELECT draft_script FROM applications")).scalar_one() == "Keep production draft"
    engine.dispose()
