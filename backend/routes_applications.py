"""REQ-406, REQ-449, REQ-002 and REQ-003: an organization's applications, each one's draft script and
its documents (all require DB mode).

Moved unchanged out of backend/main.py on 2026-11-06, because main.py was over the 1500-line limit
(GR#2). main.py includes this router where these routes used to be, so the paths and their order
are the same.
"""
from typing import Optional

from fastapi import APIRouter, Header, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()


class CreateAppRequest(BaseModel):
    name: str
    url: Optional[str] = ""
    description: Optional[str] = ""


@router.post("/applications")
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


@router.get("/applications")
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


@router.get("/applications/{app_id}")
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


@router.put("/applications/{app_id}")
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


@router.get("/applications/{app_id}/draft")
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


@router.put("/applications/{app_id}/draft")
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


@router.delete("/applications/{app_id}")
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


@router.post("/applications/{app_id}/documents")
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


@router.get("/applications/{app_id}/documents")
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


@router.delete("/applications/{app_id}/documents/{doc_id}")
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


@router.post("/applications/{app_id}/compile-context")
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
