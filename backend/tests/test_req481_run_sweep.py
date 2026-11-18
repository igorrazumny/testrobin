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


# --- the keeper: one thread's worth of rounds -------------------------------------------------------------------------
class Sessions:
    """Hands out the test's session and counts; `fail` makes the database unreachable."""

    def __init__(self, db):
        self.db, self.opened, self.fail = db, 0, None

    def __call__(self):
        self.opened += 1
        if self.fail:
            raise self.fail
        return _Open(self.db)


class _Open:
    def __init__(self, db):
        self._db, self.closed = db, False

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        self.closed = True


class Tick:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def logged():
    import logging
    lines = []

    class Keep(logging.Handler):
        def emit(self, entry):
            lines.append(entry.getMessage())
    log, handler = logging.getLogger("testrobin"), Keep()
    log.addHandler(handler)
    yield lines
    log.removeHandler(handler)


def keeper(db, owners=None, taken=None, clock=None):
    return sweep.Keeper(ME, owners or Verdicts(), Sessions(db), taken, clock or Tick())


def test_a_round_beats_and_the_sweep_runs_at_once_then_once_a_minute(db):
    a_run(db, "mine", owner=ME, beat=-1000)
    a_run(db, "theirs", owner=THEM, beat=-1000)
    owners, clock = Verdicts(**{THEM: (run_owner.UNKNOWN, "not yet")}), Tick()
    k = keeper(db, owners, clock=clock)
    before = read(db, "mine")[3]
    k.once()
    assert read(db, "mine")[3] > before and owners.asked == [THEM]         # beaten, and swept at the first round
    clock.now = 30
    k.once()
    assert owners.asked == [THEM]                                          # not yet a minute: no second sweep
    clock.now = 60
    k.once()
    assert owners.asked == [THEM, THEM]
    assert k.sessions.opened == 3 and sweep.BEAT_S == 30 and sweep.SWEEP_S == 60


def test_a_watched_run_that_was_taken_is_reported_once_and_unwatched(db, logged):
    a_run(db, "kept", owner=ME)
    a_run(db, "taken", owner=ME)
    told = []
    k = keeper(db, taken=told.append)
    k.watch("kept")
    k.watch("taken")
    k.once()
    assert told == []
    assert sweep.interrupt(db, "taken", ME) is True                        # another process judged this owner gone
    k.once()
    k.once()
    assert told == ["taken"] and k.watched == {"kept"}
    assert any("run taken no longer reads running under this process's name" in line for line in logged)
    k.unwatch("kept")
    assert sweep.finish(db, "kept", ME, "completed", {}) is True
    k.once()
    assert told == ["taken"]                                               # a run it no longer watches is not reported


def test_a_round_that_fails_is_logged_by_its_type_and_the_next_one_runs(db, logged):
    a_run(db, "mine", owner=ME, beat=-1000)
    k = keeper(db)
    k.sessions.fail = RuntimeError("password=sentinel-text")
    k.once()
    assert any("could not reach the database (RuntimeError)" in line for line in logged)

    class Broken(Verdicts):
        def verdict(self, owner):
            raise ValueError("sentinel-text")
    a_run(db, "theirs", owner=THEM, beat=-1000)
    k = sweep.Keeper(ME, Broken(), Sessions(db), None, Tick())
    before = read(db, "mine")[3]
    k.once()                                                               # the sweep fails; the heartbeat was written
    assert read(db, "mine")[3] > before and any("the keeper's sweep failed (ValueError)" in line for line in logged)
    assert "sentinel-text" not in "\n".join(logged)
    assert read(db, "theirs")[0] == "running"


def test_the_keeper_starts_one_thread(db):
    k = keeper(db)
    slept = []
    first = k.start(sleep=slept.append, rounds=2)
    first.join(5)
    assert slept == [sweep.BEAT_S, sweep.BEAT_S] and k.sessions.opened == 2
    assert k.start() is first and first.daemon and first.name == "run-keeper"


