"""REQ-594 clauses 4 and 7 (phase 2, step 2): the app waits at startup for a database that is resuming.

backend.main creates and seeds the database while it is being imported, so a database that is still
resuming (an Aurora Serverless v2 instance coming back from zero capacity takes about 15 seconds, longer
after a day asleep) would stop the app at its first query. backend.serve calls wait_for_database() before
it imports the app. It checks whether the database answers SELECT 1, at growing intervals up to 5 seconds,
and gives up after TESTROBIN_DB_WAIT_SECONDS (120 by default, inside clause 4's 3-minute wake limit; a
number of seconds above 0 and at most 900, anything else stops the process at once). Giving up ends the
process with a clear message, so a wake that cannot reach its database fails visibly instead of serving
errors. Without a database (RUNROBIN_USE_DB not true) or with SQLite there is nothing to wait for.

The whole wait is bounded by its deadline: each check runs in a short-lived
child process that is killed at its time limit, never later than the deadline, so no phase can hang it,
not name resolution, connecting, logging in, the query or closing. A check that succeeds only after the
deadline counts as too late. The messages name the attempt, the time waited and the error's type or "no
answer", never the driver's text, which can carry the connection string: the database's address and
password appear in no log line and no message.
"""
import logging
import math
import os
import re
import subprocess
import sys
import time

logger = logging.getLogger("testrobin")

DEFAULT_DEADLINE = 120.0   # seconds
MAX_DEADLINE = 900.0       # seconds; TESTROBIN_DB_WAIT_SECONDS above this is a mistake
ATTEMPT_TIMEOUT = 10.0     # seconds for one check, at most
MAX_PAUSE = 5.0            # seconds between checks, at most
URL_ENV = "TESTROBIN_DB_PROBE_URL"
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")

# The check, run as `python -I -c PROBE <connect timeout>`: the URL comes from the environment, never the
# command line, and on failure only the exception's type name is printed.
PROBE = """
import os, sys
try:
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool
    engine = create_engine(os.environ["TESTROBIN_DB_PROBE_URL"], poolclass=NullPool,
                           connect_args={"connect_timeout": int(sys.argv[1])})
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    engine.dispose()
except Exception as exc:
    print(type(exc).__name__)
    sys.exit(3)
"""


def probe(url, timeout):
    """One check with an overall time limit: None when the database answered, else what went wrong, as a
    type name or "no answer within N s"."""
    env = dict(os.environ, **{URL_ENV: url})
    connect_timeout = str(max(2, math.ceil(timeout)))
    try:
        done = subprocess.run([sys.executable, "-I", "-c", PROBE, connect_timeout], env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:  # subprocess.run has killed the check
        return f"no answer within {timeout:.0f} s"
    if done.returncode == 0:
        return None
    name = done.stdout.decode("ascii", "replace").strip()
    return name if _TYPE_NAME.fullmatch(name) else "the check failed"


def deadline_seconds(value=None):
    """The wait's limit in seconds: the argument, else TESTROBIN_DB_WAIT_SECONDS, else 120. Anything but a
    number above 0 and at most 900 stops the process, so a wrong setting never means waiting forever."""
    raw = os.environ.get("TESTROBIN_DB_WAIT_SECONDS") or DEFAULT_DEADLINE if value is None else value
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = math.nan
    if not (0 < seconds <= MAX_DEADLINE):  # also refuses nan and infinity
        raise SystemExit(f"TESTROBIN_DB_WAIT_SECONDS must be a number of seconds above 0 and at most "
                         f"{MAX_DEADLINE:.0f} (REQ-594).")
    return seconds


def wait_for_database(url=None, deadline=None, attempt=None, sleep=time.sleep, clock=time.monotonic):
    """Return True once the database answers, False when there is none to wait for; SystemExit by the deadline.

    `attempt(timeout)` is one check, returning None on success or what went wrong; it defaults to probe()."""
    if url is None:
        from backend.db import _get_db_url, use_db
        if not use_db():
            return False
        url = _get_db_url()
    if not url.startswith("postgresql"):
        return False
    deadline = deadline_seconds(deadline)
    attempt = attempt or (lambda timeout: probe(url, timeout))
    start, count, pause, last = clock(), 0, 1.0, "not tried"
    while True:
        remaining = deadline - (clock() - start)
        if remaining <= 0:
            raise SystemExit(f"The database did not answer within {deadline:.0f} s ({count} attempts; last: "
                             f"{last}). TestRobin does not start (REQ-594).")
        count += 1
        outcome = attempt(min(ATTEMPT_TIMEOUT, remaining))
        waited = clock() - start
        if outcome is None and waited <= deadline:
            if count > 1:
                logger.info("Database answered after %d attempts (%.0f s)", count, waited)
            return True
        last = "answered only after the limit" if outcome is None else outcome
        if outcome is None or waited + pause > deadline:
            raise SystemExit(f"The database did not answer within {deadline:.0f} s ({count} attempts; last: "
                             f"{last}). TestRobin does not start (REQ-594).")
        logger.warning("Database not ready (attempt %d, %.0f s): %s", count, waited, outcome)
        sleep(pause)
        pause = min(pause * 2, MAX_PAUSE)
