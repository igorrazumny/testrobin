"""REQ-594 phase 2, step 3: the reconciler's dry run reads the operators' intents (deploy/aws/lifecycle/reconciler.py).

The operator plan (the operator plan, revision 4), sections 2, 3, 5 and 10: every intent
in every row a dry run can see, its resolution in the dry run's own record (done, refused and expired move the mark;
started and waits keep the intent pending), the sleeps' validity, an intent ahead of the clock, failed or malformed
reads that decide and resolve nothing, and the record. The stand-ins are test_req594_reconciler's, which fail on any
call that changes something.
"""
import pytest

from backend.tests.test_req594_reconciler import (ECS, IDLE, NOW, TASK, TD, App, Dynamo, once, operator, rec, task,
                                                  world)

ROWS = {   # the rows of the plan's section 5 that a dry run can see (section 10), with what the app answers
    "asleep": lambda: (ECS(desired=0, tasks=[]), App()),
    "waking": lambda: (ECS(desired=1, tasks=[], pending=1), App()),
    "stopping": lambda: (ECS(desired=0, tasks=[task(status="PENDING")]), App()),
    "scaled_in": lambda: (ECS(desired=0), App(quiescent=True, idle=9000)),
    "replacing": lambda: (ECS(deployments=2), App(quiescent=True, idle=9000)),
    "awake": lambda: (ECS(), App(idle=60)),
}
INTENTS = {
    "wake": lambda: operator("wake"),
    "hold": lambda: operator("hold", until=NOW + 3600),
    "sleep": lambda: operator("sleep"),
    "forced sleep": lambda: operator("sleep", force=True),
}
TABLE = {   # (row, intent): (its outcome, what the run would do)
    ("asleep", "wake"): ("started", "wake"), ("asleep", "hold"): ("started", "wake"),
    ("asleep", "sleep"): ("done", "nothing"), ("asleep", "forced sleep"): ("done", "nothing"),
    ("waking", "wake"): ("done", "nothing"), ("waking", "hold"): ("done", "nothing"),
    ("waking", "sleep"): ("waits", "nothing"), ("waking", "forced sleep"): ("waits", "nothing"),
    ("stopping", "wake"): ("waits", "nothing"), ("stopping", "hold"): ("waits", "nothing"),
    ("stopping", "sleep"): ("done", "nothing"), ("stopping", "forced sleep"): ("done", "nothing"),
    ("scaled_in", "wake"): ("started", "repair_desired_count"), ("scaled_in", "hold"): ("started", "repair_desired_count"),
    ("scaled_in", "sleep"): ("done", "nothing"), ("scaled_in", "forced sleep"): ("started", "sleep"),
    ("replacing", "wake"): ("done", "nothing"), ("replacing", "hold"): ("done", "nothing"),
    ("replacing", "sleep"): ("waits", "nothing"), ("replacing", "forced sleep"): ("waits", "nothing"),
    ("awake", "wake"): ("done", "nothing"), ("awake", "hold"): ("done", "nothing"),
    ("awake", "sleep"): ("started", "sleep"), ("awake", "forced sleep"): ("started", "sleep"),
}


@pytest.mark.parametrize("row, intent", sorted(TABLE))
def test_every_intent_in_every_row_the_dry_run_can_see(row, intent):
    ecs, app = ROWS[row]()
    clients, app, cfg = world(ecs=ecs, app=app, intents=INTENTS[intent]())
    record = once(clients, app, cfg)
    outcome, would = TABLE[(row, intent)]
    assert record["would"] == would, record["why"]
    if outcome in ("started", "waits"):
        assert record["pending"]["outcome"] == outcome and record["marks"] == {"op_handled": 0}
        assert record["resolved"] == []
    else:
        assert record["pending"] is None and record["marks"] == {"op_handled": 1}
        assert [(r["seq"], r["outcome"]) for r in record["resolved"]] == [(1, outcome)]
    assert len(clients["dynamodb"].writes) == 1   # its own record, and nothing else


