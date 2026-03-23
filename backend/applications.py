"""RunRobin Application CRUD — create, list, update, delete applications."""

import hashlib
import io
import logging
import os

from sqlalchemy.orm import Session

from backend.db.models import Application, ApplicationDocument

logger = logging.getLogger("runrobin")

# --- Context compilation prompt ---

COMPILE_CONTEXT_PROMPT = """You are TestRobin's application context compiler. Given documentation
about a software application, produce a concise context block that helps an AI tester
understand and navigate the application.

DOCUMENTS:
{documents}

Produce a context block with these sections (skip any section if no info available):
1. APPLICATION OVERVIEW — what the application does, who uses it, key workflows
2. UI STRUCTURE — main pages/screens, navigation patterns, key UI elements
3. DATA & TERMINOLOGY — domain-specific terms, data types, field names
4. TESTING NOTES — known quirks, wait times, auth flows, common failure points

Rules:
- Be concise — this context is prepended to every AI call during test execution
- Focus on information that helps locate UI elements and validate outcomes
- Use specific names (button labels, field names, menu items) when mentioned in docs
- Maximum 1500 words
- Plain text only, no markdown headers"""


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


# --- Context compilation ---

def _extract_text(file_path: str, filename: str) -> str:
    """Extract text content from a document file (PDF, DOCX, or text)."""
    lower = filename.lower()
    try:
        with open(file_path, "rb") as f:
            raw = f.read()
    except (FileNotFoundError, OSError) as e:
        logger.warning("Cannot read doc %s: %s", file_path, e)
        return ""

    if lower.endswith(".pdf"):
        import pdfplumber
        pages = []
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    pages.append(text)
        return "\n\n".join(pages)

    if lower.endswith(".docx"):
        from docx import Document as DocxDocument
        doc = DocxDocument(io.BytesIO(raw))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip())

    # Plain text / CSV / JSON / anything else — read as UTF-8
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def compile_context(db: Session, org_id: str, app_id: str) -> str | None:
    """Compile uploaded documents into a static application context.

    Reads all docs for the app, extracts text, calls LLM to produce
    a concise context block, and saves it to Application.compiled_context.
    Returns the compiled context string, or None if app not found.
    """
    app = get_application(db, org_id, app_id)
    if not app:
        return None

    docs = list_documents(db, org_id, app_id)
    if not docs:
        # No docs — clear compiled context and return empty
        app.compiled_context = ""
        db.commit()
        return ""

    # Extract text from each document
    doc_texts = []
    for doc in docs:
        path = doc.gcs_uri
        if not path or not os.path.exists(path):
            continue
        text = _extract_text(path, doc.filename)
        if text.strip():
            header = f"--- {doc.filename} ({doc.doc_type}) ---"
            doc_texts.append(f"{header}\n{text[:8000]}")  # cap per doc

    if not doc_texts:
        app.compiled_context = ""
        db.commit()
        return ""

    combined = "\n\n".join(doc_texts)
    prompt = COMPILE_CONTEXT_PROMPT.format(documents=combined[:30000])

    # Call LLM to compile
    from backend.grounding import _call_chat
    try:
        context = _call_chat(prompt)
        context = context.strip()
    except Exception as e:
        logger.warning("Context compilation LLM call failed: %s", e)
        # Fallback: use raw doc text truncated
        context = f"APPLICATION DOCUMENTS:\n{combined[:3000]}"

    # Prepend app metadata
    header_parts = []
    if app.name:
        header_parts.append(f"Application: {app.name}")
    if app.url:
        header_parts.append(f"URL: {app.url}")
    if app.description:
        header_parts.append(f"Description: {app.description}")
    if header_parts:
        context = "\n".join(header_parts) + "\n\n" + context

    app.compiled_context = context
    db.commit()
    db.refresh(app)
    logger.info("Compiled context for app %s: %d chars from %d docs",
                app_id, len(context), len(doc_texts))
    return context
