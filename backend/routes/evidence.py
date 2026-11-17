"""REQ-530 and REQ-481: the report and evidence routes, moved out of backend/main.py as they were.

GET /reports/{run_id}, GET /evidence/{run_id} and GET /evidence/{run_id}/screenshots/{step_num}/{phase}, with their
paths, answers and messages unchanged. They read the live record from backend.evidence.active_evidence, looked up at
each request. REQ-481's storage fallback is added here in a later change (the plan,
revision 5, section 3 step 2); this change moves the code and nothing else.
"""
import base64
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from backend import evidence
from backend.report import generate_report

logger = logging.getLogger("testrobin")
router = APIRouter()


@router.get("/reports/{run_id}")
def get_report(run_id: str):
    """Generate and download PDF evidence report for a run."""
    record = evidence.active_evidence.get(run_id)
    if not record:
        return JSONResponse(
            status_code=404,
            content={"error": f"No evidence record for run: {run_id}"},
        )
    if not record.report_ready():  # REQ-573 (amended 2026-11-08) clause 6: never serve a report that would change
        message = ("The report is being completed: TestRobin is writing the execution narrative. Try again in a few seconds."
                   if record.finished_at else "The run has not finished; the report is available once it has.")
        return JSONResponse(status_code=202, headers={"Retry-After": "3"},
                            content={"status": "completing", "message": message, "retry_after_s": 3})

    try:
        pdf_bytes = generate_report(record)
    except Exception as e:
        logger.error("PDF generation failed for %s: %s", run_id, e)
        return JSONResponse(
            status_code=500,
            content={"error": f"PDF generation failed: {e}"},
        )
    filename = f"testrobin_evidence_{run_id[:8]}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/evidence/{run_id}")
def get_evidence_json(run_id: str):
    """Get evidence summary for a run (without raw screenshot data)."""
    record = evidence.active_evidence.get(run_id)
    if not record:
        return {"error": f"No evidence for run: {run_id}"}
    return record.to_dict()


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
        return {"error": "No evidence"}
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
