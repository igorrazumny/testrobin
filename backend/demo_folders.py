"""REQ-606: idempotent, organization-owned demo folder/case records."""
import uuid

from backend.db.models import Application, TestCase, TestFolder
from backend.db.folders import ensure_folder


def insert_once(db, model, values, keys):
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    connection.execute(insert(model.__table__).values(**values).on_conflict_do_nothing(index_elements=keys))


def new_application(db, org_id, name):
    """New demo targets get stable ids even when two rolling tasks seed together."""
    app_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "testrobin/demo/application/" + org_id + "/" + name))
    insert_once(db, Application, {"id": app_id, "org_id": org_id, "name": name}, ["id"])
    app = db.query(Application).filter_by(id=app_id, org_id=org_id).one()
    return app


def seed_cases(db, org, apps, specs):
    from backend.demo import parsed_steps
    groups = {}
    for key, name in (("own", "Proprietary solutions"), ("external", "External solutions")):
        fid = ensure_folder(db.connection(), org.id, "demo:" + key, name)
        folder = db.query(TestFolder).filter_by(id=fid, org_id=org.id).one()
        folder.name, folder.parent_id = name, None
        groups[name] = folder.id
    by_app = {}
    for app, spec in zip(apps, specs):
        folder_id = groups[spec.get("group", "External solutions")]
        by_app["application:" + app.id] = folder_id
        case_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "testrobin/demo/case/" + app.id))
        steps = parsed_steps(spec["script"])
        insert_once(db, TestCase, {"id": case_id, "org_id": org.id, "app_id": app.id,
            "folder_id": folder_id, "title": spec["title"], "steps": steps, "source": "demo"}, ["id"])
        case = db.query(TestCase).filter_by(id=case_id, org_id=org.id, app_id=app.id).one()
        if case.steps != steps:
            case.compiled_actions = None
            case.version = (case.version or 1) + 1
        case.steps, case.title, case.folder_id = steps, spec["title"], folder_id
        case.source = "demo"
        case.status = "compiled" if case.compiled_actions else "draft"
    # Keep any historical demo cases/folders accessible under the two groups, never delete them.
    for folder in db.query(TestFolder).filter_by(org_id=org.id, parent_id=None).all():
        if folder.id not in groups.values():
            folder.parent_id = by_app.get(folder.default_key, groups["External solutions"])
    db.commit()
