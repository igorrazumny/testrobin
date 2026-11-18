"""REQ-481: after a restart, reports and evidence are read from the store (backend/evidence_read.py and the routes).

A run is saved by the real worker into the real EvidenceStore over the stand-in S3 of the store's own tests (with
conditional writes and scripted faults). Then the process "restarts": the run leaves memory, the worker is a new
one over the same store, and nothing rebuilt is kept. The app's own routes are then asked through a test client.
"""
import base64
import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import evidence, evidence_persist as persist, evidence_read as reading, evidence_store as es, main
from backend.evidence import EvidenceRecord
from backend.routes import evidence as routes
from backend.tests.test_req481_evidence_store import S3

RUN = "3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
OTHER = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def png(color):
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), color).save(buf, "PNG")
    return buf.getvalue()


PICTURES = [png("navy"), png("teal")]


def url(data):
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


@pytest.fixture
def s3():
    return S3()


@pytest.fixture
def process(s3, monkeypatch):
    """Starts a new process over the same store: nothing of a run in memory, a new worker, nothing rebuilt kept."""
    monkeypatch.setattr(evidence, "active_evidence", {})
    monkeypatch.setattr(reading, "mark_of", lambda run_id: None)

    def restart(store="the same"):
        evidence.active_evidence.clear()
        worker = persist.Persister(es.EvidenceStore("evidence", s3) if store == "the same" else store)
        monkeypatch.setattr(persist, "_shared", worker)
        reading._kept.clear()
        return worker
    restart()
    return restart


def a_run(process, run_id=RUN, final=True, steps=2):
    """A signed-in run as the hooks save it; returns what its live record answered before the restart."""
    worker = persist.shared()
    record = EvidenceRecord(run_id, "A run", "api", initiated_by="a@b.example", mode="headless")
    evidence.active_evidence[run_id] = record
    assert worker.begin(run_id, record, durable=True) is True
    for number in range(1, steps + 1):
        record.add_step_evidence({"step_number": number, "intent": f"step {number}"},
                                 {"status": "passed", "evidence": {"capture_semantics": 2, "actions": 1,
                                                                   "before_screenshot": url(PICTURES[number % 2])}})
        worker.step(run_id)
    if final:
        record.finalize()
        worker.final(run_id)
    assert worker.drain(5) == 0
    live = record.to_dict()
    process()
    return live


@pytest.fixture
def client():
    return TestClient(main.app)


def test_after_a_restart_the_evidence_and_its_pictures_read_as_they_did_live(process, client, s3):
    live = a_run(process)
    assert RUN not in evidence.active_evidence
    assert client.get(f"/evidence/{RUN}").json() == live
    shot = client.get(f"/evidence/{RUN}/screenshots/1/before")
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/png" and shot.content == PICTURES[1]
    assert client.get(f"/evidence/{RUN}/screenshots/1/after").json() == {"error": "No screenshot"}
    assert client.get(f"/evidence/{RUN}/screenshots/9/before").json() == {"error": "Step not found"}


def test_the_report_after_a_restart_is_one_stored_document_the_same_bytes_for_everyone(process, client, s3, monkeypatch):
    a_run(process)
    first = client.get(f"/reports/{RUN}")
    assert first.status_code == 200 and first.headers["content-type"] == "application/pdf" and first.content[:5] == b"%PDF-"
    assert f'filename="testrobin_evidence_{RUN[:8]}.pdf"' in first.headers["content-disposition"]
    assert s3.objects[f"runs/{RUN}/report.pdf"][0] == first.content                 # published, and what was served
    process()                                                                       # another restart, another renderer
    monkeypatch.setattr(routes, "generate_report", lambda record, incomplete=False: b"%PDF-another renderer's bytes")
    again = client.get(f"/reports/{RUN}")
    assert again.status_code == 200 and hashlib.sha256(again.content).digest() == hashlib.sha256(first.content).digest()
    assert [c for c in s3.calls if c == ("put", f"runs/{RUN}/report.pdf")] == [("put", f"runs/{RUN}/report.pdf")]


