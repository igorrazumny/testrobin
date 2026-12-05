"""REQ-594 step 6 part 4 (c): the wake function's live mode (deploy/aws/wake/wake.py; the wake commands' contract,
the step 6 wake commands design v .5, sections 2 and 3). Stand-ins: the items app and
intent#live as DynamoDB answers them, the one ADD (answered, lost or refused) and the owner's function. The dry run's
own suite is test_req594_wake.py; its record() builds the reconciler's record here too. The shapes are production's,
as the first live run read them (2026-12-05 14:18): the owner's state holds the PUBLIC address that the origin name
publishes, the reconciler's record the task's PRIVATE address (RECORDED, what record() writes)."""
import base64
import hashlib
import json

import pytest

from backend.tests.test_req594_wake import PAGE, TD, NOW, event, load, rec, record

LIVE = {"WAKE_MODE": "live", "LIFECYCLE_TABLE": "testrobin-lifecycle", "OWNER_FUNCTION": "testrobin-owner"}
EPOCH, TASK = "e" * 32, "task/0"
ADDRESS, RECORDED = "18.222.4.254", "172.31.5.6"          # the owner's public address; the record's private one
BODY = b'{"wake":"page"}'
HASH = hashlib.sha256(BODY).hexdigest()


@pytest.fixture
def wake(monkeypatch):
    return load(monkeypatch, LIVE)


def owner(phase="awake", served=0, pending=0, **more):
    state = dict({"epoch": EPOCH, "phase": phase, "task": TASK, "definition": TD, "address": ADDRESS, "wake": {"pending": pending, "served": served}}, **more)
    return {"owner": {"S": json.dumps(state)}, "owner_version": {"N": "7"},
            "origin_journal": {"S": json.dumps({"active": {"epoch": EPOCH}})}, "origin_version": {"N": "3"}}


def app(phase="awake", fresh=True, **more):
    item = record(at=NOW if fresh else NOW - 600)
    item.update(owner(phase, **more))
    return item


class Dynamo:
    """GetItem of app and intent#live; UpdateItem recorded with its fault: None, "lost" or a refusing code."""

    def __init__(self, item, intent=None, fault=None, fail=False):
        self.item, self.intent, self.fault, self.fail, self.reads, self.writes = item, intent, fault, fail, [], []

    def get_item(self, **asked):
        self.reads.append(asked)
        if self.fail:
            raise ConnectionError("down")
        found = self.item if asked["Key"] == {"pk": {"S": "app"}} else self.intent
        return {"Item": found} if found is not None else {}

    def update_item(self, **asked):
        self.writes.append(asked)
        if self.fault == "lost":
            raise TimeoutError("no answer")
        if self.fault:
            error = Exception("refused")
            error.response = {"Error": {"Code": self.fault}}
            raise error


class Lambda:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def invoke(self, **asked):
        self.calls.append(asked)
        if self.fail:
            raise ConnectionError("down")
        return {"StatusCode": 202}


def post(body=BODY, b64=False, digest=HASH):
    raw = base64.b64encode(body).decode() if b64 else body.decode("latin-1")
    return event("POST", "/_wake", body=raw, isBase64Encoded=b64, headers={"X-Amz-Content-Sha256": digest})


def run(wake, item, intent=None, ev=None, fault=None, lam=None, left=None, fail=False):
    db, writer, inv = Dynamo(item, intent, fault, fail), None, lam or Lambda()
    db_once = db
    response, log = wake.handle_live(ev or event(), lambda: db, lambda: db_once, lambda: inv, NOW, lambda: PAGE.read_text(), left)
    return response, log, db, inv


def answer(response):
    return response["statusCode"], json.loads(response["body"])


def pending(n):
    return {"pk": {"S": "intent#live"}, "wake_pending": {"N": str(n)}}


# --- the mode -------------------------------------------------------------------------------------------------------

def test_live_needs_the_owners_function_named(monkeypatch):
    assert load(monkeypatch, LIVE).MODE == "live"
    with pytest.raises(RuntimeError, match="OWNER_FUNCTION"):
        load(monkeypatch, {"WAKE_MODE": "live", "LIFECYCLE_TABLE": "t"})


