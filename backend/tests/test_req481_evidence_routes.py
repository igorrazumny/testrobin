"""REQ-530 and REQ-481: the report and evidence routes live in backend/routes/evidence.py and answer as before.

The move changes no path, answer or message; what each route answers is covered by REQ-573's and REQ-598's suites.
This file holds the move itself in place: the app serves the three paths from the new module, backend/main.py no
longer defines them, and each reads the live record at the time of the request.
"""
from fastapi.testclient import TestClient

from backend import evidence, main
from backend.evidence import EvidenceRecord
from backend.routes import evidence as routes

PATHS = {"/reports/{run_id}": "get_report", "/evidence/{run_id}": "get_evidence_json",
         "/evidence/{run_id}/screenshots/{step_num}/{phase}": "get_screenshot"}


def test_the_app_serves_the_three_paths_once_each_from_the_routes_module():
    served = [(r.path, r.endpoint) for r in main.app.routes if getattr(r, "path", None) in PATHS]
    assert sorted(p for p, _ in served) == sorted(PATHS)
    assert all(endpoint.__module__ == "backend.routes.evidence" and endpoint.__name__ == PATHS[path]
               for path, endpoint in served)
    assert not any(hasattr(main, name) for name in PATHS.values())


def test_main_stays_under_the_file_limit_with_room_for_the_evidence_hooks():
    assert len(open(main.__file__).read().splitlines()) <= 1450


def test_each_route_reads_the_live_record_at_the_time_of_the_request(monkeypatch):
    monkeypatch.setattr(evidence, "active_evidence", {})
    client = TestClient(main.app)
    missing = client.get("/reports/nope")
    assert missing.status_code == 404 and missing.json() == {"error": "No evidence record for run: nope"}
    assert client.get("/evidence/nope").json() == {"error": "No evidence for run: nope"}
    assert client.get("/evidence/nope/screenshots/1/before").json() == {"error": "No evidence"}
    assert client.get("/evidence/nope/screenshots/1/sideways").json() == {"error": "Phase must be 'before', 'after', or 'marker'"}
    record = EvidenceRecord("r1", "A run", "api")
    evidence.active_evidence["r1"] = record                      # added after the app and the client exist
    assert client.get("/evidence/r1").json()["title"] == "A run"
    waiting = client.get("/reports/r1")
    assert waiting.status_code == 202 and waiting.headers["Retry-After"] == "3"
    assert routes.router is not None