def test_with_work_an_unforced_sleep_is_refused_and_a_forced_one_would_end_it():
    busy = dict(IDLE, run_tasks=1)
    clients, app, cfg = world(app=App(work=busy), intents=operator("sleep"))
    record = once(clients, app, cfg)
    [entry] = record["resolved"]
    assert entry["outcome"] == "refused" and "run_tasks 1" in entry["why"] and "--force" in entry["why"]
    assert record["would"] == "nothing" and record["why"].startswith("in use")
    clients, app, cfg = world(app=App(work=busy), intents=operator("sleep", force=True))
    record = once(clients, app, cfg)
    assert record["would"] == "sleep" and "ending run_tasks 1" in record["why"]
    assert record["pending"]["outcome"] == "started"


def test_a_silent_control_path_refuses_an_unforced_sleep_and_says_a_forced_ones_work_is_unknown():
    clients, app, cfg = world(app=App(status=404), intents=operator("sleep"))
    record = once(clients, app, cfg)
    assert record["resolved"][0]["outcome"] == "refused" and "work may be in progress" in record["resolved"][0]["why"]
    assert record["would"] == "nothing" and "unknown is not idle" in record["why"]
    clients, app, cfg = world(app=App(status=404), intents=operator("sleep", force=True))
    record = once(clients, app, cfg)
    assert record["would"] == "sleep" and "its work unknown" in record["why"]


def test_with_work_or_protection_a_scaled_in_task_refuses_the_sleep_and_is_repaired():
    for ecs, app in ((ECS(desired=0), App(work=dict(IDLE, browser_reserved=True))),
                     (ECS(desired=0, protected=(TASK,)), App(quiescent=True, idle=9000))):
        clients, app, cfg = world(ecs=ecs, app=app, intents=operator("sleep"))
        record = once(clients, app, cfg)
        assert record["would"] == "repair_desired_count" and record["resolved"][0]["outcome"] == "refused"


def test_a_resolution_moves_the_mark_names_what_it_superseded_and_is_kept_once():
    db = Dynamo(intents=operator("wake", seq=3))
    clients, app, cfg = world(item=db)
    first = once(clients, app, cfg)
    assert first["marks"] == {"op_handled": 3} and first["pending"] is None
    [entry] = first["resolved"]
    assert (entry["seq"], entry["kind"], entry["outcome"], entry["superseded"], entry["at"]) == (3, "wake", "done", "1 to 2", NOW)
    second = once(clients, app, cfg, now=NOW + 60)
    assert second["marks"] == {"op_handled": 3} and second["resolved"] == first["resolved"]
    db.intents = operator("hold", seq=4, until=NOW + 3600)
    third = once(clients, app, cfg, now=NOW + 120)
    assert third["resolved"][-1]["seq"] == 4 and third["resolved"][-1]["superseded"] is None


def test_a_wake_resolved_while_awake_lets_the_idle_sleep_follow():
    """The plan's test: a wake while awake is done, and once two idle hours pass the idle sleep follows, from the dry
    run's own mark."""
    db = Dynamo(intents=operator("wake"))
    clients, _, cfg = world(item=db)
    assert once(clients, App(idle=60), cfg)["resolved"][0]["outcome"] == "done"
    record = once(clients, App(quiescent=True, idle=7300), cfg, now=NOW + 7300)
    assert record["would"] == "sleep" and record["pending"] is None


def test_an_intent_it_would_start_stays_pending_and_a_sleep_then_expires():
    db = Dynamo(intents=operator("wake"))
    clients, app, cfg = world(item=db, ecs=ECS(desired=0, tasks=[]))
    for offset in (0, 60, 86400):   # a wake never expires
        record = once(clients, app, cfg, now=NOW + offset)
        assert record["would"] == "wake" and record["pending"]["outcome"] == "started" and record["marks"]["op_handled"] == 0
    for force, valid in ((True, 120), (False, 600)):
        db = Dynamo(intents=operator("sleep", force=force, at=NOW))
        clients, app, cfg = world(item=db)
        assert once(clients, App(idle=60), cfg, now=NOW + valid)["pending"]["outcome"] == "started"
        record = once(clients, App(idle=60), cfg, now=NOW + valid + 1)
        assert record["pending"] is None and record["resolved"][-1]["outcome"] == "expired"
        assert record["would"] == "nothing" and record["why"].startswith("in use")


