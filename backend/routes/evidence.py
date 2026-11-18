"""REQ-530 and REQ-481: the report and evidence routes.

GET /reports/{run_id}, GET /evidence/{run_id} and GET /evidence/{run_id}/screenshots/{step_num}/{phase}. A run that
is in this process's memory is answered from its live record (backend.evidence.active_evidence, looked up at each
request), with the answers these routes always gave. A run that is not, after a deploy, a restart or a Spot
replacement, is answered from the evidence store through backend/evidence_read.py (REQ-481 clauses 1, 2, 7 and 9;
the plan, revision 5, section 2 items 6 and 8):

- stored: the same answers as for a live run, the report being the stored document, the same bytes for everyone;
- storage or the database cannot be asked: 500 with Retry-After, never an answer that reads like absence;
- the evidence was to be kept and is not there, or is not complete: the answer says so;
- a run from before TestRobin kept evidence: "no longer available" (clause 9);
- an id nobody knows: the answers these routes always gave.

Who may read is unchanged: the run's id is what protects it (plan item 9).
"""
import base64
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from backend import evidence, evidence_persist, evidence_read
from backend.report import generate_report

logger = logging.getLogger("testrobin")
router = APIRouter()

UNAVAILABLE = "TestRobin cannot read this run's evidence at the moment. Try again in a minute."
NOT_SAVED = "This run's evidence could not be saved, so it is not available."
BEFORE = "This report is from before TestRobin kept reports and is no longer available."


def _unavailable():
    return JSONResponse(status_code=500, headers={"Retry-After": "60"}, content={"error": UNAVAILABLE, "retry_after_s": 60})


def _pdf(run_id, pdf_bytes):
    return Response(content=pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="testrobin_evidence_{run_id[:8]}.pdf"'})


def _stored_record(run_id):
    """For a run that is not in memory: (record, None) from the store, or (None, the answer to give instead of this
    route's own "no such run" answer; None again when that answer is the right one)."""
    found = evidence_read.find(run_id)
    if found.state == "stored":
        return found.record, None
    if found.state == "unavailable":
        return None, _unavailable()
    if found.state == "not-saved":
        return None, JSONResponse(status_code=404, content={"error": NOT_SAVED})
    if found.state == "before":
        return None, JSONResponse(status_code=404, content={"error": BEFORE})
    return None, None


def stored_run(run_id):
    """GET /runs/{id} for a run that is not in memory (plan item 8): what the run page reads, from the run's row and
    its stored record; storage or database trouble is never answered as a missing run."""
    found = evidence_read.run(run_id)
    if found.state == "run":
        return found.data
    if found.state == "unavailable":
        return _unavailable()
    return {"error": f"Run not found: {run_id}"}


def _stored_report(run_id, live=None):
    """The report as it is stored, made and published once if it is not yet (REQ-481 clause 2). `live` is the
    record of a run still in memory whose saves have ended."""
    try:
        found = evidence_read.report(run_id, lambda record, incomplete: generate_report(record, incomplete=incomplete), live)
    except Exception as e:  # noqa: BLE001 - the renderer's failure, as for a live run
        logger.error("PDF generation failed for %s: %s", run_id, e)
        return JSONResponse(status_code=500, content={"error": f"PDF generation failed: {e}"})
    if found.state == "pdf":
        return _pdf(run_id, found.data)
    if found.state == "unavailable":   # the store or the database could not be read: the same answer for every run
        return _unavailable()
    if found.state == "saving":        # made, and not stored yet: nothing unstored is given out
        return JSONResponse(status_code=202, headers={"Retry-After": "60"},
                            content={"status": "saving", "message": "The report is being saved; try again in a minute.",
                                     "retry_after_s": 60})
    if found.state == "pending":
        return JSONResponse(status_code=202, headers={"Retry-After": "3"},
                            content={"status": "completing", "retry_after_s": 3,
                                     "message": "The run has not finished; the report is available once it has."})
    if found.state == "not-saved":
        return JSONResponse(status_code=404, content={"error": NOT_SAVED})
    if found.state == "before":
        return JSONResponse(status_code=404, content={"error": BEFORE})
    return JSONResponse(status_code=404, content={"error": f"No evidence record for run: {run_id}"})


@router.get("/reports/{run_id}")
def get_report(run_id: str):
    """Generate and download PDF evidence report for a run."""
    record = evidence.active_evidence.get(run_id)
    if not record:
        return _stored_report(run_id)
    if not record.report_ready():  # REQ-573 (amended 2026-11-08) clause 6: never serve a report that would change
        message = ("The report is being completed: TestRobin is writing the execution narrative. Try again in a few seconds."
                   if record.finished_at else "The run has not finished; the report is available once it has.")
        return JSONResponse(status_code=202, headers={"Retry-After": "3"},
                            content={"status": "completing", "message": message, "retry_after_s": 3})

    settled = evidence_persist.shared().settled(run_id)
    if settled is not None:   # REQ-481: a kept run's report is given out only as it is stored, the same for everyone
        if not settled:
            return JSONResponse(status_code=202, headers={"Retry-After": "3"},
                                content={"status": "saving", "retry_after_s": 3,
                                         "message": "The report is being saved; try again in a few seconds."})
        return _stored_report(run_id, live=record)
    try:
        pdf_bytes = generate_report(record)
    except Exception as e:
        logger.error("PDF generation failed for %s: %s", run_id, e)
        return JSONResponse(
            status_code=500,
            content={"error": f"PDF generation failed: {e}"},
        )
    return _pdf(run_id, pdf_bytes)


@router.get("/evidence/{run_id}")
def get_evidence_json(run_id: str):
    """Get evidence summary for a run (without raw screenshot data)."""
    record = evidence.active_evidence.get(run_id)
    if not record:
        record, instead = _stored_record(run_id)
        if not record:
            return instead or {"error": f"No evidence for run: {run_id}"}
    return record.to_dict()


@router.get("/evidence/{run_id}/state")
def get_evidence_state(run_id: str):
    """REQ-481 clause 7b: the state of the run's evidence as the page words it, from what is stored. A run still in
    memory is given as the report's route gives it: its record, once it is report-ready and its saves have ended."""
    record = evidence.active_evidence.get(run_id)
    live = record if record is not None and record.report_ready() and evidence_persist.shared().settled(run_id) else None
    return evidence_read.state(run_id, live)


@router.get("/evidence/{run_id}/screenshots/{step_num}/{phase}")
def get_screenshot(run_id: str, step_num: int, phase: str):
    """Get a screenshot image for a specific step.

    Phases (REQ-420 added 'marker'):
      - before: state right before the action
      - after: state right after the action
      - marker: where the AI was targeting (REQ-052 live marker-visible
        screenshot, or REQ-049 synthetic red-dot overlay fallback)
    """
    if phase not in ("before", "after", "marker"):
        return {"error": "Phase must be 'before', 'after', or 'marker'"}
    record = evidence.active_evidence.get(run_id)
    if not record:
        record, instead = _stored_record(run_id)
        if not record:
            return instead or {"error": "No evidence"}
    for s in record.steps:
        if s.step_number == step_num:
            if phase == "before":
                shot = s.before_screenshot
            elif phase == "after":
                shot = s.after_screenshot
            else:
                shot = s.marker_screenshot
            if shot and "," in shot:
                b64_data = shot.split(",", 1)[1]
                return Response(
                    content=base64.b64decode(b64_data),
                    media_type="image/png",
                )
            return {"error": "No screenshot"}
    return {"error": "Step not found"}
