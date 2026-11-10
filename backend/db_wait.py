"""REQ-594 clauses 4 and 7 (phase 2, step 2): the app waits at startup for a database that is resuming.

backend.main creates and seeds the database while it is being imported, so a database that is still
resuming (an Aurora Serverless v2 instance coming back from zero capacity takes about 15 seconds, longer
after a day asleep) would stop the app at its first query. backend.serve calls wait_for_database() before
it imports the app: it opens a connection and runs SELECT 1 until that works, each attempt bounded by its
own connect timeout, at growing intervals up to 5 seconds. It gives up after TESTROBIN_DB_WAIT_SECONDS
(120 by default, inside clause 4's 3-minute wake limit), and giving up ends the process with a clear
message, so a wake that cannot reach its database fails visibly instead of serving errors. Without a
database (RUNROBIN_USE_DB not true) or with SQLite there is nothing to wait for. Log lines name the
attempt, the time waited and the error's type and first line; the database's password never appears.
"""
import logging
import os
import time

logger = logging.getLogger("testrobin")

DEFAULT_DEADLINE = 120.0   # seconds
ATTEMPT_TIMEOUT = 10       # seconds for one connection attempt (psycopg2's connect_timeout)
MAX_PAUSE = 5.0            # seconds between attempts, at most


def _connect_once(url, timeout):
    """One connection and SELECT 1 on a pool of its own, which is closed again."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": timeout})
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    finally:
        engine.dispose()


def _password(url):
    """The URL's password, to be kept out of every message; empty when the URL has none or does not parse."""
    try:
        from sqlalchemy.engine import make_url
        return make_url(url).password or str()
    except Exception:
        return str()


def _first_line(exc, hide):
    """The error's own first line (a SQLAlchemy error's underlying driver error when there is one), with
    `hide` blanked out should a driver ever echo it."""
    lines = str(getattr(exc, "orig", None) or exc).strip().splitlines()
    line = lines[0][:200] if lines else str()
    return line.replace(hide, "***") if hide else line


def wait_for_database(url=None, deadline=None, connect=None, sleep=time.sleep, clock=time.monotonic):
    """Return True once the database answers, False when there is none to wait for; SystemExit at the deadline."""
    if url is None:
        from backend.db import _get_db_url, use_db
        if not use_db():
            return False
        url = _get_db_url()
    if not url.startswith("postgresql"):
        return False
    if deadline is None:
        deadline = float(os.environ.get("TESTROBIN_DB_WAIT_SECONDS") or DEFAULT_DEADLINE)
    connect = connect or (lambda: _connect_once(url, ATTEMPT_TIMEOUT))
    hide = _password(url)
    start, attempt, pause = clock(), 0, 1.0
    while True:
        attempt += 1
        try:
            connect()
        except Exception as exc:  # any failure is a database not ready yet, until the deadline
            waited = clock() - start
            if waited + pause > deadline:
                raise SystemExit(f"The database did not answer within {deadline:.0f} s ({attempt} attempts; last: "
                                 f"{type(exc).__name__}: {_first_line(exc, hide)}). TestRobin does not start (REQ-594).")
            logger.warning("Database not ready (attempt %d, %.0f s): %s: %s", attempt, waited,
                           type(exc).__name__, _first_line(exc, hide))
            sleep(pause)
            pause = min(pause * 2, MAX_PAUSE)
            continue
        if attempt > 1:
            logger.info("Database answered after %d attempts (%.0f s)", attempt, clock() - start)
        return True