# --- the ordered table (3.4) -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("item, intent, state", [
    ({"pk": {"S": "app"}}, None, "unknown"),                                                        # no owner active
    (dict(app(), origin_journal={"S": json.dumps({})}), None, "unknown"),                             # a partial activation
    (app(), {"pk": {"S": "intent#live"}, "wake_pending": {"S": "1"}}, "unknown"),                    # malformed pending: never 0
    (app(), {"pk": {"S": "intent#live"}, "wake_pending": {"N": "1.5"}}, "unknown"),
    (app(served="x"), None, "unknown"), (app(phase="dozing"), None, "unknown"),
    (app(phase="halted"), pending(3), "unknown"), (app(phase="unresolved"), pending(3), "unknown"),   # row 2 before row 3
    (app(phase="asleep"), pending(3), "waking"), (app(phase="awake"), pending(3), "waking"),         # a wake pending
    (app(phase="asleep"), pending(2), "asleep"),                                                    # pending 2 = served 2? no: served 0
])
def test_each_row_of_the_table_in_its_order(wake, item, intent, state):
    if state == "asleep":
        item = app(phase="asleep", served=2)
    response, log, db, _ = run(wake, item, intent)
    assert answer(response) == (200, {"state": state, "since": None, "expected_seconds": None if state == "awake" else 90}) and db.writes == []


@pytest.mark.parametrize("phase", ["starting", "publishing", "proving", "opening", "closing", "reopening", "parking", "waiting", "stopping"])
def test_a_wake_or_a_sleep_in_progress_is_waking(wake, phase):
    assert answer(run(wake, app(phase=phase))[0])[1]["state"] == "waking"


def test_awake_needs_a_fresh_positive_record_of_the_owners_own_bound_task(wake):
    assert answer(run(wake, app())[0])[1]["state"] == "awake"                                   # public beside private
    assert answer(run(wake, app(fresh=False))[0])[1]["state"] == "unknown"                       # stale
    for other in ({"task": "task/9"}, {"definition": TD + "0"}):                                    # a replacement started closed
        assert answer(run(wake, app(**other))[0])[1]["state"] == "unknown", other


def test_the_addresses_are_never_compared(wake):
    """The first live run's shapes (v .5): the owner's public address beside the record's private one is the owner's own
    task; so is any other address, or none, on either side. The task is named by its ARN and revision alone."""
    assert rec.plain(record(at=NOW)["dry_run"])["observed"]["tasks"][0]["address"] == RECORDED != ADDRESS
    for owner_address in (ADDRESS, RECORDED, "10.0.0.9", "", None):
        for task in ({"arn": TASK, "revision": TD, "address": RECORDED}, {"arn": TASK, "revision": TD, "address": "10.0.0.9"},
                     {"arn": TASK, "revision": TD}):
            state = bare("awake", address=owner_address)
            if owner_address is None:
                del state["address"]
            response, log, db, _ = run(wake, owned(state, tasks=[task]))
            assert answer(response)[1]["state"] == "awake" and db.writes == [], (owner_address, task, log["why"])


def test_awake_needs_exactly_one_observed_task_and_it_the_owners(wake):
    """A record of two tasks, the first of them the owner's, is no proof of the owner's own task alone (3.4, row 6)."""
    item = record(at=NOW, tasks=2)
    item.update(owner("awake"))
    assert answer(run(wake, item)[0])[1]["state"] == "unknown"


def test_row_ones_reasons_are_kept_apart_in_the_log(wake):
    """No active owner is said as such, never as a phase the owner does not know (3.4, row 1)."""
    for item, why in (({"pk": {"S": "app"}}, "no owner is active"), (app(phase="dozing"), "the owner's phase is not one it knows"),
                      (app(served="x"), "the owner's wake is not a mapping of whole numbers")):
        assert run(wake, item)[1]["why"] == why, why


def test_the_owners_state_and_the_record_come_from_one_read_of_app_then_intent_live(wake):
    _, _, db, _ = run(wake, app())
    assert db.reads == [{"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "ConsistentRead": True},
                        {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "intent#live"}}, "ConsistentRead": True, "ProjectionExpression": "wake_pending"}]


def test_a_read_that_fails_answers_500_and_writes_nothing(wake):
    response, log, db, inv = run(wake, app(), ev=post(), fail=True)
    assert response["statusCode"] == 500 and db.writes == [] and inv.calls == []