def test_two_first_requests_with_different_renderers_get_the_same_document(process, client, s3, monkeypatch):
    a_run(process)
    rendered = []

    def racing(record, incomplete=False):   # while this one renders, another process publishes its own rendering
        if not rendered:
            s3.objects[f"runs/{RUN}/report.pdf"] = (b"%PDF-the other process was first", '"etag-other"')
        rendered.append(1)
        return b"%PDF-this process's rendering"
    monkeypatch.setattr(routes, "generate_report", racing)
    assert client.get(f"/reports/{RUN}").content == b"%PDF-the other process was first"   # the stored one, never its own


@pytest.mark.parametrize("how", ["AccessDenied", "SlowDown", "timeout"])
@pytest.mark.parametrize("what", ["record.json", "images/", "report.pdf"])
def test_storage_that_cannot_be_asked_is_never_answered_as_absence(process, client, s3, how, what):
    a_run(process)
    paths = [f"/reports/{RUN}"] if what == "report.pdf" else [f"/reports/{RUN}", f"/evidence/{RUN}", f"/evidence/{RUN}/screenshots/1/before"]
    for path in paths:
        process()
        s3.faults.clear()
        s3.fault("get", how, what)
        r = client.get(path)
        assert r.status_code == 500 and r.headers["Retry-After"] == "60", (path, r.status_code, r.text)
        assert r.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}
    assert f"runs/{RUN}/report.pdf" not in s3.objects                   # and nothing was published from a failed read


def pdf_text(data):
    pdfplumber = pytest.importorskip("pdfplumber")
    return "\n".join((page.extract_text() or "") for page in pdfplumber.open(io.BytesIO(data)).pages)


def test_a_picture_that_is_gone_is_shown_as_missing_and_the_report_says_the_evidence_is_incomplete(process, client, s3):
    a_run(process)
    gone = [k for k in s3.objects if "/images/" in k][0]
    del s3.objects[gone]
    shown = client.get(f"/evidence/{RUN}").json()
    assert sorted(step["has_before_screenshot"] for step in shown["steps"]) == [False, True]
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and s3.objects[f"runs/{RUN}/report.pdf"][0] == r.content   # published as it is
    first_page = pdf_text(r.content).split("Run ID")[0]
    assert "Evidence incomplete: a save of this run's evidence failed." in " ".join(first_page.split())


def test_a_report_without_the_note_is_byte_for_byte_what_it_was(process):
    from backend.report import INCOMPLETE_NOTE, generate_report
    record = EvidenceRecord(RUN, "A run", "api")
    record.add_step_evidence({"step_number": 1, "intent": "x"}, {"status": "passed", "evidence": {"before_screenshot": url(PICTURES[0])}})
    record.finalize()
    plain, noted = generate_report(record), generate_report(record, incomplete=True)
    assert plain == generate_report(record, incomplete=False) and plain != noted
    assert INCOMPLETE_NOTE.split(":")[0] not in pdf_text(plain) and "Evidence incomplete" in pdf_text(noted)


# --- a kept run that is still in memory: its report is given out only as it is stored (plan item 4) ------------------
def a_live_run(worker, final=True):
    record = EvidenceRecord(RUN, "A run", "api", initiated_by="a@b.example", mode="headless")
    evidence.active_evidence[RUN] = record
    worker.begin(RUN, record, durable=True)
    record.add_step_evidence({"step_number": 1, "intent": "x"}, {"status": "passed", "evidence": {"before_screenshot": url(PICTURES[0])}})
    worker.step(RUN)
    record.finalize()
    if final:
        worker.final(RUN)
    return record


def test_a_kept_runs_report_is_the_same_document_before_and_after_a_restart(process, client, s3):
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0 and worker.state(RUN) == "stored"
    before = client.get(f"/reports/{RUN}")
    assert before.status_code == 200 and before.content == s3.objects[f"runs/{RUN}/report.pdf"][0]
    assert "Evidence incomplete" not in pdf_text(before.content)
    process()                                                           # a deploy, a restart, a Spot replacement
    after = client.get(f"/reports/{RUN}")
    assert after.status_code == 200
    assert hashlib.sha256(after.content).hexdigest() == hashlib.sha256(before.content).hexdigest()   # REQ-481's acceptance


