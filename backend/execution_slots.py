"""REQ-606: one headless start/preparation at a time across all entry points.

A folder run holds the admission slot while preparing/sequencing its children.
An agent start holds it while compiling and handing off to the driver. Once a
single run starts, HeadlessDriver.RESERVED covers startup through teardown.
The slot is process-local, like the single-worker browser/run registries.
"""
import asyncio
import logging
import os
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar

_holder = None
_current = ContextVar("testrobin_execution_slot", default=None)


class Busy(Exception):
    pass


class Closed(Busy):
    """REQ-594 clause 11: the lifecycle controller closed admission; the app is about to sleep."""


# REQ-594 step 6 part 4 (a): the gate for NEW work. Closed, acquire() refuses, and spawn() refuses unless its caller
# holds the active admission lease (a folder run already admitted goes on sequencing its children: that is work in
# progress). Closing releases no hold and cancels nothing. Process-local and synchronous like everything here, so the
# controller's "close, then count the work" is one step no start can slip into (backend.control).
SLEEPING = "TestRobin is about to sleep; try again in a few minutes."
START_ENV = "ADMISSION_AT_START"


def _at_start(env=None):
    """(closed, error) from ADMISSION_AT_START, read once at import, before any listener serves: unset is open
    (today's behaviour); "open" or "closed"; anything else, an empty value included, is a configuration error and
    closes the gate, loudly (an operator sees it in the log and in the controller's status)."""
    value = (os.environ if env is None else env).get(START_ENV)
    if value is None or value == "open":
        return False, None
    if value == "closed":
        return True, None
    return True, f"{START_ENV} is neither open nor closed; admission is closed"


_closed, _gate_error = _at_start()
_gate_seq = None
if _gate_error:
    logging.getLogger("testrobin").error("Admission CLOSED: %s (REQ-594)", _gate_error)


def closed():
    return _closed


def gate():
    """The gate as the controller reads it: its state, the sequence last applied (None before any) and a start
    configuration error, if there was one."""
    return {"admission": "closed" if _closed else "open", "seq": _gate_seq, "error": _gate_error}


def set_gate(shut, seq):
    """Apply the controller's command. No hold is released and no task is cancelled."""
    global _closed, _gate_seq
    _closed, _gate_seq = bool(shut), seq


def refusing():
    """Whether a start asked NOW is new work the closed gate refuses. Work under the ACTIVE lease is not new: a folder
    run's next child and an agent's prepared run reach the same start route as a person's click, and go on.
    A lease kept in a task's context after its release is no such exception. The one
    rule for the routes' early check and for spawn(); closed() stays the gate's raw state."""
    return _closed and not (_holder is not None and _current.get() is _holder)


def blocked():
    return _holder is not None and _holder is not _current.get()


def busy():
    from backend.headless_driver import RESERVED
    return blocked() or bool(RESERVED)


def acquire():
    global _holder
    if _closed:
        raise Closed(SLEEPING)
    if _holder is not None or busy():
        raise Busy("TestRobin's browser is in use; try again when the current run finishes.")
    lease = object()
    _holder = lease
    _activity()  # REQ-594 clause 5: work starting is activity
    return lease


def release(lease):
    global _holder
    if _holder is lease:
        _holder = None
        _activity()  # REQ-594 clause 5: the idle time starts no earlier than this


def _activity():
    from backend import activity, task_protection
    activity.touch()
    task_protection.changed()  # REQ-594 step 3c: where work starts and ends, the protection follows


@contextmanager
def activate(lease):
    if _holder is not lease:
        raise RuntimeError("Execution admission is no longer held")
    token = _current.set(lease)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def reservation():
    lease = acquire()
    try:
        with activate(lease):
            yield
    finally:
        release(lease)


_sessions = Counter()
_tasks = set()


def held():
    """REQ-594 step 3a: True while a start, a preparation or a folder run holds the admission slot."""
    return _holder is not None


def task_count():
    """REQ-594 step 3a: the run tasks spawned and not yet finished (single, batch and parallel runs)."""
    return len(_tasks)


def session_busy(session_id):
    return _sessions[session_id] > 0


def spawn(coroutine, session_ids=()):
    """Register sessions before scheduling; the done callback also covers early cancellation."""
    if refusing():
        coroutine.close()              # never submitted: no counter changed, nothing to clean up
        raise Closed(SLEEPING)
    ids = set(session_ids)
    _sessions.update(ids)
    def finished(task):
        _tasks.discard(task)
        for sid in ids:
            _sessions[sid] -= 1
            if _sessions[sid] == 0:
                del _sessions[sid]
        # REQ-594 clause 5: a run task ending is activity, observed or not. After the bookkeeping, so the
        # protection's notification sees the new count (step 3c).
        _activity()
    try:
        task = asyncio.create_task(coroutine)
    except BaseException:
        finished(None)
        coroutine.close()
        raise
    _tasks.add(task)
    task.add_done_callback(finished)
    _activity()  # REQ-594 clause 5: a run task starting is activity
    return task
