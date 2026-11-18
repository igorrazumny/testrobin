"""REQ-606: folders and case moves; every lookup is scoped to the caller's organization."""
from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

from backend import demo_visitors, folders
from backend.db.models import TestCase, TestFolder

router = APIRouter()


class FolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent_id: str | None = None


class FolderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    parent_id: str | None = None


class CaseMove(BaseModel):
    folder_id: str = Field(min_length=1)


@router.get("/folders")
def list_folders(authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.assign_missing(db, user.org_id)
        rows = folders.all_folders(db, user.org_id)
        counts = folders.recursive_counts(db, user.org_id, rows)  # REQ-609 clause 3: what Run all tests would run
        return {"folders": [{**f.to_dict(), "test_count": counts[f.id]} for f in rows]}


@router.post("/folders")
def create_folder(req: FolderCreate, authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.writable(user)
        if req.parent_id:
            folders.get_folder(db, user.org_id, req.parent_id)
        folder = TestFolder(org_id=user.org_id, name=folders.named(req.name), parent_id=req.parent_id)
        db.add(folder); db.flush()
        return folder.to_dict()


@router.put("/folders/{folder_id}")
def update_folder(folder_id: str, req: FolderUpdate, authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.writable(user)
        folder = folders.get_folder(db, user.org_id, folder_id)
        if req.name is not None:
            folder.name = folders.named(req.name)
        if "parent_id" in req.model_fields_set:
            folders.change_parent(db, user.org_id, folder, req.parent_id)
        db.flush()
        return folder.to_dict()


@router.delete("/folders/{folder_id}")
def delete_folder(folder_id: str, authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.writable(user)
        destination = folders.remove_folder(db, user.org_id, folder_id)
        return {"deleted": True, "cases_moved_to": destination}


@router.get("/folders/{folder_id}/cases")
def folder_cases(folder_id: str, authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.assign_missing(db, user.org_id)
        folder = folders.get_folder(db, user.org_id, folder_id)
        cases = db.query(TestCase).filter_by(org_id=user.org_id, folder_id=folder.id).order_by(
            TestCase.title, TestCase.id).all()
        latest = folders.latest_runs(db, user.org_id, [c.id for c in cases], _may_see(user, authorization))
        return {"folder": folder.to_dict(), "test_cases": [
            {**folders.case_data(db, user.org_id, c), "latest_run": latest.get(c.id)} for c in cases]}


def _may_see(user, authorization):
    """REQ-481 clause 8 with REQ-612: a demo visitor sees only the runs of their own session; everyone else sees
    their organization's runs except a demo visitor's, which are closed to all others. The visitor is read from
    the request's own login (backend/demo.py demo_claims), as the demo's guard reads it: the request context that
    names a visitor is set only around requests that create something, not around this one."""
    if getattr(user, "role", None) == "demo":
        from backend.demo import demo_claims
        claims = demo_claims(authorization)
        visitor = claims.get("visitor") if claims else None
        return lambda run_id: demo_visitors.may_read(run_id, visitor)
    return lambda run_id: demo_visitors.owner(run_id) is None


class CaseCreate(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    app_id: str = Field(min_length=1)


@router.post("/folders/{folder_id}/cases")
def create_case(folder_id: str, req: CaseCreate, authorization: str = Header(None)):
    """REQ-609 clause 8: a new test case in a suite, for a system of the caller's organization."""
    from fastapi import HTTPException
    from backend.db.models import Application
    with folders.organization_db(authorization) as (db, user):
        folders.writable(user)
        folder = folders.get_folder(db, user.org_id, folder_id)
        if db.query(Application).filter_by(id=req.app_id, org_id=user.org_id, is_active=True).first() is None:
            raise HTTPException(404, "System not found")
        case = TestCase(org_id=user.org_id, app_id=req.app_id, folder_id=folder.id,
                        title=folders.named(req.title), steps=[], source="manual")
        db.add(case); db.flush()
        return folders.case_data(db, user.org_id, case)


@router.put("/test-cases/{case_id}/folder")
def move_case(case_id: str, req: CaseMove, authorization: str = Header(None)):
    with folders.organization_db(authorization) as (db, user):
        folders.writable(user)
        folder = folders.get_folder(db, user.org_id, req.folder_id)
        case = db.query(TestCase).filter_by(id=case_id, org_id=user.org_id).first()
        if case is None:
            from fastapi import HTTPException
            raise HTTPException(404, "Test case not found")
        case.folder_id = folder.id
        db.flush()
        return case.to_dict()


class FolderRunRequest(BaseModel):
    headless: bool = True
    session_id: str = ""


@router.post("/folders/{folder_id}/run")
async def run_folder(folder_id: str, req: FolderRunRequest, authorization: str = Header(None)):
    from backend import folder_runs, run_sweep
    with folders.organization_db(authorization) as (db, user):
        selection = folders.snapshot(db, user.org_id, folder_id)
    if (refused := await run_sweep.refusal()) is not None:  # REQ-481 clause 6a: a suite is not started case by case into refusals
        return refused
    return folder_runs.start(folder_id, user, selection, authorization, req.headless, req.session_id)


@router.get("/folder-runs/{run_id}")
async def get_folder_run(run_id: str, authorization: str = Header(None)):
    from backend import folder_runs
    with folders.organization_db(authorization) as (_db, user):
        return folder_runs.view(run_id, user.org_id)


@router.post("/folder-runs/{run_id}/stop")
async def stop_folder_run(run_id: str, authorization: str = Header(None)):
    from backend import folder_runs
    with folders.organization_db(authorization) as (_db, user):
        return folder_runs.stop(run_id, user.org_id)
