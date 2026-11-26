"""REQ-481 clause 6, build plan revision 6 (the plan): the program of the cutover
step's disposable tasks (make end-legacy-runs). The operator's script puts this text into each task definition; the
tasks run the cutover's own image, which has the database driver and the AWS SDK. The tests run it as it is.

A run that was in progress under the last release without ownership leaves a row that reads "running" and names no
owner. Nobody can judge its owner, so the app's sweep leaves it for good. After the operator's script has proved the
barrier (the new release serves, every old task has ended), this program ends those rows once.

  LEGACY_MODE       check | capture | write
  DATABASE_URL      the app's own connection string, injected as the app gets it (never printed)
  LEGACY_IMAGE      the cutover's image digest (capture, write)
  LEGACY_PROVED_AT  when the barrier was proved, as the operator's script wrote it (capture)
  LEGACY_PARAM      the scope's parameter (capture); LEGACY_REGION its region
  LEGACY_SCOPE      the stored scope, injected by the execution role (write)
  LEGACY_DEADLINE   when the program ends itself, in seconds (300)

check    reads only: names the server and counts the rows that read running with no owner. Nothing is stored.
capture  the same read, in a read-only session, then the scope stored once: the image, the time, the server's own
         name, the database's name and the rows' ids, as an advanced SecureString that is created and never
         replaced. The task's role may create that one parameter and nothing else; it cannot read it. A scope too
         long for the parameter is refused with nothing stored; it is never shortened.
write    given the stored scope: refuses a scope of another image or another database than the one it is on; then
         every listed row that still reads running with no owner becomes what the sweep makes of an interrupted run
         (backend/run_sweep.py: failed, its finish time, the sweep's message and mark in its summary), with what its
         summary held before kept beside them. A row that ended meanwhile, gained an owner or is gone is left alone.
         One transaction; then the listed rows are read back on a new connection, and only that read decides: after
         a lost answer, or run again, nothing is ended twice.

Its rules:
1. No id leaves this program except into the scope. Every line it prints is this file's own words with counts: a
   failure is one of a fixed list of causes with the error's type name (and AWS's error code), never an error's
   message, a statement, a row or a connection string. No statement's text holds an id either, because the server
   writes a failing statement into its own log: the write and the read-back put the scope's ids into a temporary
   table of their connection (by COPY on PostgreSQL) and name each row by its number.
2. Whatever cannot be read decides nothing: the program ends with a failure and the rows are as they were.
3. It is bounded: every session carries a statement and a lock bound, every connection a timeout and keepalives,
   every AWS call a timeout, and the program a deadline that holds whatever the main thread is waiting in: a second
   thread says so and ends the process, so a database call that never returns cannot keep the task. What was
   not read back by then is unknown.
4. Which database a connection is on is asked on that connection, in the transaction that reads or writes, every
   time: the rows are captured, ended and read back only on a connection that has just named the right database. An
   answer from an earlier connection is no guarantee for the next one.
Every line begins with "LEGACY "; the last one is "LEGACY done rc=<n>".
"""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

MESSAGE = "TestRobin stopped during the run"   # backend/run_sweep.py MESSAGE; a test holds the two equal
INTERRUPTED = "failed"                         # backend/run_sweep.py INTERRUPTED
RUNNING = "running"
KEPT = "before_interruption"                   # where a summary's replaced content is kept
LIMIT = 8192                                   # bytes: the value of an advanced parameter
VERSION = 1
ROW_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MOMENT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
PARAM = re.compile(r"/[A-Za-z0-9_./-]{1,200}")
BOUNDS = "-c statement_timeout=120000 -c lock_timeout=5000"   # on every session, before its first statement
READ_ONLY = " -c default_transaction_read_only=on"


class Stop(Exception):
    """An end with a cause in this file's own words (rule 1)."""


class Elsewhere(Exception):
    """This connection is on another database than the one expected (rule 4): nothing is read or written on it."""


def say(text):
    print("LEGACY " + text, flush=True)


def kind(exc):
    """What may be said of an error: its type's name, and AWS's code when it carries one. Never its message."""
    code = None
    response = getattr(exc, "response", None)
    if isinstance(response, dict) and isinstance(response.get("Error"), dict):
        code = response["Error"].get("Code")
    name = type(exc).__name__
    return f"{name}: {code}" if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9.]{1,80}", code) else name


def runs_table():
    from sqlalchemy import JSON, Column, DateTime, MetaData, String, Table
    return Table("runs", MetaData(), Column("id", String(36), primary_key=True), Column("status", String(50)),
                 Column("owner", String(512)), Column("result_summary", JSON), Column("finished_at", DateTime))


