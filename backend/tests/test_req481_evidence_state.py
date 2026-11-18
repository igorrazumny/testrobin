"""REQ-481 clauses 7b and 7c: the evidence state as the page words it, and the report of a failed run whose final
evidence was never saved.

The fixtures are those of test_req481_run_readback.py: the app's own routes over a stand-in S3 and a real database
file, the real worker, and a judge of owners whose verdict the test sets. Every state is asked through the route,
and where a report exists the two are read together: they must say the same.
"""
import json
from datetime import timedelta

import pytest

from backend import evidence_persist as persist, evidence_read as reading, run_sweep
from backend.tests.test_req481_run_readback import (  # noqa: F401 - fixtures and helpers
    OWNER, RUN, T0, a_row, a_saved_run, client, cut_off, db, ended_unsaved, owners, pdf_text, process, s3, unsealed_final)

FAILED = ("Evidence incomplete: a save of this run's evidence failed. The test's result is unchanged. "
          "The report holds what was recorded; steps or pictures may be missing.")
STOPPED = "Evidence incomplete: TestRobin stopped during this run. The report holds the steps saved before it stopped."
NOT_SAVED = "Evidence not saved: this run's evidence could not be stored. The test's result is unchanged, and no report is available."
UNKNOWN = "This run's evidence state could not be read. Reload the page to try again."
NO_WARNINGS = "Warnings raised during this run were not recorded."


def state(client):
    r = client.get(f"/evidence/{RUN}/state")
    assert r.status_code == 200
    return r.json()


def report(client):
    r = client.get(f"/reports/{RUN}")
    return r.status_code, " ".join(pdf_text(r.content).split()) if r.status_code == 200 else ""


def test_a_sealed_run_reads_complete_and_shows_nothing_before_and_after_a_restart(process, client, db, s3):
    a_saved_run()
    a_row(db, "completed", {"passed": 1, "failed": 1, "total": 2})
    before = state(client)                                  # this process was the writer and has finished
    process()
    assert before == state(client) == {"state": "complete", "text": None, "warnings_recorded": True, "note": None}
    code, page = report(client)
    assert code == 200 and "Evidence incomplete" not in page


def test_while_this_process_still_writes_it_reads_saving_and_the_store_is_not_asked(process, client, db, s3, monkeypatch):
    worker = persist.shared()
    from backend.evidence import EvidenceRecord
    worker.begin(RUN, EvidenceRecord(RUN, "t", "api", mode="headless"), durable=True)
    monkeypatch.setattr(reading, "find", lambda *a, **k: 1 / 0)            # asking the store would fail the test
    monkeypatch.setattr(reading, "row_of", lambda *a, **k: 1 / 0)
    got = state(client)
    assert got == {"state": "saving", "text": "Evidence is being saved.", "warnings_recorded": True, "note": None}
    monkeypatch.undo()


@pytest.mark.parametrize("verdict, word", [("alive", "saving"), ("unknown", "saving"), ("gone", "failed")])
def test_a_final_record_without_a_seal_follows_its_writer_as_the_report_does(process, client, db, s3, owners, verdict, word):
    owners(verdict)
    unsealed_final(process, db, s3)
    got = state(client)
    assert got["state"] == word and got["warnings_recorded"] is True      # the final record is there, and its warnings with it
    code, page = report(client)
    assert (code == 200 and "a save of this run's evidence failed" in page) if word == "failed" else code == 202


def test_a_failed_saves_mark_reads_incomplete_also_under_a_seal(process, client, db, s3):
    a_saved_run()
    key = f"runs/{RUN}/record.json"
    body, *rest = s3.objects[key]
    stored = json.loads(body)
    stored["incomplete"] = "PutObject: SlowDown"
    s3.objects[key] = (json.dumps(stored).encode(), *rest)
    a_row(db, "completed", {"passed": 1, "failed": 1, "total": 2})
    process()
    assert state(client) == {"state": "failed", "text": FAILED, "warnings_recorded": True, "note": None}
    code, page = report(client)
    assert code == 200 and "a save of this run's evidence failed" in page


def test_an_interrupted_run_reads_stopped_and_says_its_warnings_were_not_recorded(process, client, db, s3):
    cut_off(process, db)
    assert state(client)["state"] == "saving"               # still running, as far as anyone knows
    assert run_sweep.interrupt(db, RUN, OWNER, T0 + timedelta(minutes=5)) is True
    assert state(client) == {"state": "stopped", "text": STOPPED, "warnings_recorded": False, "note": NO_WARNINGS}
    code, page = report(client)
    assert code == 200 and "TestRobin stopped during the run" in page


