"""REQ-606: tenant-scoped folder operations and immutable run selections."""
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from copy import deepcopy

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from backend.db.models import Application, TestCase, TestFolder
from backend.db.folders import default_folder_id


@contextmanager
def organization_db(authorization):
    from backend.auth_local import get_current_user
    from backend.db import get_db, use_db
    if not use_db():
        raise HTTPException(501, "Folders require database mode")
    user = get_current_user(authorization)
    db = next(get_db())
    try:
        yield db, user
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "The folder changed concurrently; refresh and try again") from None
    finally:
        db.close()


def writable(user):
    if user.role == "demo":
        raise HTTPException(403, "The live demo's folders and test cases are read-only")


def named(value):
    name = value.strip()
    if not name:
        raise HTTPException(422, "A folder needs a name")
    return name


def get_folder(db, org_id, folder_id):
    value = db.query(TestFolder).filter_by(id=folder_id, org_id=org_id).first()
    if value is None:
        raise HTTPException(404, "Folder not found")
    return value


def assign_missing(db, org_id):
    """Old tasks may insert without folder_id during rolling deploy/rollback.

    The additive column remains nullable for those writers. On folder access assign
    their cases once, within the same transaction; never overwrite a user's move.
    """
    cases = db.query(TestCase).filter_by(org_id=org_id, folder_id=None).with_for_update().all()
    for case in cases:
        case.folder_id = default_folder_id(db.connection(), org_id, case.app_id)
    db.flush()


def all_folders(db, org_id, locked=False):
    query = db.query(TestFolder).filter_by(org_id=org_id).order_by(TestFolder.id)
    return (query.with_for_update() if locked else query).all()


def subtree(db, org_id, folder_id):
    rows = all_folders(db, org_id)
    by_id = {f.id: f for f in rows}
    if folder_id not in by_id:
        raise HTTPException(404, "Folder not found")
    children = defaultdict(list)
    for f in sorted(rows, key=lambda f: (f.name.casefold(), f.id)):
        children[f.parent_id].append(f.id)
    todo, out, seen = deque([folder_id]), [], set()
    while todo:
        current = todo.popleft()
        if current in seen:
            raise HTTPException(409, "The folder hierarchy contains a cycle")
        seen.add(current)
        out.append(current)
        todo.extend(children[current])
    return out


def change_parent(db, org_id, folder, parent_id):
    by_id = {f.id: f for f in all_folders(db, org_id, locked=True)}
    parent, seen = parent_id, {folder.id}
    while parent is not None:
        if parent in seen:
            raise HTTPException(409, "A folder cannot contain itself")
        if parent not in by_id:
            raise HTTPException(404, "Parent folder not found")
        seen.add(parent)
        parent = by_id[parent].parent_id
    folder.parent_id = parent_id


def remove_folder(db, org_id, folder_id):
    all_folders(db, org_id, locked=True)
    folder = get_folder(db, org_id, folder_id)
    if folder.parent_id:
        destination = get_folder(db, org_id, folder.parent_id).id
    else:
        # Deleting Unfiled itself creates a new default before relocating its cases.
        if folder.default_key == "unfiled":
            folder.default_key = None
            db.flush()
        destination = default_folder_id(db.connection(), org_id)
    db.query(TestCase).filter_by(org_id=org_id, folder_id=folder.id).update(
        {"folder_id": destination}, synchronize_session=False)
    db.query(TestFolder).filter_by(org_id=org_id, parent_id=folder.id).update(
        {"parent_id": folder.parent_id}, synchronize_session=False)
    db.delete(folder)
    db.flush()
    return destination


def case_data(db, org_id, case):
    app = db.query(Application).filter_by(id=case.app_id, org_id=org_id).first() if case.app_id else None
    return {
        **case.to_dict(), "application_name": app.name if app else "No system",
        "application_url": app.url or "" if app else "",
        "steps": deepcopy(case.steps or []), "compiled_actions": deepcopy(case.compiled_actions),
    }


def latest_runs(db, org_id, case_ids, may_see):
    """REQ-481 clause 8: {test case id: the id of its newest run}, newest by the time the run was created (never by
    when it ended or was last heard of), among the organization's runs that `may_see(run id)` allows."""
    from backend.db.models import Run
    latest = {}
    if not case_ids:
        return latest
    rows = db.query(Run.test_case_id, Run.id).filter(Run.org_id == org_id, Run.test_case_id.in_(list(case_ids))).order_by(
        Run.created_at.desc(), Run.id.desc()).all()
    for case_id, run_id in rows:
        if case_id not in latest and may_see(run_id):
            latest[case_id] = run_id
    return latest


def snapshot(db, org_id, folder_id):
    assign_missing(db, org_id)
    ids = subtree(db, org_id, folder_id)
    order = {fid: i for i, fid in enumerate(ids)}
    cases = db.query(TestCase).filter(TestCase.org_id == org_id, TestCase.folder_id.in_(ids)).all()
    cases.sort(key=lambda c: (order[c.folder_id], c.title.casefold(), c.id))
    return [case_data(db, org_id, c) for c in cases]


def recursive_counts(db, org_id, rows):
    """{folder id: test cases in it and in its subfolders}; a damaged hierarchy never loops."""
    direct = Counter(fid for (fid,) in db.query(TestCase.folder_id).filter_by(org_id=org_id).all())
    children = defaultdict(list)
    for f in rows:
        children[f.parent_id].append(f.id)
    def total(fid, path):
        return direct[fid] + sum(total(c, path | {c}) for c in children[fid] if c not in path)
    return {f.id: total(f.id, {f.id}) for f in rows}


def validate_case_start(org_id, case_id, app_id):
    """A child run must never link to another organization's case or another application."""
    from backend.db import get_db, use_db
    if not use_db():
        return
    db = next(get_db())
    try:
        case = db.query(TestCase).filter_by(id=case_id, org_id=org_id).first()
        if case is None or (case.app_id or "") != (app_id or ""):
            raise HTTPException(404, "Test case not found in this application")
    finally:
        db.close()
