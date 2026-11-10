"""REQ-606: one headless start/preparation at a time across all entry points.

A folder run holds the admission slot while preparing/sequencing its children.
An agent start holds it while compiling and handing off to the driver. Once a
single run starts, HeadlessDriver.RESERVED covers startup through teardown.
The slot is process-local, like the single-worker browser/run registries.
"""
import asyncio
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar

_holder = None
_current = ContextVar("testrobin_execution_slot", default=None)


class Busy(Exception):
    pass


def blocked():
    return _holder is not None and _holder is not _current.get()


def busy():
    from backend.headless_driver import RESERVED
    return blocked() or bool(RESERVED)


def acquire():
    global _holder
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
