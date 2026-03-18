"""Tests for all ORM models — creation and relationships."""

import os
import tempfile

import pytest


@pytest.fixture
def db():
    """Provide a fresh DB session with all tables."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"

    from backend.db import reset_engine, init_db, get_db
    reset_engine()
    init_db()

    gen = get_db()
    session = next(gen)
    yield session

    try:
        next(gen)
    except StopIteration:
        pass
    os.environ.pop("DATABASE_URL", None)
    reset_engine()
    os.unlink(db_path)


def test_all_tables_created(db):
    """init_db creates all 9 tables."""
    from sqlalchemy import inspect
    tables = set(inspect(db.bind).get_table_names())
    expected = {
        "organizations", "users", "applications", "application_documents",
        "test_cases", "runs", "run_steps", "audit_log", "consumption_log",
    }
    assert expected.issubset(tables), f"Missing: {expected - tables}"


def test_application_crud(db):
    """Create application linked to org."""
    from backend.db.models import Organization, Application
    org = Organization(name="Test", slug="test-app-crud")
    db.add(org)
    db.commit()
    app = Application(org_id=org.id, name="PKM", url="https://pkm.example.com")
    db.add(app)
    db.commit()
    db.refresh(app)
    assert app.id is not None
    assert app.org_id == org.id
    d = app.to_dict()
    assert d["name"] == "PKM"
    assert d["url"] == "https://pkm.example.com"


def test_application_document(db):
    """Create document linked to application."""
    from backend.db.models import Organization, Application, ApplicationDocument
    org = Organization(name="Test", slug="test-doc")
    db.add(org)
    db.commit()
    app = Application(org_id=org.id, name="App1")
    db.add(app)
    db.commit()
    doc = ApplicationDocument(
        app_id=app.id, doc_type="architecture",
        filename="arch.pdf", file_size_bytes=12345,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    assert doc.id is not None
    assert doc.app_id == app.id
    db.refresh(app)
    assert len(app.documents) == 1


def test_test_case(db):
    """Create test case with steps JSON."""
    from backend.db.models import Organization, TestCase
    org = Organization(name="Test", slug="test-tc")
    db.add(org)
    db.commit()
    tc = TestCase(
        org_id=org.id, title="Login Flow",
        steps=[{"action": "navigate", "target": "login"}],
        source="upload",
    )
    db.add(tc)
    db.commit()
    db.refresh(tc)
    assert tc.steps == [{"action": "navigate", "target": "login"}]
    assert tc.status == "draft"
    assert tc.version == 1


def test_run_with_steps(db):
    """Create run with run_steps."""
    from backend.db.models import Organization, Run, RunStep
    org = Organization(name="Test", slug="test-run")
    db.add(org)
    db.commit()
    run = Run(org_id=org.id, status="running")
    db.add(run)
    db.commit()
    step = RunStep(
        run_id=run.id, step_order=1, action_type="click",
        status="passed", action_detail={"target": "Submit"},
    )
    db.add(step)
    db.commit()
    db.refresh(run)
    assert len(run.steps) == 1
    assert run.steps[0].action_type == "click"


def test_audit_and_consumption(db):
    """Audit log and consumption log entries."""
    from backend.db.models import Organization, User, AuditLog, ConsumptionLog
    org = Organization(name="Test", slug="test-logs")
    db.add(org)
    db.commit()
    user = User(org_id=org.id, email="a@test.com", name="A", role="admin")
    db.add(user)
    db.commit()
    entry = AuditLog(
        org_id=org.id, user_id=user.id,
        action="app_create", resource_type="application",
        detail={"name": "New App"},
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    assert entry.created_at is not None
    assert entry.action == "app_create"
    log = ConsumptionLog(
        org_id=org.id, event_type="llm_compile",
        tokens_used=1500, model="gpt-5.2",
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    assert log.tokens_used == 1500
    assert log.model == "gpt-5.2"
