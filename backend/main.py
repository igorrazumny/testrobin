"""TestRobin Backend — FastAPI application."""

import asyncio
import base64
import json
import logging
import os
import re
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

from pathlib import Path

from fastapi import FastAPI, Header, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from backend.static_nocache import NoCacheStaticFiles  # REQ-572 (subclasses StaticFiles)
from typing import Optional
from pydantic import BaseModel, Field

print("REQ-526-PROBE startup", file=sys.stderr, flush=True)  # TODO: remove after REQ-526 verified in prod logs
logging.basicConfig(level=logging.INFO, force=True)  # REQ-526: override uvicorn root handler
logger = logging.getLogger("testrobin")
# REQ-538: the surgical setLevel/propagate fix did NOT unblock the
# testrobin logger on prod (verified 2026-05-31: Agent config + STEP logs
# still invisible after deploy). Something between this point and the
# actual logger.info calls still suppresses the named "testrobin" logger,
# while the "runrobin" logger from backend/db works fine via the same
# root handler. Stronger fix: attach an EXPLICIT StreamHandler on
# sys.stderr directly to the testrobin logger so messages reach stderr
# regardless of propagation / root handler / Uvicorn dictConfig state.
# Then propagate=False so we don't double-log via root.
logger.setLevel(logging.INFO)
_testrobin_handler = logging.StreamHandler(sys.stderr)
_testrobin_handler.setLevel(logging.INFO)
_testrobin_handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
logger.addHandler(_testrobin_handler)
logger.propagate = False
print("REQ-538-LOGGER-PROBE testrobin handler attached", file=sys.stderr, flush=True)
logger.info("REQ-538 testrobin logger initialized at INFO with direct stderr handler")

from backend.brainstorm import ask_brainstorm
from backend.grounding import vision_locate
from backend.compiler import compile_steps
from backend.evidence import EvidenceRecord, active_evidence
from backend.gap_analysis import analyze_gaps
from backend.generator import generate_test_cases
from backend.lora_pipeline import build_training_dataset, get_dataset_info, validate_dataset
from backend.orchestrator import (ExecutionRun, RunStatus, active_runs,
                                  execute_run, run_status_is_terminal)
from backend.agent_orchestrator import agent_execute_run
from backend.parallel import ParallelRun, execute_parallel_run, split_steps_for_parallel
from backend.parser import parse_test_case, parse_test_case_bytes
from backend.report import generate_report
from backend.traces import export_traces, get_trace, save_trace, trace_stats

# REQ-470 URL-scheme classification for injection_failed messages.
# - Restricted schemes (chrome://, devtools://, data:, etc.) = TargetError
#   (AI navigated to wrong page; step fails, run continues)
# - about:blank / about:* = transient REQ-062 startup state (not a failure)
# - Empty/null URL = tab closed mid-inject (transient, not infra)
# - Otherwise = InfraError (real infrastructure failure)
# Full REQ-459 taxonomy dispatch lands in PR 3.
_INJECTION_FAILED_RESTRICTED_SCHEMES = (
    "chrome://", "chrome-extension://", "devtools://",
    "file://", "view-source:", "data:",
    # Explicit handling — would otherwise default to infra_error
    # and abort runs when REQ-459 dispatch lands in PR 3.
    "blob:",       # programmatically created object URLs; AI shouldn't navigate here
    "javascript:", # JS-in-URL-bar; AI mistake territory
)

def _classify_injection_failed_url(tab_url: "str | None") -> str:
    """REQ-470: classify content.js injection failure by URL scheme.

    Accepts None (tab gone) or empty string — both return "transient".
    Returns one of: "transient", "target_error", "infra_error".
    """
    if not tab_url:
        return "transient"
    if tab_url == "about:blank" or tab_url.startswith("about:"):
        return "transient"
    if tab_url.startswith(_INJECTION_FAILED_RESTRICTED_SCHEMES):
        return "target_error"
    return "infra_error"


_version_file = Path(__file__).resolve().parent.parent / "VERSION"
APP_VERSION = _version_file.read_text().strip() if _version_file.exists() else "dev"

app = FastAPI(title="RunRobin", version=APP_VERSION)

# CORS — allow dashboard and extension origins
ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://localhost:8100,https://testrobin.ai,https://testrobin.9robots.ai",
).split(",")

CORS_ORIGIN_REGEX = os.getenv("CORS_ORIGIN_REGEX", r"https://testrobin-[a-z0-9-]+\.run\.app")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- DB initialization on startup ---
from backend.db import use_db as _use_db

if _use_db():
    from backend.db import init_db
    from backend.db.seed import seed_defaults
    from backend.db import get_db as _get_db_startup
    init_db()
    _startup_db = next(_get_db_startup())
    try:
        seed_defaults(_startup_db)
    finally:
        _startup_db.close()
    logger.info("Database initialized with seed data")

# --- REQ-448 startup configuration consistency check ---
# If AGENT_MODEL is a GPT variant but AGENT_PROVIDER is
# something other than 'openai', REQ-447's per-provider prompt switch will
# silently route GPT through the open-model minimal prompt — same regression
# REQ-447 just patched. Loud-fail at startup so misconfig is caught before
# any user-facing damage.
_AGENT_MODEL = os.getenv("AGENT_MODEL", "")
_AGENT_PROVIDER = os.getenv("AGENT_PROVIDER", "openai").lower()
if "gpt" in _AGENT_MODEL.lower() and _AGENT_PROVIDER != "openai":
    raise RuntimeError(
        f"REQ-448 startup check: AGENT_MODEL={_AGENT_MODEL!r} looks like a "
        f"GPT model but AGENT_PROVIDER={_AGENT_PROVIDER!r}. GPT models must "
        f"run with AGENT_PROVIDER=openai so REQ-447 prompt switch picks the "
        f"full STEP_PROMPT. Set AGENT_PROVIDER=openai or change AGENT_MODEL."
    )
logger.info("Agent config: provider=%s model=%s", _AGENT_PROVIDER, _AGENT_MODEL or "(default gpt-5.4)")


# --- Active connections (extension + local agent) ---
# session_id -> WebSocket
active_connections: dict[str, WebSocket] = {}

# session_id -> "extension" | "local"
session_types: dict[str, str] = {}

# --- Per-session message queues for orchestrator ---
# session_id -> asyncio.Queue (filled by WebSocket, consumed by orchestrator)
session_queues: dict[str, asyncio.Queue] = {}

# Thread pool for running orchestration in background
_executor = ThreadPoolExecutor(max_workers=4)


@app.get("/health")
def health():
    from backend.db import use_db
    return {
        "status": "ok",
        "service": "runrobin",
        "version": APP_VERSION,
        "connections": len(active_connections),
        "agents": sum(1 for t in session_types.values() if t == "local"),
        "extensions": sum(1 for t in session_types.values() if t == "extension"),
        "db_mode": use_db(),
    }


# --- Authentication ---


class LoginRequest(BaseModel):
    email: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@app.post("/auth/login")
