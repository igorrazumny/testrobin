"""REQ-530: test-case CRUD + generate + gaps routes extracted from main.py.

Verbatim move of lines 718-862 from backend/main.py at parent commit
f7a4140 (list_test_cases through analyze_test_gaps). Only mechanical
change: @app.X → @router.X + FastAPI APIRouter scaffolding. No behavior
change, no path change. Pydantic models stay attached to their routes.
"""

import logging

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.compiler import compile_steps
from backend.gap_analysis import analyze_gaps
from backend.generator import generate_test_cases

logger = logging.getLogger("testrobin")

router = APIRouter()
CHANGED = "This test case changed while it was being prepared. Review it and run it again."


@router.get("/applications/{app_id}/test-cases")
def list_test_cases(app_id: str, authorization: str = Header(None)):
    """List test cases for an application."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        cases = db.query(TestCase).filter_by(
            app_id=app_id, org_id=user.org_id,
        ).order_by(TestCase.created_at.desc()).all()
        return {"test_cases": [tc.to_dict() for tc in cases]}
    finally:
        db.close()


@router.get("/test-cases/{test_case_id}")
def get_test_case(test_case_id: str, authorization: str = Header(None)):
    """Get a single test case by ID."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        tc = db.query(TestCase).filter_by(
            id=test_case_id, org_id=user.org_id,
        ).first()
        if not tc:
            return JSONResponse(status_code=404, content={"error": "Test case not found"})
        from backend.folders import case_data
        return case_data(db, user.org_id, tc)  # REQ-609: the page names the case's system and revision
    finally:
        db.close()


@router.post("/test-cases/{test_case_id}/prepare")
def prepare_test_case(test_case_id: str, authorization: str = Header(None)):
    """REQ-609 clause 5: the executable steps of exactly this saved test case; never creates another case."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        tc = db.query(TestCase).filter_by(id=test_case_id, org_id=user.org_id).first()
        if not tc:
            return JSONResponse(status_code=404, content={"error": "Test case not found"})
        if not tc.steps:
            return JSONResponse(status_code=400, content={"error": "This test case has no test steps yet."})
        if tc.compiled_actions:
            return {"title": tc.title, "steps": tc.compiled_actions, "version": tc.version}
        title, steps, seen = tc.title, tc.steps, tc.version
        db.rollback()  # no transaction is held during the model call
        compiled = compile_steps(steps)
        # A compilation belongs only to the revision it was made from; never publish it over a newer one.
        same = TestCase.version == seen if seen is not None else TestCase.version.is_(None)
        stored = db.query(TestCase).filter(TestCase.id == test_case_id, TestCase.org_id == user.org_id, same).update(
            {"compiled_actions": compiled, "status": "compiled"}, synchronize_session=False)
        db.commit()
        if not stored:
            return JSONResponse(status_code=409, content={"error": CHANGED})
        return {"title": title, "steps": compiled, "version": seen}
    finally:
        db.close()


class UpdateTestCaseRequest(BaseModel):
    title: str = None
    steps: list[dict] = None
    recompile: bool = False


@router.put("/test-cases/{test_case_id}")
def update_test_case(test_case_id: str, req: UpdateTestCaseRequest,
                     authorization: str = Header(None)):
    """Update a test case's title and/or steps, optionally recompile."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        tc = db.query(TestCase).filter_by(
            id=test_case_id, org_id=user.org_id,
        ).first()
        if not tc:
            return JSONResponse(status_code=404, content={"error": "Test case not found"})

        if req.title is not None:
            tc.title = req.title
        if req.steps is not None:
            tc.steps = req.steps
            if req.recompile:
                compiled = compile_steps(req.steps)
                tc.compiled_actions = compiled
                tc.status = "compiled"
            else:  # REQ-609 clause 5: never run an older compilation of changed steps
                tc.compiled_actions = None
                tc.status = "draft"
        tc.version = (tc.version or 1) + 1
        db.commit()
        db.refresh(tc)
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "update_test_case", "test_case", tc.id,
                   detail={"version": tc.version})
        return tc.to_dict()
    finally:
        db.close()


@router.delete("/test-cases/{test_case_id}")
def delete_test_case(test_case_id: str, authorization: str = Header(None)):
    """Delete a test case."""
    from backend.db import use_db, get_db
    from backend.auth_local import get_current_user
    if not use_db():
        return JSONResponse(status_code=501, content={"error": "DB not enabled"})

    user = get_current_user(authorization)
    from backend.db.models import TestCase
    db = next(get_db())
    try:
        tc = db.query(TestCase).filter_by(
            id=test_case_id, org_id=user.org_id,
        ).first()
        if not tc:
            return JSONResponse(status_code=404, content={"error": "Test case not found"})
        from backend.audit import log_action
        log_action(db, user.org_id, user.id, "delete_test_case", "test_case", tc.id)
        db.delete(tc)
        db.commit()
        return {"deleted": True}
    finally:
        db.close()


class GenerateRequest(BaseModel):
    requirements: str


@router.post("/test-cases/generate")
def generate_from_requirements(req: GenerateRequest):
    """Generate test cases from user requirements text (TR-601)."""
    result = generate_test_cases(req.requirements)
    if "error" in result:
        return result
    logger.info("Generated %d test cases from requirements (%s)",
                result["count"], result["source"])
    return result


class GapAnalysisRequest(BaseModel):
    requirements: str
    test_cases: list[dict]


@router.post("/test-cases/gaps")
def analyze_test_gaps(req: GapAnalysisRequest):
    """Analyze coverage gaps between requirements and existing tests (TR-602)."""
    result = analyze_gaps(req.requirements, req.test_cases)
    if "error" in result:
        return result
    logger.info("Gap analysis: %d requirements, %d%% covered (%s)",
                result["summary"]["total_requirements"],
                result["summary"]["coverage_pct"],
                result.get("source", "unknown"))
    return result

