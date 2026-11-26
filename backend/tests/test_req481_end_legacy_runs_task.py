"""REQ-481 clause 6, build plan revision 6: the program of the cutover step's tasks (deploy/aws/end_legacy_runs_task.py).

The program is run as it is, with the app's own tables:
- on SQLite, with a stand-in for SSM and a given identity: what is captured, stored, refused, ended, kept and left
  alone; what a lost answer, a failed read and the deadline mean; and that no id and no error's text is ever printed;
- with LEGACY_DOCKER=1 and Docker, against a real PostgreSQL 16.13 as a role that is not a superuser: how the server
  names itself, the read-only session of check and capture, the whole cycle with the real JSON column, and a row
  locked by another session.
"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text

from backend import run_sweep
from backend.db.models import Base, Organization, Run, RunStep

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "deploy" / "aws" / "end_legacy_runs_task.py"
IMAGE_ID = "sha256:" + "a" * 64
IDENT = ("postgresql:7400000000000000001", "testrobin")
BASE = {"LEGACY_IMAGE": IMAGE_ID, "LEGACY_PROVED_AT": "2026-11-20T10:00:00Z", "LEGACY_PARAM": "/testrobin/cutover/legacy-runs",
        "LEGACY_REGION": "us-east-2", "DATABASE_URL": "postgresql://never:used@127.0.0.1:1/never"}


def load():
    spec = importlib.util.spec_from_file_location("end_legacy_runs_task", PROGRAM)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


task = load()


class Refused(Exception):
    def __init__(self, code):
        super().__init__(f"{code}: the text of an error, with run 0f0f0f0f and postgresql://u:phrase@host/db")
        self.response = {"Error": {"Code": code, "Message": "a message that is never printed"}}


class Ssm:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def put_parameter(self, **given):
        self.calls.append(given)
        if self.fail is not None:
            raise self.fail


class Db:
    """The app's tables in a SQLite file, and rows put into them the way the app's models do."""

    def __init__(self, engine):
        from sqlalchemy.orm import Session
        self.engine = engine
        Base.metadata.create_all(engine)
        with Session(engine) as session:               # a real server holds the runs to their organization
            session.add(Organization(id="org", name="An organization", slug="org"))
            session.commit()

    def add(self, status="running", owner=None, summary=None, steps=0):
        from sqlalchemy.orm import Session
        run_id = str(uuid.uuid4())
        with Session(self.engine) as session:
            session.add(Run(id=run_id, org_id="org", status=status, owner=owner, result_summary=summary, tokens_consumed=7))
            for order in range(steps):
                session.add(RunStep(run_id=run_id, step_order=order, action_type="click", status="passed", result={"n": order}))
            session.commit()
        return run_id

    def row(self, run_id):
        with self.engine.connect() as conn:
            got = conn.execute(text("select status, owner, result_summary, finished_at, tokens_consumed, created_at from runs where id = :i"),
                               {"i": run_id}).first()
        return None if got is None else (got[0], got[1], json.loads(got[2]) if isinstance(got[2], str) else got[2], *got[3:])

    def steps(self):
        with self.engine.connect() as conn:
            return [tuple(r) for r in conn.execute(text("select id, run_id, step_order, status, result from run_steps order by id"))]

    def set(self, run_id, **values):
        with self.engine.begin() as conn:
            conn.execute(text("update runs set " + ", ".join(f"{k} = :{k}" for k in values) + " where id = :i"), {**values, "i": run_id})


@pytest.fixture
def db(tmp_path):
    return Db(create_engine(f"sqlite:///{tmp_path}/app.db"))


def go(capsys, db, mode, ssm=None, ident=lambda conn: IDENT, **env):
    ssm = ssm or Ssm()
    code = task.main({**BASE, "LEGACY_MODE": mode, **env}, engine=db.engine, ssm=ssm, ident=ident, pause=lambda s: None)
    out = capsys.readouterr()
    assert out.err == "" and out.out.rstrip().endswith(f"LEGACY done rc={code}")
    assert all(line.startswith("LEGACY ") for line in out.out.splitlines())
    return code, out.out, ssm


def captured(capsys, db, **env):
    code, out, ssm = go(capsys, db, "capture", **env)
    assert code == 0 and len(ssm.calls) == 1
    return ssm.calls[0]["Value"]


def silent(out, *ids):
    assert not [one for one in ids if one in out], "an id was printed"


# --- the marks are the sweep's -----------------------------------------------------------------------------------------
def test_an_ended_row_reads_as_the_sweep_would_have_left_it(capsys, db):
    assert (task.MESSAGE, task.INTERRUPTED, task.RUNNING) == (run_sweep.MESSAGE, run_sweep.INTERRUPTED, run_sweep.RUNNING)
    ours, theirs = db.add(), db.add(owner="a-task#1")
    scope = captured(capsys, db)
    assert go(capsys, db, "write", LEGACY_SCOPE=scope)[0] == 0
    from sqlalchemy.orm import Session
    with Session(db.engine) as session:
        assert run_sweep.interrupt(session, theirs, "a-task#1")
    assert db.row(ours)[:3] == ("failed", None, {"status_message": run_sweep.MESSAGE, "interrupted": True})
    assert db.row(theirs)[0] == db.row(ours)[0] and db.row(theirs)[2] == db.row(ours)[2]
    assert db.row(ours)[3] is not None


# --- check and capture -------------------------------------------------------------------------------------------------
def test_check_counts_and_stores_nothing(capsys, db):
    ids = [db.add(), db.add(), db.add(owner="a-task#1"), db.add(status="completed")]
    before = [db.row(one) for one in ids]
    code, out, ssm = go(capsys, db, "check")
    assert code == 0 and ssm.calls == [] and [db.row(one) for one in ids] == before
    assert "check: the server names itself (postgresql) and its database; 2 row(s) read running with no owner; nothing was stored" in out
    silent(out, *ids)


def test_capture_stores_once_the_rows_that_read_running_with_no_owner(capsys, db):
    mine = sorted([db.add(), db.add(summary={"passed": 1})])
    others = [db.add(owner="a-task#1"), db.add(status="completed"), db.add(status="failed", owner=None)]
    before = [db.row(one) for one in mine + others]
    code, out, ssm = go(capsys, db, "capture")
    assert code == 0 and "capture: 2 row(s) read running with no owner; the scope's parameter: created" in out
    call = ssm.calls[0]
    assert {k: call[k] for k in ("Name", "Type", "Tier", "Overwrite")} == {
        "Name": "/testrobin/cutover/legacy-runs", "Type": "SecureString", "Tier": "Advanced", "Overwrite": False}
    assert json.loads(call["Value"]) == {"v": 1, "image": IMAGE_ID, "proved_at": "2026-11-20T10:00:00Z",
                                         "server": IDENT[0], "database": IDENT[1], "runs": mine}
    assert [db.row(one) for one in mine + others] == before          # capture changes no row
    silent(out, *mine, *others)


def test_capture_with_no_such_row_stores_an_empty_scope(capsys, db):
    db.add(owner="a-task#1")
    assert json.loads(captured(capsys, db))["runs"] == []


@pytest.mark.parametrize("fail, said, code", [
    (Refused("ParameterAlreadyExists"), "already there", 0),
    (Refused("AccessDeniedException"), "not confirmed (Refused: AccessDeniedException)", 1),
    (TimeoutError("no answer, with run 0f0f0f0f"), "not confirmed (TimeoutError)", 1),
])
def test_a_create_that_does_not_create_is_said_and_never_repeated(capsys, db, fail, said, code):
    one = db.add()
    got, out, ssm = go(capsys, db, "capture", ssm=Ssm(fail))
    assert got == code and f"the scope's parameter: {said}" in out and len(ssm.calls) == 1
    assert "0f0f0f0f" not in out and "never printed" not in out and "phrase" not in out
    silent(out, one)


def test_a_scope_too_long_for_the_parameter_is_refused_and_never_shortened(capsys, db):
    ids = [db.add() for _ in range(230)]
    code, out, ssm = go(capsys, db, "capture")
    assert code == 1 and ssm.calls == [] and "more than the parameter's 8192; nothing was stored and nothing changed" in out
    assert "the scope of 230 rows" in out
    silent(out, *ids)


@pytest.mark.parametrize("key, value, said", [
    ("LEGACY_IMAGE", "testrobin:arm64-test", "the cutover's image digest was not given in its form"),
    ("LEGACY_PROVED_AT", "today", "the time the barrier was proved was not given in its form"),
    ("LEGACY_PARAM", "legacy runs", "the scope's parameter was not given in its form"),
    ("LEGACY_MODE", "apply", "the mode is none of check, capture, write"),
])
def test_capture_needs_each_value_in_its_form(capsys, db, key, value, said):
    db.add()
    code, out, ssm = go(capsys, db, "capture", **{key: value})
    assert code == 1 and said in out and ssm.calls == []


# --- write ---------------------------------------------------------------------------------------------------------------
def test_write_ends_the_listed_rows_and_keeps_what_their_summaries_held(capsys, db):
    plain, counted = db.add(steps=2), db.add(summary={"passed": 1, "total": 3})
    clash = db.add(summary={"status_message": "another", "interrupted": False, "x": 1})
    odd = db.add(summary="a sentence")
    before, steps = {one: db.row(one) for one in (plain, counted, clash, odd)}, db.steps()
    scope = captured(capsys, db)
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 0 and "write: on the database the scope names; 4 row(s) listed" in out
    assert "write: 4 ended, 0 already ended, 0 under an owner, 0 no longer there, 0 changed meanwhile; committed" in out
    assert "read back: 4 interrupted, 0 ended otherwise, 0 running under an owner, 0 running with no owner, 0 no longer there" in out
    assert "LEGACY ended: no listed row reads running with no owner" in out
    mark = {"status_message": run_sweep.MESSAGE, "interrupted": True}
    assert db.row(plain)[2] == mark
    assert db.row(counted)[2] == {"passed": 1, "total": 3, **mark}
    assert db.row(clash)[2] == {"x": 1, **mark, "before_interruption": {"status_message": "another", "interrupted": False}}
    assert db.row(odd)[2] == {**mark, "before_interruption": "a sentence"}
    for one, was in before.items():
        now = db.row(one)
        assert now[0] == "failed" and now[1] is None and now[3] is not None and now[4:] == was[4:]
    assert db.steps() == steps and len(steps) == 2                 # step rows are left as they are
    silent(out, plain, counted, clash, odd)


def test_rows_that_changed_since_the_capture_are_left_alone(capsys, db):
    stays, adopted, ended, gone = db.add(), db.add(), db.add(), db.add()
    scope = captured(capsys, db)
    db.set(adopted, owner="a-task#9")
    db.set(ended, status="completed", result_summary=json.dumps({"passed": 2}))
    with db.engine.begin() as conn:
        conn.execute(text("delete from runs where id = :i"), {"i": gone})
    later = db.add()                                                # running with no owner, but after the scope
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 0 and "write: 1 ended, 1 already ended, 1 under an owner, 1 no longer there, 0 changed meanwhile" in out
    assert "read back: 1 interrupted, 1 ended otherwise, 1 running under an owner, 0 running with no owner, 1 no longer there" in out
    assert db.row(stays)[0] == "failed"
    assert db.row(adopted)[:3] == ("running", "a-task#9", None) and db.row(adopted)[3] is None
    assert db.row(ended)[:3] == ("completed", None, {"passed": 2})
    assert db.row(later)[:3] == ("running", None, None)             # never in the scope, never touched
    silent(out, stays, adopted, ended, gone, later)


def test_a_second_run_ends_nothing_twice(capsys, db):
    one, two = db.add(), db.add(summary={"k": 1})
    scope = captured(capsys, db)
    assert go(capsys, db, "write", LEGACY_SCOPE=scope)[0] == 0
    first = [db.row(one), db.row(two)]
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 0 and "write: 0 ended, 2 already ended" in out and "read back: 2 interrupted" in out
    assert [db.row(one), db.row(two)] == first


def scope_of(**changes):
    scope = {"v": 1, "image": IMAGE_ID, "proved_at": "2026-11-20T10:00:00Z", "server": IDENT[0], "database": IDENT[1], "runs": []}
    scope.update(changes)
    return scope


@pytest.mark.parametrize("make, ident, said", [
    (lambda i: json.dumps(scope_of(runs=[i], image="sha256:" + "b" * 64)), IDENT, "names another image than this cutover's"),
    (lambda i: json.dumps(scope_of(runs=[i])), ("postgresql:9", "testrobin"), "names another database than the one this task is on"),
    (lambda i: json.dumps(scope_of(runs=[i])), (IDENT[0], "other"), "names another database than the one this task is on"),
    (lambda i: "not json " + i, IDENT, "cannot be read as this step's scope"),
    (lambda i: json.dumps(scope_of(runs=[i], v=2)), IDENT, "cannot be read as this step's scope"),
    (lambda i: json.dumps(scope_of(runs=[i, i])), IDENT, "cannot be read as this step's scope"),
    (lambda i: json.dumps(scope_of(runs=[i + " or 1=1"])), IDENT, "cannot be read as this step's scope"),
    (lambda i: json.dumps({k: v for k, v in scope_of(runs=[i]).items() if k != "server"}), IDENT, "cannot be read as this step's scope"),
    (lambda i: json.dumps([i]), IDENT, "cannot be read as this step's scope"),
    (lambda i: None, IDENT, "cannot be read as this step's scope"),
])
def test_a_scope_of_another_cutover_or_database_changes_no_row(capsys, db, make, ident, said):
    one = db.add(summary={"k": 1})
    before = db.row(one)
    env = {} if make(one) is None else {"LEGACY_SCOPE": make(one)}
    code, out, _ = go(capsys, db, "write", ident=lambda conn: ident, **env)
    assert code == 1 and said in out and "no row was changed" in out and db.row(one) == before
    silent(out, one)


def test_a_lost_answer_is_decided_by_the_read_back(capsys, db, monkeypatch):
    one = db.add()
    scope = captured(capsys, db)
    real = task.end_rows

    def lost(*a):
        real(*a)
        raise RuntimeError(f"connection lost after commit, run {one}")
    monkeypatch.setattr(task, "end_rows", lost)
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 0 and "write: the write did not confirm (RuntimeError); the read-back decides" in out
    assert "read back: 1 interrupted" in out and "connection lost" not in out and db.row(one)[0] == "failed"
    silent(out, one)


def test_a_write_that_failed_leaves_the_step_unfinished(capsys, db, monkeypatch):
    one = db.add()
    scope = captured(capsys, db)
    monkeypatch.setattr(task, "end_rows", lambda *a: (_ for _ in ()).throw(RuntimeError("lock timeout")))
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 1 and "STOPPED: 1 listed row(s) still read running with no owner: run the step again" in out
    assert "LEGACY ended:" not in out and db.row(one)[:3] == ("running", None, None)


def test_rows_that_cannot_be_read_back_are_unknown_not_ended(capsys, db, monkeypatch):
    one = db.add()
    scope = captured(capsys, db)
    monkeypatch.setattr(task, "read_back", lambda *a: (_ for _ in ()).throw(OSError(f"no route, run {one}")))
    code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    assert code == 1 and out.count("read back: try") == 3 and "(OSError)" in out
    assert "could not be read back; what they read is unknown: run the step again" in out and "LEGACY ended:" not in out
    silent(out, one)


def test_the_update_itself_is_conditional_and_a_row_it_did_not_match_is_not_counted_as_ended(capsys, db):
    """The lock makes the look and the update one; the update still carries the condition itself, so on a database
    that gives no such lock a row that changed in between is not ended. Here the row gains an owner on the same
    connection just before the program's update runs."""
    one = db.add()
    scope = captured(capsys, db)
    statements = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def meanwhile(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        if statement.startswith("UPDATE runs SET"):
            cursor.execute("update runs set owner = 'a-task#7' where id = ?", (one,))
    try:
        code, out, _ = go(capsys, db, "write", LEGACY_SCOPE=scope)
    finally:
        event.remove(db.engine, "before_cursor_execute", meanwhile)
    assert code == 0 and "write: 0 ended, 0 already ended, 0 under an owner, 0 no longer there, 1 changed meanwhile" in out
    assert db.row(one)[:3] == ("running", "a-task#7", None) and "read back: 0 interrupted, 0 ended otherwise, 1 running under an owner" in out
    change = next(text_ for text_ in statements if text_.startswith("UPDATE runs SET"))
    assert "runs.status = ?" in change and "runs.owner IS NULL" in change
    assert not [text_ for text_ in statements if one in text_]          # rule 1: no statement's text holds an id


PERMANENT = "create table legacy_scope (n integer primary key, id varchar(64) not null)"


def test_a_table_of_the_scopes_name_that_the_database_holds_is_never_touched(capsys, db):
    """The ids go into the connection's own temporary table, whatever else is called so."""
    one = db.add()
    with db.engine.begin() as conn:
        conn.execute(text(PERMANENT))
        conn.execute(text("insert into legacy_scope values (7, 'someone-elses-row')"))
    scope = captured(capsys, db)
    for _ in range(2):                                              # and again on the same connection: the repeated path
        assert go(capsys, db, "write", LEGACY_SCOPE=scope)[0] == 0
    with db.engine.connect() as conn:
        assert [tuple(r) for r in conn.execute(text("select n, id from main.legacy_scope"))] == [(7, "someone-elses-row")]
    assert db.row(one)[0] == "failed"


# --- rule 4: which database a connection is on is asked on that connection, every time ---------------
class Switching:
    """An engine whose connections go to database "a" or "b" in a given order; each names itself from a table of its own."""

    def __init__(self, tmp_path, order):
        self.dbs = {name: Db(create_engine(f"sqlite:///{tmp_path}/{name}.db")) for name in "ab"}
        for name, one in self.dbs.items():
            with one.engine.begin() as conn:
                conn.execute(text("create table whoami (name text)"))
                conn.execute(text("insert into whoami values (:n)"), {"n": name})
        self.order, self.used = list(order), []

    def connect(self):
        name = self.order.pop(0)
        self.used.append(name)
        return self.dbs[name].engine.connect()

    @staticmethod
    def ident(conn):
        return ("postgresql:" + conn.execute(text("select name from whoami")).scalar(), "testrobin")

    def copy_of(self, run_id, status):
        """The same id in "b", as a copied database would hold it."""
        with self.dbs["b"].engine.begin() as conn:
            conn.execute(text("insert into runs (id, org_id, status) values (:i, 'org', :s)"), {"i": run_id, "s": status})


def switched(capsys, world, mode, **env):
    code = task.main({**BASE, "LEGACY_MODE": mode, **env}, engine=world, ssm=env.pop("ssm", None) or Ssm(), ident=world.ident,
                     pause=lambda s: None)
    return code, capsys.readouterr().out


def test_the_scope_names_the_database_its_rows_were_read_on(capsys, tmp_path):
    world = Switching(tmp_path, "b")
    in_a, in_b = world.dbs["a"].add(), world.dbs["b"].add()
    ssm = Ssm()
    code = task.main({**BASE, "LEGACY_MODE": "capture"}, engine=world, ssm=ssm, ident=world.ident)
    capsys.readouterr()
    scope = json.loads(ssm.calls[0]["Value"])
    assert code == 0 and world.used == ["b"]                           # one connection: the name and the rows together
    assert scope["server"] == "postgresql:b" and scope["runs"] == [in_b] and in_a not in scope["runs"]


def scope_for(world, name, *ids):
    return json.dumps({"v": 1, "image": IMAGE_ID, "proved_at": "2026-11-20T10:00:00Z", "server": f"postgresql:{name}",
                       "database": "testrobin", "runs": sorted(ids)})


def test_a_write_connection_on_another_database_writes_nothing_there(capsys, tmp_path):
    world = Switching(tmp_path, "abaaa")                               # the first check on a, the write's connection on b
    one = world.dbs["a"].add()
    world.copy_of(one, "running")
    code, out = switched(capsys, world, "write", LEGACY_SCOPE=scope_for(world, "a", one))
    assert code == 1 and "the connection for the write was on another database than the scope names; nothing was written on it" in out
    assert world.dbs["b"].row(one)[:2] == ("running", None) and world.dbs["a"].row(one)[:2] == ("running", None)
    assert "1 listed row(s) still read running with no owner: run the step again" in out and world.used[:3] == ["a", "b", "a"]


def test_a_read_back_from_another_database_is_not_taken(capsys, tmp_path, monkeypatch):
    world = Switching(tmp_path, "aabbb")                               # checked and written on a; every read-back on b
    one = world.dbs["a"].add()
    world.copy_of(one, "completed")                                    # b would say: ended
    monkeypatch.setattr(task, "end_rows", lambda *a: (_ for _ in ()).throw(RuntimeError("the write failed")))
    world.order = list("abbb")
    code, out = switched(capsys, world, "write", LEGACY_SCOPE=scope_for(world, "a", one))
    assert code == 1 and out.count("was on another database than the scope names; its answer is not taken") == 3
    assert "could not be read back; what they read is unknown: run the step again" in out and "LEGACY ended:" not in out
    assert world.dbs["a"].row(one)[:2] == ("running", None)


def test_a_read_back_that_reaches_the_right_database_after_a_wrong_one_decides(capsys, tmp_path):
    world = Switching(tmp_path, "aaba")                                # check, write, a read-back on b, then one on a
    one = world.dbs["a"].add()
    world.copy_of(one, "running")
    code, out = switched(capsys, world, "write", LEGACY_SCOPE=scope_for(world, "a", one))
    assert code == 0 and "read back: try 1 was on another database" in out and "read back: 1 interrupted" in out
    assert world.dbs["a"].row(one)[0] == "failed" and world.dbs["b"].row(one)[:2] == ("running", None)


# --- its bounds and its words ---------------------------------------------------------------------------------------------
def test_the_deadline_ends_a_program_whose_database_call_never_returns():
    """The database driver waits in native code, where a signal handler does not run. The program
    itself, as a process, against a server that accepts the connection and never answers."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    held = []
    threading.Thread(target=lambda: held.append(server.accept()), daemon=True).start()
    env = {**BASE, "LEGACY_MODE": "check", "LEGACY_DEADLINE": "1", "PATH": os.environ.get("PATH", ""),
           "DATABASE_URL": f"postgresql://user:phrase@127.0.0.1:{server.getsockname()[1]}/never"}
    began = time.monotonic()
    try:
        done = subprocess.run([sys.executable, str(PROGRAM)], env=env, capture_output=True, text=True, timeout=15)
    finally:
        server.close()
    assert time.monotonic() - began < 8 and held, "the program outlived its deadline, or never reached the server"
    assert done.returncode == 1 and done.stdout.splitlines()[-2:] == [
        "LEGACY STOPPED: the task's own deadline was reached; what was not read back is unknown: run the step again",
        "LEGACY done rc=1"]
    assert "phrase" not in done.stdout + done.stderr


def test_the_deadline_is_a_thread_that_ends_the_process_and_is_cancelled_when_the_program_ends_first(capsys, db):
    left = []
    code = task.main({**BASE, "LEGACY_MODE": "check", "LEGACY_DEADLINE": "1"}, leave=left.append, engine=db.engine,
                     ident=lambda conn: time.sleep(2.5) or IDENT)
    out = capsys.readouterr().out
    assert left == [1] and "LEGACY STOPPED: the task's own deadline was reached" in out   # said while the call was still waiting
    left.clear()
    assert task.main({**BASE, "LEGACY_MODE": "check", "LEGACY_DEADLINE": "1"}, leave=left.append, engine=db.engine, ident=lambda conn: IDENT) == 0
    time.sleep(1.5)
    assert left == [] and code == 0                                    # (with a real exit the first run would have ended at the deadline)


def test_an_error_is_named_by_its_type_and_never_by_its_text(capsys, db):
    one = db.add()

    def broken(conn):
        raise ValueError(f"row {one} at postgresql://user:phrase@host/db")
    code, out, _ = go(capsys, db, "check", ident=broken)
    assert code == 1 and "STOPPED: the server could not be asked which one it is, or its rows could not be read (ValueError)" in out
    assert "phrase" not in out and "postgresql://" not in out
    silent(out, one)
    code, out, _ = go(capsys, db, "check", ident=lambda conn: ("", "testrobin"))
    assert code == 1 and "this server does not name itself or its database" in out


def test_an_address_that_is_not_postgresql_is_refused_without_being_printed(capsys):
    code = task.main({**BASE, "LEGACY_MODE": "check", "DATABASE_URL": "mysql://user:phrase@host/db"})
    out = capsys.readouterr().out
    assert code == 1 and "the database's address is not a PostgreSQL one" in out and "phrase" not in out and "mysql" not in out


def test_every_session_is_bounded_and_read_only_when_asked(monkeypatch):
    import sqlalchemy
    seen = []
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda url, **kw: seen.append(kw) or "engine")
    assert task.engine_for("postgresql://u:p@h:5432/d", read_only=True) == "engine"
    assert task.engine_for("postgresql://u:p@h:5432/d", read_only=False) == "engine"
    ro, rw = (kw["connect_args"] for kw in seen)
    for args in (ro, rw):
        assert "statement_timeout=120000" in args["options"] and "lock_timeout=5000" in args["options"] and args["connect_timeout"] == 20
        assert args["keepalives"] == 1 and args["keepalives_idle"] + args["keepalives_interval"] * args["keepalives_count"] <= 60
    assert "default_transaction_read_only=on" in ro["options"] and "read_only" not in rw["options"]
    assert all(kw["poolclass"].__name__ == "NullPool" for kw in seen)


def test_the_callers_environment_is_left_as_it_is(capsys, db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://the:tests@own/value")
    go(capsys, db, "check")
    assert os.environ["DATABASE_URL"] == "postgresql://the:tests@own/value"


def test_what_a_summary_keeps():
    mark = {"status_message": task.MESSAGE, "interrupted": True}
    assert task.kept(None) == mark and task.kept({}) == mark and task.kept(mark) == mark
    assert task.kept([1, 2]) == {**mark, "before_interruption": [1, 2]}
    assert task.kept({"before_interruption": "x", "a": 1}) == {"a": 1, **mark, "before_interruption": {"before_interruption": "x"}}
    assert task.kept({"interrupted": True, "status_message": "other"}) == {**mark, "before_interruption": {"status_message": "other"}}


# --- against a real PostgreSQL 16.13, as a role that is not a superuser ---------------------------------------------------
needs_docker = pytest.mark.skipif(not (os.environ.get("LEGACY_DOCKER") and shutil.which("docker")),
                                  reason="LEGACY_DOCKER=1 and Docker run the program against a real PostgreSQL 16.13")
PG = "public.ecr.aws/docker/library/postgres:16.13"


@pytest.fixture
def pg():
    tag = f"testrobin-legacytest-{os.getpid()}"
    docker = lambda *a, **k: subprocess.run(["docker", *a], capture_output=True, text=True, timeout=300, input=k.get("input"))  # noqa: E731
    try:
        assert docker("run", "-d", "--rm", "--name", tag, "-p", "127.0.0.1::5432", "-e", "POSTGRES_PASSWORD=superPhrase", PG).returncode == 0
        for _ in range(60):   # over TCP: the image's temporary start-up server answers on its socket only
            if docker("exec", tag, "psql", "-h", "127.0.0.1", "-U", "postgres", "-c", "select 1").returncode == 0:
                break
            time.sleep(1)
        sql = lambda text_, base="postgres": docker("exec", "-i", tag, "psql", "-U", "postgres", "-d", base, "-v", "ON_ERROR_STOP=1", "-q", "-A", "-t", input=text_)  # noqa: E731
        made = sql("create role runrobin login nosuperuser password 'appPhrase';\ncreate database testrobin owner runrobin;\n")
        sql.log = lambda: (lambda r: r.stdout + r.stderr)(docker("logs", tag))
        assert made.returncode == 0, made.stderr
        port = docker("port", tag, "5432/tcp").stdout.strip().rsplit(":", 1)[1]
        url = f"postgresql://runrobin:appPhrase@127.0.0.1:{port}/testrobin"
        yield Db(create_engine(url)), url, sql
    finally:
        docker("rm", "-f", tag)


def real(capsys, mode, url, ssm=None, **env):
    ssm = ssm or Ssm()
    code = task.main({**BASE, "LEGACY_MODE": mode, "DATABASE_URL": url, **env}, ssm=ssm, pause=lambda s: None)
    return code, capsys.readouterr().out, ssm


@needs_docker
def test_real_server_the_whole_cycle_as_a_plain_role(capsys, pg):
    db, url, sql = pg
    plain, counted, owned = db.add(steps=1), db.add(summary={"passed": 1}), db.add(owner="a-task#1")
    code, out, _ = real(capsys, "check", url)
    assert code == 0 and "the server names itself (postgresql) and its database; 2 row(s)" in out, out
    code, out, ssm = real(capsys, "capture", url)
    assert code == 0 and "the scope's parameter: created" in out, out
    scope = json.loads(ssm.calls[0]["Value"])
    assert scope["runs"] == sorted([plain, counted]) and scope["database"] == "testrobin"
    assert scope["server"].startswith("postgresql:") and scope["server"].split(":")[1].isdigit()
    began = datetime.now(timezone.utc).replace(tzinfo=None)
    code, out, _ = real(capsys, "write", url, LEGACY_SCOPE=ssm.calls[0]["Value"])
    assert code == 0 and "write: 2 ended" in out and "read back: 2 interrupted" in out, out
    mark = {"status_message": run_sweep.MESSAGE, "interrupted": True}
    assert db.row(plain)[:3] == ("failed", None, mark) and db.row(counted)[2] == {"passed": 1, **mark}
    assert abs((db.row(plain)[3] - began).total_seconds()) < 60     # the finish time is the moment, in UTC as the app writes it
    assert db.row(owned)[:3] == ("running", "a-task#1", None) and len(db.steps()) == 1
    code, out, _ = real(capsys, "write", url, LEGACY_SCOPE=ssm.calls[0]["Value"])
    assert code == 0 and "write: 0 ended, 2 already ended" in out
    silent(out, plain, counted, owned)


@needs_docker
def test_real_server_a_permanent_table_of_the_scopes_name_is_never_touched(capsys, pg):
    db, url, sql = pg
    one = db.add()
    made = sql(PERMANENT + ";\ninsert into legacy_scope values (7, 'someone-elses-row');\ngrant all on legacy_scope to runrobin;\n", "testrobin")
    assert made.returncode == 0, made.stderr
    code, out, ssm = real(capsys, "capture", url)
    for wanted in ("write: 1 ended", "write: 0 ended, 1 already ended"):
        code, out, _ = real(capsys, "write", url, LEGACY_SCOPE=ssm.calls[0]["Value"])
        assert code == 0 and wanted in out, out
    assert sql("select n || '|' || id from public.legacy_scope", "testrobin").stdout.split() == ["7|someone-elses-row"]
    assert db.row(one)[0] == "failed" and one not in sql("select id from public.legacy_scope", "testrobin").stdout


@needs_docker
def test_real_server_check_and_capture_sessions_cannot_change_a_row(pg):
    db, url, sql = pg
    one = db.add()
    engine = task.engine_for(url, read_only=True)
    with pytest.raises(Exception) as refused:
        with engine.begin() as conn:
            conn.execute(text("update runs set status = 'failed' where id = :i"), {"i": one})
    assert "read-only transaction" in str(refused.value) and db.row(one)[0] == "running"


@needs_docker
def test_real_server_names_itself_as_aurora_where_it_has_that_function(capsys, pg):
    db, url, sql = pg
    stub = sql("create function public.aurora_db_instance_identifier() returns text language sql as $$ select 'testrobin-1' $$;", "testrobin")
    assert stub.returncode == 0, stub.stderr
    code, out, ssm = real(capsys, "capture", url)
    assert code == 0 and json.loads(ssm.calls[0]["Value"])["server"] == "aurora:testrobin-1"


@needs_docker
def test_real_server_a_row_locked_by_another_session_is_not_ended_and_the_next_run_ends_it(capsys, pg):
    db, url, sql = pg
    one = db.add()
    code, out, ssm = real(capsys, "capture", url)
    holder = create_engine(url).connect()
    held = holder.begin()
    holder.execute(text("select id from runs where id = :i for update"), {"i": one})
    began = time.monotonic()
    code, out, _ = real(capsys, "write", url, LEGACY_SCOPE=ssm.calls[0]["Value"])
    assert code == 1 and "the write did not confirm" in out and "still read running with no owner: run the step again" in out, out
    assert 4 < time.monotonic() - began < 30                        # the lock bound, not a wait without end
    log = sql.log()                                                 # The server writes the failing statement down
    assert "canceling statement due to lock timeout" in log and "FOR UPDATE" in log and one not in log
    held.rollback()
    holder.close()
    code, out, _ = real(capsys, "write", url, LEGACY_SCOPE=ssm.calls[0]["Value"])
    assert code == 0 and "write: 1 ended" in out and db.row(one)[0] == "failed"