def login(req: LoginRequest):
    """Authenticate with email/password, return JWT token."""
    from backend.db import use_db, get_db, init_db
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    from backend.db.models import User
    from backend.auth_local import verify_password, create_access_token

    db = next(get_db())
    try:
        user = db.query(User).filter_by(email=req.email, is_active=True).first()
        if not user or not user.password_hash:
            return JSONResponse(status_code=401, content={"error": "Invalid credentials"})
        if not verify_password(req.password, user.password_hash):
            return JSONResponse(status_code=401, content={"error": "Invalid credentials"})

        token = create_access_token(user.id, user.org_id, user.email, user.role)
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "login", "user", user.id)
        return {
            "token": token,
            "user": user.to_dict(),
        }
    finally:
        db.close()


@app.put("/users/me/password")
def change_password(req: ChangePasswordRequest, authorization: str = Header(None)):
    """Change the current user's password."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user, verify_password, hash_password
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    if not user.password_hash:
        return JSONResponse(status_code=400, content={"error": "No password set"})

    if not verify_password(req.current_password, user.password_hash):
        return JSONResponse(status_code=401, content={"error": "Current password incorrect"})

    if len(req.new_password) < 8:
        return JSONResponse(status_code=400, content={"error": "Password must be at least 8 characters"})

    db = next(get_db())
    try:
        from backend.db.models import User
        db_user = db.query(User).filter_by(id=user.id).first()
        db_user.password_hash = hash_password(req.new_password)
        db.commit()
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "change_password", "user", user.id)
        return {"changed": True}
    finally:
        db.close()


@app.get("/consumption")
def get_consumption(days: int = 30, authorization: str = Header(None)):
    """Get per-org consumption summary for the last N days."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import ConsumptionLog
    from datetime import datetime, timezone, timedelta
    db = next(get_db())
    try:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        entries = db.query(ConsumptionLog).filter(
            ConsumptionLog.org_id == user.org_id,
            ConsumptionLog.created_at >= since,
        ).all()
        total_tokens = sum(e.tokens_used or 0 for e in entries)
        total_cost = sum(e.cost_usd or 0.0 for e in entries)
        by_type = {}
        for e in entries:
            t = e.event_type or "unknown"
            if t not in by_type:
                by_type[t] = {"count": 0, "tokens": 0, "cost_usd": 0.0}
            by_type[t]["count"] += 1
            by_type[t]["tokens"] += e.tokens_used or 0
            by_type[t]["cost_usd"] += e.cost_usd or 0.0
        return {
            "org_id": user.org_id, "days": days,
            "total_tokens": total_tokens, "total_cost_usd": round(total_cost, 4),
            "total_calls": len(entries), "by_type": by_type,
        }
    finally:
        db.close()


# --- Application CRUD (requires DB mode) ---


class CreateAppRequest(BaseModel):
    name: str
    url: Optional[str] = ""
    description: Optional[str] = ""


@app.post("/applications")
def create_app(req: CreateAppRequest, authorization: str = Header(None)):
    """Create a new application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import create_application
    db = next(get_db())
    try:
        app_obj = create_application(db, user.org_id, req.name, req.url or "", req.description or "")
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "create_application", "application", app_obj.id)
        return app_obj.to_dict()
    finally:
        db.close()


@app.get("/applications")
def list_apps(authorization: str = Header(None)):
    """List all applications for the current user's organization."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import list_applications
    from backend.db.models import TestCase, ApplicationDocument
    from sqlalchemy import func
    db = next(get_db())
    try:
        apps = list_applications(db, user.org_id)
        app_ids = [a.id for a in apps]
        # Batch count queries (2 queries total, not 2N)
        tc_counts = {}
        doc_counts = {}
        if app_ids:
            for app_id, cnt in db.query(TestCase.app_id, func.count()).filter(
                    TestCase.app_id.in_(app_ids)).group_by(TestCase.app_id).all():
                tc_counts[app_id] = cnt
            for app_id, cnt in db.query(ApplicationDocument.app_id, func.count()).filter(
                    ApplicationDocument.app_id.in_(app_ids)).group_by(ApplicationDocument.app_id).all():
                doc_counts[app_id] = cnt
        result = []
        for a in apps:
            d = a.to_dict()
            d["test_case_count"] = tc_counts.get(a.id, 0)
            d["document_count"] = doc_counts.get(a.id, 0)
            result.append(d)
        return {"applications": result}
    finally:
        db.close()


@app.get("/applications/{app_id}")
def get_app(app_id: str, authorization: str = Header(None)):
    """Get a single application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import get_application
    db = next(get_db())
    try:
        app_obj = get_application(db, user.org_id, app_id)
        if not app_obj:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        return app_obj.to_dict()
    finally:
        db.close()


class UpdateAppRequest(BaseModel):
    name: str = None
    url: str = None
    description: str = None


@app.put("/applications/{app_id}")
def update_app(app_id: str, req: UpdateAppRequest, authorization: str = Header(None)):
    """Update an application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import update_application
    db = next(get_db())
    try:
        kwargs = {k: v for k, v in req.model_dump().items() if v is not None}
        app_obj = update_application(db, user.org_id, app_id, **kwargs)
        if not app_obj:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "update_application", "application", app_id)
        return app_obj.to_dict()
    finally:
        db.close()


class DraftScriptRequest(BaseModel):
    script: str = ""
    title: str = ""


@app.get("/applications/{app_id}/draft")
def get_app_draft(app_id: str, authorization: str = Header(None)):
    """REQ-449: per-application Script Editor draft. Returns the persisted
    draft_script + draft_title for the app, so the Script Editor reload
    is no longer dependent on browser localStorage. Compiled output lives
    separately in compile_cache (REQ-438) and is invalidated by script
    edits via the SHA-256 hash key."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    from backend.db.models import Application
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})
    user = get_current_user(authorization)
    db = next(get_db())
    try:
        app_obj = db.query(Application).filter_by(id=app_id, org_id=user.org_id).first()
        if not app_obj:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        return {
            "script": app_obj.draft_script or "",
            "title": app_obj.draft_title or "",
            "updated_at": app_obj.draft_updated_at.isoformat() if app_obj.draft_updated_at else None,
        }
    finally:
        db.close()


@app.put("/applications/{app_id}/draft")
def put_app_draft(app_id: str, req: DraftScriptRequest, authorization: str = Header(None)):
    """REQ-449: persist Script Editor content to the application's draft_script
    column. Called from the dashboard on debounced edit (500ms idle). Writes
    are idempotent — same content, same column, just a fresh updated_at."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    from backend.db.models import Application
    from datetime import datetime, timezone
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})
    user = get_current_user(authorization)
    db = next(get_db())
    try:
        app_obj = db.query(Application).filter_by(id=app_id, org_id=user.org_id).first()
        if not app_obj:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        app_obj.draft_script = req.script or ""
        app_obj.draft_title = req.title or ""
        app_obj.draft_updated_at = datetime.now(timezone.utc)
        db.commit()
        return {
            "script": app_obj.draft_script,
            "title": app_obj.draft_title,
            "updated_at": app_obj.draft_updated_at.isoformat(),
        }
    finally:
        db.close()