def engine_for(url, read_only):
    """One connection at a time, never kept; every session bounded (rule 3), and read-only when asked."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    if not isinstance(url, str) or not url.startswith("postgresql"):
        raise Stop("the database's address is not a PostgreSQL one")
    try:
        return create_engine(url, poolclass=NullPool, connect_args={
            "connect_timeout": 20, "application_name": "testrobin-end-legacy-runs",
            "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
            "options": BOUNDS + (READ_ONLY if read_only else "")})
    except Exception as exc:  # noqa: BLE001 - rule 1: the address is in the error, so only its type is said
        raise Stop(f"the database's address could not be used ({kind(exc)})") from None


def identity(conn):
    """(the server's own name for itself, the database's name): never an address. Aurora's instance identifier
    where the server has that function, otherwise PostgreSQL's system identifier; neither is a refusal."""
    from sqlalchemy import text
    database = conn.execute(text("select current_database()")).scalar()
    if conn.execute(text("select count(*) from pg_proc where proname = 'aurora_db_instance_identifier'")).scalar():
        form, name = "aurora", conn.execute(text("select aurora_db_instance_identifier()")).scalar()
    else:
        form, name = "postgresql", conn.execute(text("select system_identifier from pg_control_system()")).scalar()
    if not database or name is None or not str(name):
        raise Stop("this server does not name itself or its database")
    return f"{form}:{name}", str(database)


def on_connection(conn, ident, wanted=None):
    """Rule 4: the identity of the database THIS connection is on; Elsewhere when it is not the one wanted."""
    got = ident(conn)
    if not isinstance(got, tuple) or len(got) != 2 or not all(isinstance(part, str) and part for part in got):
        raise Stop("this server does not name itself or its database")
    if wanted is not None and got != tuple(wanted):
        raise Elsewhere()
    return got


def look(engine, runs, ident):
    """(the database's identity, the ids of the rows that read running with no owner, sorted), both read on one
    connection in one transaction (rule 4)."""
    from sqlalchemy import select
    try:
        with engine.connect() as conn:
            with conn.begin():
                got = on_connection(conn, ident)
                ids = sorted(row[0] for row in conn.execute(
                    select(runs.c.id).where(runs.c.status == RUNNING, runs.c.owner.is_(None))))
    except Stop:
        raise
    except Exception as exc:  # noqa: BLE001
        raise Stop(f"the server could not be asked which one it is, or its rows could not be read ({kind(exc)})") from None
    return got, ids


def scope_on(conn, ids):
    """The scope's ids where a statement can name them by number (rule 1): a temporary table of this connection,
    gone with its transaction, filled by COPY on PostgreSQL, whose data is in no statement. It is made and named in
    the connection's own temporary schema, always: a table of that name that the database happens to hold is never
    looked at, emptied or filled."""
    from sqlalchemy import Column, Integer, MetaData, String, Table
    own = "pg_temp" if conn.dialect.name == "postgresql" else "temp"
    scope = Table("legacy_scope", MetaData(), Column("n", Integer, primary_key=True), Column("id", String(64), nullable=False),
                  schema=own, prefixes=["TEMPORARY"], postgresql_on_commit="DROP")
    conn.exec_driver_sql(f"drop table if exists {own}.legacy_scope")   # one left by this connection's earlier transaction
    scope.create(conn, checkfirst=False)
    if not ids:
        return scope
    if conn.dialect.name == "postgresql":
        import io
        cursor = conn.connection.cursor()
        try:
            cursor.copy_expert("copy pg_temp.legacy_scope (n, id) from stdin",
                               io.StringIO("".join(f"{n}\t{one}\n" for n, one in enumerate(ids))))
        finally:
            cursor.close()
    else:
        conn.execute(scope.insert(), [{"n": n, "id": one} for n, one in enumerate(ids)])
    return scope


def scope_text(image, proved_at, server, database, ids):
    """The scope as it is stored. Refused, never shortened, when it does not fit; refused when an id is not of the
    form this step stores (it would not come back as written)."""
    if not all(isinstance(one, str) and ROW_ID.fullmatch(one) for one in ids):
        raise Stop("a row's id is not of the form this step stores; nothing was stored and nothing changed")
    text = json.dumps({"v": VERSION, "image": image, "proved_at": proved_at, "server": server, "database": database,
                       "runs": list(ids)}, sort_keys=True, separators=(",", ":"))
    size = len(text.encode("utf-8"))
    if size > LIMIT:
        raise Stop(f"the scope of {len(ids)} rows takes {size} bytes, more than the parameter's {LIMIT}; "
                   "nothing was stored and nothing changed")
    return text


