"""TestRobin Auth — JWT verification for Auth0 integration.

Validates Bearer tokens from Auth0. When AUTH0_DOMAIN is not set,
authentication is disabled (development mode).
"""

import logging
import os
import time

import jwt
import requests

logger = logging.getLogger("testrobin")

AUTH0_DOMAIN = os.getenv("AUTH0_DOMAIN", "")
AUTH0_AUDIENCE = os.getenv("AUTH0_AUDIENCE", "https://testrobin.9robots.ai")
AUTH0_ALGORITHMS = ["RS256"]
# Explicit dev mode flag — auth disabled ONLY when explicitly set
AUTH_DEV_MODE = os.getenv("TESTROBIN_DEV_MODE", "false").lower() == "true"

# JWKS cache
_jwks_cache: dict | None = None
_jwks_fetched_at: float = 0
JWKS_CACHE_TTL = 3600  # 1 hour


def _get_jwks() -> dict:
    """Fetch and cache Auth0 JWKS (JSON Web Key Set)."""
    global _jwks_cache, _jwks_fetched_at

    if _jwks_cache and (time.time() - _jwks_fetched_at) < JWKS_CACHE_TTL:
        return _jwks_cache

    url = f"https://{AUTH0_DOMAIN}/.well-known/jwks.json"
    resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    _jwks_cache = resp.json()
    _jwks_fetched_at = time.time()
    return _jwks_cache


def verify_token(token: str) -> dict | None:
    """Verify a JWT token from Auth0.

    Returns the decoded payload if valid, None if auth is disabled,
    or raises ValueError on invalid token.
    """
    if not AUTH0_DOMAIN:
        if AUTH_DEV_MODE:
            return None  # auth explicitly disabled via TESTROBIN_DEV_MODE=true
        raise ValueError("AUTH0_DOMAIN not configured. Set TESTROBIN_DEV_MODE=true to disable auth.")

    if not token:
        raise ValueError("Missing token")

    try:
        unverified = jwt.get_unverified_header(token)
    except jwt.DecodeError as e:
        raise ValueError(f"Invalid token header: {e}")

    kid = unverified.get("kid")
    if not kid:
        raise ValueError("Token missing key ID")

    jwks = _get_jwks()
    rsa_key = None
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            rsa_key = jwt.algorithms.RSAAlgorithm.from_jwk(key)
            break

    if not rsa_key:
        raise ValueError("Unable to find matching key")

    try:
        payload = jwt.decode(
            token,
            rsa_key,
            algorithms=AUTH0_ALGORITHMS,
            audience=AUTH0_AUDIENCE,
            issuer=f"https://{AUTH0_DOMAIN}/",
        )
        return payload
    except jwt.ExpiredSignatureError:
        raise ValueError("Token expired")
    except jwt.InvalidAudienceError:
        raise ValueError("Invalid audience")
    except jwt.InvalidIssuerError:
        raise ValueError("Invalid issuer")
    except jwt.DecodeError as e:
        raise ValueError(f"Token decode error: {e}")


def get_user_id(payload: dict | None) -> str:
    """Extract user ID from token payload. Returns 'anonymous' if auth disabled."""
    if not payload:
        return "anonymous"
    return payload.get("sub", "anonymous")
