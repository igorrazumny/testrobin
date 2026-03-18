"""RunRobin Application CRUD — create, list, update, delete applications."""

import logging

from sqlalchemy.orm import Session

from backend.db.models import Application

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