def read_scope(text, image):
    """The stored scope's content, checked for its form and its image. Its ids are returned, never said."""
    try:
        scope = json.loads(text)
    except (TypeError, ValueError):
        raise Stop("the stored scope cannot be read as this step's scope; no row was changed") from None
    ids = scope.get("runs") if isinstance(scope, dict) else None
    if (not isinstance(scope, dict) or scope.get("v") != VERSION or not isinstance(ids, list)
            or not all(isinstance(scope.get(key), str) and scope[key] for key in ("image", "server", "database"))
            or not all(isinstance(one, str) and ROW_ID.fullmatch(one) for one in ids) or len(set(ids)) != len(ids)):
        raise Stop("the stored scope cannot be read as this step's scope; no row was changed")
    if scope["image"] != image:
        raise Stop("the stored scope names another image than this cutover's; no row was changed")
    return scope


def store(ssm, name, text):
    """One create, never a replacement: "created", "already there", or "not confirmed (...)". The role may not
    read the parameter, so what is stored is read by the operator's script afterwards, whatever this says."""
    try:
        ssm.put_parameter(Name=name, Value=text, Type="SecureString", Tier="Advanced", Overwrite=False,
                          Description="REQ-481: the rows the cutover step ends (make end-legacy-runs); never replaced")
    except Exception as exc:  # noqa: BLE001 - a lost answer and a refusal both leave the decision to the read
        if kind(exc).endswith(": ParameterAlreadyExists"):
            return "already there"
        return f"not confirmed ({kind(exc)})"
    return "created"


def kept(old):
    """A row's new summary: the sweep's message and mark, and beside them what the summary held before. A key they
    replace with another value, or a summary that is not an object, is kept under KEPT."""
    mark = {"status_message": MESSAGE, "interrupted": True}
    if old is None:
        return mark
    if not isinstance(old, dict):
        return {**mark, KEPT: old}
    replaced = {key: old[key] for key in mark if key in old and old[key] != mark[key]}
    if KEPT in old:
        replaced[KEPT] = old[KEPT]
    new = {**old, **mark}
    if replaced:
        new[KEPT] = replaced
    return new


def end_rows(engine, runs, ids, now, ident, wanted):
    """One transaction on a connection that has just named the right database (rule 4): each listed row is locked
    and looked at, and ended only while it reads running with no owner. Returns the counts of what was done; the
    commit is this function's end, and an error from it says nothing about whether the rows were ended."""
    from sqlalchemy import select, update
    seen = {"ended": 0, "already ended": 0, "under an owner": 0, "no longer there": 0, "changed meanwhile": 0}
    with engine.connect() as conn:
        with conn.begin():
            on_connection(conn, ident, wanted)
            scope = scope_on(conn, ids)
            for n in range(len(ids)):
                one = select(scope.c.id).where(scope.c.n == n).scalar_subquery()
                row = conn.execute(select(runs.c.status, runs.c.owner, runs.c.result_summary)
                                   .where(runs.c.id == one).with_for_update(of=runs)).first()
                if row is None:
                    seen["no longer there"] += 1
                elif row[0] != RUNNING:
                    seen["already ended"] += 1
                elif row[1] is not None:
                    seen["under an owner"] += 1
                else:
                    done = conn.execute(
                        update(runs).where(runs.c.id == one, runs.c.status == RUNNING, runs.c.owner.is_(None))
                        .values(status=INTERRUPTED, finished_at=now, result_summary=kept(row[2])))
                    seen["ended" if done.rowcount == 1 else "changed meanwhile"] += 1
    return seen


def read_back(engine, runs, ids, ident, wanted):
    """What the listed rows read now, on a connection of its own that has just named the right database."""
    from sqlalchemy import select
    seen = {"interrupted": 0, "ended otherwise": 0, "running under an owner": 0, "running with no owner": 0,
            "no longer there": 0}
    with engine.connect() as conn:
        with conn.begin():
            on_connection(conn, ident, wanted)
            scope = scope_on(conn, ids)
            for n in range(len(ids)):
                one = select(scope.c.id).where(scope.c.n == n).scalar_subquery()
                row = conn.execute(select(runs.c.status, runs.c.owner, runs.c.result_summary)
                                   .where(runs.c.id == one)).first()
                if row is None:
                    seen["no longer there"] += 1
                elif row[0] == RUNNING:
                    seen["running with no owner" if row[1] is None else "running under an owner"] += 1
                elif (row[0] == INTERRUPTED and isinstance(row[2], dict) and row[2].get("interrupted") is True
                      and row[2].get("status_message") == MESSAGE):
                    seen["interrupted"] += 1
                else:
                    seen["ended otherwise"] += 1
    return seen