# --- the wake request (3.1, 3.3) ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("ev", [event("POST", "/_wake"), post(b""), post(b'{"wake": "page"}'), post(BODY + b" "), post(BODY, digest="0" * 64),
                                post(b"x" * 100), dict(post(), body="%%%", isBase64Encoded=True), dict(post(), headers={})])
def test_a_post_that_is_not_the_pages_own_writes_and_invokes_nothing(wake, ev):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=ev)
    assert answer(response) == (202, {"state": "asleep", "since": None, "expected_seconds": 90, "asked": False})
    assert db.writes == [] and inv.calls == []


@pytest.mark.parametrize("b64", [False, True])
def test_a_counted_post_adds_one_once_then_nudges_the_owner_once(wake, b64):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(b64=b64))
    assert answer(response) == (202, {"state": "waking", "since": None, "expected_seconds": 90, "asked": True})
    assert db.writes == [{"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "intent#live"}}, "UpdateExpression": "ADD #w :one",
                          "ExpressionAttributeNames": {"#w": "wake_pending"}, "ExpressionAttributeValues": {":one": {"N": "1"}}, "ReturnValues": "NONE"}]
    assert inv.calls == [{"FunctionName": "testrobin-owner", "InvocationType": "Event", "Payload": b'{"nudge": "testrobin-wake"}'}]
    assert "receipt" not in json.loads(inv.calls[0]["Payload"])


def test_an_asked_wake_is_coalesced_nothing_written_or_invoked(wake):
    response, log, db, inv = run(wake, app(phase="asleep"), pending(1), ev=post())
    assert answer(response)[1]["asked"] is True and db.writes == [] and inv.calls == []


def test_an_awake_owner_is_not_special_cased_and_a_post_that_wrote_never_answers_awake(wake):
    response, log, db, inv = run(wake, app(), ev=post())
    assert answer(response)[1] == {"state": "waking", "since": None, "expected_seconds": 90, "asked": True} and len(db.writes) == 1


@pytest.mark.parametrize("item", [{"pk": {"S": "app"}}, dict(app(), origin_journal={"S": json.dumps({})}), app(served="x"), app(phase="dozing")])
def test_without_an_active_owner_and_valid_fields_nothing_is_written(wake, item):
    response, log, db, inv = run(wake, item, ev=post())
    assert answer(response)[1] == {"state": "unknown", "since": None, "expected_seconds": 90, "asked": False} and db.writes == [] and inv.calls == []


@pytest.mark.parametrize("phase", ["halted", "unresolved"])
def test_a_halted_or_unresolved_owner_records_the_wake_and_answers_unknown(wake, phase):
    """Delivery and progress are separate facts: the wake is recorded for the owner, the state stays unknown."""
    response, log, db, inv = run(wake, app(phase=phase), ev=post())
    assert answer(response)[1] == {"state": "unknown", "since": None, "expected_seconds": 90, "asked": True} and len(db.writes) == 1


def test_an_add_whose_answer_is_lost_is_unknown_never_the_earlier_reading_and_the_nudge_goes(wake):
    response, log, db, inv = run(wake, app(), ev=post(), fault="lost")
    assert answer(response)[1] == {"state": "waking", "since": None, "expected_seconds": 90, "asked": "unknown"}
    assert len(db.writes) == 1 and len(inv.calls) == 1 and log["add"] == "unknown"


@pytest.mark.parametrize("code", ["AccessDeniedException", "ValidationException", "ResourceNotFoundException"])
def test_an_add_refused_answers_500_asked_false_and_nudges_nothing(wake, code):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(), fault=code)
    assert response["statusCode"] == 500 and json.loads(response["body"])["asked"] is False and inv.calls == []


def test_a_nudge_that_fails_changes_nothing_the_intent_stays(wake):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(), lam=Lambda(fail=True))
    assert answer(response)[1]["asked"] is True and len(db.writes) == 1 and log["nudge"].startswith("failed")


# --- time (3.5) -----------------------------------------------------------------------------------------------------------

def times(*values):
    left = list(values)
    return lambda: left.pop(0) if len(left) > 1 else left[0]