def test_while_a_kept_runs_saves_are_open_its_report_waits_and_nothing_is_given_out_from_memory(process, client, s3):
    worker = persist.shared()
    a_live_run(worker, final=False)                                     # report-ready, its final record not handed over yet
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 202 and r.json()["status"] == "saving" and r.headers["Retry-After"] == "3"
    assert f"runs/{RUN}/report.pdf" not in s3.objects
    worker.final(RUN)
    assert worker.drain(5) == 0
    assert client.get(f"/reports/{RUN}").status_code == 200


def test_a_kept_run_whose_evidence_was_not_saved_gets_a_report_that_says_so_once_it_can_be_stored(process, client, s3):
    worker = persist.shared()
    for _ in range(40):
        s3.fault("put", "AccessDenied", "runs/")                       # every save of the run is refused
        s3.fault("get", "AccessDenied", "record.json")
    a_live_run(worker)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and worker.settled(RUN) is True
    held = client.get(f"/reports/{RUN}")                                # storage cannot even be read: unavailable,
    assert held.status_code == 500 and held.headers["Retry-After"] == "60"   # as for a run that is not in memory
    assert held.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}
    assert not any(k.endswith("report.pdf") for k in s3.objects)
    s3.faults.clear()                                                   # storage answers again; the run's record is not there
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and r.content == s3.objects[f"runs/{RUN}/report.pdf"][0]
    assert "Evidence incomplete" in pdf_text(r.content)
    process()
    assert client.get(f"/reports/{RUN}").content == r.content           # and that document stays the run's report


def test_a_run_that_is_not_kept_is_served_from_memory_as_before(process, client, s3):
    worker = persist.shared()
    record = EvidenceRecord(RUN, "A demo visitor's run", "api")
    evidence.active_evidence[RUN] = record
    assert worker.begin(RUN, record, durable=False) is False
    record.finalize()
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and r.content[:5] == b"%PDF-" and s3.calls == [] and worker.settled(RUN) is None


def test_settled_says_when_nothing_more_will_be_saved(process):
    worker = persist.shared()
    assert worker.settled("nobody") is None
    record = EvidenceRecord(RUN, "A run", "api")
    worker.begin(RUN, record, durable=True)
    assert worker.drain(5) == 0 and worker.settled(RUN) is False        # nothing open, but the run can still hand over
    record.finalize()
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.settled(RUN) is True


def test_a_record_that_is_not_final_gives_its_evidence_and_no_report_yet(process, client, s3):
    a_run(process, final=False)
    assert len(client.get(f"/evidence/{RUN}").json()["steps"]) == 2
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 202 and r.json()["status"] == "completing" and r.headers["Retry-After"] == "3"
    assert f"runs/{RUN}/report.pdf" not in s3.objects


@pytest.mark.parametrize("mark, status, said", [
    ("durable-v1", 404, "NOT_SAVED"),          # meant to be kept, and not there
    ("", 404, "BEFORE"),                       # a row from before TestRobin kept evidence (clause 9)
    (None, 404, None),                         # nobody knows this run: the answers these routes always gave
])
def test_a_run_with_nothing_stored_is_told_apart_by_its_row(process, client, s3, monkeypatch, mark, status, said):
    monkeypatch.setattr(reading, "mark_of", lambda run_id: mark)
    report, json_view, shot = (client.get(f"/reports/{OTHER}"), client.get(f"/evidence/{OTHER}"),
                               client.get(f"/evidence/{OTHER}/screenshots/1/before"))
    if said is None:
        assert report.status_code == 404 and report.json() == {"error": f"No evidence record for run: {OTHER}"}
        assert json_view.status_code == 200 and json_view.json() == {"error": f"No evidence for run: {OTHER}"}
        assert shot.json() == {"error": "No evidence"}
    else:
        message = getattr(routes, said)
        assert report.status_code == status and report.json() == {"error": message}
        assert json_view.status_code == 404 and json_view.json() == {"error": message}
        assert shot.status_code == 404 and shot.json() == {"error": message}
    assert routes.NOT_SAVED != routes.BEFORE and "before TestRobin kept reports" in routes.BEFORE