def test_an_intent_more_than_60_s_ahead_is_refused():
    for ahead, outcome in ((60, "done"), (61, "refused")):
        clients, app, cfg = world(intents=operator("wake", at=NOW + ahead))
        record = once(clients, app, cfg)
        assert record["resolved"][0]["outcome"] == outcome, ahead
    assert "61 s ahead of the reconciler's clock" in record["resolved"][0]["why"]


def test_with_ecs_unread_only_time_resolves():
    for at, outcome in ((NOW - 121, "expired"), (NOW - 30, "waits")):
        clients, app, cfg = world(ecs=ECS(fail=True), intents=operator("sleep", force=True, at=at))
        record = once(clients, app, cfg)
        assert record["would"] == "nothing" and "ECS could not be read" in record["why"]
        got = record["resolved"][0]["outcome"] if record["resolved"] else record["pending"]["outcome"]
        assert got == outcome


@pytest.mark.parametrize("intents, said", [
    (None, "ConnectionError"),
    ({"pk": {"S": "intent#dry-run"}, "seq": {"S": "1"}, "op": rec.typed({"kind": "wake"})}, "Malformed: seq"),
    ({"pk": {"S": "intent#dry-run"}, "seq": {"N": "1"}}, "Malformed: op"),
    ({**operator("wake"), "op": rec.typed({"kind": "reboot", "seq": 1, "at": NOW, "by": "x", "id": "y"})}, "Malformed: op"),
    (operator("wake", seq=2, item_seq=1), "Malformed: op"),
    ({**operator("sleep"), "op": rec.typed({"kind": "sleep", "seq": 1, "at": NOW, "by": "x", "id": "y"})}, "Malformed: op.force"),
    ({**operator("hold"), "op": rec.typed({"kind": "hold", "seq": 1, "at": NOW, "by": "x", "id": "y"})}, "Malformed: op.until"),
    ({**operator("wake"), "hold_until": {"S": "soon"}}, "Malformed: hold_until"),
    ({**operator("wake"), "op": {"N": "1"}}, "Malformed: op"),
])
def test_unread_or_malformed_intents_decide_and_resolve_nothing(intents, said):
    db = Dynamo(intents=intents, intents_fail=intents is None)
    clients, app, cfg = world(item=db, app=App(quiescent=True, idle=9000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and f"the operators' intents could not be read ({said})" in record["why"]
    assert record["pending"] is None and record["resolved"] == [] and record["marks"] == {"op_handled": 0}


def test_a_sequence_below_the_mark_is_not_trusted():
    db = Dynamo(intents=operator("wake", seq=5))
    clients, app, cfg = world(item=db, app=App(quiescent=True, idle=9000))
    once(clients, app, cfg)
    db.intents = operator("sleep", seq=2)   # the item made again
    record = once(clients, app, cfg, now=NOW + 60)
    assert record["would"] == "nothing" and "below this record's mark 5" in record["why"]
    assert record["marks"] == {"op_handled": 5} and len(record["resolved"]) == 1


def test_it_reads_only_its_own_two_items_and_keeps_no_caller_or_id():
    clients, app, cfg = world(intents=operator("hold", until=NOW + 3600))
    record = once(clients, app, cfg)
    assert sorted(clients["dynamodb"].reads) == ["app", "intent#dry-run"]
    assert record["intents"] == {"read": "present", "seq": 1, "hold_until": NOW + 3600,
                                 "op": {"kind": "hold", "seq": 1, "at": NOW - 30, "force": None, "until": NOW + 3600}}
    stored = rec.plain(clients["dynamodb"].writes[0]["ExpressionAttributeValues"][":d"])
    assert "user/operator" not in repr(stored) and "c0ffee01" not in repr(stored) and stored["marks"] == {"op_handled": 1}


def test_a_run_that_another_run_overtakes_stores_nothing_and_the_mark_never_falls():
    """A reads the record and intent 1; B reads intent 2, resolves it and
    stores first; A's write over the version it read is then refused. B's mark and resolution stand, A says it stored
    nothing, and the next run decides from B's record."""
    db = Dynamo(intents=operator("wake", seq=1))
    clients, app, cfg = world(item=db)

    def b_stores_first():
        db.intents = operator("hold", seq=2, until=NOW + 3600)
        b = once(clients, App(idle=60), cfg, now=NOW + 1)
        assert b["stored"] is True and b["marks"] == {"op_handled": 2}

    db.before_write = b_stores_first
    a = once(clients, app, cfg)
    assert a["stored"] is False and a["marks"] == {"op_handled": 1}      # A's own view, never stored
    stored = rec.plain(db.item["dry_run"])
    assert stored["marks"] == {"op_handled": 2} and [r["seq"] for r in stored["resolved"]] == [2]
    assert db.item["dry_run_version"] == {"N": "1"}
    after = once(clients, App(idle=60), cfg, now=NOW + 60)
    assert after["stored"] is True and after["marks"] == {"op_handled": 2} and [r["seq"] for r in after["resolved"]] == [2]
    assert db.item["dry_run_version"] == {"N": "2"} and db.writes[-1]["ConditionExpression"] == "#v = :read"


def test_a_write_that_fails_otherwise_is_not_taken_for_a_concurrent_run():
    class Broken(Dynamo):
        def update_item(self, **kw):
            raise TimeoutError("no answer")
    clients, app, cfg = world(item=Broken())
    with pytest.raises(TimeoutError):
        once(clients, app, cfg)


@pytest.mark.parametrize("intents", [
    operator("hold", until=NOW + 3600, hold_until=NOW + 3599),                 # shorter than asked
    {k: v for k, v in operator("hold", until=NOW + 3600).items() if k != "hold_until"},   # missing
    {**operator("hold", until=NOW + 3600), "hold_until": {"NULL": True}},      # null
    operator("sleep", hold_until=NOW + 3600),                                  # a sleep beside a hold
])
def test_an_intent_that_disagrees_with_the_hold_decides_and_resolves_nothing(intents):
    """The commands write a hold's hold_until (at least its asked end) and remove it
    with a sleep in the same transaction, so an item that says otherwise is malformed: no acknowledgement, no sleep."""
    clients, app, cfg = world(intents=intents, app=App(quiescent=True, idle=9000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "the operators' intents could not be read (Malformed: a " in record["why"]
    assert record["resolved"] == [] and record["pending"] is None and record["marks"] == {"op_handled": 0}


def test_a_hold_that_has_ended_and_an_older_hold_after_a_wake_are_whole():
    """I2's other side: an expired hold, and a later wake that keeps an older hold, are well formed."""
    for intents, said in ((operator("hold", at=NOW - 7200, until=NOW - 3600), "awake; the hold ended at"),
                          (operator("wake", seq=2, hold_until=NOW - 60), "awake"),
                          (operator("wake", seq=2, hold_until=NOW + 600), "awake")):
        clients, app, cfg = world(intents=intents, app=App(quiescent=True, idle=9000))
        record = once(clients, app, cfg)
        assert record["resolved"][0]["outcome"] == "done" and record["resolved"][0]["why"].startswith(said), record["why"]


def test_the_record_keeps_the_last_twenty_resolutions():
    db = Dynamo()
    clients, app, cfg = world(item=db)
    for seq in range(1, 26):
        db.intents = operator("wake", seq=seq, at=NOW + seq * 60 - 30)
        record = once(clients, app, cfg, now=NOW + seq * 60)
    assert [r["seq"] for r in record["resolved"]] == list(range(6, 26)) and record["marks"] == {"op_handled": 25}


# --- more cases -------------------------------------------------------

@pytest.mark.parametrize("ecs", [
    lambda: ECS(desired=0, tasks=[task(), task(arn=TASK + "2", ip="172.31.5.7")]),   # two running tasks
    lambda: ECS(desired=0, deployments=2),                                            # two deployments
    lambda: ECS(desired=0, tasks=[task(td=TD + "x")]),                                # a task of another revision
    lambda: ECS(desired=0, pending=1),                                                # a pending count
])
@pytest.mark.parametrize("kind", ["wake", "hold"])
def test_an_overlap_at_desired_count_0_keeps_a_wake_or_hold_waiting(ecs, kind):
    """Every task is being stopped, so nothing will serve; the wake follows the sleep (sections 5 and 10)."""
    clients, app, cfg = world(ecs=ecs(), app=App(quiescent=True, idle=9000),
                              intents=operator(kind, until=NOW + 3600 if kind == "hold" else None))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and record["pending"]["outcome"] == "waits"
    assert record["pending"]["why"] == "the wake follows the sleep" and record["marks"] == {"op_handled": 0}


def _counts(work):
    app = App(quiescent=True, idle=9000)
    answer = dict(app.answers["quiescence"][1])
    if work == "absent":
        del answer["work"]
    else:
        answer["work"] = work
    app.answers["quiescence"] = (200, answer)
    return app


@pytest.mark.parametrize("work", ["absent", {}, None, {"admission_held": False, "browser_reserved": False},
                                  dict(IDLE, run_tasks="0"), dict(IDLE, run_tasks=-1), dict(IDLE, extra=0),
                                  dict(IDLE, browser_reserved=0), [], "none"])
def test_without_its_three_well_formed_counts_no_work_is_unknown(work):
    """A positive no-work answer is quiescence 200 with the three counts present, well formed and empty, for the
    reconciler as for make sleep and the deploy guard; anything else refuses an unforced sleep, writes its record, and
    never sleeps for idleness."""
    clients, app, cfg = world(app=_counts(work), intents=operator("sleep"))
    record = once(clients, app, cfg)
    assert record["resolved"][0]["outcome"] == "refused" and "work counts are missing or malformed" in record["resolved"][0]["why"]
    assert record["would"] == "nothing" and "unknown is not idle" in record["why"]
    assert rec.work_counts(work) is None
    assert len(clients["dynamodb"].writes) == 1


def test_the_shared_judgement_of_no_work():
    assert rec.work_counts(dict(IDLE)) == {}
    assert rec.work_counts(dict(IDLE, run_tasks=2, browser_reserved=True)) == {"run_tasks": 2, "browser_reserved": True}


def test_a_hold_that_has_ended_no_longer_holds_and_the_idle_sleep_follows():
    """Test gap: a hold keeps the app awake until its end, and not after it (TC-REQ-594-36)."""
    db = Dynamo(intents=operator("hold", at=NOW - 30, until=NOW + 3600))
    clients, _, cfg = world(item=db)
    held = once(clients, App(quiescent=True, idle=9000), cfg)
    assert held["would"] == "nothing" and held["why"].startswith("a hold is in force")
    ended = once(clients, App(quiescent=True, idle=9000), cfg, now=NOW + 3601)
    assert ended["would"] == "sleep" and ended["why"].startswith("the app answered quiescent")


def test_a_scaled_in_task_whose_app_is_silent_refuses_an_unforced_sleep():
    """Test gap: desired count 0, one task, its control path silent: work may be in progress, so not done."""
    clients, app, cfg = world(ecs=ECS(desired=0), app=App(status=404), intents=operator("sleep"))
    record = once(clients, app, cfg)
    assert record["resolved"][0]["outcome"] == "refused" and "work may be in progress" in record["resolved"][0]["why"]


def test_a_scaled_in_task_with_a_hold_in_force_is_repaired():
    """Test gap: a hold in force (a later wake kept it) restores the desired count."""
    db = Dynamo(intents=operator("wake", seq=2, hold_until=NOW + 600))
    clients, _, cfg = world(item=db)
    assert once(clients, App(), cfg)["marks"] == {"op_handled": 2}   # the wake resolved while awake; the hold stays
    clients["ecs"] = ECS(desired=0)
    record = once(clients, App(quiescent=True, idle=9000), cfg, now=NOW + 60)
    assert record["would"] == "repair_desired_count" and record["pending"] is None


def test_an_intent_without_its_caller_decides_and_resolves_nothing():
    """Test gap: by is part of a whole intent (section 3)."""
    op = rec.plain(operator("wake")["op"])
    del op["by"]
    clients, app, cfg = world(intents={**operator("wake"), "op": rec.typed(op)}, app=App(quiescent=True, idle=9000))
    record = once(clients, app, cfg)
    assert record["would"] == "nothing" and "Malformed: op" in record["why"] and record["pending"] is None