def test_too_little_time_before_the_reads_answers_500_and_reads_nothing(wake):
    response, log, db, inv = run(wake, app(), ev=post(), left=times(wake.READ_ALLOWANCE))
    assert response["statusCode"] == 500 and db.reads == [] and db.writes == [] and log["error"] == "no time left"


def test_too_little_time_before_the_add_writes_nothing_and_asks_again(wake):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(), left=times(30, 30, wake.ONCE_ALLOWANCE))
    assert answer(response)[1]["asked"] is False and db.writes == [] and inv.calls == []


def test_too_little_time_before_the_nudge_skips_it_and_the_intent_stays(wake):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(), left=times(30, 30, 30, wake.ONCE_ALLOWANCE))
    assert answer(response)[1]["asked"] is True and len(db.writes) == 1 and inv.calls == [] and log["nudge"].startswith("skipped")


def test_the_live_budget_is_the_sum_of_its_allowances_not_a_bound_on_a_call(wake):
    """Making the clients, two reads of two attempts, the ADD and the nudge of one attempt each (3.5, P1)."""
    assert wake.READ_ALLOWANCE == 2 * (1 + 2) + 1 and wake.ONCE_ALLOWANCE == 1 + 2
    assert wake.LIVE_BUDGET_SECONDS == wake.CLIENT_SECONDS + 2 * wake.READ_ALLOWANCE + 2 * wake.ONCE_ALLOWANCE == 25


def test_the_page_and_other_paths_do_not_read(wake):
    for ev, status in ((event("GET", "/_wake/page"), 200), (event("GET", "/other"), 404), (event("PUT", "/_wake"), 404)):
        response, log, db, inv = run(wake, app(), ev=ev)
        assert response["statusCode"] == status and db.reads == [] and db.writes == [] and inv.calls == []


# --- Time admitted at each call, the forms, the body's bound -------------------------------

def clocked(wake, item, intent=None, ev=None, spend=None):
    """handle_live on a clock that making a client can spend: `spend` maps reader, writer or invoker to the seconds that
    are left once it has made its client (the factories run BEFORE the time they leave is checked)."""
    db, inv, left = Dynamo(item, intent), Lambda(), {"now": 30.0}

    def made(name, client):
        def factory():
            if spend and name in spend:
                left["now"] = spend[name]
            return client
        return factory
    response, log = wake.handle_live(ev or event(), made("reader", db), made("writer", db), made("invoker", inv), NOW,
                                     lambda: PAGE.read_text(), lambda: left["now"])
    return response, log, db, inv


def test_a_reader_that_spends_the_time_reads_nothing_and_answers_500(wake):
    response, log, db, inv = clocked(wake, app(phase="asleep"), ev=post(), spend={"reader": 1.0})
    assert response["statusCode"] == 500 and log["error"] == "no time left" and db.reads == [] and db.writes == [] and inv.calls == []


def test_a_first_read_that_leaves_too_little_for_the_second_begins_no_second_read(wake):
    response, log, db, inv = run(wake, app(phase="asleep"), ev=post(), left=times(30, wake.READ_ALLOWANCE))
    assert response["statusCode"] == 500 and log["error"] == "no time left" and len(db.reads) == 1 and db.writes == [] and inv.calls == []


def test_a_writer_that_spends_the_time_sends_no_add_and_asks_again(wake):
    response, log, db, inv = clocked(wake, app(phase="asleep"), ev=post(), spend={"writer": 1.0})
    assert answer(response)[1]["asked"] is False and log["add"] == "no time left" and db.writes == [] and inv.calls == []


def test_an_invoker_that_spends_the_time_skips_the_nudge_and_keeps_the_add(wake):
    response, log, db, inv = clocked(wake, app(phase="asleep"), ev=post(), spend={"invoker": 1.0})
    assert answer(response)[1]["asked"] is True and len(db.writes) == 1 and inv.calls == [] and log["nudge"].startswith("skipped")


def owned(state, tasks=None):
    """The item app with a fresh positive record and the owner's state exactly as given: a member can be absent. `tasks`
    replaces the record's observed tasks."""
    item = record(at=NOW)
    if tasks is not None:
        dry = rec.plain(item["dry_run"])
        dry["observed"]["tasks"] = tasks
        item["dry_run"] = rec.typed(dry)
    item.update({"owner": {"S": json.dumps(state)}, "owner_version": {"N": "7"},
                 "origin_journal": {"S": json.dumps({"active": {"epoch": EPOCH}})}, "origin_version": {"N": "3"}})
    return item


