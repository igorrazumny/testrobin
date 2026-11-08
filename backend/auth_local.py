"""RunRobin Local Auth — simple email/password with JWT tokens.

Separate from auth.py (Auth0 JWT verification). This module handles
local login for the MVP before Auth0 is wired into the dashboard.
"""

import logging
import os
import time

import bcrypt
import jwt

logger = logging.getLogger("runrobin")

JWT_SECRET = os.getenv("RUNROBIN_JWT_SECRET", "dev-secret-change-in-prod")
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_SECONDS = 86400  # 24 hours


def hash_password(plain: str) -> str:
    """Hash a plaintext password with bcrypt."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def create_access_token(user_id: str, org_id: str, email: str, role: str, extra: dict = None) -> str:
    """Create a signed JWT access token."""
    payload = {
        "sub": user_id,
        "org_id": org_id,
        "email": email,
        "role": role,
        "iat": int(time.time()),
        "exp": int(time.time()) + JWT_EXPIRY_SECONDS,
        **(extra or {}),  # REQ-612: the demo visitor's own id
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and verify a JWT access token. Raises ValueError on failure."""
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise ValueError("Token expired")
    except jwt.InvalidTokenError as e:
        raise ValueError(f"Invalid token: {e}")


# --- FastAPI dependency ---

# Mock user for dev mode (no DB)
_DEV_USER = type("DevUser", (), {
    "id": "dev-user", "org_id": "dev-org", "email": "dev@local",
    "name": "Dev User", "role": "admin", "is_active": True,
    "to_dict": lambda self: {
        "id": self.id, "org_id": self.org_id, "email": self.email,
        "name": self.name, "role": self.role, "is_active": True,
    },
})()


def get_current_user(authorization: str = None):
    """FastAPI dependency — extract current user from JWT or return dev user.

    Usage: current_user = Depends(get_current_user)
    """
    from backend.db import use_db

    dev_mode = os.getenv("RUNROBIN_DEV_MODE", "false").lower() == "true"

    if not use_db() or dev_mode:
        return _DEV_USER

    if not authorization or not authorization.startswith("Bearer "):
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Missing authorization token")

    token = authorization[7:]  # strip "Bearer "
    try:
        payload = decode_access_token(token)
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail=str(e))

    from backend.db import get_db
    from backend.db.queries import get_user_by_id
    db = next(get_db())
    try:
        user = get_user_by_id(db, payload["sub"])
        if not user:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="User not found")
        return user
    finally:
        db.close()
