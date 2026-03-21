"""Tests for local authentication — password hashing, JWT, login endpoint."""

import os
import tempfile
import time

import pytest


def test_hash_and_verify():
    """Password hash round-trip works."""
    from backend.auth_local import hash_password, verify_password
    hashed = hash_password("Welcome123!")
    assert verify_password("Welcome123!", hashed)
    assert not verify_password("wrong", hashed)


def test_create_and_decode_jwt():
    """JWT create/decode round-trip."""
    from backend.auth_local import create_access_token, decode_access_token
    token = create_access_token("uid-1", "org-1", "test@test.com", "admin")
    payload = decode_access_token(token)
    assert payload["sub"] == "uid-1"
    assert payload["org_id"] == "org-1"
    assert payload["email"] == "test@test.com"
    assert payload["role"] == "admin"


def test_decode_expired_jwt():
    """Expired JWT raises ValueError."""
    import jwt as pyjwt
    from backend.auth_local import JWT_SECRET, JWT_ALGORITHM, decode_access_token
    token = pyjwt.encode(
        {"sub": "x", "exp": int(time.time()) - 10},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )
    with pytest.raises(ValueError, match="expired"):
        decode_access_token(token)


def test_decode_invalid_jwt():
    """Garbage token raises ValueError."""
    from backend.auth_local import decode_access_token
    with pytest.raises(ValueError, match="Invalid"):
        decode_access_token("not.a.token")


@pytest.fixture
def db_client():
    """FastAPI test client with DB enabled and seeded."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"

    from backend.db import reset_engine, init_db, get_db
    from backend.db.seed import seed_defaults
    reset_engine()
    init_db()

    gen = get_db()
    db = next(gen)
    seed_defaults(db)
    try:
        next(gen)
    except StopIteration:
        pass

    from starlette.testclient import TestClient
    from backend.main import app
    client = TestClient(app)
    yield client

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    reset_engine()
    os.unlink(db_path)


def test_login_success(db_client):
    """Login with correct credentials returns token."""
    from backend.db.seed import DEFAULT_EMAIL, DEFAULT_PASSWORD
    resp = db_client.post("/auth/login", json={
        "email": DEFAULT_EMAIL,
        "password": DEFAULT_PASSWORD,
    })
    assert resp.status_code == 200
    data = resp.json()
    assert "token" in data
    assert data["user"]["email"] == DEFAULT_EMAIL
    assert data["user"]["role"] == "admin"


def test_login_wrong_password(db_client):
    """Login with wrong password returns 401."""
    from backend.db.seed import DEFAULT_EMAIL
    resp = db_client.post("/auth/login", json={
        "email": DEFAULT_EMAIL,
        "password": "WrongPassword!",
    })
    assert resp.status_code == 401


def test_login_unknown_email(db_client):
    """Login with unknown email returns 401."""
    resp = db_client.post("/auth/login", json={
        "email": "nobody@test.com",
        "password": "whatever",
    })
    assert resp.status_code == 401


def test_health_includes_db_mode(db_client):
    """Health endpoint includes db_mode flag."""
    resp = db_client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "db_mode" in data
    assert data["db_mode"] is True
    assert data["service"] == "runrobin"


def _login(client):
    """Helper: login and return auth header dict."""
    from backend.db.seed import DEFAULT_EMAIL, DEFAULT_PASSWORD
    resp = client.post("/auth/login", json={
        "email": DEFAULT_EMAIL, "password": DEFAULT_PASSWORD,
    })
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_change_password_success(db_client):
    """Change password with correct current password succeeds."""
    from backend.db.seed import DEFAULT_PASSWORD
    headers = _login(db_client)
    resp = db_client.put("/users/me/password", json={
        "current_password": DEFAULT_PASSWORD,
        "new_password": "NewSecure99!",
    }, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["changed"] is True

    # Old password no longer works
    from backend.db.seed import DEFAULT_EMAIL
    resp2 = db_client.post("/auth/login", json={
        "email": DEFAULT_EMAIL, "password": DEFAULT_PASSWORD,
    })
    assert resp2.status_code == 401

    # New password works
    resp3 = db_client.post("/auth/login", json={
        "email": DEFAULT_EMAIL, "password": "NewSecure99!",
    })
    assert resp3.status_code == 200


def test_change_password_wrong_current(db_client):
    """Change password with wrong current password returns 401."""
    headers = _login(db_client)
    resp = db_client.put("/users/me/password", json={
        "current_password": "WrongOldPassword!",
        "new_password": "NewSecure99!",
    }, headers=headers)
    assert resp.status_code == 401


def test_change_password_too_short(db_client):
    """Change password with new password under 8 chars returns 400."""
    from backend.db.seed import DEFAULT_PASSWORD
    headers = _login(db_client)
    resp = db_client.put("/users/me/password", json={
        "current_password": DEFAULT_PASSWORD,
        "new_password": "short",
    }, headers=headers)
    assert resp.status_code == 400