def test_a_database_that_cannot_be_asked_decides_nothing(process, client, monkeypatch):
    def down(run_id):
        raise RuntimeError("connection refused, sentinel-text")
    monkeypatch.setattr(reading, "mark_of", down)
    for path in (f"/reports/{OTHER}", f"/evidence/{OTHER}"):
        r = client.get(path)
        assert r.status_code == 500 and r.json()["error"] == routes.UNAVAILABLE and "sentinel-text" not in r.text


def test_the_rows_mark_is_read_from_the_database_and_the_session_is_closed(monkeypatch):
    import backend.db as db
    closed, asked = [], []

    class Query:
        def filter(self, *a):
            asked.append(a)
            return self

        def first(self):
            return rows.pop(0)

    class Session:
        def query(self, column):
            return Query()

        def close(self):
            closed.append(1)

    rows = [("durable-v1",), (None,), None]
    monkeypatch.setattr(db, "use_db", lambda: True)
    monkeypatch.setattr(db, "get_db", lambda: iter([Session()]))
    assert [reading.mark_of(RUN), reading.mark_of(RUN), reading.mark_of(RUN)] == ["durable-v1", "", None]
    assert len(closed) == 3 and len(asked) == 3
    monkeypatch.setattr(db, "use_db", lambda: False)
    assert reading.mark_of(RUN) is None


def test_a_process_that_keeps_nothing_and_an_id_that_is_no_runs_never_ask_the_store(process, client, s3):
    for path, answer in ((f"/reports/not-a-uuid", {"error": "No evidence record for run: not-a-uuid"}),
                         (f"/evidence/not-a-uuid", {"error": "No evidence for run: not-a-uuid"}),
                         ("/evidence/../../etc/screenshots/1/before", None)):
        r = client.get(path)
        if answer is not None:
            assert r.json() == answer
    assert s3.calls == []
    process(store=None)                                                # no bucket named: as before REQ-481
    assert client.get(f"/reports/{RUN}").json() == {"error": f"No evidence record for run: {RUN}"}
    assert client.get(f"/evidence/{RUN}").json() == {"error": f"No evidence for run: {RUN}"}
    assert s3.calls == []


def test_a_store_that_could_not_be_made_reads_unavailable_never_absent(process, client):
    process(store=persist.Down())
    for path in (f"/reports/{RUN}", f"/evidence/{RUN}", f"/evidence/{RUN}/screenshots/1/before"):
        r = client.get(path)
        assert r.status_code == 500 and r.json()["error"] == routes.UNAVAILABLE


def test_a_report_that_cannot_be_stored_is_not_served_and_is_served_once_it_is(process, client, s3):
    a_run(process)
    s3.fault("put", "AccessDenied", "report.pdf")
    s3.fault("get", "AccessDenied", "report.pdf")                       # nor can it be told what is stored: first the read
    assert client.get(f"/reports/{RUN}").status_code == 500
    s3.faults.clear()
    for _ in range(es.ATTEMPTS):                                        # the store tries again; refuse every try
        s3.fault("put", "SlowDown", "report.pdf")
    held = client.get(f"/reports/{RUN}")                                # rendered, each write refused, read back: absent
    assert held.status_code == 202 and held.json()["status"] == "saving" and held.headers["Retry-After"] == "60"
    assert f"runs/{RUN}/report.pdf" not in s3.objects
    s3.faults.clear()
    served = client.get(f"/reports/{RUN}")
    assert served.status_code == 200 and served.content == s3.objects[f"runs/{RUN}/report.pdf"][0]


def test_a_renderer_that_fails_answers_as_for_a_live_run(process, client, monkeypatch, s3):
    a_run(process)

    def broken(record, incomplete=False):
        raise RuntimeError("no font")
    monkeypatch.setattr(routes, "generate_report", broken)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.json() == {"error": "PDF generation failed: no font"}
    assert f"runs/{RUN}/report.pdf" not in s3.objects


