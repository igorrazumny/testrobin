"""REQ-572: the dashboard HTML/JS is served with Cache-Control: no-cache so the iframed
Cloud Run URL revalidates after a deploy (no stale app.compiled.js). Tested in isolation —
no full-app/DB import needed."""

from pathlib import Path

from starlette.applications import Starlette
from starlette.testclient import TestClient

from backend.static_nocache import NoCacheStaticFiles

_DASH = Path(__file__).resolve().parents[2] / "dashboard"


def _client():
    app = Starlette()
    app.mount("/", NoCacheStaticFiles(directory=str(_DASH), html=True), name="dashboard")
    return TestClient(app)


def test_req572_index_html_is_no_cache():
    """The entrypoint HTML must revalidate (root '/' -> index.html in html mode)."""
    c = _client()
    r = c.get("/")
    assert r.status_code == 200
    assert "no-cache" in r.headers.get("cache-control", "")


def test_req572_index_html_direct_is_no_cache():
    c = _client()
    r = c.get("/index.html")
    assert r.status_code == 200
    assert "no-cache" in r.headers.get("cache-control", "")


def test_req572_non_html_js_asset_keeps_default_caching():
    """A PNG (or other static asset) must NOT get the no-cache override — only HTML/JS do."""
    c = _client()
    asset = _DASH / "assets" / "logo.png"
    if not asset.exists():
        import pytest
        pytest.skip("no logo.png asset to check")
    r = c.get("/assets/logo.png")
    assert r.status_code == 200
    assert "no-cache" not in r.headers.get("cache-control", "")