def bare(phase="awake", **more):
    return dict({"epoch": EPOCH, "phase": phase, "task": TASK, "definition": TD, "address": ADDRESS, "wake": {"pending": 0, "served": 0}}, **more)


def test_only_an_absent_wake_takes_its_default(wake):
    state = bare("asleep")
    del state["wake"]
    response, log, db, inv = run(wake, owned(state), ev=post())
    assert answer(response)[1]["asked"] is True and len(db.writes) == 1                       # absent: served 0, the wake is asked


@pytest.mark.parametrize("value", [None, [], [0, 0], {"pending": 0}, {"served": 0}, {"pending": 0, "served": -1},
                                   {"pending": 0, "served": True}, {"pending": "0", "served": 0}, 0])
def test_a_present_wake_of_another_form_is_unreadable_and_nothing_is_written(wake, value):
    response, log, db, inv = run(wake, owned(bare("asleep", wake=value)), ev=post())
    assert answer(response)[1] == {"state": "unknown", "since": None, "expected_seconds": 90, "asked": False}
    assert log["why"] == "the owner's wake is not a mapping of whole numbers" and db.writes == [] and inv.calls == []


@pytest.mark.parametrize("owner_less, task", [
    (("task", "definition"), {}),                                                # nothing on either side
    ((), {}), (("task",), {"arn": TASK, "revision": TD, "address": RECORDED}),
    (("definition",), {"arn": TASK, "revision": TD, "address": RECORDED}), ((), {"arn": TASK, "address": RECORDED}),
    ((), {"revision": TD, "address": RECORDED}), ((), {"arn": "", "revision": TD, "address": RECORDED}),
    ((), {"arn": TASK, "revision": "", "address": RECORDED}),
])
def test_equal_absences_are_no_identity_and_never_awake(wake, owner_less, task):
    state = {k: v for k, v in bare("awake").items() if k not in owner_less}
    response, log, db, _ = run(wake, owned(state, tasks=[task]))
    assert answer(response)[1]["state"] == "unknown" and log["why"].startswith("the owner is awake, and its bound task or the record's one task") and db.writes == []


def test_empty_texts_on_both_sides_are_no_identity(wake):
    for empty in ({"task": ""}, {"definition": ""}):
        side = {"arn": "" if "task" in empty else TASK, "revision": "" if "definition" in empty else TD, "address": RECORDED}
        response, log, _, _ = run(wake, owned(bare("awake", **empty), tasks=[side]))
        assert answer(response)[1]["state"] == "unknown", empty
    response, log, _, _ = run(wake, owned(bare("awake"), tasks=[{"arn": TASK, "revision": TD, "address": RECORDED}]))
    assert answer(response)[1]["state"] == "awake"                                            # the whole identity matches


def test_a_body_text_beyond_the_bound_is_never_decoded(wake, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a body beyond the bound was decoded")
    monkeypatch.setattr(wake.base64, "b64decode", refuse)
    long = event("POST", "/_wake", body="QUFB" * 23, isBase64Encoded=True, headers={"X-Amz-Content-Sha256": HASH})   # 92 > 88
    response, log, db, inv = run(wake, app(phase="asleep"), ev=long)
    assert answer(response)[1]["asked"] is False and db.writes == [] and inv.calls == []
    plain = event("POST", "/_wake", body=BODY.decode() + " " * 50, isBase64Encoded=False, headers={"X-Amz-Content-Sha256": HASH})
    assert run(wake, app(phase="asleep"), ev=plain)[2].writes == []

    class Loud(str):                                     # a text that must not be encoded: it is beyond the bound
        def encode(self, *args, **kwargs):
            raise AssertionError("a body beyond the bound was encoded")
    loud = event("POST", "/_wake", body=Loud(BODY.decode() + " " * 50), isBase64Encoded=False, headers={"X-Amz-Content-Sha256": HASH})
    assert run(wake, app(phase="asleep"), ev=loud)[2].writes == []