@pytest.mark.parametrize("where, owner_starts, asks_ecs", [
    ("outside ECS", "local#", False),
    ("in ECS", "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "a" * 32 + "#", True),
    ("in ECS, its own name unreadable", "unreadable-", False),
])
def test_the_processs_keeper_is_made_from_its_surroundings(monkeypatch, db, where, owner_starts, asks_ecs, logged):
    monkeypatch.setattr(sweep, "_shared", None)
    made = []

    def read_arn():
        if where == "outside ECS":
            return None
        if where == "in ECS":
            return "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "a" * 32
        raise ValueError("no task named")
    k = sweep.shared(sessions=Sessions(db), read_arn=read_arn, ecs_client=lambda: made.append(1) or "an ECS client")
    assert k.owner.startswith(owner_starts) and k.owner.endswith("#" + run_owner.START_ID)
    assert bool(made) == asks_ecs and (k.owners.ecs == "an ECS client") == asks_ecs
    assert sweep.shared() is k                                             # one per process
    if where.endswith("unreadable"):
        assert any("this task's own name could not be read (ValueError)" in line for line in logged)
        # a later process, unreadable too, can never judge this one gone by a shared made-up name
        later = run_owner.Owners("unreadable-" + "f" * 32, None, start_id="later")
        assert later.verdict(k.owner)[0] == run_owner.UNKNOWN
    monkeypatch.setattr(sweep, "_shared", None)


# --- the process starts its keeper (backend/serve.py) -------------------------------------------------------------------
def test_the_server_starts_the_keeper_in_database_mode_and_a_taken_run_is_told_to_stop(monkeypatch, db):
    import backend.db as db_mod
    from backend import serve
    from backend.orchestrator import active_runs
    monkeypatch.setattr(sweep, "_shared", None)
    monkeypatch.setattr(run_owner, "read_task_arn", lambda *a, **k: None)
    monkeypatch.setattr(sweep.run_owner, "read_task_arn", lambda *a, **k: None)
    started = []
    monkeypatch.setattr(sweep.Keeper, "start", lambda self, *a, **k: started.append(self))
    monkeypatch.setattr(db_mod, "use_db", lambda: False)
    assert serve.keep_runs() is None and started == []                     # no database: no rows to keep
    monkeypatch.setattr(db_mod, "use_db", lambda: True)
    monkeypatch.setattr(sweep, "shared", lambda taken=None, **k: sweep.Keeper("local#x", Verdicts(), Sessions(db), taken, Tick()))
    k = serve.keep_runs()
    assert started == [k]

    class ARun:
        abort_requested = False
    monkeypatch.setitem(active_runs, "r-taken", ARun())
    k.taken("r-taken")
    k.taken("r-unknown")                                                   # a run this process no longer holds: nothing to stop
    assert active_runs["r-taken"].abort_requested is True


def test_the_keeper_is_started_before_the_listeners(monkeypatch):
    from backend import serve
    import backend.db_wait as db_wait
    order = []
    monkeypatch.setattr(serve, "tls_files", lambda: None)
    monkeypatch.setattr(db_wait, "wait_for_database", lambda: None)
    monkeypatch.setattr(serve, "keep_runs", lambda: order.append("keeper"))
    monkeypatch.setattr(serve, "listeners", lambda app, tls: order.append("listeners") or [])

    async def run(servers):
        order.append("served")
    monkeypatch.setattr(serve, "run", run)
    monkeypatch.setattr(serve, "save_evidence_before_exit", lambda: order.append("evidence"))
    serve.main()
    assert order == ["keeper", "listeners", "served", "evidence"]


# --- more cases -----------------------------------------------------------------------------------
# rule 6: a run that finished is never made an interrupted one
GONE = {THEM: (run_owner.GONE, "ECS says the task has stopped")}
END = ("completed", {"passed": 2, "failed": 0, "skipped": 0, "errors": 0, "total": 2, "reconciled": True})


def test_a_suspect_whose_final_record_is_stored_gets_its_own_end_not_an_interruption(db):
    a_run(db, "r1", beat=0)
    asked = []
    seen = sweep.sweep(db, Verdicts(**GONE), ME, at(600), ended=lambda run_id: asked.append(run_id) or END)
    status, owner, summary, _, finished = read(db, "r1")
    assert (status, summary) == END and finished is not None and owner == THEM and asked == ["r1"]
    assert seen == [("r1", "finished", "the store holds its final record")]
    assert "interrupted" not in summary and summary.get("status_message") is None


def test_a_suspect_with_no_final_record_stored_is_interrupted_as_before(db):
    a_run(db, "r1", beat=0)
    seen = sweep.sweep(db, Verdicts(**GONE), ME, at(600), ended=lambda run_id: None)
    assert read(db, "r1")[0] == "failed" and read(db, "r1")[2]["interrupted"] is True and seen[0][1] == "interrupted"


def test_a_store_that_cannot_be_asked_leaves_the_suspect_as_it_is(db):
    a_run(db, "r1", beat=0)

    def away(run_id):
        raise RuntimeError("the store is away")
    seen = sweep.sweep(db, Verdicts(**GONE), ME, at(600), ended=away)
    assert read(db, "r1")[0] == "running" and seen == [("r1", "unknown", "its stored evidence could not be asked about (RuntimeError)")]
    assert sweep.sweep(db, Verdicts(**GONE), ME, at(700), ended=lambda run_id: END)[0][1] == "finished"   # and it is looked at again


def test_the_store_is_asked_only_about_a_suspect_whose_owner_is_gone(db):
    a_run(db, "r1", beat=0)
    asked = []
    sweep.sweep(db, Verdicts(**{THEM: (run_owner.ALIVE, "running")}), ME, at(600), ended=lambda run_id: asked.append(run_id))
    assert asked == [] and read(db, "r1")[0] == "running"


def test_the_keeper_gives_the_sweep_its_way_of_asking_the_store(db):
    a_run(db, "r1", beat=-600)
    k = sweep.Keeper(ME, Verdicts(**GONE), Sessions(db), clock=Tick(), ended=lambda run_id: END)
    k.once()
    assert read(db, "r1")[0] == "completed"


def test_what_the_store_holds_of_a_runs_end(monkeypatch):
    from backend import evidence, evidence_persist as persist, evidence_store as es
    from backend.evidence import EvidenceRecord
    from backend.tests.test_req481_evidence_store import S3
    s3, run_id = S3(), "3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
    worker = persist.Persister(es.EvidenceStore("evidence", s3))
    monkeypatch.setattr(persist, "_shared", worker)
    assert sweep.stored_end(run_id) is None                                 # nothing stored
    record = EvidenceRecord(run_id, "A run", "api")
    worker.begin(run_id, record, durable=True)
    record.add_step_evidence({"step_number": 1, "intent": "x"}, {"status": "passed"})
    record.add_step_evidence({"step_number": 2, "intent": "y"}, {"status": "failed"})
    worker.step(run_id)
    assert worker.drain(5) == 0 and sweep.stored_end(run_id) is None        # a record that is not final says nothing
    record.finalize()
    worker.final(run_id, "aborted")
    assert worker.drain(5) == 0
    assert sweep.stored_end(run_id) == ("aborted", {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2, "reconciled": True})
    s3.fault("get", "AccessDenied", "record.json")
    with pytest.raises(RuntimeError):
        sweep.stored_end(run_id)                                            # unreadable is not "no final record"
    monkeypatch.setattr(persist, "_shared", persist.Persister(None))
    assert sweep.stored_end(run_id) is None                                 # a process that keeps nothing


# rule 8: one failed try at this process's surroundings settles nothing for good
ARN = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "a" * 32


def test_a_task_name_that_could_not_be_read_is_tried_again_and_its_runs_are_handed_to_it(monkeypatch, db, logged):
    monkeypatch.setattr(sweep, "_shared", None)
    tries, made = [], []

    def read_arn():
        tries.append(1)
        if len(tries) < 3:
            raise ValueError("no task named")
        return ARN
    k = sweep.shared(sessions=Sessions(db), read_arn=read_arn, ecs_client=lambda: made.append(1) or "an ECS client")
    stand_in = k.owner
    assert stand_in.startswith("unreadable-") and made == []
    db.add(sweep.claim(Run(id="mine", org_id="o", status="running", created_at=at(0)), k.owner)); db.commit()
    a_run(db, "theirs", owner=THEM)
    k.once()                                                               # still unreadable: nothing changes
    assert k.owner == stand_in and read(db, "mine")[1] == stand_in and len(tries) == 2
    k.once()
    assert k.owner == ARN + "#" + run_owner.START_ID and read(db, "mine")[1] == k.owner and read(db, "theirs")[1] == THEM
    assert k.owners.me == ARN and k.owners.ecs == "an ECS client" and made == [1]
    k.once()
    assert len(tries) == 3 and made == [1]                                 # known now: asked no more
    monkeypatch.setattr(sweep, "_shared", None)


def test_an_ecs_client_that_could_not_be_made_is_tried_again(monkeypatch, db):
    monkeypatch.setattr(sweep, "_shared", None)
    tries = []

    def client():
        tries.append(1)
        if len(tries) < 2:
            raise OSError("no credentials yet")
        return "an ECS client"
    k = sweep.shared(sessions=Sessions(db), read_arn=lambda: ARN, ecs_client=client)
    assert k.owners.ecs is None and k.owner.startswith(ARN)
    k.once()
    assert k.owners.ecs == "an ECS client" and len(tries) == 2
    k.once()
    assert len(tries) == 2
    monkeypatch.setattr(sweep, "_shared", None)


def test_outside_ecs_nothing_is_tried_again(monkeypatch, db):
    monkeypatch.setattr(sweep, "_shared", None)
    made = []
    k = sweep.shared(sessions=Sessions(db), read_arn=lambda: None, ecs_client=lambda: made.append(1))
    k.once(); k.once()
    assert made == [] and k.owner.startswith("local#") and k.read_arn is None and k.make_ecs is None
    monkeypatch.setattr(sweep, "_shared", None)


# rule 7: a run taken from this process is lost to it
def test_a_run_the_keeper_finds_taken_is_lost_for_good(monkeypatch, db):
    a_run(db, "r1", owner=ME)
    k = keeper(db)
    monkeypatch.setattr(sweep, "_shared", k)
    k.watch("r1")
    assert sweep.lost("r1") is False
    assert sweep.interrupt(db, "r1", ME, at(5)) is True                    # another process took it
    k.once()
    assert sweep.lost("r1") is True and "r1" not in k.watched
    k.once()
    assert sweep.lost("r1") is True and sweep.lost("r2") is False
    monkeypatch.setattr(sweep, "_shared", None)
    assert sweep.lost("r1") is False                                       # a process without a keeper lost nothing


# --- The change of name is safe for a run claimed while it happens -----------------
def learning(monkeypatch, db, taken=None):
    """A keeper that could not read its task's name at first and can from the next round on."""
    monkeypatch.setattr(sweep, "_shared", None)
    state = {"known": False}

    def read_arn():
        if not state["known"]:
            raise ValueError("no task named")
        return ARN
    k = sweep.shared(sessions=Sessions(db), taken=taken, read_arn=read_arn, ecs_client=lambda: "an ECS client")
    stand_in = k.owner
    state["known"] = True
    return k, stand_in


def test_a_run_claimed_under_the_old_name_while_the_name_changes_stays_this_processs(monkeypatch, db):
    told = []
    k, stand_in = learning(monkeypatch, db, taken=told.append)
    plain = sweep.adopt

    def adopt_then_a_request_lands(session, old, new):
        done = plain(session, old, new)
        if not session.query(Run).filter(Run.id == "late").count():      # a request that read the owner a moment ago
            session.add(sweep.claim(Run(id="late", org_id="o", status="running", created_at=at(0)), stand_in, at(-900)))
            session.commit()
            k.watch("late")
        return done
    monkeypatch.setattr(sweep, "adopt", adopt_then_a_request_lands)
    k.once()
    status, owner, _, heartbeat, _ = read(db, "late")
    assert k.owner.startswith(ARN) and k.names == {k.owner, stand_in}
    assert status == "running" and owner == stand_in                       # still under the old name for this round,
    assert heartbeat is not None and heartbeat.replace(tzinfo=timezone.utc) > at(0)   # heartbeaten all the same,
    assert told == [] and not sweep.lost("late") and "late" in k.watched   # and not taken for another's
    k.once()
    assert read(db, "late")[1] == k.owner and told == [] and not sweep.lost("late")    # the next round hands it over
    monkeypatch.setattr(sweep, "_shared", None)


def test_a_run_still_under_the_old_name_is_ended_by_its_own_process_and_never_swept_by_it(monkeypatch, db):
    k, stand_in = learning(monkeypatch, db)
    k._identity(db)                                                        # the name is known; nothing was there to hand over
    db.add(sweep.claim(Run(id="late", org_id="o", status="running", created_at=at(0)), stand_in, at(-900))); db.commit()
    assert sweep.suspects(db, k.names, at(0)) == []                        # stale as it is, it is this process's own
    assert sweep.still_running(db, k.names) == {"late"}
    assert sweep.finish(db, "late", k.names, "completed", {"passed": 1}) is True
    assert read(db, "late")[0] == "completed"
    assert sweep.finish(db, "other", k.names, "completed", {}) is False
    monkeypatch.setattr(sweep, "_shared", None)


def test_rows_finished_under_the_stand_in_are_handed_to_the_real_name_too(monkeypatch, db):
    monkeypatch.setattr(sweep, "_shared", None)
    state = {"known": False}

    def read_arn():
        if not state["known"]:
            raise ValueError("no task named")
        return ARN
    k = sweep.shared(sessions=Sessions(db), read_arn=read_arn, ecs_client=lambda: "an ECS client")
    stand_in = k.owner
    for run_id, status in (("done", "completed"), ("cut", "failed"), ("going", "running")):
        db.add(sweep.claim(Run(id=run_id, org_id="o", status=status, created_at=at(0)), stand_in))
    a_run(db, "theirs", owner=THEM, status="completed")
    db.commit()
    state["known"] = True
    k.once()
    assert {read(db, r)[1] for r in ("done", "cut", "going")} == {k.owner} and k.owner.startswith(ARN)
    assert read(db, "theirs")[1] == THEM and [read(db, r)[0] for r in ("done", "cut", "going")] == ["completed", "failed", "running"]
    monkeypatch.setattr(sweep, "_shared", None)


# --- Taken is read from the run's row and from nowhere else (rule 7) ---------------
REAL = ARN + "#" + run_owner.START_ID


def test_what_a_row_says_of_an_owners_hold(db):
    a_run(db, "mine", owner=ME)
    a_run(db, "theirs", owner=THEM)
    a_run(db, "ended", owner=ME, status="completed")
    assert [sweep.held(db, r, {ME, "old-name"}) for r in ("mine", "theirs", "ended", "nobody")] == ["ours", "taken", "taken", "absent"]


def test_an_end_given_names_a_moment_old_is_written_with_the_names_as_they_are_now(db):   # the captured set
    a_run(db, "mine", owner=REAL)                       # the keeper has just handed the row to the real name
    asked = []

    def names():                                        # the first answer is the one main captured before that
        asked.append(1)
        return {"unreadable-old#1"} if len(asked) == 1 else {REAL, "unreadable-old#1"}
    assert sweep.end(db, "mine", names, "completed", {"passed": 1}) == "written"
    assert read(db, "mine")[0] == "completed" and len(asked) >= 3


def test_an_end_is_called_taken_only_when_the_row_says_so(db):
    a_run(db, "mine", owner=ME)
    assert sweep.interrupt(db, "mine", ME, at(5)) is True
    assert sweep.end(db, "mine", lambda: {ME}, "completed", {}) == "taken" and read(db, "mine")[0] == "failed"
    a_run(db, "theirs", owner=THEM)
    assert sweep.end(db, "theirs", lambda: {ME}, "completed", {}) == "taken" and read(db, "theirs")[0] == "running"
    assert sweep.end(db, "nobody", lambda: {ME}, "completed", {}) == "unknown"


def test_a_run_that_ends_normally_while_the_fence_looks_is_not_called_taken(monkeypatch, db):
    a_run(db, "mine", owner=ME)
    told = []
    k = keeper(db, taken=told.append)
    monkeypatch.setattr(sweep, "_shared", k)
    k.watch("mine")
    plain = sweep.held

    def the_owner_ends_it_first(session, run_id, owner):
        if run_id == "mine" and "mine" in k.watched:     # as main does: unwatch, then write the end
            k.unwatch("mine")
            assert sweep.finish(session, "mine", k.names, "completed", {"passed": 1}) is True
        return plain(session, run_id, owner)
    monkeypatch.setattr(sweep, "held", the_owner_ends_it_first)
    k.once()
    assert read(db, "mine")[0] == "completed" and told == [] and not sweep.lost("mine")
    monkeypatch.setattr(sweep, "_shared", None)


def test_a_watched_run_whose_row_is_not_there_yet_is_not_called_taken(monkeypatch, db):
    told = []
    k = keeper(db, taken=told.append)
    monkeypatch.setattr(sweep, "_shared", k)
    k.watch("not-inserted-yet")
    k.once()
    assert told == [] and not sweep.lost("not-inserted-yet") and "not-inserted-yet" in k.watched
    monkeypatch.setattr(sweep, "_shared", None)


def test_the_real_end_of_a_run_survives_the_keepers_change_of_name_in_between(monkeypatch, db):   # through main
    from backend import main as m, evidence_persist as persist
    import backend.audit as audit
    import backend.db as dbm
    k, stand_in = learning(monkeypatch, db)
    db.add(sweep.claim(Run(id="mine", org_id="o", status="running", created_at=at(0)), stand_in)); db.commit()
    k.watch("mine")
    monkeypatch.setattr(dbm, "use_db", lambda: True)
    monkeypatch.setattr(dbm, "get_db", lambda: iter([_Open(db)]))
    audited, abandoned = [], []
    monkeypatch.setattr(audit, "log_action", lambda *a, **kw: audited.append(a[3]))
    monkeypatch.setattr(persist.shared(), "abandon", lambda run_id, *a: abandoned.append(run_id))
    plain = sweep.finish
    state = {"first": True}

    def the_keeper_learns_its_name_first(session, run_id, owner, status, summary, at=None):
        if state.pop("first", None):                    # main has captured its names; now the keeper's round runs
            k.once()
        return plain(session, run_id, owner, status, summary, at)
    monkeypatch.setattr(sweep, "finish", the_keeper_learns_its_name_first)
    run = m.ExecutionRun("mine", "s", [])
    run.ensure_terminal()
    m._mirror_run_status_to_db(run, "mine")
    status, owner, _, _, _ = read(db, "mine")
    assert status == run.status.value and owner == k.owner and k.owner.startswith(ARN)
    assert not sweep.lost("mine") and abandoned == [] and audited == ["complete_run"]
    monkeypatch.setattr(sweep, "_shared", None)