@pytest.mark.parametrize("verdict, word", [("gone", "failed"), ("alive", "saving"), ("unknown", "saving")])
def test_a_run_that_ended_without_its_final_evidence_follows_clause_7a(process, client, db, s3, owners, verdict, word):
    owners(verdict)
    ended_unsaved(process, db, counted=3)
    got = state(client)
    assert got["state"] == word and got["warnings_recorded"] is (word != "failed")
    assert got["note"] == (NO_WARNINGS if word == "failed" else None) and got["text"] == (FAILED if word == "failed" else "Evidence is being saved.")
    code, page = report(client)
    assert (code == 200 and "INCONCLUSIVE" in page) if word == "failed" else code == 202


def test_a_durable_run_with_nothing_stored_reads_not_saved_and_an_older_or_unknown_run_shows_nothing(process, client, db, s3):
    a_row(db, "completed", {"total": 0})                    # the row carries the mark; the store holds nothing
    process()
    assert state(client) == {"state": "not_saved", "text": NOT_SAVED, "warnings_recorded": False, "note": NO_WARNINGS}
    assert client.get(f"/reports/{RUN}").status_code == 404
    other = client.get("/evidence/11111111-2222-4333-8444-555555555555/state").json()
    assert other == {"state": "not_kept", "text": None, "warnings_recorded": True, "note": None}
    assert client.get("/evidence/not-a-run/state").json()["state"] == "not_kept"


def test_a_run_from_before_evidence_was_kept_shows_nothing(process, client, db, s3):
    a_row(db, "completed", {"total": 0}, mark=None)
    process()
    assert state(client)["state"] == "not_kept"


def test_a_process_that_keeps_nothing_shows_nothing(process, client, db, monkeypatch):
    monkeypatch.setattr(persist, "_shared", persist.Persister(None))
    assert state(client)["state"] == "not_kept"


@pytest.mark.parametrize("trouble", ["store", "seal", "database", "judge"])
def test_whatever_cannot_be_asked_reads_unknown_never_complete_or_incomplete(process, client, db, s3, owners, trouble):
    if trouble == "judge":
        owners(RuntimeError("ecs is away"))
        unsealed_final(process, db, s3)
    else:
        a_saved_run()
        a_row(db, "completed", {"passed": 1, "failed": 1, "total": 2})
        process()
        if trouble == "store":
            s3.fault("get", "AccessDenied", "record.json")
        elif trouble == "seal":
            s3.fault("get", "AccessDenied", "complete.json")
        else:
            db.down()
    assert state(client) == {"state": "unknown", "text": UNKNOWN, "warnings_recorded": True, "note": None}


# --- clause 7c: a failed run whose final evidence was never saved ---------------------------------------------------------
def failed_unsaved(process, db):
    a_saved_run(steps=(("passed", ""),), final=False)
    a_row(db, "failed", {"passed": 1, "failed": 0, "skipped": 0, "errors": 0, "total": 3, "status_message": "The browser closed unexpectedly"},
          finished=T0 + timedelta(seconds=90))
    process()


def test_once_its_process_is_gone_a_failed_run_gets_the_interrupted_report_and_the_page_says_the_same(process, client, db, s3, owners):
    owners("gone")
    failed_unsaved(process, db)
    stored = s3.objects[f"runs/{RUN}/record.json"]
    assert state(client) == {"state": "stopped", "text": STOPPED, "warnings_recorded": False, "note": NO_WARNINGS}
    code, page = report(client)
    assert code == 200 and "Outcome: EXECUTION ERROR." in page and "The browser closed unexpectedly" in page
    assert "Evidence incomplete: TestRobin stopped during the run. This report holds the steps saved before it stopped." in page
    assert "1 step saved: 1 passed" in page and "Overall status: error." in page
    assert s3.objects[f"runs/{RUN}/record.json"] == stored                 # from a copy; the record is as it was
    process()
    assert report(client) == (code, page) and client.get(f"/runs/{RUN}").json()["status"] == "failed"


@pytest.mark.parametrize("verdict", ["alive", "unknown"])
def test_while_its_process_may_live_a_failed_runs_report_waits_and_the_page_says_saving(process, client, db, s3, owners, verdict):
    owners(verdict)
    failed_unsaved(process, db)
    assert state(client)["state"] == "saving" and client.get(f"/reports/{RUN}").status_code == 202
    assert f"runs/{RUN}/report.pdf" not in s3.objects


def test_the_states_sentences_are_the_requirements(process):
    assert reading.SAID == {"complete": None, "not_kept": None, "saving": "Evidence is being saved.", "failed": FAILED,
                            "stopped": STOPPED, "not_saved": NOT_SAVED, "unknown": UNKNOWN}
    assert reading.NO_WARNINGS == NO_WARNINGS
