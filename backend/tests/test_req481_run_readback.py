"""REQ-481 step 2, plan item 8: GET /runs/{id} for a run that is no longer in this process's memory.

The real routes, the real reader (backend/evidence_read.py), the real worker and store over the stand-in S3, and a
real SQLite table for the runs' rows. The stand-in S3 is the store tests' own (it answers as S3 does)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.db
from backend import evidence, evidence_persist as persist, evidence_read as reading, evidence_store as es, main, run_sweep
from backend.db.models import Base, Organization, Run, RunStep
from backend.evidence import EvidenceRecord
from backend.orchestrator import ExecutionRun, active_runs
from backend.routes import evidence as routes
from backend.tests.test_req481_evidence_store import S3
from backend.tests.test_req481_read_path import PICTURES, pdf_text, url

RUN = "3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
OWNER = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/0123456789abcdef0123456789abcdef#start-1"
T0 = datetime(2026, 11, 18, 12, 0, 0)
GONE = {"error": f"Run not found: {RUN}"}


@pytest.fixture
def s3():
    return S3()


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'runs.db'}")
    Base.metadata.create_all(engine)
    make = sessionmaker(bind=engine)
    state = {"down": False}

    def get_db():
        if state["down"]:
            raise RuntimeError("the database is away")
        session = make()
        try:
            yield session
        finally:
            session.close()
    monkeypatch.setattr(backend.db, "use_db", lambda: True)
    monkeypatch.setattr(backend.db, "get_db", get_db)
    session = make()
    session.down = lambda: state.update(down=True)
    yield session
    session.close()


@pytest.fixture
def process(s3, db, monkeypatch):
    """A process over the same store and database with nothing of any run in memory."""
    monkeypatch.setattr(evidence, "active_evidence", {})
    monkeypatch.setattr(persist, "_shared", persist.Persister(es.EvidenceStore("evidence", s3)))
    reading._kept.clear()
    active_runs.pop(RUN, None)

    def restart():
        evidence.active_evidence.clear()
        monkeypatch.setattr(persist, "_shared", persist.Persister(es.EvidenceStore("evidence", s3)))
        reading._kept.clear()
    yield restart
    active_runs.pop(RUN, None)


@pytest.fixture
def client():
    return TestClient(main.app)


def a_row(db, status="running", summary=None, mark=es.MARK, finished=None, app_id=None):
    row = Run(id=RUN, org_id="org-1", app_id=app_id, status=status, result_summary=summary, created_at=T0,
              finished_at=finished, evidence=mark)
    run_sweep.claim(row, OWNER, T0)
    db.add(row)
    db.commit()


def a_saved_run(steps=(("passed", ""), ("failed", "")), final=True):
    """A headless run saved by the real worker: one step per (status, verification method)."""
    worker = persist.shared()
    record = EvidenceRecord(RUN, "Sign in works", "api", initiated_by="a@b.example", mode="headless")
    evidence.active_evidence[RUN] = record
    worker.begin(RUN, record, durable=True)
    for number, (status, method) in enumerate(steps, 1):
        record.add_step_evidence({"step_number": number, "intent": f"step {number}"},
                                 {"status": status, "verification_method": method, "step_summary": f"saw {number}",
                                  "error": "boom" if status == "error" else None, "started_at": 100.0 + number,
                                  "finished_at": 101.0 + number,
                                  "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": url(PICTURES[0]),
                                               "after_screenshot": url(PICTURES[1])}})
        worker.step(RUN)
    if final:
        record.finalize()
        worker.final(RUN)
    assert worker.drain(5) == 0
    return record


def test_a_finished_run_reads_after_a_restart_in_the_shape_the_page_knows(process, client, db, s3):
    record = a_saved_run()
    a_row(db, "completed", {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2}, finished=T0 + timedelta(seconds=90), app_id="app-1")
    process()
    got = client.get(f"/runs/{RUN}").json()
    assert set(got) == set(ExecutionRun(RUN, "s", []).to_dict())             # every key the page reads live, no other
    assert got["run_id"] == RUN and got["status"] == "completed" and got["title"] == "Sign in works"
    assert got["headless"] is True and got["app_id"] == "app-1" and got["warnings"] == [] and got["status_message"] is None
    assert got["total_steps"] == 2 and got["current_step"] == 2
    assert got["summary"] == {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2}
    assert [(r["step_number"], r["status"], r["result_data"]["step_summary"]) for r in got["results"]] == [(1, "passed", "saw 1"), (2, "failed", "saw 2")]
    assert set(got["results"][0]) == {"step_number", "status", "action_sent", "result_data", "started_at", "finished_at", "retries", "error"}
    assert (got["results"][0]["started_at"], got["results"][0]["finished_at"]) == (101.0, 102.0)
    assert got["started_at"] == record.created_at                              # the record's own start, as live
    assert got["finished_at"] == (T0 + timedelta(seconds=90)).replace(tzinfo=timezone.utc).timestamp()
    assert "screenshot" not in str(got)                                      # pictures are the evidence routes' to give,
    assert not [c for c in s3.calls if c[0] == "get" and "/images/" in c[1]]  # and none was even read for this
    assert RUN not in reading._kept                                          # nor is a record without them kept as whole
    assert client.get(f"/evidence/{RUN}/screenshots/1/before").content == PICTURES[0]


def test_the_times_of_a_row_are_read_as_utc(process, client, db):
    a_row(db, "completed", {"total": 0}, mark=None, finished=T0 + timedelta(seconds=90))
    got = client.get(f"/runs/{RUN}").json()
    noon = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc).timestamp()   # whatever zone this machine is in
    assert got["started_at"] == noon and got["finished_at"] == noon + 90


def test_a_run_cut_off_reads_running_until_it_is_marked_and_then_failed_with_the_reason(process, client, db):
    a_saved_run(steps=(("passed", ""),), final=False)                        # one step saved, then the process ended
    a_row(db)
    process()
    got = client.get(f"/runs/{RUN}").json()
    assert got["status"] == "running" and got["status_message"] is None and [r["status"] for r in got["results"]] == ["passed"]
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    got = client.get(f"/runs/{RUN}").json()
    assert got["status"] == "failed" and got["status_message"] == run_sweep.MESSAGE == "TestRobin stopped during the run"
    assert [r["status"] for r in got["results"]] == ["passed"] and got["finished_at"] is not None
    assert got["summary"] == {"passed": 1, "failed": 0, "skipped": 0, "errors": 0, "total": 1}


def test_a_step_that_ended_in_an_error_keeps_its_method_and_error(process, client, db):
    a_saved_run(steps=(("error", "ai_error"),))
    a_row(db, "failed", {"passed": 0, "failed": 0, "skipped": 0, "errors": 1, "total": 3, "status_message": "it broke"})
    process()
    got = client.get(f"/runs/{RUN}").json()
    assert got["status_message"] == "it broke" and got["total_steps"] == 3 and got["current_step"] == 1
    assert got["results"][0]["error"] == "boom" and got["results"][0]["result_data"]["verification_method"] == "ai_error"


def test_a_run_with_nothing_stored_reads_its_step_rows(process, client, db):
    a_row(db, "completed", {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2}, mark=None)   # from before
    db.add_all([RunStep(run_id=RUN, step_order=2, action_type="click", status="failed", result={"status": "failed", "error": "no button"}),
                RunStep(run_id=RUN, step_order=1, action_type="click", status="passed", result={"status": "passed"})])
    db.commit()
    got = client.get(f"/runs/{RUN}").json()
    assert [(r["step_number"], r["status"], r["error"]) for r in got["results"]] == [(1, "passed", None), (2, "failed", "no button")]
    assert got["results"][1]["result_data"] == {"status": "failed", "error": "no button"}
    assert got["status"] == "completed" and got["title"] == "" and got["headless"] is False


def test_a_kept_run_whose_evidence_was_not_saved_reads_its_row_with_no_steps(process, client, db):
    a_row(db, "completed", {"passed": 2, "failed": 0, "skipped": 0, "errors": 0, "total": 2})
    got = client.get(f"/runs/{RUN}").json()
    assert got["status"] == "completed" and got["results"] == [] and got["summary"]["passed"] == 2 and got["current_step"] == 0


@pytest.mark.parametrize("run_id", [RUN, "not-a-run", "x" * 36])
def test_a_run_no_row_knows_is_not_found_as_before(process, client, db, s3, run_id):
    assert client.get(f"/runs/{run_id}").json().get("error", "").startswith("Run not found: ")
    assert s3.calls == []


def test_a_run_with_a_stored_record_and_no_row_is_not_found(process, client, db):
    a_saved_run()
    process()
    assert client.get(f"/runs/{RUN}").json() == GONE


def test_a_database_that_cannot_be_asked_is_unavailable_never_a_missing_run(process, client, db):
    a_saved_run()
    a_row(db, "completed")
    process()
    db.down()
    r = client.get(f"/runs/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and r.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}


def test_a_store_that_cannot_be_read_is_unavailable_never_a_run_without_steps(process, client, db, s3):
    a_saved_run()
    a_row(db, "completed")
    process()
    s3.fault("get", "AccessDenied", "record.json")
    r = client.get(f"/runs/{RUN}")
    assert r.status_code == 500 and r.json() == {"error": routes.UNAVAILABLE, "retry_after_s": 60}
    assert client.get(f"/runs/{RUN}").json()["status"] == "completed"       # and it reads once the store answers


def test_a_run_in_memory_is_answered_from_memory_and_nothing_else_is_asked(process, client, db, s3):
    a_row(db, "failed")
    live = ExecutionRun(RUN, "session", [{"step_number": 1}], title="Live")
    active_runs[RUN] = live
    db.down()
    assert client.get(f"/runs/{RUN}").json() == live.to_dict() and s3.calls == []


def test_a_process_that_keeps_nothing_still_reads_the_row(process, client, db, monkeypatch):
    monkeypatch.setattr(persist, "_shared", persist.Persister(None))
    a_row(db, "completed", {"total": 1}, mark=None)
    assert client.get(f"/runs/{RUN}").json()["status"] == "completed"


# --- the report of a run that was cut off (clause 6) ---------------------------------------------------------------------
def cut_off(process, db):
    a_saved_run(steps=(("passed", ""),), final=False)
    a_row(db)
    process()


def test_the_report_of_a_cut_off_run_waits_until_the_run_is_marked_interrupted(process, client, db, s3):
    cut_off(process, db)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects      # still running, as far as anyone knows


def test_once_marked_its_report_is_an_execution_error_that_says_testrobin_stopped(process, client, db, s3):
    cut_off(process, db)
    stored = s3.objects[f"runs/{RUN}/record.json"]
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    page = " ".join(pdf_text(r.content).split())
    assert "Evidence incomplete: TestRobin stopped during the run. This report holds the steps saved before it stopped." in page
    assert "EXECUTION ERROR" in page and "Outcome: EXECUTION ERROR." in page and "PASSED" not in page.replace("1 passed", "")
    assert "Evidence state incomplete, review required" in page and "Evidence state complete" not in page
    assert "a save of this run's evidence failed" not in page                          # the other note is not this run's
    assert "step 1" in page                                                            # the step saved before the stop remains
    assert r.content == s3.objects[f"runs/{RUN}/report.pdf"][0]                        # published once,
    assert s3.objects[f"runs/{RUN}/record.json"] == stored                             # from a copy: the record is as it was
    process()
    assert client.get(f"/reports/{RUN}").content == r.content                          # and the same document for good
    assert client.get(f"/evidence/{RUN}").json()["steps"][0]["step_number"] == 1


def test_a_cut_off_runs_report_is_unavailable_while_the_database_cannot_be_asked(process, client, db, s3):
    cut_off(process, db)
    run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5))
    db.down()
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and f"runs/{RUN}/report.pdf" not in s3.objects


def test_a_run_that_ended_with_no_final_record_stored_waits_while_its_process_may_be_alive(process, client, db, s3):
    """Clause 7a needs the process confirmed gone; this owner is a task nobody here can ask about."""
    a_saved_run(steps=(("passed", ""),), final=False)
    a_row(db, "completed", {"passed": 2, "failed": 0, "skipped": 0, "errors": 0, "total": 2})
    process()
    assert client.get(f"/reports/{RUN}").status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects


def test_only_a_record_marked_interrupted_changes_the_reports_outcome():
    from backend.report import outcome
    record = EvidenceRecord(RUN, "A run", "api")
    record.add_step_evidence({"step_number": 1, "intent": "x"}, {"status": "passed"})
    assert outcome(record) == "PASSED"
    record.interrupted = "TestRobin stopped during the run"
    assert outcome(record) == "EXECUTION ERROR"


# --- a final record without a seal, asked for by a process that does not hold the run -------
def unsealed_final(process, db, s3, status="completed", summary=None):
    a_saved_run()
    del s3.objects[f"runs/{RUN}/complete.json"]                       # the final record landed; nothing says complete
    a_row(db, status, summary if summary is not None else {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2})
    process()


class Owners:
    def __init__(self, verdict):
        self.said, self.asked = verdict, []

    def verdict(self, owner):
        self.asked.append(owner)
        if isinstance(self.said, Exception):
            raise self.said
        return self.said, "said so"


@pytest.fixture
def owners(monkeypatch):
    def set_to(verdict):
        judge = Owners(verdict)
        monkeypatch.setattr(run_sweep, "shared", lambda *a, **k: type("Keeper", (), {"owners": judge})())
        return judge
    return set_to


@pytest.mark.parametrize("verdict", ["alive", "unknown"])
def test_an_unsealed_final_record_waits_while_its_writer_is_alive_or_cannot_be_judged(process, client, db, s3, owners, verdict):
    judge = owners(verdict)
    unsealed_final(process, db, s3)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects and judge.asked == [OWNER]


def test_an_unsealed_final_record_whose_writer_is_gone_is_reported_incomplete_never_complete(process, client, db, s3, owners):
    owners("gone")
    unsealed_final(process, db, s3)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200
    page = " ".join(pdf_text(r.content).split())
    assert "Evidence incomplete: a save of this run's evidence failed." in page and "Evidence state complete" not in page
    assert "TestRobin stopped during the run" not in page and "FAILED" in page       # the run's own result stands
    process()
    assert client.get(f"/reports/{RUN}").content == r.content


def test_an_unsealed_final_record_of_a_run_marked_interrupted_reads_as_the_run_page_does(process, client, db, s3, owners):
    judge = owners("alive")
    unsealed_final(process, db, s3, status="running", summary={})
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "Evidence incomplete: TestRobin stopped during the run." in page and "Outcome: EXECUTION ERROR." in page
    assert client.get(f"/runs/{RUN}").json()["status"] == "failed" and judge.asked == []      # the row had the answer


def test_a_sealed_final_record_asks_its_row_and_never_the_judge(process, client, db, s3, owners):
    judge = owners(RuntimeError("must not be asked"))
    a_saved_run()
    a_row(db, "completed")
    process()
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "Evidence incomplete" not in page and judge.asked == []


def test_a_sealed_final_record_whose_row_cannot_be_read_is_unavailable_until_it_can(process, client, db, s3, owners):
    owners("gone")
    a_saved_run()
    a_row(db, "completed")
    process()
    db.down()
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and f"runs/{RUN}/report.pdf" not in s3.objects


@pytest.mark.parametrize("trouble", ["the database", "the judge"])
def test_an_unsealed_final_record_is_unavailable_when_the_end_of_its_writer_cannot_be_asked(process, client, db, s3, owners, trouble):
    owners(RuntimeError("ecs is away"))
    unsealed_final(process, db, s3)
    if trouble == "the database":
        db.down()
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and f"runs/{RUN}/report.pdf" not in s3.objects


def test_an_unsealed_final_record_with_no_row_or_no_owner_waits(process, client, db, s3, owners):
    judge = owners("gone")
    a_saved_run()
    del s3.objects[f"runs/{RUN}/complete.json"]
    process()
    assert client.get(f"/reports/{RUN}").status_code == 202                         # no row at all
    row = Run(id=RUN, org_id="org-1", status="completed", result_summary={}, created_at=T0, evidence=es.MARK)
    db.add(row); db.commit()                                                         # a row nobody claimed
    assert client.get(f"/reports/{RUN}").status_code == 202 and judge.asked == []


# --- more cases -----------------------------------------------------------------------------------
INTERRUPTED = "Evidence incomplete: TestRobin stopped during the run."


@pytest.mark.parametrize("beside", ["nothing", "a failed-save mark", "a missing picture", "a seal that landed late"])
def test_a_row_that_says_interrupted_gives_the_interrupted_report_whatever_the_store_holds_beside_it(process, client, db, s3, owners, beside):
    judge = owners("gone")
    if beside == "a failed-save mark":
        for _ in range(es.ATTEMPTS):
            s3.fault("put", "AccessDenied", "record.json")              # record 0 fails: every later record carries the mark
    a_saved_run(steps=(("passed", ""),))
    s3.faults.clear()
    final = s3.record()
    assert final["final"] is True and ("incomplete" in final) == (beside == "a failed-save mark")
    if beside != "a seal that landed late":
        s3.objects.pop(f"runs/{RUN}/complete.json", None)
    if beside == "a missing picture":
        del s3.objects[next(k for k in s3.objects if "/images/" in k)]
    a_row(db)
    process()
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True      # the sweep's mark, as the row holds it
    assert client.get(f"/runs/{RUN}").json()["status"] == "failed"
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200
    page = " ".join(pdf_text(r.content).split())
    assert INTERRUPTED in page and "Outcome: EXECUTION ERROR." in page and "Outcome: PASSED" not in page
    assert "a save of this run's evidence failed" not in page and "Evidence state complete" not in page
    assert judge.asked == []                                                # the row had the answer
    process()
    assert client.get(f"/reports/{RUN}").content == r.content


def demo_org(db):
    from backend.demo import ORG_SLUG
    db.add(Organization(id="org-demo", name="Demo", slug=ORG_SLUG))
    db.commit()


def test_a_row_the_demo_kept_for_its_caps_is_nobodys_run(process, client, db, s3):   # REQ-612
    demo_org(db)
    row = Run(id=RUN, org_id="org-demo", app_id="app-1", status="running", result_summary=None, created_at=T0)
    db.add(row); db.commit()                                              # as the demo's cleanup leaves it: bare, still "running"
    assert client.get(f"/runs/{RUN}").json() == GONE                      # as before this change
    assert s3.calls == []                                                 # and the store is not even asked


def test_a_customers_row_in_another_organization_still_reads(process, client, db):   # the control
    demo_org(db)
    db.add(Organization(id="org-1", name="Customer", slug="customer")); db.commit()
    a_row(db, "completed", {"total": 0}, mark=None)
    assert client.get(f"/runs/{RUN}").json()["status"] == "completed"


def test_a_row_whose_organization_is_not_in_the_table_is_not_taken_for_a_demo_row(process, client, db):
    """A row whose organization is not in the table is no demo row (an old customer row keeps reading); only the demo's
    own organization, by its fixed slug, is excluded."""
    a_row(db, "completed", {"total": 0}, mark=None)                       # org-1 has no Organization row here
    assert client.get(f"/runs/{RUN}").json()["status"] == "completed"


# --- The interrupted report is made from a copy; what every other reader gets stays ------------
@pytest.mark.parametrize("cache", ["cold", "warmed by a reader"])
def test_making_the_interrupted_report_leaves_the_evidence_as_the_store_holds_it(process, client, db, s3, owners, cache):
    owners("gone")
    a_saved_run(steps=(("passed", ""),))                                   # sealed and final: the kind this module keeps
    a_row(db)
    process()
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    if cache == "warmed by a reader":
        client.get(f"/evidence/{RUN}")
    stored = s3.objects[f"runs/{RUN}/record.json"]
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert INTERRUPTED in page and "Outcome: EXECUTION ERROR." in page
    after = client.get(f"/evidence/{RUN}").json()
    assert RUN in reading._kept                                            # it is the kept one that is read here
    process()                                                              # and after a restart, straight from the store
    fresh = client.get(f"/evidence/{RUN}").json()
    assert after == fresh and after["overall_status"] == "passed"
    assert "TestRobin stopped" not in str(after) and s3.objects[f"runs/{RUN}/record.json"] == stored


# --- clause 7a (delegation of 2026-11-18): a run that ended, but whose final evidence was never saved -------------
SAVE_FAILED = "Evidence incomplete: a save of this run's evidence failed. This report holds what was recorded; steps or pictures may be missing."


def ended_unsaved(process, db, counted, status="completed", saved=(("passed", ""),)):
    a_saved_run(steps=saved, final=False)
    a_row(db, status, {"passed": counted, "failed": 0, "skipped": 0, "errors": 0, "total": counted}, finished=T0 + timedelta(seconds=90))
    process()


@pytest.mark.parametrize("status", ["completed", "aborted"])
def test_once_its_process_is_gone_the_report_is_made_from_the_saved_steps_with_the_note(process, client, db, s3, owners, status):
    judge = owners("gone")
    ended_unsaved(process, db, counted=1, status=status)
    stored = s3.objects[f"runs/{RUN}/record.json"]
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 200 and judge.asked == [OWNER]
    page = " ".join(pdf_text(r.content).split())
    assert SAVE_FAILED in page and "were not saved" not in page            # every step the run counted is here
    assert "Outcome: PASSED." in page and "Evidence state incomplete, review required" in page
    assert "TestRobin stopped" not in page
    assert s3.objects[f"runs/{RUN}/record.json"] == stored                 # made from a copy; the record is as it was
    process()
    assert client.get(f"/reports/{RUN}").content == r.content
    assert client.get(f"/runs/{RUN}").json()["status"] == status          # the run page keeps the row's own result


def test_with_fewer_steps_saved_than_the_run_counted_the_outcome_is_inconclusive_and_the_note_says_how_many(process, client, db, s3, owners):
    owners("gone")
    ended_unsaved(process, db, counted=3)
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert SAVE_FAILED + " 2 of the run's 3 steps were not saved." in page
    assert "Outcome: INCONCLUSIVE." in page and "Outcome: PASSED" not in page
    got = client.get(f"/runs/{RUN}").json()
    assert got["status"] == "completed" and got["summary"]["passed"] == 3   # the row's own result, untouched


@pytest.mark.parametrize("verdict", ["alive", "unknown"])
def test_while_its_process_is_alive_or_cannot_be_judged_no_report_is_made(process, client, db, s3, owners, verdict):
    owners(verdict)
    ended_unsaved(process, db, counted=1)
    assert client.get(f"/reports/{RUN}").status_code == 202 and f"runs/{RUN}/report.pdf" not in s3.objects


def test_a_judge_that_cannot_be_asked_is_unavailable_for_an_ended_run_too(process, client, db, s3, owners):
    owners(RuntimeError("ecs is away"))
    ended_unsaved(process, db, counted=1)
    r = client.get(f"/reports/{RUN}")
    assert r.status_code == 500 and r.headers["Retry-After"] == "60" and f"runs/{RUN}/report.pdf" not in s3.objects


def test_a_run_whose_own_process_wrote_failed_is_outside_clause_7a_and_still_waits(process, client, db, s3, owners):
    """Open: the requirement names completed and aborted; a crash status the owner wrote
    itself, with no final record, is not decided."""
    owners("gone")
    ended_unsaved(process, db, counted=1, status="failed")
    assert client.get(f"/reports/{RUN}").status_code == 202


# --- clause 1a: a run's warnings are kept with its evidence and shown again -----------------------------------------------
WARNINGS = [{"type": "login_wall", "text": "The page asked for a login TestRobin's browser does not have."},
            {"type": "popup", "text": "A dialog opened that the headless browser cannot drive."}]


def test_a_runs_warnings_read_after_a_restart_exactly_as_they_showed_live(process, client, db, s3):
    worker = persist.shared()
    record = EvidenceRecord(RUN, "Sign in works", "api", mode="headless")
    evidence.active_evidence[RUN] = record
    worker.begin(RUN, record, durable=True)
    record.finalize()
    live = ExecutionRun(RUN, "s", [])
    live.warnings = [dict(w) for w in WARNINGS]
    worker.final(RUN, "completed", live.warnings)
    assert worker.drain(5) == 0
    a_row(db, "completed", {"total": 0})
    process()
    got = client.get(f"/runs/{RUN}").json()
    assert got["warnings"] == live.to_dict()["warnings"] == WARNINGS
    assert "login" not in " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split()).lower()   # not in the report


def test_a_run_without_warnings_and_a_run_with_no_final_record_show_none(process, client, db, s3):
    a_saved_run(final=False)
    a_row(db)
    process()
    assert client.get(f"/runs/{RUN}").json()["warnings"] == [] and "warnings" not in s3.record()


@pytest.mark.parametrize("summary, words", [
    ({}, "How many steps the run had is not recorded."),
    ({"passed": "1", "failed": 0, "skipped": 0, "errors": 0}, "How many steps the run had is not recorded."),
    ({"passed": 0, "failed": 0, "skipped": 0, "errors": 0}, "The run counted 0 steps and 1 are saved here."),
])
def test_a_count_that_is_not_recorded_or_does_not_agree_is_inconclusive_never_taken_as_complete(process, client, db, s3, owners, summary, words):
    owners("gone")
    a_saved_run(steps=(("passed", ""),), final=False)
    a_row(db, "completed", summary, finished=T0 + timedelta(seconds=90))
    process()
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert SAVE_FAILED + " " + words in page and "Outcome: INCONCLUSIVE." in page and "Outcome: PASSED" not in page
    assert "Passed" in page                                                # the saved step keeps its own result


# --- A report made from saved steps states nothing about the run as a whole ----------
NO_OVERALL = "The run's steps are not all accounted for in this evidence, so no overall status is stated here."


def test_a_partial_reports_own_lines_speak_of_the_saved_steps_and_state_no_overall_result(process, client, db, s3, owners):
    owners("gone")
    ended_unsaved(process, db, counted=3)                                   # one passed step saved, three counted
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "INCONCLUSIVE" in page and "Overall status" not in page and "Executed 1 step" not in page
    assert "1 step saved: 1 passed, 0 failed, 0 errored, 0 skipped. " + NO_OVERALL in page
    assert "1 of the 1 saved steps passed; 0 exceptions." in page and "1 saved steps: 1 passed" in page
    assert "1 of 1 steps passed" not in page and "Passed" in page           # the saved step keeps its own result


def test_no_saved_step_of_a_run_that_counted_steps_is_not_called_no_executed_step(process, client, db, s3, owners):
    owners("gone")
    ended_unsaved(process, db, counted=2, saved=())
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert SAVE_FAILED + " 2 of the run's 2 steps were not saved." in page and "Outcome: INCONCLUSIVE." in page
    assert "No step's evidence was saved." in page and "No step was executed" not in page
    assert "0 steps saved: 0 passed, 0 failed, 0 errored, 0 skipped. " + NO_OVERALL in page and "Executed 0 step" not in page


def test_with_every_counted_step_saved_the_reports_lines_stay_those_of_a_whole_run(process, client, db, s3, owners):
    owners("gone")
    ended_unsaved(process, db, counted=1)
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "Executed 1 step: 1 passed, 0 failed, 0 errored, 0 skipped. Overall status: passed." in page
    assert "1 of 1 steps passed; 0 exceptions." in page and "saved steps" not in page and NO_OVERALL not in page


def test_a_run_that_counted_no_step_and_saved_none_still_reads_as_ended_before_its_first_step(process, client, db, s3, owners):
    owners("gone")
    ended_unsaved(process, db, counted=0, saved=())
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "No step was executed: the run ended before its first step." in page and "No step's evidence was saved" not in page


def test_an_interrupted_runs_report_counts_what_was_saved_never_what_was_executed(process, client, db, s3):
    a_saved_run(steps=(), final=False)
    a_row(db)
    process()
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    page = " ".join(pdf_text(client.get(f"/reports/{RUN}").content).split())
    assert "Outcome: EXECUTION ERROR." in page and "No step's evidence was saved." in page
    assert "No step was executed" not in page and "Executed 0 step" not in page
    assert "0 steps saved: 0 passed, 0 failed, 0 errored, 0 skipped. Overall status: error." in page