def test_a_final_record_is_rebuilt_once_and_a_record_in_progress_every_time(process, client, s3):
    a_run(process)
    client.get(f"/evidence/{RUN}")
    reads = len(s3.calls)
    client.get(f"/evidence/{RUN}")
    client.get(f"/evidence/{RUN}/screenshots/1/before")
    assert len(s3.calls) == reads                                       # kept: no second read of record or pictures
    a_run(process, run_id=OTHER, final=False)
    client.get(f"/evidence/{OTHER}")
    reads = len(s3.calls)
    client.get(f"/evidence/{OTHER}")
    assert len(s3.calls) > reads                                        # not final: it may have moved on


def test_at_most_two_rebuilt_records_are_kept(process, client, s3):
    ids = [RUN, OTHER, "11111111-2222-4333-8444-555555555555"]
    worker = persist.shared()
    for run_id in ids:
        record = EvidenceRecord(run_id, "A run", "api")
        worker.begin(run_id, record, durable=True)
        record.finalize()
        worker.final(run_id)
    assert worker.drain(5) == 0
    process()
    for run_id in ids:
        assert client.get(f"/evidence/{run_id}").json()["run_id"] == run_id
    assert list(reading._kept) == ids[1:] and reading.KEEP == 2


def test_a_live_run_is_still_answered_from_memory_and_the_store_is_not_asked(process, client, s3):
    record = EvidenceRecord(RUN, "Live", "api")
    evidence.active_evidence[RUN] = record
    assert client.get(f"/evidence/{RUN}").json()["title"] == "Live"
    assert client.get(f"/reports/{RUN}").status_code == 202
    assert s3.calls == []


# --- more cases ------------------------------------------------------------------------------------
def a_run_whose_first_save_failed(worker, s3):
    """Record 0 cannot be written (every try refused); the step's and the final save then succeed."""
    for _ in range(es.ATTEMPTS):
        s3.fault("put", "AccessDenied", "record.json")
    record = EvidenceRecord(RUN, "A run", "api", initiated_by="a@b.example", mode="headless")
    evidence.active_evidence[RUN] = record
    worker.begin(RUN, record, durable=True)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and not s3.faults
    record.add_step_evidence({"step_number": 1, "intent": "x"},
                             {"status": "passed", "evidence": {"capture_semantics": 2, "actions": 1,
                                                               "before_screenshot": url(PICTURES[0]), "after_screenshot": url(PICTURES[1])}})
    worker.step(RUN)
    record.finalize()
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and worker.settled(RUN) is True
    return record


@pytest.mark.parametrize("first_download", ["while the run is in memory", "after a restart"])
def test_a_run_one_of_whose_saves_failed_says_so_in_its_report_also_when_later_saves_succeeded(process, client, s3, first_download):
    a_run_whose_first_save_failed(persist.shared(), s3)
    stored = s3.record()
    assert stored["final"] is True and stored["incomplete"] == "Unavailable"       # kept where a restart can read it
    assert all(name in " ".join(s3.objects) for name in ("record.json", "/images/"))   # and nothing is missing in the store
    if first_download == "after a restart":
        process()
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and r.content == s3.objects[f"runs/{RUN}/report.pdf"][0]
    page = " ".join(pdf_text(r.content).split())
    assert "Evidence incomplete: a save of this run's evidence failed." in page
    assert "Evidence state incomplete, review required" in page and "Evidence state complete" not in page   # one state
    process()
    assert client.get(f"/reports/{RUN}").content == r.content


def test_a_run_whose_saves_all_succeeded_carries_no_mark_and_no_note(process, client, s3):   # the control
    a_live_run(persist.shared())
    assert persist.shared().drain(5) == 0
    assert "incomplete" not in s3.record()
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "Evidence incomplete" not in page and "Evidence state" in page


def test_the_note_changes_the_evidence_state_and_never_the_tests_result(process):
    from backend.report import generate_report, outcome
    record = EvidenceRecord(RUN, "A run", "api")
    record.add_step_evidence({"step_number": 1, "intent": "x"},
                             {"status": "passed", "evidence": {"capture_semantics": 2, "actions": 1,
                                                               "before_screenshot": url(PICTURES[0]), "after_screenshot": url(PICTURES[1])}})
    record.finalize()
    plain, noted = (" ".join(pdf_text(generate_report(record, incomplete=flag)).split()) for flag in (False, True))
    assert "Evidence state complete" in plain and "Evidence incomplete" not in plain
    assert "Evidence state incomplete, review required" in noted and "Evidence state complete" not in noted
    word = outcome(record)
    assert word in plain and word in noted                                # the result reads the same in both


