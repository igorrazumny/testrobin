"""REQ-481 clause 6: backend/run_sweep.py marks a run interrupted only when its owner is gone, and only once.

The app's own Run table in a SQLite database of the test's own; the owners' verdicts come from a stand-in.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import run_owner, run_sweep as sweep
from backend.db.models import Base, Run

ME, THEM, THIRD = "task-me#1", "task-them#1", "task-third#1"
T0 = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)


def at(seconds):
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'runs.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def a_run(db, run_id, owner=THEM, beat=0, status="running", summary=None):
    row = Run(id=run_id, org_id="org-1", status=status, result_summary=summary, created_at=at(0))
    if owner is not None:
        sweep.claim(row, owner, at(beat))
    db.add(row)
    db.commit()
    return row


def read(db, run_id):
    db.expire_all()
    row = db.query(Run).filter(Run.id == run_id).one()
    return row.status, row.owner, row.result_summary, row.heartbeat_at, row.finished_at


class Verdicts:
    def __init__(self, **by_owner):
        self.by_owner, self.asked, self.before = by_owner, [], None

    def verdict(self, owner):
        self.asked.append(owner)
        if self.before:
            self.before(owner)
        return self.by_owner.get(owner, (run_owner.UNKNOWN, "not known to the test"))


def test_a_run_is_its_owners_from_the_insert(db):
    a_run(db, "r1", owner=ME, beat=5)
    status, owner, summary, heartbeat, finished = read(db, "r1")
    assert (status, owner, summary, finished) == ("running", ME, None, None) and heartbeat is not None


def test_the_heartbeat_touches_only_this_owners_running_runs_and_nothing_but_the_time(db):
    a_run(db, "mine", owner=ME, summary={"kept": 1})
    a_run(db, "mine-done", owner=ME, status="completed", summary={"done": 1})
    a_run(db, "theirs", owner=THEM)
    a_run(db, "nobody", owner=None)
    assert sweep.beat(db, ME, at(60)) == 1
    assert read(db, "mine")[:3] == ("running", ME, {"kept": 1}) and read(db, "mine")[3] > read(db, "theirs")[3]
    assert read(db, "mine-done")[3] == read(db, "theirs")[3] and read(db, "nobody")[3] is None
    assert read(db, "mine-done")[2] == {"done": 1}


def test_a_suspect_is_another_owners_running_run_with_a_stale_or_missing_heartbeat(db):
    a_run(db, "stale", owner=THEM, beat=0)
    a_run(db, "fresh", owner=THEM, beat=100)
    a_run(db, "mine", owner=ME, beat=0)
    a_run(db, "done", owner=THEM, beat=0, status="completed")
    a_run(db, "older", owner=None)                                       # from before ownership existed: not swept here
    row = a_run(db, "no-beat", owner=THIRD)
    row.heartbeat_at = None
    db.commit()
    assert sorted(sweep.suspects(db, ME, at(121))) == [("no-beat", THIRD), ("stale", THEM)]
    assert sweep.suspects(db, ME, at(120)) == [("no-beat", THIRD)]       # exactly two minutes is not yet older than two


def test_only_a_run_whose_owner_is_gone_is_marked_and_it_reads_as_an_interrupted_execution_error(db):
    a_run(db, "gone", owner=THEM, summary=None)
    a_run(db, "alive", owner=THIRD)
    a_run(db, "unknown", owner="task-x#1")
    owners = Verdicts(**{THEM: (run_owner.GONE, "ECS says the owner's task has stopped"), THIRD: (run_owner.ALIVE, "RUNNING")})
    seen = sweep.sweep(db, owners, ME, at(300))
    assert sorted(seen) == [("alive", "alive", "RUNNING"), ("gone", "interrupted", "ECS says the owner's task has stopped"),
                            ("unknown", "unknown", "not known to the test")]
    status, owner, summary, _, finished = read(db, "gone")
    assert status == "failed" == sweep.INTERRUPTED and owner == THEM and finished is not None
    assert summary == {"status_message": "TestRobin stopped during the run", "interrupted": True}
    assert read(db, "alive")[0] == "running" and read(db, "unknown")[0] == "running"
    assert sweep.sweep(db, owners, ME, at(400)) == [("alive", "alive", "RUNNING"), ("unknown", "unknown", "not known to the test")]


def test_a_run_its_owner_finished_in_the_meantime_is_not_touched(db):
    a_run(db, "r1", owner=THEM)
    owners = Verdicts(**{THEM: (run_owner.GONE, "stopped")})

    def the_owner_finishes_first(owner):                                  # between the listing and the mark
        assert sweep.finish(db, "r1", THEM, "completed", {"passed": 3}, at(250)) is True
    owners.before = the_owner_finishes_first
    assert sweep.sweep(db, owners, ME, at(300)) == [("r1", "taken by another", "stopped")]
    assert read(db, "r1")[:3] == ("completed", THEM, {"passed": 3})


def test_of_two_sweepers_one_marks_the_run(db):
    a_run(db, "r1", owner=THEM)
    assert sweep.interrupt(db, "r1", THEM, at(300)) is True
    first = read(db, "r1")
    assert sweep.interrupt(db, "r1", THEM, at(400)) is False             # the second finds nothing to mark
    assert read(db, "r1") == first


def test_the_mark_is_for_the_owner_the_verdict_was_about(db):
    a_run(db, "r1", owner=THIRD)                                          # another owner than the one judged gone
    assert sweep.interrupt(db, "r1", THEM, at(300)) is False and read(db, "r1")[0] == "running"


def test_an_owner_whose_run_was_taken_is_told_and_writes_nothing(db):     # fencing
    a_run(db, "r1", owner=ME)
    assert sweep.interrupt(db, "r1", ME, at(300)) is True                 # another process judged this owner gone
    taken = read(db, "r1")
    assert sweep.finish(db, "r1", ME, "completed", {"passed": 3}, at(310)) is False
    assert read(db, "r1") == taken
    a_run(db, "r2", owner=ME)
    assert sweep.finish(db, "r2", ME, "completed", {"passed": 3}, at(310)) is True
    assert read(db, "r2")[:3] == ("completed", ME, {"passed": 3}) and read(db, "r2")[4] is not None
    assert sweep.finish(db, "r2", ME, "failed", {}, at(320)) is False     # and an end is written once


def test_a_database_that_cannot_be_asked_marks_nothing(db):
    a_run(db, "r1", owner=THEM)

    class Down:
        def query(self, *a):
            raise RuntimeError("connection lost")
    with pytest.raises(RuntimeError):
        sweep.sweep(Down(), Verdicts(**{THEM: (run_owner.GONE, "stopped")}), ME, at(300))
    assert read(db, "r1")[0] == "running"


def test_a_verdict_is_asked_only_for_suspects(db):
    a_run(db, "fresh", owner=THEM, beat=290)
    a_run(db, "mine", owner=ME)
    owners = Verdicts()
    assert sweep.sweep(db, owners, ME, at(300)) == [] and owners.asked == []
