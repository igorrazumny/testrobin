"""RunRobin audit logging — append-only action recording + consumption tracking."""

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


def log_consumption(event_type, model, tokens_used, cost_usd=None,
                    org_id=None, user_id=None, run_id=None):
    """Record LLM token consumption. Fire-and-forget — never raises."""
    try:
        from backend.db import use_db, get_db
        if not use_db():
            return
        from backend.db.models import ConsumptionLog
        db = next(get_db())
        try:
            entry = ConsumptionLog(
                org_id=org_id or "system", user_id=user_id,
                event_type=event_type, model=model or "unknown",
                tokens_used=tokens_used or 0, cost_usd=cost_usd,
                run_id=run_id,
            )
            db.add(entry)
            db.commit()
        finally:
            db.close()
    except Exception as e:
        logger.warning("Consumption log failed: %s", e)