@pytest.mark.parametrize("what", ["report.pdf", "record.json", "images/"])
def test_for_a_run_in_memory_too_a_store_that_cannot_be_read_is_unavailable_not_saving(process, client, s3, what):
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0 and worker.settled(RUN) is True
    s3.fault("get", "AccessDenied", what)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and r.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}
    assert f"runs/{RUN}/report.pdf" not in s3.objects
    s3.faults.clear()
    assert client.get(f"/reports/{RUN}").status_code == 200              # and it is served once the store answers


def test_for_a_run_in_memory_a_report_that_cannot_be_published_is_being_saved(process, client, s3):   # 202 is for this only
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0
    for _ in range(es.ATTEMPTS):
        s3.fault("put", "SlowDown", "report.pdf")
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 202 and r.json()["status"] == "saving" and r.headers["Retry-After"] == "60"
    assert f"runs/{RUN}/report.pdf" not in s3.objects


# --- The store alone says complete (the worker's rule 8) ----------------------------------
NOTE = "Evidence incomplete: a save of this run's evidence failed."


def page_of(client):
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200, r.text
    return " ".join(pdf_text(r.content).split())


def both_ways(process, client, s3, first_download):
    """The report's first page, first asked for while the run is in memory or only after a restart; then again
    after another restart, where it must be the same stored document."""
    if first_download == "after a restart":
        process()
    first = client.get(f"/reports/{RUN}")
    assert first.status_code == 200, first.text
    process()
    assert client.get(f"/reports/{RUN}").content == first.content == s3.objects[f"runs/{RUN}/report.pdf"][0]
    return " ".join(pdf_text(first.content).split())


WHEN = pytest.mark.parametrize("first_download", ["while the run is in memory", "after a restart"])


def unsealed(process, client, s3, first_download):
    """A final record with no seal and no failure the store itself shows. The writer's own process, its saves
    ended, reports it incomplete, and that stays the report. Any other process cannot tell a failed writer from
    one still at work: it waits and publishes nothing. Nobody reports it complete."""
    if first_download == "while the run is in memory":
        page = both_ways(process, client, s3, first_download)
        assert NOTE in page and "Evidence state incomplete, review required" in page and "Evidence state complete" not in page
        return
    process()
    for _ in range(2):
        r = client.get(f"/reports/{RUN}")
        assert r.status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects


@WHEN
def test_a_sealed_run_reads_complete_whenever_its_report_is_first_made(process, client, s3, first_download):   # the control
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0 and worker.state(RUN) == "stored" and s3.objects[f"runs/{RUN}/complete.json"][0] == es.SEAL
    page = both_ways(process, client, s3, first_download)
    assert NOTE not in page and "Evidence state" in page


@WHEN
def test_a_final_record_that_landed_with_its_answer_lost_is_never_reported_complete(process, client, s3, first_download):
    worker = persist.shared()
    a_live_run(worker, final=False)
    assert worker.drain(5) == 0
    s3.fault("put", "after", "record.json")                      # the final PUT lands; its answer is lost,
    plain = s3.put_object

    def put(**call):
        try:
            return plain(**call)
        finally:
            if call["Key"].endswith("record.json"):
                s3.fault("get", "AccessDenied", "record.json")   # and the read-back that follows is refused
    s3.put_object = put
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and worker.settled(RUN) is True
    s3.put_object = plain
    s3.faults.clear()
    assert s3.record()["final"] is True and "incomplete" not in s3.record()      # the final record is there, unmarked,
    assert f"runs/{RUN}/complete.json" not in s3.objects                          # and nothing says complete
    unsealed(process, client, s3, first_download)


