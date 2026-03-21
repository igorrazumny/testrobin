"""RunRobin Application CRUD — create, list, update, delete applications."""

import hashlib
import logging
import os

from sqlalchemy.orm import Session

from backend.db.models import Application, ApplicationDocument

logger = logging.getLogger("runrobin")


def create_application(db: Session, org_id: str, name: str, url: str = None,
                       description: str = None) -> Application:
    """Create a new application."""
    app = Application(
        org_id=org_id, name=name, url=url, description=description,
    )
    db.add(app)
    db.commit()
    db.refresh(app)
    logger.info("Application created: %s (org=%s)", app.name, org_id)
    return app


def list_applications(db: Session, org_id: str) -> list:
    """List all active applications for an organization."""
    return (
        db.query(Application)
        .filter_by(org_id=org_id, is_active=True)
        .order_by(Application.created_at.desc())
        .all()
    )


def get_application(db: Session, org_id: str, app_id: str):
    """Get a single application by ID, scoped to org."""
    return (
        db.query(Application)
        .filter_by(id=app_id, org_id=org_id, is_active=True)
        .first()
    )


def update_application(db: Session, org_id: str, app_id: str, **kwargs) -> Application:
    """Update an application's fields."""
    app = get_application(db, org_id, app_id)
    if not app:
        return None
    allowed = {"name", "url", "description", "compiled_context", "settings"}
    for key, value in kwargs.items():
        if key in allowed:
            setattr(app, key, value)
    db.commit()
    db.refresh(app)
    return app


def delete_application(db: Session, org_id: str, app_id: str) -> bool:
    """Soft-delete an application."""
    app = get_application(db, org_id, app_id)
    if not app:
        return False
    app.is_active = False
    db.commit()
    return True


# --- Document management ---

UPLOAD_ROOT = os.environ.get("RUNROBIN_UPLOAD_DIR", "data/uploads")


def upload_document(db: Session, org_id: str, app_id: str, doc_type: str,
                    filename: str, content: bytes) -> ApplicationDocument:
    """Save uploaded document to local storage and record in DB."""
    app = get_application(db, org_id, app_id)
    if not app:
        return None

    content_hash = hashlib.sha256(content).hexdigest()
    safe_filename = os.path.basename(filename)
    doc_dir = os.path.join(UPLOAD_ROOT, org_id, app_id, "docs")
    os.makedirs(doc_dir, exist_ok=True)
    file_path = os.path.join(doc_dir, safe_filename)
    with open(file_path, "wb") as f:
        f.write(content)

    doc = ApplicationDocument(
        app_id=app_id, doc_type=doc_type, filename=safe_filename,
        gcs_uri=file_path, file_size_bytes=len(content),
        content_hash=content_hash,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    logger.info("Document uploaded: %s for app %s", filename, app_id)
    return doc


def list_documents(db: Session, org_id: str, app_id: str) -> list:
    """List documents for an application."""
    app = get_application(db, org_id, app_id)
    if not app:
        return []
    return (
        db.query(ApplicationDocument)
        .filter_by(app_id=app_id)
        .order_by(ApplicationDocument.created_at.desc())
        .all()
    )


def delete_document(db: Session, org_id: str, app_id: str, doc_id: str) -> bool:
    """Delete a document."""
    app = get_application(db, org_id, app_id)
    if not app:
        return False
    doc = db.query(ApplicationDocument).filter_by(id=doc_id, app_id=app_id).first()
    if not doc:
        return False
    if doc.gcs_uri and os.path.exists(doc.gcs_uri):
        os.remove(doc.gcs_uri)
    db.delete(doc)
    db.commit()
    return True
