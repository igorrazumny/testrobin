"""Tests for Auth0 JWT verification (TR-405)."""

import os
from unittest.mock import patch

import pytest

from backend.auth import verify_token, get_user_id


def test_auth_disabled_in_dev_mode():
    """When AUTH0_DOMAIN is empty and DEV_MODE is true, auth returns None."""
    from backend import auth
    original_domain = auth.AUTH0_DOMAIN
    original_dev = auth.AUTH_DEV_MODE
    auth.AUTH0_DOMAIN = ""
    auth.AUTH_DEV_MODE = True
    try:
        result = verify_token("any-token")
        assert result is None
    finally:
        auth.AUTH0_DOMAIN = original_domain
        auth.AUTH_DEV_MODE = original_dev


def test_auth_fails_closed_without_dev_mode():
    """When AUTH0_DOMAIN is empty and DEV_MODE is false, auth raises."""
    from backend import auth
    original_domain = auth.AUTH0_DOMAIN
    original_dev = auth.AUTH_DEV_MODE
    auth.AUTH0_DOMAIN = ""
    auth.AUTH_DEV_MODE = False
    try:
        with pytest.raises(ValueError, match="AUTH0_DOMAIN not configured"):
            verify_token("any-token")
    finally:
        auth.AUTH0_DOMAIN = original_domain
        auth.AUTH_DEV_MODE = original_dev


def test_auth_disabled_user_id():
    """Anonymous user when auth disabled."""
    assert get_user_id(None) == "anonymous"


def test_get_user_id_from_payload():
    payload = {"sub": "auth0|user123", "email": "user@example.com"}
    assert get_user_id(payload) == "auth0|user123"


def test_get_user_id_missing_sub():
    payload = {"email": "user@example.com"}
    assert get_user_id(payload) == "anonymous"


def test_verify_empty_token():
    """Empty token raises ValueError when auth is enabled."""
    from backend import auth
    original = auth.AUTH0_DOMAIN
    auth.AUTH0_DOMAIN = "test.auth0.com"
    try:
        with pytest.raises(ValueError, match="Missing token"):
            verify_token("")
    finally:
        auth.AUTH0_DOMAIN = original


def test_verify_invalid_token_header():
    """Malformed token raises ValueError."""
    from backend import auth
    original = auth.AUTH0_DOMAIN
    auth.AUTH0_DOMAIN = "test.auth0.com"
    try:
        with pytest.raises(ValueError, match="Invalid token"):
            verify_token("not-a-jwt")
    finally:
        auth.AUTH0_DOMAIN = original


def test_health_no_auth_required():
    """Health endpoint should work without auth."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
