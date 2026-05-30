"""REQ-530 round-A sanity check: extracted routes mount correctly.

This is the smoke test verifying that backend/routes/test_cases.py
routes register on the FastAPI app at byte-identical paths. Failures here mean
the route extraction broke client API contracts.
"""

import os

# Ensure dev-mode shim so tests don't require GCP secrets at import.
os.environ.setdefault("TESTROBIN_DEV_MODE", "true")
os.environ.setdefault("AGENT_PROVIDER", "openai")


def test_test_cases_router_mounted_on_app():
    """Verify the extracted test-cases router is mounted at the expected paths."""
    from backend.main import app

    paths = {route.path for route in app.routes if hasattr(route, "path")}
    expected = {
        "/applications/{app_id}/test-cases",
        "/test-cases/{test_case_id}",
        "/test-cases/generate",
        "/test-cases/gaps",
    }
    missing = expected - paths
    assert not missing, f"Routes missing from app after REQ-530 extraction: {missing}"


def test_brainstorm_and_traces_still_in_main():
    """REQ-530 round A scope: brainstorm + traces stay in main.py for now."""
    from backend.main import app

    paths = {route.path for route in app.routes if hasattr(route, "path")}
    assert "/brainstorm" in paths
    assert "/traces" in paths
    assert "/traces/{run_id}" in paths
