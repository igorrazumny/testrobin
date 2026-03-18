"""RunRobin shared query helpers."""

from sqlalchemy.orm import Session

from backend.db.models import AuditLog, Organization, User


def get_user_by_email(db: Session, email: str):
    """Fetch active user by email."""
    return db.query(User).filter_by(email=email, is_active=True).first()


def get_user_by_id(db: Session, user_id: str):
    """Fetch active user by ID."""
    return db.query(User).filter_by(id=user_id, is_active=True).first()


def get_org_by_id(db: Session, org_id: str):
    """Fetch organization by ID."""
    return db.query(Organization).filter_by(id=org_id).first()


def create_audit_entry(
    db: Session, org_id: str, user_id: str, action: str,
    resource_type: str = None, resource_id: str = None,
    detail: dict = None, ip_address: str = None,
):
    """Create an append-only audit log entry."""
    entry = AuditLog(
        org_id=org_id, user_id=user_id, action=action,
        resource_type=resource_type, resource_id=resource_id,
        detail=detail, ip_address=ip_address,
    )
    db.add(entry)
    db.commit()
    return entry