@app.delete("/applications/{app_id}")
def delete_app(app_id: str, authorization: str = Header(None)):
    """Soft-delete an application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import delete_application
    db = next(get_db())
    try:
        deleted = delete_application(db, user.org_id, app_id)
        if not deleted:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "delete_application", "application", app_id)
        return {"deleted": True}
    finally:
        db.close()


# --- Application Documents (requires DB mode) ---


@app.post("/applications/{app_id}/documents")
def upload_doc(app_id: str, file: UploadFile, doc_type: str = "additional",
               authorization: str = Header(None)):
    """Upload a document to an application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    raw = file.file.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        return JSONResponse(status_code=413, content={"error": "File too large (max 5 MB)"})

    from backend.applications import upload_document
    db = next(get_db())
    try:
        doc = upload_document(db, user.org_id, app_id, doc_type,
                              file.filename or "upload", raw)
        if not doc:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "upload_document", "document", doc.id,
                   detail={"app_id": app_id, "filename": file.filename})
        return doc.to_dict()
    finally:
        db.close()


@app.get("/applications/{app_id}/documents")
def list_docs(app_id: str, authorization: str = Header(None)):
    """List documents for an application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import list_documents
    db = next(get_db())
    try:
        docs = list_documents(db, user.org_id, app_id)
        return {"documents": [d.to_dict() for d in docs]}
    finally:
        db.close()


@app.delete("/applications/{app_id}/documents/{doc_id}")
def remove_doc(app_id: str, doc_id: str, authorization: str = Header(None)):
    """Delete a document."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import delete_document
    db = next(get_db())
    try:
        deleted = delete_document(db, user.org_id, app_id, doc_id)
        if not deleted:
            return JSONResponse(status_code=404, content={"error": "Document not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "delete_document", "document", doc_id,
                   detail={"app_id": app_id})
        return {"deleted": True}
    finally:
        db.close()


@app.post("/applications/{app_id}/compile-context")
def compile_app_context(app_id: str, authorization: str = Header(None)):
    """Compile uploaded documents into a static application context for AI calls."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.applications import compile_context
    db = next(get_db())
    try:
        result = compile_context(db, user.org_id, app_id)
        if result is None:
            return JSONResponse(status_code=404, content={"error": "Application not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "compile_context", "application", app_id,
                   detail={"context_length": len(result)})
        return {"compiled_context": result, "length": len(result)}
    finally:
        db.close()


@app.get("/sessions")
def list_sessions():
    """List active sessions with their type (extension/local)."""
    return {
        "sessions": [
            {"session_id": sid, "type": session_types.get(sid, "unknown")}
            for sid in active_connections
        ]
    }


MAX_UPLOAD_SIZE = 5 * 1024 * 1024  # 5 MB


def _read_and_parse(file: UploadFile) -> dict:
    """Read upload file and parse into steps (text or binary)."""
    raw = file.file.read(MAX_UPLOAD_SIZE + 1)
    if len(raw) > MAX_UPLOAD_SIZE:
        return {"error": "File too large (max 5 MB)"}

    fname = file.filename or "upload.txt"
    ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""

    try:
        if ext in ("pdf", "docx"):
            return parse_test_case_bytes(raw, fname)
        else:
            content = raw.decode("utf-8")
            return parse_test_case(content, fname)
    except Exception as e:
        return {"error": f"Parse error: {e}"}


@app.post("/test-cases/upload")
def upload_test_case(file: UploadFile):
    """Upload a test case file and parse it into steps."""
    parsed = _read_and_parse(file)
    if "error" in parsed:
        return parsed
    logger.info("Parsed %d steps from %s", len(parsed["steps"]), file.filename)
    return parsed


@app.post("/test-cases/parse-to-text")
def parse_to_text(file: UploadFile):
    """Parse a test case file and return step descriptions as editor-ready text."""
    parsed = _read_and_parse(file)
    if "error" in parsed:
        return parsed
    text = "\n".join(
        f"{s.get('step_number', i)}. {s.get('description', s.get('intent', ''))}"
        for i, s in enumerate(parsed["steps"], 1)
    )
    return {"title": parsed["title"], "text": text, "step_count": len(parsed["steps"])}


@app.post("/test-cases/compile")
def compile_test_case(file: UploadFile):
    """Upload, parse, and compile a test case into executable steps."""
    parsed = _read_and_parse(file)
    if "error" in parsed:
        return parsed
    compiled = compile_steps(parsed["steps"])
    logger.info("Compiled %d steps from %s", len(compiled), file.filename)
    return {
        "title": parsed["title"],
        "source_file": parsed["source_file"],
        "steps": compiled,
    }


class CompileStepsRequest(BaseModel):
    steps: list[dict]
    app_id: str = ""
    title: str = ""


class CompileTextRequest(BaseModel):
    text: str
    title: str = ""
    app_id: str = ""


@app.post("/test-cases/compile-text")
def compile_text(req: CompileTextRequest, authorization: str = Header(None)):
    """Parse plain-text script into executable steps via AI compilation."""
    from backend.auth_local import get_current_user
    user = get_current_user(authorization)
    lines = [l.strip() for l in req.text.strip().splitlines() if l.strip()]
    if not lines:
        return JSONResponse(status_code=400, content={"error": "No steps found in text"})
    steps = []
    for i, line in enumerate(lines, 1):
        cleaned = re.sub(r'^\d+[\.\)]\s*', '', line)
        steps.append({"step_number": i, "description": cleaned})
    compiled = compile_steps(steps)
    title = req.title or f"Script ({len(compiled)} steps)"
    result = {"title": title, "steps": compiled}

    # Persist to DB if app_id provided and DB mode active
    if req.app_id:
        from backend.db import use_db, get_db
        if use_db():
            from backend.db.models import TestCase
            db = next(get_db())
            try:
                tc = TestCase(
                    app_id=req.app_id, org_id=user.org_id,
                    title=title, steps=steps,
                    compiled_actions=compiled,
                    source="script", status="compiled",
                )
                db.add(tc)
                db.commit()
                db.refresh(tc)
                result["test_case_id"] = tc.id
                from backend.audit import log_action
                log_action(db, user.org_id, user.id, "create_test_case",
                           "test_case", tc.id, detail={"app_id": req.app_id})
            finally:
                db.close()

    logger.info("Compiled %d steps from text input", len(compiled))
    return result


@app.post("/test-cases/compile-steps")
def compile_steps_json(req: CompileStepsRequest, authorization: str = Header(None)):
    """Compile pre-parsed steps into executable format (for generated test cases)."""
    from backend.auth_local import get_current_user
    user = get_current_user(authorization)
    compiled = compile_steps(req.steps)
    result = {"steps": compiled}

    # Persist to DB if app_id provided and DB mode active
    if req.app_id:
        from backend.db import use_db, get_db
        if use_db():
            from backend.db.models import TestCase
            db = next(get_db())
            try:
                tc = TestCase(
                    app_id=req.app_id, org_id=user.org_id,
                    title=req.title or "Untitled",
                    steps=[s for s in req.steps],
                    compiled_actions=compiled,
                    source="upload", status="compiled",
                )
                db.add(tc)
                db.commit()
                db.refresh(tc)
                result["test_case_id"] = tc.id
                from backend.audit import log_action
                log_action(db, user.org_id, user.id, "create_test_case",
                           "test_case", tc.id, detail={"app_id": req.app_id})
            finally:
                db.close()

    return result


# REQ-530: test-case CRUD + generate + gaps routes moved to
# backend/routes/test_cases.py. Routes mount at the same paths with
# byte-identical bodies; no API contract change. Reduces main.py under the
# 1500-line file cap. Frontend dashboard/app.jsx refactor is REQ-520, separate.
from backend.routes.test_cases import router as test_cases_router
app.include_router(test_cases_router)


class BrainstormRequest(BaseModel):
    step_description: str
    target: str
    action_type: str
    error_history: list[str]
    app_context: str = ""


@app.post("/brainstorm")
def brainstorm_help(req: BrainstormRequest):
    """Ask ColdVault brainstorm for help when agent is stuck (TR-605)."""
    result = ask_brainstorm(
        step_description=req.step_description,
        target=req.target,
        action_type=req.action_type,
        error_history=req.error_history,
        app_context=req.app_context,
    )
    logger.info("Brainstorm: %d suggestions for '%s' (%s)",
                len(result.get("suggestions", [])),
                req.target,
                result.get("source", "unknown"))
    return result


# --- Trace collection endpoints (TR-603) ---


@app.get("/traces/{run_id}")
def get_run_trace(run_id: str):
    """Get the execution trace for a completed run."""
    trace = get_trace(run_id)
    if not trace:
        return {"error": f"No trace found for run: {run_id}"}
    return trace


@app.get("/traces")
def list_traces(days: int = 7):
    """Export traces from the last N days for training data."""
    records = export_traces(days=days)
    stats = trace_stats()
    return {"traces": records, "stats": stats}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    """WebSocket endpoint for Chrome Extension communication.

    Protocol:
    - Extension connects and sends {"type": "register", "session_id": "..."}
    - Backend sends commands: {"type": "execute_action", "step": N, "action": {...}}
    - Extension responds: {"type": "action_result", "step": N, "data": {...}}
    - REQ-528: the legacy DOM-summary message pair was retired with the
      vision-only architecture (REQ-529).
    """
    await ws.accept()
    session_id = None

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            msg_type = msg.get("type", "unknown")

            if msg_type == "register":
                session_id = msg.get("session_id", "default")
                agent_type = msg.get("agent_type", "extension")
                active_connections[session_id] = ws
                session_types[session_id] = agent_type
                session_queues[session_id] = asyncio.Queue()
                logger.info("%s registered: %s", agent_type.title(), session_id)
                await ws.send_json({"type": "registered", "session_id": session_id})

            elif msg_type in ("action_result", "hitl_response",
                               "screenshot_result", "scroll_result",
                               "marker_result"):
                # Route to orchestrator queue. REQ-058 (post-REQ-052): added
                # marker_result so the pre-click confirmation loop's
                # _wait_for_message("marker_result", ...) call inside
                # _confirm_click_position finds the reply instead of timing
                # out (which would silently abort every click step with
                # confirmation_unverified — observed 2026-05-22 20:42).
                # REQ-528: dom_state removed from the routed set; no caller.
                queue = session_queues.get(session_id)
                if queue:
                    queue.put_nowait(msg)
                if msg_type == "action_result":
                    logger.info("Action result for step %s: %s",
                                msg.get("step"), msg.get("data", {}).get("status"))
                elif msg_type == "screenshot_result":
                    logger.info("Screenshot received for step %s",
                                msg.get("step"))
                elif msg_type == "scroll_result":
                    logger.info("Scroll result for step %s: changed=%s",
                                msg.get("step"), msg.get("data", {}).get("changed"))
                elif msg_type == "marker_result":
                    logger.info("Marker result for step %s: kind=%s ok=%s",
                                msg.get("step"), msg.get("data", {}).get("kind"),
                                msg.get("data", {}).get("ok"))

            elif msg_type == "injection_failed":
                # REQ-470: extension surfaced content.js injection failure.
                tab_url = msg.get("url") or ""
                ext_err = msg.get("error", "unknown")
                # Previously stripped stage/attempts when
                # forwarding to session_queues, defeating the REQ-470 contract
                # update. Forward both verbatim so the REQ-459
                # orchestrator dispatch (PR 3) sees the spec-mandated shape.
                ext_stage = msg.get("stage", "retry")
                ext_attempts = msg.get("attempts")
                cls = _classify_injection_failed_url(tab_url)
                logger.warning("REQ-470 injection_failed %s url=%s err=%s stage=%s attempts=%s",
                               cls, tab_url[:120], ext_err[:200], ext_stage, ext_attempts)
                q = session_queues.get(session_id)
                if q is not None:
                    # An earlier version added a try/except asyncio.QueueFull guard.
                    # But asyncio.Queue()
                    # is unbounded by default — QueueFull cannot fire and the
                    # guard is dead code masking a latent memory-leak risk on
                    # abandoned sessions. The full fix (bounded queue +
                    # producer back-pressure or DLQ) is tracked as REQ-490;
                    # for PR 1 the guard remains defensively in case a future
                    # commit bounds the queue and forgets to add the guard.
                    try:
                        q.put_nowait({
                            "type": "injection_failed",
                            "url": tab_url,
                            "error": ext_err,
                            "classification": cls,
                            "stage": ext_stage,
                            "attempts": ext_attempts,
                        })
                    except asyncio.QueueFull:
                        logger.error("REQ-470 injection_failed dropped — "
                                     "session_queue full session=%s url=%s",
                                     session_id, tab_url[:120])

            elif msg_type == "extension_log":
                ext_level = msg.get("level", "info")
                ext_msg = msg.get("message", "")
                if ext_level == "error":
                    logger.error("[EXT] %s", ext_msg)
                elif ext_level == "warn":
                    logger.warning("[EXT] %s", ext_msg)
                else:
                    logger.info("[EXT] %s", ext_msg)

            elif msg_type in ("pong", "ping"):
                pass  # keepalive, no action needed

            else:
                logger.warning("Unknown message type: %s", msg_type)

    except WebSocketDisconnect:
        logger.info("Extension disconnected: %s", session_id)
    except Exception as e:
        logger.error("WebSocket error: %s", e)
    finally:
        if session_id and session_id in active_connections:
            del active_connections[session_id]
        if session_id and session_id in session_types:
            del session_types[session_id]
        if session_id and session_id in session_queues:
            del session_queues[session_id]


async def send_to_session(session_id: str, message: dict) -> bool:
    """Send a command to a connected extension or local agent."""
    ws = active_connections.get(session_id)
    if not ws:
        logger.warning("No connection for session: %s", session_id)
        return False
    await ws.send_json(message)
    return True


# Backward compatibility alias
send_to_extension = send_to_session


# --- Run execution endpoints ---


class StartRunRequest(BaseModel):
    session_id: str
    steps: list[dict]
    title: str = ""
    source_file: str = ""
    app_url: str = ""
    app_id: str = ""
    test_case_id: str = ""
    script_text: str = ""  # raw test script for agent goal
    headless: bool = False  # REQ-583: drive a server-side Playwright browser (no extension)


def _mirror_run_status_to_db(run, db_run_id):
    """REQ-485/REQ-582: mirror the terminal status (+ crash reason) to the DB so a
    refresh sees the real outcome, never a stale "running"."""
    if not db_run_id:
        return
    from backend.db import use_db, get_db
    if not use_db():
        return
    from backend.db.models import Run as RunModel
    db = next(get_db())
    try:
        db_run = db.query(RunModel).filter_by(id=db_run_id).first()
        if db_run:
            db_run.status = run.status.value
            # REQ-485: the Run table has no status_message column, so
            # carry the crash reason in result_summary (JSON) — the DB tier keeps
            # the diagnostic context, not just the trace.
            summary = run._summary()
            if run.status_message:
                summary = {**summary, "status_message": run.status_message}
            db_run.result_summary = summary
            db.commit()
        # NOTE (REQ-485): log_action fires even when db_run
        # is None (org_id=None). Behavior preserved.
        from backend.audit import log_action
        log_action(db, db_run.org_id if db_run else None, None,
                   "complete_run", "run", db_run_id,
                   detail={"status": run.status.value})
    finally:
        db.close()


def _finalize_run(run, record, db_run_id, run_id):
    """REQ-485/REQ-582: durably finalize a run's terminal status.

    Called AFTER ``run.ensure_terminal()`` has set a terminal status. Runs EVERY
    persistence step even if a prior step raises — INCLUDING a ``BaseException``
    (``SystemExit`` / ``KeyboardInterrupt`` / an explicitly-raised
    ``CancelledError``, REQ-485): an ordinary error is logged and swallowed;
    a ``BaseException`` is logged, the remaining steps still run, and it is
    re-raised at the end so the fatal signal is not itself swallowed. (A transient
    DB *write* failure is left to REQ-484; a hard kill is REQ-481 — neither masked.)
    """
    fatal_signals = []

    def _step(label, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — ordinary failure: log, keep persisting
            logger.error("REQ-485 finalize step %s failed: %s", label, exc, exc_info=True)
        except BaseException as exc:  # noqa: BLE001 — run remaining steps, then re-raise ALL
            logger.error("REQ-485 finalize step %s raised %r", label, exc, exc_info=True)
            fatal_signals.append(exc)

    _step("record.finalize", record.finalize)
    _step("push_run_event", lambda: push_run_event(run_id))              # REQ-040: flip live UI to done
    _step("save_trace", lambda: save_trace(run.to_dict()))              # REQ-582: durable trace
    _step("db_mirror", lambda: _mirror_run_status_to_db(run, db_run_id))  # REQ-582/485: DB status
    # NB BaseExceptionGroup is a Python 3.11+ builtin (REQ-485); the prod
    # image pins `python:3.11-slim` (Dockerfile), and CI/local run 3.13 — so it is
    # always defined. Do NOT run this service on <3.11.
    # REQ-485: surface EVERY fatal signal, not just the first — a later step's
    # SystemExit must not be lost behind an earlier step's KeyboardInterrupt.
    if len(fatal_signals) == 1:
        raise fatal_signals[0]
    if fatal_signals:
        raise BaseExceptionGroup(
            "REQ-485 finalize: multiple persistence steps raised fatal signals", fatal_signals)


async def _teardown_and_finalize(run, driver, record, db_run_id, run_id):
    """REQ-485: coerce to a terminal status, then GUARANTEE durable persistence.

    ensure_terminal() first sets the in-memory terminal status. The fallible
    browser teardown (driver.stop) + warning-surfacing run inside a ``try`` whose
    ``finally`` performs the (synchronous) persistence via _finalize_run() — so
    persistence completes even when teardown RAISES or is CANCELLED.

    Why the inner finally matters (REQ-485): asyncio.CancelledError — raised
    on SIGTERM / task-cancel at an await point such as ``await driver.stop()`` — is
    a BaseException, so a plain ``except Exception`` around driver.stop() does NOT
    catch it. Without the inner finally, a cancellation mid-teardown would skip the
    DB write and strand the row "running". _finalize_run() is synchronous, so once
    the finally is entered it always runs to completion before the cancellation
    (or teardown error) re-propagates.
    """
    run.ensure_terminal()
    teardown_exc = None
    try:
        if driver is not None:
            # REQ-583: free the heavy Chromium process; guarded so a teardown
            # error never masks the run outcome.
            try:
                await driver.stop()
            except Exception as _exc:  # noqa: BLE001
                logger.warning("REQ-583 headless stop failed: %s", _exc, exc_info=True)
            # REQ-586 No-Silent-Green: surface any structural wall the headless run
            # hit as loud run-level warnings. Guarded (REQ-485): though it is
            # documented as never-raising, defensive durability must not depend on
            # that — a warning-surfacing failure must NOT become a teardown fatal
            # that could group with / mask the real persistence signal below.
            from backend.headless_driver import surface_run_warnings
            try:
                surface_run_warnings(run, getattr(driver, "login_reason", None),
                                     getattr(driver, "walls", None))
            except Exception as _exc:  # noqa: BLE001 — best-effort; never block finalize
                logger.warning("REQ-586 surface_run_warnings failed: %s", _exc, exc_info=True)
    except BaseException as exc:  # noqa: BLE001 — capture a cancellation / fatal from teardown
        teardown_exc = exc
        raise
    finally:
        # Persistence MUST run (the durability invariant). If it ALSO raises a fatal
        # signal while a teardown fatal (e.g. a CancelledError) is in flight, surface
        # BOTH via a BaseExceptionGroup rather than letting the finalizer clobber the
        # cancellation (AC#1: a fatal signal is never swallowed). REQ-485.
        try:
            _finalize_run(run, record, db_run_id, run_id)
        except BaseException as fin_exc:  # noqa: BLE001
            if teardown_exc is not None and fin_exc is not teardown_exc:
                signals = []
                for _e in (teardown_exc, fin_exc):
                    signals.extend(_e.exceptions if isinstance(_e, BaseExceptionGroup) else [_e])
                raise BaseExceptionGroup(
                    "REQ-485: teardown and persistence both raised fatal signals", signals) from None
            raise


@app.post("/runs/start")
async def start_run(req: StartRunRequest, authorization: str = Header(None)):
    """Start executing compiled steps on a connected extension or agent.

    Requires an active WebSocket connection for the given session_id.
    Returns the run_id immediately; execution happens in background.
    """
    from backend.auth_local import get_current_user
    user = get_current_user(authorization)

    # REQ-583: headless is an SSRF primitive — it navigates arbitrary
    # URLs server-side and returns screenshots of the response. It is OFF by
    # default and only runs when HEADLESS_ENABLED is explicitly set, so
    # production (which does not set it) physically cannot trigger it until
    # URL allow-listing / anonymous-auth are built. Fail loudly when disabled.
    if req.headless and os.getenv("HEADLESS_ENABLED", "").strip().lower() not in ("true", "1", "yes"):
        # A security gate returns a proper 403 (so SSRF probes show up
        # in WAF/LB/telemetry), with a generic body (no env-var disclosure to a
        # prober). The other start_run rejections still use 200+{error};
        # harmonizing the whole route to 4xx is tracked as separate tech debt.
        logger.warning("REQ-583 headless run rejected: HEADLESS_ENABLED not set")
        return JSONResponse(status_code=403,
                            content={"error": "Headless execution is not permitted."})

    # REQ-583: headless runs drive an in-process Playwright browser and need NO
    # extension WebSocket session. The extension path is otherwise unchanged.
    if not req.headless and req.session_id not in active_connections:
        return {"error": f"No session connected: {req.session_id}"}

    if not req.steps:
        return {"error": "No steps to execute"}

    run_id = str(uuid.uuid4())

    # Load compiled application context from DB if available
    app_context = ""
    if req.app_id:
        from backend.db import use_db, get_db
        if use_db():
            from backend.applications import get_application
            _db = next(get_db())
            try:
                _app = get_application(_db, user.org_id, req.app_id)
                if _app and _app.compiled_context:
                    app_context = _app.compiled_context
            finally:
                _db.close()

    run = ExecutionRun(run_id=run_id, session_id=req.session_id, steps=req.steps,
                       app_url=req.app_url, app_id=req.app_id,
                       title=req.title or f"Run {run_id[:8]}",
                       org_id=user.org_id, app_context=app_context,
                       script_text=req.script_text)
    # REQ-586: record the run's OWN execution mode so the dashboard
    # gates the headless guardrail banner on the run, not the live UI toggle.
    run.headless = bool(req.headless)

    # REQ-583: choose the execution transport. Headless = an in-process
    # Playwright driver that owns its own queue + ws_send (a "virtual
    # extension"); extension = the live WebSocket session (unchanged).
    # The browser is LAUNCHED inside _run_and_trace (below), NOT here,
    # so its teardown is ALWAYS protected by that task's finally — setup code
    # between this point and create_task() can no longer leak a Chromium.
    driver = None
    if req.headless:
        from backend.headless_driver import HeadlessDriver
        driver = HeadlessDriver(run_id=run_id)
        queue = driver.queue
    else:
        queue = session_queues.get(req.session_id)
        if not queue:
            queue = asyncio.Queue()
            session_queues[req.session_id] = queue

    # Create evidence record so /reports/{run_id} works
    title = req.title or f"Run {run_id[:8]}"
    source_file = req.source_file or "api"
    record = EvidenceRecord(run_id=run_id, title=title, source_file=source_file)
    active_evidence[run_id] = record

    def _on_step_complete(step, result):
        """Callback: record evidence for each completed step."""
        # Use extension's raw status when available (evidence module expects
        # "done" not "passed"), fall back to orchestrator status
        raw_status = (result.result_data or {}).get("status", result.status.value)
        result_data = {
            "status": raw_status,
            "error": result.error,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            # REQ-582: route the agent's per-step done(summary) observation into the evidence.
            "step_summary": (result.result_data or {}).get("step_summary", ""),
        }
        # Preserve extension evidence (screenshots, DOM) if available
        if result.result_data:
            result_data["evidence"] = result.result_data.get("evidence", {})
        ev = record.add_step_evidence(step, result_data)
        # Record HITL intervention in evidence for ALCOA+ audit trail
        if result.result_data and result.result_data.get("hitl_intervention"):
            ev.hitl_intervention = result.result_data["hitl_intervention"]

        # Persist RunStep to DB for ALCOA+ audit trail
        if db_run_id:
            try:
                from backend.db import use_db, get_db
                if use_db():
                    from backend.db.models import RunStep
                    sdb = next(get_db())
                    try:
                        hitl = result.result_data.get("hitl_intervention") if result.result_data else None
                        rs = RunStep(
                            run_id=db_run_id,
                            step_order=step.get("step_number", 0),
                            action_type=step.get("action_type", "unknown"),
                            action_detail=step,
                            status=raw_status,
                            result=result_data,
                            hitl_requested=bool(hitl),
                            hitl_response=hitl,
                        )
                        sdb.add(rs)
                        sdb.commit()
                    finally:
                        sdb.close()
            except Exception as e:
                logger.warning("RunStep persist failed: %s", e)

        # REQ-040: notify any SSE subscribers that the run state changed.
        push_run_event(run_id)

    # Safe sender: uses current connection (survives reconnects), absorbs errors
    async def _safe_send(message):
        current_ws = active_connections.get(req.session_id)
        if not current_ws:
            logger.warning("No active connection for session %s (run %s)",
                           req.session_id, run_id)
            return
        try:
            await current_ws.send_json(message)
        except Exception as e:
            logger.warning("WebSocket send failed (run %s): %s", run_id, e)

    # Persist run to DB if DB mode active (must happen before async task)
    db_run_id = None
    if req.app_id:
        from backend.db import use_db, get_db
        if use_db():
            if user:
                from backend.db.models import Run
                db = next(get_db())
                try:
                    db_run = Run(
                        id=run_id, org_id=user.org_id, app_id=req.app_id,
                        test_case_id=req.test_case_id or None,
                        triggered_by=user.id, trigger_type="manual",
                        status="running",
                    )
                    db.add(db_run)
                    db.commit()
                    db_run_id = run_id
                    from backend.audit import log_action
                    log_action(db, user.org_id, user.id, "start_run", "run", run_id,
                               detail={"app_id": req.app_id, "steps": len(req.steps)})
                finally:
                    db.close()

    # Launch orchestrator in background task, save trace on completion
    _db_run_id = db_run_id  # capture for closure

    # REQ-583: the engine is transport-agnostic — pass the headless driver's
    # ws_send for a headless run, else the extension _safe_send closure.
    send_fn = driver.ws_send if driver is not None else _safe_send

    async def _run_and_trace():
        try:
            # Launch the headless browser INSIDE the task so the
            # finally below always tears it down (no leak if start() fails).
            if driver is not None:
                try:
                    await driver.start()
                except Exception as _start_exc:  # noqa: BLE001
                    # start() failure is ASYNC here (start_run already
                    # returned "started"). Mark the run ABORTED so the client/DB
                    # don't hang in "running" forever; the finally still finalizes
                    # the trace and tears the (partially-started) browser down.
                    logger.error("REQ-583 headless start failed (run %s): %r",
                                 run_id, _start_exc)
                    run.status = RunStatus.ABORTED
                    run.status_message = "headless browser failed to start"
                    return
            await agent_execute_run(run, send_fn, queue,
                                    on_step_complete=_on_step_complete)
        finally:
            # REQ-485: coerce a still-live run to a terminal status as the VERY
            # FIRST finally step — before any fallible cleanup (driver stop,
            # record.finalize) that could raise and skip it. ensure_terminal() is
            # an infallible in-memory mutation: a run left RUNNING/PENDING by an
            # unhandled exception or a graceful cancellation becomes FAILED, so the
            # persistence steps below (save_trace, the DB status mirror, the SSE
            # finish) write a terminal state instead of stranding the row "running".
            # COMPLETED/ABORTED are preserved.
            # REQ-485: coerce to a terminal status + durably persist it, structured
            # so persistence runs even if the browser teardown is CANCELLED
            # (asyncio.CancelledError is a BaseException, so `except Exception` on
            # driver.stop() would let it escape and skip the DB write -> a zombie
            # "running" row). _teardown_and_finalize() runs the fallible teardown in
            # a try whose inner `finally` performs the (synchronous) persistence,
            # so it completes even through a cancelled or raising teardown.
            await _teardown_and_finalize(run, driver, record, _db_run_id, run_id)
            # REQ-582: attach the verbal execution-summary narrative LAST. Best-effort, never
            # raises, bounded by its own timeout. An immediate report download gets the
            # deterministic fallback finalize() set; the richer narrative overwrites it seconds
            # later. /reports/{run_id} reads this SAME live record from active_evidence, so the
            # narrative is in the PDF with no extra save.
            await record.attach_narrative_async()

    asyncio.get_event_loop().create_task(_run_and_trace())

    logger.info("Run %s started for session %s (%d steps)",
                run_id, req.session_id, len(req.steps))

    return {"run_id": run_id, "status": "started", "total_steps": len(req.steps)}


class BatchRunRequest(BaseModel):
    session_id: str
    test_case_ids: list[str]
    app_url: str = ""
    app_id: str = ""


@app.post("/runs/start-batch")
async def start_batch_run(req: BatchRunRequest, authorization: str = Header(None)):
    """Run multiple test cases sequentially on one session. Continues on failure."""
    if req.session_id not in active_connections:
        return {"error": f"No session connected: {req.session_id}"}
    if not req.test_case_ids:
        return {"error": "No test cases specified"}

    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        cases = db.query(TestCase).filter(
            TestCase.id.in_(req.test_case_ids),
            TestCase.org_id == user.org_id,
        ).all()
        if not cases:
            return JSONResponse(status_code=404, content={"error": "No test cases found"})
        # Preserve requested order
        case_map = {tc.id: tc for tc in cases}
        ordered = [case_map[tid] for tid in req.test_case_ids if tid in case_map]
        case_data = [{"id": tc.id, "title": tc.title, "steps": tc.compiled_actions or tc.steps or []} for tc in ordered]
    finally:
        db.close()

    batch_id = str(uuid.uuid4())
    child_run_ids = []

    async def _safe_send(message):
        current_ws = active_connections.get(req.session_id)
        if current_ws:
            try:
                await current_ws.send_json(message)
            except Exception:
                pass

    async def _run_batch():
        queue = session_queues.get(req.session_id)
        if not queue:
            queue = asyncio.Queue()
            session_queues[req.session_id] = queue

        for idx, tc in enumerate(case_data):
            await _safe_send({"type": "batch_progress", "batch_id": batch_id,
                              "current": idx + 1, "total": len(case_data),
                              "test_case_title": tc["title"]})
            child_id = str(uuid.uuid4())
            child_run_ids.append(child_id)
            run = ExecutionRun(run_id=child_id, session_id=req.session_id,
                               steps=tc["steps"], app_url=req.app_url,
                               org_id=user.org_id)
            record = EvidenceRecord(run_id=child_id, title=tc["title"], source_file="batch")
            active_evidence[child_id] = record
            try:
                await execute_run(run, _safe_send, queue)
            except Exception as e:
                logger.warning("Batch child %s failed: %s", child_id, e)
            finally:
                record.finalize()
            save_trace(run.to_dict())

        await _safe_send({"type": "batch_complete", "batch_id": batch_id,
                          "child_run_ids": child_run_ids})

    asyncio.get_event_loop().create_task(_run_batch())
    logger.info("Batch %s started: %d test cases on session %s",
                batch_id, len(case_data), req.session_id)
    return {"batch_id": batch_id, "status": "started", "test_case_count": len(case_data)}


@app.post("/runs/{run_id}/stop")
def stop_run(run_id: str, authorization: str = Header(None)):
    """Stop a running test execution."""
    from backend.auth_local import get_current_user
    get_current_user(authorization)
    run = active_runs.get(run_id)
    if not run:
        logger.warning("Stop requested for unknown run %s (active_runs has %d entries: %s)",
                       run_id, len(active_runs), list(active_runs.keys())[:5])
        return JSONResponse(status_code=404, content={"error": "Run not found"})
    run.abort_requested = True
    logger.info("Run %s: stop requested by user (status was %s)", run_id, run.status.value)
    return {"run_id": run_id, "status": "stopping"}


@app.get("/runs")
def list_runs(app_id: str = None, authorization: str = Header(None)):
    """List execution runs, optionally filtered by app_id."""
    from backend.auth_local import get_current_user
    user = get_current_user(authorization)

    # In-memory runs — filtered by org_id
    in_mem = [{
        "run_id": r.run_id, "session_id": r.session_id,
        "status": r.status.value, "total_steps": len(r.steps),
        "started_at": r.started_at, "finished_at": r.finished_at,
        "summary": r._summary(),
        "app_id": r.app_id,
        "title": r.title,
    } for r in active_runs.values() if r.org_id == user.org_id]

    # Merge DB runs (completed runs that left memory)
    from backend.db import use_db, get_db
    if use_db():
        from backend.db.models import Run as RunModel
        try:
            db = next(get_db())
            try:
                mem_ids = {r["run_id"] for r in in_mem}
                query = db.query(RunModel).filter_by(org_id=user.org_id)
                if app_id:
                    query = query.filter_by(app_id=app_id)
                db_runs = query.order_by(RunModel.created_at.desc()).limit(100).all()
                for r in db_runs:
                    if r.id not in mem_ids:
                        in_mem.append({
                            "run_id": r.id, "session_id": "",
                            "status": r.status or "unknown",
                            "total_steps": 0,
                            "started_at": r.created_at.timestamp() if r.created_at else None,
                            "finished_at": r.updated_at.timestamp() if r.updated_at else None,
                            "summary": r.result_summary,
                            "app_id": r.app_id or "",
                            "title": r.test_case_id or "",
                        })
            finally:
                db.close()
        except Exception:
            pass  # Fall back to in-memory only

    # Filter in-memory runs by app_id if specified
    if app_id:
        in_mem = [r for r in in_mem if r.get("app_id") == app_id]

    in_mem.sort(key=lambda r: r.get("started_at") or 0, reverse=True)
    return {"runs": in_mem}


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    """Get the status and results of an execution run."""
    run = active_runs.get(run_id)
    if not run:
        return {"error": f"Run not found: {run_id}"}
    return run.to_dict()


# REQ-040: per-run event queues for the SSE push channel. Created lazily when
# the dashboard subscribes to /runs/{id}/stream. The producer (push_run_event,
# called from _on_step_complete) only pushes if a queue exists.
_run_event_queues: dict[str, asyncio.Queue] = {}


def push_run_event(run_id: str):
    """REQ-040: notify SSE subscribers that the run state changed.

    Pushes a snapshot of run.to_dict() onto the per-run queue if one exists.
    No-op if no client is subscribed (lazy queue allocation).
    """
    q = _run_event_queues.get(run_id)
    if q is None:
        return
    run = active_runs.get(run_id)
    if not run:
        return
    try:
        q.put_nowait(run.to_dict())
    except asyncio.QueueFull:
        # Unbounded by default; this branch is defensive only.
        pass


async def _run_event_stream(run_id):
    """REQ-040 SSE generator for a run's state — extracted from stream_run so the
    terminal break-condition is unit-testable without a live server / httpx
    (REQ-485). Yields a snapshot on connect, then each pushed event, and
    STOPS as soon as the run reaches a terminal status (completed/aborted/failed).
    """
    run = active_runs.get(run_id)
    if not run:
        yield f"event: error\ndata: {json.dumps({'error': 'run not found'})}\n\n"
        return

    # Initial snapshot — client gets full state without waiting for next event.
    snapshot = run.to_dict()
    yield f"data: {json.dumps(snapshot)}\n\n"
    if run_status_is_terminal(snapshot.get("status")):  # REQ-485 shared predicate
        return  # already terminal; don't subscribe

    q = _run_event_queues.setdefault(run_id, asyncio.Queue())
    try:
        while True:
            try:
                event = await asyncio.wait_for(q.get(), timeout=30.0)
            except asyncio.TimeoutError:
                # Heartbeat keeps idle proxies (Cloud Run) from killing the connection.
                yield ": keepalive\n\n"
                continue
            yield f"data: {json.dumps(event)}\n\n"
            if run_status_is_terminal(event.get("status")):  # REQ-485 shared predicate
                break
    finally:
        # Best-effort: if no other consumers, drop the queue so the dict
        # doesn't grow unbounded across runs.
        existing = _run_event_queues.get(run_id)
        if existing is q and q.empty():
            _run_event_queues.pop(run_id, None)


@app.get("/runs/{run_id}/stream")
async def stream_run(run_id: str):
    """REQ-040: server-sent events stream for a run's state.

    Yields a snapshot on connect, then a snapshot every time
    _on_step_complete pushes one. Closes when status reaches a terminal
    value (completed | aborted). Polling stays as fallback in the
    dashboard, so a failed SSE connection is not user-visible.
    """
    return StreamingResponse(
        _run_event_stream(run_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable proxy buffering on Cloud Run
        },
    )


@app.get("/runs/{run_id}/steps")
def get_run_steps(run_id: str, authorization: str = Header(None)):
    """Get persisted step-level detail for a run (ALCOA+ audit trail)."""
    from backend.db import use_db, get_db
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    from backend.auth_local import get_current_user
    from backend.db.models import RunStep
    user = get_current_user(authorization)
    db = next(get_db())
    try:
        steps = db.query(RunStep).filter_by(run_id=run_id).order_by(
            RunStep.step_order).all()
        return {"steps": [s.to_dict() for s in steps]}
    finally:
        db.close()


@app.get("/reports/{run_id}")
def get_report(run_id: str):
    """Generate and download PDF evidence report for a run."""
    record = active_evidence.get(run_id)
    if not record:
        return JSONResponse(
            status_code=404,
            content={"error": f"No evidence record for run: {run_id}"},
        )

    try:
        pdf_bytes = generate_report(record)
    except Exception as e:
        logger.error("PDF generation failed for %s: %s", run_id, e)
        return JSONResponse(
            status_code=500,
            content={"error": f"PDF generation failed: {e}"},
        )
    filename = f"testrobin_evidence_{run_id[:8]}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/evidence/{run_id}")
def get_evidence_json(run_id: str):
    """Get evidence summary for a run (without raw screenshot data)."""
    record = active_evidence.get(run_id)
    if not record:
        return {"error": f"No evidence for run: {run_id}"}
    return record.to_dict()


@app.get("/evidence/{run_id}/screenshots/{step_num}/{phase}")
def get_screenshot(run_id: str, step_num: int, phase: str):
    """Get a screenshot image for a specific step.

    Phases (REQ-420 added 'marker'):
      - before: state right before the action
      - after: state right after the action
      - marker: where the AI was targeting (REQ-052 live marker-visible
        screenshot, or REQ-049 synthetic red-dot overlay fallback)
    """
    if phase not in ("before", "after", "marker"):
        return {"error": "Phase must be 'before', 'after', or 'marker'"}
    record = active_evidence.get(run_id)
    if not record:
        return {"error": "No evidence"}
    for s in record.steps:
        if s.step_number == step_num:
            if phase == "before":
                shot = s.before_screenshot
            elif phase == "after":
                shot = s.after_screenshot
            else:
                shot = s.marker_screenshot
            if shot and "," in shot:
                b64_data = shot.split(",", 1)[1]
                return Response(
                    content=base64.b64decode(b64_data),
                    media_type="image/png",
                )
            return {"error": "No screenshot"}
    return {"error": "Step not found"}


# --- Parallel execution endpoint (TR-606) ---


class ParallelRunRequest(BaseModel):
    session_ids: list[str]
    steps: list[dict]


@app.post("/runs/parallel")
async def start_parallel_run(req: ParallelRunRequest):
    """Start parallel execution across multiple sessions."""
    missing = [sid for sid in req.session_ids if sid not in active_connections]
    if missing:
        return {"error": f"Sessions not connected: {missing}"}
    if not req.steps:
        return {"error": "No steps to execute"}

    run_id = str(uuid.uuid4())
    prun = ParallelRun(run_id=run_id, session_ids=req.session_ids, steps=req.steps)

    senders = {sid: active_connections[sid].send_json for sid in req.session_ids}
    queues = {sid: session_queues.get(sid, asyncio.Queue()) for sid in req.session_ids}

    async def _run_parallel():
        await execute_parallel_run(prun, senders, queues)
        save_trace(prun.to_dict())

    asyncio.get_event_loop().create_task(_run_parallel())
    return {"run_id": run_id, "status": "started", "sessions": len(req.session_ids)}


# --- LoRA pipeline endpoints (TR-604) ---


@app.post("/training/build")
def build_dataset(days: int = 30):
    """Build training dataset from execution traces."""
    return build_training_dataset(days=days)


@app.get("/training/datasets")
def list_datasets():
    """List available training datasets."""
    return get_dataset_info()


class ValidateRequest(BaseModel):
    dataset_name: str


@app.post("/training/validate")
def validate_training_dataset(req: ValidateRequest):
    """Validate a training dataset for fine-tuning readiness."""
    from backend.lora_pipeline import DATASET_DIR
    # Restrict to DATASET_DIR — prevent path traversal
    safe_name = Path(req.dataset_name).name  # strip any path components
    dataset_path = str(DATASET_DIR / safe_name)
    return validate_dataset(dataset_path)


# --- Agent version endpoint (for auto-update checks) ---

AGENT_LATEST_VERSION = os.getenv("TESTROBIN_AGENT_VERSION", "0.1.0")


@app.get("/agent/version")
def agent_version():
    """Return latest agent version for auto-update checks."""
    return {
        "latest_version": AGENT_LATEST_VERSION,
        "download_url": "",
        "release_notes": "",
    }


# --- Dashboard static files (must be last — catches all unmatched routes) ---
# REQ-572: NoCacheStaticFiles forces revalidation of the dashboard HTML/JS so a deploy is
# picked up immediately in the iframed Cloud Run URL (no manual hard-refresh).
_dashboard_dir = Path(__file__).resolve().parent.parent / "dashboard"
if _dashboard_dir.exists():
    app.mount("/", NoCacheStaticFiles(directory=str(_dashboard_dir), html=True), name="dashboard")
