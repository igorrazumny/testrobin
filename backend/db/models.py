"""RunRobin ORM models — SQLAlchemy declarative base."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import declarative_base, relationship
from backend.db.folders import case_folder_default

Base = declarative_base()


def _uuid():
    return str(uuid.uuid4())


def _now():
    return datetime.now(timezone.utc)


class CompileCache(Base):
    """REQ-438: cached LLM compile output keyed by SHA-256(script_text) +
    compile_model. compile_steps() looks here first, returns the cached
    `compiled_json` on hit, runs the LLM + writes on miss. Per-hash
    entries never evicted (a handful of scripts per session, not worth
    a TTL/LRU).

    The compile_model is part of the key so swapping COMPILE_MODEL env
    var organically invalidates all stale entries.
    """
    __tablename__ = "compile_cache"

    script_hash = Column(String(64), primary_key=True)  # SHA-256 hex
    compile_model = Column(String(255), primary_key=True)
    compiled_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=_now)


class Application(Base):
    __tablename__ = "applications"

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    url = Column(String(2048), nullable=True)
    description = Column(Text, nullable=True)
    compiled_context = Column(Text, nullable=True)
    grounding_cache_gcs_uri = Column(String(2048), nullable=True)
    settings = Column(JSON, default=dict)
    is_active = Column(Boolean, default=True)
    # REQ-449: per-app draft script that survives browser/tab/account
    # changes. The Script Editor reads on app-select, writes on edit
    # (debounced). Compiled output stays in compile_cache (REQ-438) keyed
    # by SHA-256(script) so an edit naturally invalidates the cache.
    draft_script = Column(Text, nullable=True)
    draft_title = Column(String(255), nullable=True)
    draft_updated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    organization = relationship("Organization")
    documents = relationship("ApplicationDocument", back_populates="application")

    def to_dict(self):
        return {
            "id": self.id, "org_id": self.org_id, "name": self.name,
            "url": self.url, "description": self.description,
            "compiled_context": self.compiled_context,
            "settings": self.settings or {},
            "is_active": self.is_active,
            "draft_script": self.draft_script,
            "draft_title": self.draft_title,
            "draft_updated_at": self.draft_updated_at.isoformat() if self.draft_updated_at else None,
        }


class ApplicationDocument(Base):
    __tablename__ = "application_documents"

    id = Column(String(36), primary_key=True, default=_uuid)
    app_id = Column(String(36), ForeignKey("applications.id"), nullable=False)
    doc_type = Column(String(50), nullable=False)  # architecture / requirements / additional
    filename = Column(String(255), nullable=False)
    gcs_uri = Column(String(2048), nullable=True)
    file_size_bytes = Column(Integer, nullable=True)
    content_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=_now)

    application = relationship("Application", back_populates="documents")

    def to_dict(self):
        return {
            "id": self.id, "app_id": self.app_id, "doc_type": self.doc_type,
            "filename": self.filename, "file_size_bytes": self.file_size_bytes,
        }


class TestFolder(Base):
    """REQ-606: folders belong to an organization, independently of applications."""
    __tablename__ = "test_folders"
    __table_args__ = (UniqueConstraint("org_id", "default_key", name="uq_folder_default"),)

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    parent_id = Column(String(36), ForeignKey("test_folders.id"), nullable=True)
    name = Column(String(255), nullable=False)
    default_key = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=_now)

    def to_dict(self):
        return {"id": self.id, "name": self.name, "parent_id": self.parent_id}


class TestCase(Base):
    __tablename__ = "test_cases"
    # Nullable for additive migration of old SQLite tables; every app insert has this
    # connection-bound default, and the migration backfills every existing case.
    folder_id = Column(String(36), ForeignKey("test_folders.id", name="fk_case_folder"),
                       default=case_folder_default, nullable=True)

    id = Column(String(36), primary_key=True, default=_uuid)
    app_id = Column(String(36), ForeignKey("applications.id"), nullable=True)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    title = Column(String(500), nullable=False)
    steps = Column(JSON, default=list)
    compiled_actions = Column(JSON, nullable=True)
    source = Column(String(50), default="upload")  # upload / generated / recorded
    status = Column(String(50), default="draft")  # draft / compiled / archived
    version = Column(Integer, default=1)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    organization = relationship("Organization")

    def to_dict(self):
        return {
            "id": self.id, "app_id": self.app_id, "org_id": self.org_id, "folder_id": self.folder_id,
            "title": self.title, "steps": self.steps or [],
            "compiled_actions": self.compiled_actions,
            "source": self.source, "status": self.status, "version": self.version,
        }


class Run(Base):
    __tablename__ = "runs"

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    app_id = Column(String(36), ForeignKey("applications.id"), nullable=True)
    test_case_id = Column(String(36), ForeignKey("test_cases.id"), nullable=True)
    triggered_by = Column(String(36), ForeignKey("users.id"), nullable=True)
    trigger_type = Column(String(50), default="manual")  # manual / scheduled / api
    status = Column(String(50), default="pending")
    result_summary = Column(JSON, nullable=True)
    evidence_gcs_prefix = Column(String(2048), nullable=True)
    tokens_consumed = Column(Integer, default=0)
    created_at = Column(DateTime, default=_now)
    finished_at = Column(DateTime, nullable=True)
    # REQ-481 (migration 006). No code gives them a value yet, but every read and insert of a run names them, so
    # the migration must have run. No default: a row without the mark is a run from before TestRobin kept reports,
    # so the mark is only ever written on purpose, in the insert that creates a run.
    evidence = Column(String(32), nullable=True)       # "durable-v1" from REQ-481 on
    owner = Column(String(512), nullable=True)         # the ECS task's ARN and the process's start id
    heartbeat_at = Column(DateTime, nullable=True)     # when its owner last said it was still running it

    organization = relationship("Organization")
    steps = relationship("RunStep", back_populates="run", order_by="RunStep.step_order")

    def to_dict(self):
        return {
            "id": self.id, "org_id": self.org_id, "app_id": self.app_id,
            "test_case_id": self.test_case_id, "status": self.status,
            "result_summary": self.result_summary,
            "tokens_consumed": self.tokens_consumed,
        }


class RunStep(Base):
    __tablename__ = "run_steps"

    id = Column(String(36), primary_key=True, default=_uuid)
    run_id = Column(String(36), ForeignKey("runs.id"), nullable=False)
    step_order = Column(Integer, nullable=False)
    action_type = Column(String(50), nullable=False)
    action_detail = Column(JSON, nullable=True)
    status = Column(String(50), default="pending")
    result = Column(JSON, nullable=True)
    screenshot_gcs = Column(String(2048), nullable=True)
    hitl_requested = Column(Boolean, default=False)
    hitl_response = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=_now)

    run = relationship("Run", back_populates="steps")

    def to_dict(self):
        return {
            "id": self.id, "run_id": self.run_id, "step_order": self.step_order,
            "action_type": self.action_type, "status": self.status,
            "hitl_requested": self.hitl_requested,
        }


class AuditLog(Base):
    """Append-only audit log — no updated_at."""
    __tablename__ = "audit_log"

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=True)
    action = Column(String(100), nullable=False)
    resource_type = Column(String(100), nullable=True)
    resource_id = Column(String(36), nullable=True)
    detail = Column(JSON, nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime, default=_now)


class ConsumptionLog(Base):
    """Token/resource consumption tracking."""
    __tablename__ = "consumption_log"

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    user_id = Column(String(36), ForeignKey("users.id"), nullable=True)
    event_type = Column(String(100), nullable=False)
    tokens_used = Column(Integer, default=0)
    model = Column(String(100), nullable=True)
    cost_usd = Column(Float, nullable=True)
    run_id = Column(String(36), ForeignKey("runs.id"), nullable=True)
    created_at = Column(DateTime, default=_now)


class Organization(Base):
    __tablename__ = "organizations"

    id = Column(String(36), primary_key=True, default=_uuid)
    name = Column(String(255), nullable=False)
    slug = Column(String(100), unique=True, nullable=False)
    billing_tier = Column(String(50), default="free")
    max_seats = Column(Integer, default=5)
    settings = Column(JSON, default=dict)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    users = relationship("User", back_populates="organization")

    def to_dict(self):
        return {
            "id": self.id, "name": self.name, "slug": self.slug,
            "billing_tier": self.billing_tier, "max_seats": self.max_seats,
            "settings": self.settings or {},
        }


class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=_uuid)
    org_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    email = Column(String(320), unique=True, nullable=False)
    name = Column(String(255), nullable=False)
    role = Column(String(50), default="tester")  # admin / tester / viewer / service
    password_hash = Column(String(255), nullable=True)
    tier_override = Column(String(50), nullable=True)
    is_service_account = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    organization = relationship("Organization", back_populates="users")

    def to_dict(self):
        return {
            "id": self.id, "org_id": self.org_id, "email": self.email,
            "name": self.name, "role": self.role,
            "is_active": self.is_active,
        }