def listed(counts):
    return ", ".join(f"{count} {what}" for what, count in counts.items())


def need(env, key, form, what):
    value = env.get(key)
    if not isinstance(value, str) or not form.fullmatch(value):
        raise Stop(f"{what} was not given in its form")
    return value


def ssm_client(region):
    import boto3
    from botocore.config import Config
    return boto3.client("ssm", region_name=region, config=Config(
        connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 3, "mode": "standard"}))


def run(env, engine=None, ssm=None, ident=identity, now=None, pause=time.sleep):
    mode = env.get("LEGACY_MODE")
    if mode not in ("check", "capture", "write"):
        raise Stop("the mode is none of check, capture, write")
    url = env.get("DATABASE_URL")
    runs = runs_table()
    if mode == "write":
        image = need(env, "LEGACY_IMAGE", DIGEST, "the cutover's image digest")
        scope = read_scope(env.get("LEGACY_SCOPE"), image)
        engine = engine or engine_for(url, read_only=False)
        wanted, ids = (scope["server"], scope["database"]), scope["runs"]
        try:
            with engine.connect() as conn:
                on_connection(conn, ident, wanted)
        except Elsewhere:
            raise Stop("the stored scope names another database than the one this task is on; no row was changed") from None
        except Stop:
            raise
        except Exception as exc:  # noqa: BLE001
            raise Stop(f"the server could not be asked which one it is ({kind(exc)}); no row was changed") from None
        say(f"write: on the database the scope names; {len(ids)} row(s) listed")
        try:
            done = end_rows(engine, runs, ids, now or datetime.now(timezone.utc), ident, wanted)
            say(f"write: {listed(done)}; committed")
        except Elsewhere:
            say("write: the connection for the write was on another database than the scope names; nothing was written on it; the read-back decides")
        except Exception as exc:  # noqa: BLE001 - a failed write and a lost answer look the same from here
            say(f"write: the write did not confirm ({kind(exc)}); the read-back decides")
        after = None
        for attempt in range(3):
            try:
                after = read_back(engine, runs, ids, ident, wanted)
                break
            except Elsewhere:
                say(f"read back: try {attempt + 1} was on another database than the scope names; its answer is not taken")
            except Exception as exc:  # noqa: BLE001
                say(f"read back: try {attempt + 1} failed ({kind(exc)})")
            pause(5)
        if after is None:
            raise Stop("the listed rows could not be read back; what they read is unknown: run the step again")
        say(f"read back: {listed(after)}")
        if after["running with no owner"]:
            raise Stop(f"{after['running with no owner']} listed row(s) still read running with no owner: run the step again")
        say("ended: no listed row reads running with no owner")
        return 0
    engine = engine or engine_for(url, read_only=True)
    if mode == "capture":
        image = need(env, "LEGACY_IMAGE", DIGEST, "the cutover's image digest")
        proved_at = need(env, "LEGACY_PROVED_AT", MOMENT, "the time the barrier was proved")
        name = need(env, "LEGACY_PARAM", PARAM, "the scope's parameter")
    (server, database), ids = look(engine, runs, ident)
    if mode == "check":
        say(f"check: the server names itself ({server.split(':', 1)[0]}) and its database; {len(ids)} row(s) read "
            "running with no owner; nothing was stored and nothing changed")
        return 0
    text = scope_text(image, proved_at, server, database, ids)
    outcome = store(ssm or ssm_client(env.get("LEGACY_REGION")), name, text)
    say(f"capture: {len(ids)} row(s) read running with no owner; the scope's parameter: {outcome}")
    return 0 if outcome in ("created", "already there") else 1


def main(env=None, leave=os._exit, **given):
    if env is None:                      # the task itself: nothing started from here inherits the two values
        env = dict(os.environ)
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("LEGACY_SCOPE", None)

    def late():   # rule 3: on a thread of its own, so it holds while the main thread waits in a call that never returns
        say("STOPPED: the task's own deadline was reached; what was not read back is unknown: run the step again")
        say("done rc=1")
        leave(1)
    try:
        deadline = max(1, int(env.get("LEGACY_DEADLINE") or 300))
    except ValueError:
        deadline = 300
    watch = threading.Timer(deadline, late)
    watch.daemon = True
    watch.start()
    try:
        code = run(env, **given)
    except Stop as stop:
        say(f"STOPPED: {stop}")
        code = 1
    except Exception as exc:  # noqa: BLE001 - rule 1: no traceback, no message
        say(f"STOPPED: an error this program does not name ({kind(exc)})")
        code = 1
    finally:
        watch.cancel()
    say(f"done rc={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
