"""RunRobin seed data — default organization and admin user."""

import logging
import os

import bcrypt

logger = logging.getLogger("runrobin")


DEFAULT_ORG_NAME = "9Robots"
DEFAULT_ORG_SLUG = "9robots"
_SEED_EMAIL = os.environ.get("RUNROBIN_SEED_EMAIL", "")
SEED_EMAIL_GIVEN = bool(_SEED_EMAIL.strip())   # an empty or blank setting counts as none
DEFAULT_EMAIL = _SEED_EMAIL if SEED_EMAIL_GIVEN else "admin@example.com"   # else the built-in identity
DEFAULT_PASSWORD = os.environ.get("RUNROBIN_SEED_PASSWORD", "Change-Me-On-First-Login-1!")
DEFAULT_NAME = "Admin"


def seed_defaults(db):
    """Create default org and admin user if they don't exist. Idempotent."""
    from backend.db.models import Organization, User

    org = db.query(Organization).filter_by(slug=DEFAULT_ORG_SLUG).first()
    if not org:
        org = Organization(name=DEFAULT_ORG_NAME, slug=DEFAULT_ORG_SLUG)
        db.add(org)
        db.commit()
        db.refresh(org)
        logger.info("Seeded organization: %s", org.name)

    user = db.query(User).filter_by(email=DEFAULT_EMAIL).first()
    # The built-in identity is seeded only into a database that has no administrator yet; an identity given in
    # RUNROBIN_SEED_EMAIL is seeded whenever it is missing.
    if not user and (SEED_EMAIL_GIVEN or db.query(User).filter_by(role="admin").first() is None):
        pw_hash = bcrypt.hashpw(
            DEFAULT_PASSWORD.encode("utf-8"), bcrypt.gensalt()
        ).decode("utf-8")
        user = User(
            org_id=org.id,
            email=DEFAULT_EMAIL,
            name=DEFAULT_NAME,
            role="admin",
            password_hash=pw_hash,
        )
        db.add(user)
        db.commit()
        logger.info("Seeded admin user: %s", user.email)

    return org, user
