"""RunRobin audit logging — append-only action recording."""

import logging

logger = logging.getLogger("runrobin")


def log_action(db, org_id, user_id, action, resource_type=None,
               resource_id=None, detail=None, ip_address=None):
    """Record an audit log entry. Fire-and-forget — never raises."""
    try:
        from backend.db.models import AuditLog
        entry = AuditLog(
            org_id=org_id, user_id=user_id, action=action,
            resource_type=resource_type, resource_id=resource_id,
            detail=detail, ip_address=ip_address,
        )
        db.add(entry)
        db.commit()
    except Exception as e:
        logger.warning("Audit log failed: %s", e)
        try:
            db.rollback()
        except Exception:
            pass