@WHEN
def test_a_run_marked_incomplete_while_its_final_record_was_in_flight_is_never_reported_complete(process, client, s3, first_download):
    worker = persist.shared()
    a_live_run(worker, final=False)
    assert worker.drain(5) == 0
    plain = worker.store.write_record

    def lands_late(run_id, stored):
        answer = plain(run_id, stored)
        worker._incomplete(run_id, "not saved before shutdown")   # the shutdown's limit, reached while the call ran
        return answer
    worker.store.write_record = lands_late
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete"
    assert s3.record()["final"] is True and f"runs/{RUN}/complete.json" not in s3.objects
    unsealed(process, client, s3, first_download)


@WHEN
def test_a_seal_that_could_not_be_stored_is_never_reported_complete(process, client, s3, first_download):
    worker = persist.shared()
    a_live_run(worker, final=False)
    assert worker.drain(5) == 0
    for _ in range(es.ATTEMPTS):
        s3.fault("put", "SlowDown", "complete.json")
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and f"runs/{RUN}/complete.json" not in s3.objects
    s3.faults.clear()
    unsealed(process, client, s3, first_download)


@WHEN
def test_the_store_decides_also_against_this_process_s_memory(process, client, s3, first_download):
    """The seal landed and its answer was lost for good: this worker reads incomplete, the store says complete.
    The report goes by the store, so it reads the same whenever it is first made."""
    worker = persist.shared()
    a_live_run(worker, final=False)
    assert worker.drain(5) == 0
    s3.fault("put", "after", "complete.json")
    s3.fault("get", "AccessDenied", "complete.json")
    worker.final(RUN)
    assert worker.drain(5) == 0 and worker.state(RUN) == "incomplete" and f"runs/{RUN}/complete.json" in s3.objects
    page = both_ways(process, client, s3, first_download)
    assert NOTE not in page


@WHEN
def test_a_seal_that_cannot_be_read_is_unavailable_and_nothing_is_published(process, client, s3, first_download):
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0 and worker.state(RUN) == "stored"
    if first_download == "after a restart":
        process()
    s3.fault("get", "SlowDown", "complete.json")
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and r.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}
    assert f"runs/{RUN}/report.pdf" not in s3.objects
    assert NOTE not in page_of(client)                             # once the store answers: sealed, so complete


def test_a_final_record_without_a_seal_is_read_again_and_never_kept_as_complete(process, client, s3):
    worker = persist.shared()
    a_live_run(worker)
    assert worker.drain(5) == 0
    seal = s3.objects.pop(f"runs/{RUN}/complete.json")
    process()
    found = reading.find(RUN)
    assert found.state == "stored" and found.final and found.sealed is False and RUN not in reading._kept
    s3.objects[f"runs/{RUN}/complete.json"] = seal                 # another process's seal arrives
    assert reading.find(RUN).sealed is True and RUN in reading._kept



def test_a_healthy_writer_between_its_final_record_and_its_seal_is_waited_for_by_another_process(process, client, s3):
    import threading
    writer = persist.shared()
    reached, go = threading.Event(), threading.Event()
    plain = writer.store.seal

    def held(run_id):
        reached.set()
        assert go.wait(10)
        return plain(run_id)
    writer.store.seal = held
    a_live_run(writer)
    assert reached.wait(10) and s3.record()["final"] is True          # the final record is stored; the seal is not yet
    process()                                                          # another process: its own worker, nothing in memory
    for _ in range(2):
        r = client.get(f"/reports/{RUN}")
        assert r.status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects
    assert client.get(f"/evidence/{RUN}").json()["steps"]             # its evidence reads meanwhile
    go.set()
    assert writer.drain(5) == 0 and writer.state(RUN) == "stored" and writer.cause(RUN) is None
    page = page_of(client)
    assert NOTE not in page                                            # and the one report ever published is the true one
    process()
    assert NOTE not in page_of(client)


def test_an_established_failure_is_reported_by_any_process_without_waiting_for_a_seal(process, client, s3):
    a_run_whose_first_save_failed(persist.shared(), s3)                # the final record carries the mark; no seal follows
    assert f"runs/{RUN}/complete.json" not in s3.objects and s3.record()["incomplete"]
    process()
    assert NOTE in page_of(client)
