"""REQ-492: GET /auth/me confirms a login before the dashboard or the sign-in page shows anything
(backend/main.py), and the live demo's guard lets the demo's own login reach it (backend/demo.py).
The app's own tokens; the user lookup is a stand-in."""
import pytest

from backend import auth_local, demo
from backend.tests.test_req598_demo import MAIN_APP, _Session, call, token
# REQ-612: the demo's login belongs to a registered visitor, or the guard answers 401 "session ended". This
# autouse fixture registers the visitor that token() names, here as in the demo's own tests.
from backend.tests.test_req598_demo import the_visitor  # noqa: F401


HASH_STAND_IN = "SOME_HASH"  # a stored hash as the user row would carry it; it must never be returned


class _U:
    def __init__(self, uid, org, role):
        self.id, self.org_id, self.email, self.name, self.role = uid, org, f"{uid}@example.com", uid, role
        self.is_active = True
        self.password_hash = HASH_STAND_IN

    def to_dict(self):
        return {"id": self.id, "org_id": self.org_id, "email": self.email, "name": self.name, "role": self.role,
                "is_active": self.is_active}


@pytest.fixture
def app(monkeypatch):
    import backend.db as db
    import backend.db.queries as queries
    users = {"u1": _U("u1", "org-1", "admin"), "u-demo": _U("u-demo", "org-demo", "demo")}
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([_Session()]))
    monkeypatch.setattr(queries, "get_user_by_id", lambda s, uid: users.get(uid))
    monkeypatch.delenv("RUNROBIN_DEV_MODE", raising=False)
    return demo.mount(MAIN_APP)


def test_auth_me_answers_only_a_login_the_server_accepts(app):
    assert call(app, "GET", "/auth/me").status_code == 401
    assert call(app, "GET", "/auth/me", auth="Bearer not-a-token").status_code == 401
    assert call(app, "GET", "/auth/me", auth=token("admin", sub="u1", org="org-1", expires_in=-10)).status_code == 401
    assert call(app, "GET", "/auth/me", auth=token("admin", sub="u1", org="org-1",
                                                    key="another-signing-key-32-bytes-long!!")).status_code == 401
    assert call(app, "GET", "/auth/me", auth=token("admin", sub="nobody", org="org-1")).status_code == 401
    r = call(app, "GET", "/auth/me", auth=token("admin", sub="u1", org="org-1"))
    assert r.status_code == 200
    assert r.json()["user"] == {"id": "u1", "org_id": "org-1", "email": "u1@example.com", "name": "u1", "role": "admin",
                                "is_active": True}
    assert "password" not in r.text and HASH_STAND_IN not in r.text


def test_the_demos_login_reaches_auth_me_through_its_guard(app):
    r = call(app, "GET", "/auth/me", auth=token("demo"))
    assert r.status_code == 200 and r.json()["user"]["role"] == "demo" and r.json()["user"]["id"] == "u-demo"
    assert "/auth/me" in demo.READS


def test_auth_me_needs_no_login_without_a_database(monkeypatch):
    import backend.db as db
    monkeypatch.setattr(db, "use_db", lambda: False)
    r = call(MAIN_APP, "GET", "/auth/me")
    assert r.status_code == 200 and r.json()["user"]["id"] == auth_local._DEV_USER.id
