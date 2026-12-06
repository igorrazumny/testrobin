"""REQ-594 step 6 part 4 (b), b2.3a: make owner ARGS="--receipt FILE" (TC-REQ-594-84; the adapter's contract, section 6
point 5, v .16). The command runs against boto3's real Lambda client under botocore's Stubber, so the request it sends
and the answers it reads have the service's own shapes; a timeout is a client of its own that raises."""
import importlib.util
import inspect
import io
import json
import types
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ReadTimeoutError
from botocore.response import StreamingBody
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("owner_cli_under_test", ROOT / "deploy" / "aws" / "owner_cli.py")
cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cli)

COUNT = {"op": "op-1", "kind": "scale", "outcome": "accepted", "detail": "the service took the count"}
NAME = {"claim": "c-1", "outcome": "accepted", "detail": "/change/C1"}
SEEN = {"stop": "op-2", "kind": "seen", "tasks": ["arn:aws:ecs:us-east-2:123456789012:task/testrobin/0123456789abcdef0123456789abcdef"]}


NO_KEYS = {"aws_access_key_id": "none", "aws_secret_access_key": "none"}      # placeholders: the Stubber answers, nothing is sent


def client():
    return boto3.client("lambda", region_name="us-east-2", **NO_KEYS)


def answer(**more):
    body = json.dumps(dict({"phase": "awake", "state": "idle", "text": "nothing to do", "steps": 2, "ended": None}, **more)).encode()
    return {"StatusCode": 200, "ExecutedVersion": "$LATEST", "Payload": StreamingBody(io.BytesIO(body), len(body))}


def stubbed(response, receipt, error=None):
    c = client()
    stub = Stubber(c)
    expected = {"FunctionName": "testrobin-owner", "InvocationType": "RequestResponse", "Payload": json.dumps({"receipt": receipt}).encode()}
    if error:
        stub.add_client_error("invoke", service_error_code=error, http_status_code=429, expected_params=expected)
    else:
        stub.add_response("invoke", response, expected)
    stub.activate()
    return c, stub


def write(tmp_path, receipt):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt) if not isinstance(receipt, str) else receipt)
    return path


class Untouchable:
    def __getattr__(self, name):
        raise AssertionError("AWS was asked before the file was validated: " + name)


@pytest.mark.parametrize("receipt", [COUNT, NAME, SEEN])
@pytest.mark.parametrize("state", ["recorded", "stale"])
def test_a_receipt_of_each_shape_handed_in_and_answered_final_succeeds(tmp_path, capsys, receipt, state):
    path = write(tmp_path, receipt)
    c, stub = stubbed(answer(handed={"state": state, "text": "the owner's words"}), receipt)
    assert cli.main(["--receipt", str(path)], client=c) == 0
    stub.assert_no_pending_responses()
    assert f"the owner answered for this receipt: {state}" in capsys.readouterr().out and path.exists()


@pytest.mark.parametrize("body", [
    {}, {"handed": None}, {"handed": {"state": "receipt-unsaved"}}, {"handed": {"state": "stopped"}}, {"handed": "recorded"},
    {"state": "recorded"}, {"stale": [COUNT]}, {"state": "stale", "stale": [COUNT], "handed": {"state": "pending"}}])
def test_an_answer_that_does_not_say_this_receipt_is_final_is_no_success(tmp_path, capsys, body):
    """The top-level state is the last step's and `stale` can name another receipt: neither is this one's disposition."""
    path = write(tmp_path, COUNT)
    c, _ = stubbed(answer(**body), COUNT)
    assert cli.main(["--receipt", str(path)], client=c) == 1
    assert "the file stays where it is" in capsys.readouterr().out and path.exists()


def test_a_function_error_is_no_success_even_with_a_final_word(tmp_path, capsys):
    path = write(tmp_path, COUNT)
    c, _ = stubbed(dict(answer(handed={"state": "recorded"}), FunctionError="Unhandled"), COUNT)
    assert cli.main(["--receipt", str(path)], client=c) == 1
    assert "the function failed (Unhandled)" in capsys.readouterr().out


def test_a_refused_invocation_says_the_function_did_not_run(tmp_path, capsys):
    path = write(tmp_path, COUNT)
    c, _ = stubbed(None, COUNT, error="TooManyRequestsException")
    assert cli.main(["--receipt", str(path)], client=c) == 1
    assert "was not invoked (TooManyRequestsException)" in capsys.readouterr().out and path.exists()


def test_a_timeout_is_not_known_and_is_never_invoked_again(tmp_path, capsys):
    path = write(tmp_path, NAME)

    class TimesOut:
        calls = 0

        def invoke(self, **asked):
            TimesOut.calls += 1
            raise ReadTimeoutError(endpoint_url="https://lambda.us-east-2.amazonaws.com")

    assert cli.main(["--receipt", str(path)], client=TimesOut()) == 1
    assert TimesOut.calls == 1 and "NOT KNOWN" in capsys.readouterr().out and path.exists()


@pytest.mark.parametrize("content", ["not json", json.dumps({"op": "x"}), json.dumps(dict(COUNT, kind="other")), json.dumps(dict(SEEN, tasks=[])), json.dumps([COUNT])])
def test_a_file_of_none_of_the_three_shapes_is_refused_before_any_call(tmp_path, capsys, content):
    path = write(tmp_path, content)
    assert cli.main(["--receipt", str(path)], client=Untouchable()) == 1
    assert "REFUSED, nothing was sent" in capsys.readouterr().out


def test_a_missing_file_is_refused_before_any_call(tmp_path, capsys):
    assert cli.main(["--receipt", str(tmp_path / "absent.json")], client=Untouchable()) == 1
    assert "REFUSED, nothing was sent" in capsys.readouterr().out


def test_the_invoking_client_waits_longer_than_the_function_may_run_and_tries_once():
    c = cli.invoker()
    assert c.meta.config.read_timeout > 300 and c.meta.config.retries.get("total_max_attempts") == 1 and c.meta.region_name == "us-east-2"


@pytest.mark.parametrize("argv", [[], ["--receipt"], ["--receipt", "a", "b"], ["--live"], ["--activate", "now"], ["--status", "--activate"]])
def test_other_arguments_send_nothing(capsys, argv):
    assert cli.main(argv, client=Untouchable()) == 1


# --- --status (the contract's section 7, v .16): reads only, says what it cannot read, labels persisted observations ---

APP = {"pk": {"S": "app"}}
INTENT = {"pk": {"S": "intent#live"}}
STATE = {"epoch": "e" * 32, "phase": "proving", "route": "alb", "task": "arn:t", "definition": "arn:d", "address": "10.0.0.1",
         "gate": {"admission": "closed", "seq": 4}, "wake": {"pending": 2, "served": 0}, "back_seen": 7, "sleep_seen": 7,
         "goal": {"kind": "wake", "since": 1000}, "done": [{"what": "started", "at": 1500}]}
JOURNAL = {"handover": {"id": "a" * 32}, "owner": "a" * 32, "active": {"epoch": "e" * 32, "at": 900}}


def typed(owner=None, journal=None):
    item = dict(APP)
    if owner is not None:
        item.update(owner={"S": json.dumps(owner)}, owner_version={"N": "3"})
    if journal is not None:
        item.update(origin_journal={"S": json.dumps(journal)}, origin_version={"N": "25"})
    return item


def readers_for(app=None, intent=None, reserved=1, app_error=None, reserved_error=None):
    ddb = boto3.client("dynamodb", region_name="us-east-2", **NO_KEYS)
    lam = client()
    d, l = Stubber(ddb), Stubber(lam)
    if app_error:
        d.add_client_error("get_item", service_error_code=app_error, expected_params={"TableName": "testrobin-lifecycle", "Key": APP, "ConsistentRead": True})
    else:
        d.add_response("get_item", {"Item": app} if app else {}, {"TableName": "testrobin-lifecycle", "Key": APP, "ConsistentRead": True})
    d.add_response("get_item", {"Item": intent} if intent else {}, {"TableName": "testrobin-lifecycle", "Key": INTENT, "ConsistentRead": True})
    if reserved_error:
        l.add_client_error("get_function_concurrency", service_error_code=reserved_error)
    else:
        l.add_response("get_function_concurrency", {"ReservedConcurrentExecutions": reserved} if reserved is not None else {}, {"FunctionName": "testrobin-owner"})
    d.activate(), l.activate()
    return {"dynamodb": ddb, "lambda": lam}


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "EPOCHS", tmp_path / "owner_epochs.jsonl")
    return tmp_path / "owner_epochs.jsonl"


def test_status_on_an_item_without_owner_reads_and_says_inactive(capsys, record):
    assert cli.main(["--status"], clients=readers_for(typed(journal={"handover": {"id": "a" * 32}})), journal=lambda: ["journal: as make origin shows it"]) == 0
    out = capsys.readouterr().out
    assert "ownership:   INACTIVE" in out and "reservation: 1" in out and '"wake": 0' in out and "activation attempts in this machine's local record (unfiltered, not attributed to an account or function): 0" in out and "as make origin shows it" in out


def test_status_on_a_coherent_owner_labels_persisted_observations_and_ages_from_their_source(capsys, record):
    record.write_text('{"epoch": "x"}\n{"epoch": "y"}\n')
    intent = {"pk": {"S": "intent#live"}, "wake_pending": {"N": "2"}}
    assert cli.status(readers_for(typed(STATE, JOURNAL), intent), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "ACTIVE: epoch " + "e" * 32 + ", phase proving, owner_version 3, journal version 25" in out and "persisted observation, not a current reading" in out
    assert "goal wake since 1000 s ago" in out and "started (500 s ago)" in out and "wake:        pending 2, served 0\n" in out
    for line in ("route:       alb, generation 0; goal wake since", "token:       none", "route work:  none", "leaving:     none", "witness:     none",
                 "back done:   none", "halt:        none", "seen:        sleep 7; direct 0, commit 0, leave 0, back 7, retry 0"):      # 4b's members by the migration
        assert line in out, line
    assert "activation attempts in this machine's local record (unfiltered, not attributed to an account or function): 2; the last: {\"epoch\": \"y\"}" in out
    assert "bound:       task arn:t, definition arn:d, address 10.0.0.1, start None" in out and "cycle:       none" in out
    assert "open:        nothing" in out and "held:        nothing" in out and "affected:" not in out and "deadline:" not in out


@pytest.mark.parametrize("app, error", [(typed(STATE), None), (typed(journal=JOURNAL), None), (typed(dict(STATE, epoch="f" * 32), JOURNAL), None), (None, "ProvisionedThroughputExceededException")])
def test_status_says_an_item_it_cannot_read_as_one_activation_unreadable_never_inactive(capsys, record, app, error):
    assert cli.status(readers_for(app, app_error=error), journal=lambda: []) == 1
    out = capsys.readouterr().out
    assert "ownership:   UNREADABLE" in out and "INACTIVE" not in out and "reservation: 1" in out      # the other parts are still read and shown


@pytest.mark.parametrize("intent, reserved_error, journal_fails", [
    ({"pk": {"S": "intent#live"}, "wake_pending": {"S": "two"}}, None, False), (None, "ServiceException", False), (None, None, True)])
def test_status_says_each_part_it_cannot_read_and_ends_with_1(capsys, record, intent, reserved_error, journal_fails):
    def journal():
        if journal_fails:
            raise RuntimeError("the name servers did not answer")
        return []
    assert cli.status(readers_for(typed(), intent, reserved_error=reserved_error), journal=journal) == 1
    assert "UNREADABLE" in capsys.readouterr().out


# --- the rest of section 7: what the owner waits for, the open operation's and the stop's ages, the journal's own view ---

OWNER = cli.load("owner")


def test_every_phase_of_the_owner_has_its_plain_words():
    # and `updating`, the phase only an operator's code update writes (the owner's contract, 4c), which the owner does not know
    assert set(cli.WAITS) == set(OWNER.PHASES) | {"updating"} and all(waits and can for waits, can in cli.WAITS.values())


@pytest.mark.parametrize("phase", OWNER.PHASES)
def test_status_says_in_every_phase_what_the_owner_waits_for_and_what_an_operator_can_do(capsys, record, phase):
    assert cli.status(readers_for(typed(dict(STATE, phase=phase), JOURNAL)), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert f"phase {phase}," in out and f"waits for:   {cli.WAITS[phase][0]}\noperator:    {cli.WAITS[phase][1]}" in out


def test_status_shows_an_unanswered_change_of_the_task_count_with_its_age_and_the_one_way_out(capsys, record):
    op = {"id": "op-9", "kind": "scale", "count": 0, "outcome": "unknown", "from": "waiting", "to": "stopping", "at": 1200, "detail": "read timeout"}
    why = "the change of the task count to 0 was sent and not answered; no count that reads as asked settles it"
    assert cli.status(readers_for(typed(dict(STATE, phase="unresolved", open=op, why=why), JOURNAL)), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "open:        scale op-9: the task count 0, outcome unknown, journalled 800 s ago" in out and f"why:         {why}" in out
    assert "has no recorded terminal answer (unknown: sent and not answered): only its own receipt settles it" in out
    assert 'hand it in with make owner ARGS="--receipt FILE"; no switch clears an unknown' in out


def test_status_shows_the_tasks_seen_during_an_accepted_stop_with_the_stops_age(capsys, record):
    op = {"id": "op-7", "kind": "scale", "count": 0, "outcome": "accepted", "from": "waiting", "to": "stopping", "at": 1700}
    state = dict(STATE, phase="stopping", open=op, affected=["arn:t2", "arn:t3"], cycle={"kind": "sleep", "seq": 3, "began": 1400})
    assert cli.status(readers_for(typed(state, JOURNAL)), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "affected:    2 task(s) seen while the accepted stop completes: arn:t2, arn:t3; the stop op-7 was journalled 300 s ago" in out
    assert "cycle:       sleep (intent 3), began 600 s ago" in out and "open:        scale op-7: the task count 0, outcome accepted, journalled 300 s ago" in out


def test_status_shows_an_open_gate_command_and_invents_no_age_for_it(capsys, record):
    commands = [{"task": "arn:t", "start": "s-1", "admission": "closed", "seq": 5}, {"task": "arn:t", "start": "s-1", "admission": "open", "seq": 6}]
    state = dict(STATE, phase="reopening", open={"id": "g-1", "kind": "gate", "commands": commands})
    assert cli.status(readers_for(typed(state, JOURNAL)), journal=lambda: [], now=2000) == 0
    shown = [line for line in capsys.readouterr().out.splitlines() if line.startswith("open:")]
    assert shown == ["open:        gate g-1: 2 command(s), the last open with seq 6, not confirmed; no time is kept for it"]


@pytest.mark.parametrize("deadline, said", [(2100, "in 100 s"), (1950, "passed 50 s ago"), (2000.0, "passed 0 s ago")])
def test_status_shows_when_the_wait_after_parking_ends(capsys, record, deadline, said):
    assert cli.status(readers_for(typed(dict(STATE, phase="waiting", deadline=deadline), JOURNAL)), journal=lambda: [], now=2000) == 0
    assert f"deadline:    {said}; then the stop is sent" in capsys.readouterr().out


E32 = "e" * 32


def test_status_shows_the_routes_members_a_halt_under_leaving_and_its_one_way_out(capsys, record):
    """The owner's contract 4b (v .17): the route, its generation, the work and the leave under way, the halt with the
    retry it followed, back_done as history, and the watermarks; under leaving only the edge tool's retry takes it up."""
    state = dict(STATE, phase="halted", route="leaving", route_gen=2, leave_seen=5, retry_seen=6, goal=None, why="the service refused the task count 1",
                 leaving={"seq": 5, "gen": 2, "epoch": E32, "since": 1200, "retry": 6}, route_work={"purpose": "leave", "seq": 5, "gen": 2, "epoch": E32},
                 halt={"kind": "count-refused", "count": 1, "op": "op-4", "at": 1900, "after": 6},
                 back_done={"seq": 3, "gen": 1, "epoch": E32, "task": "arn:t0", "start": "s-0", "at": 1000})
    assert cli.status(readers_for(typed(state, JOURNAL)), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    for line in ("route:       leaving, generation 2; no goal", "token:       none", "route work:  leave 5, generation 2",
                 "leaving:     the leave 5, generation 2, since 800 s ago; the last retry taken 6", "witness:     none",
                 "back done:   the back 3 (generation 1) for task arn:t0, 1000 s ago; history, not a reading that the app is up",
                 "halt:        count-refused (the count 1) of op-4, after the retry 6, 100 s ago",
                 "seen:        sleep 7; direct 0, commit 0, leave 5, back 7, retry 6", f"operator:    {cli.WAITS['halted'][1]}"):
        assert line in out, line
    assert '--to-alb --retry' in cli.WAITS["halted"][1]


def test_status_shows_the_token_under_route_direct_and_the_witness_of_a_completed_leave(capsys, record):
    token = {"epoch": E32, "gen": 0, "seq": 2, "task": "arn:t", "start": "s-1", "definition": "arn:d", "address": "10.0.0.1",
             "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}}
    assert cli.status(readers_for(typed(dict(STATE, phase="awake", start="s-1", route="direct", prepared=token, direct_seen=2, commit_seen=3, goal=None), JOURNAL)),
                      journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "route:       direct, generation 0; no goal" in out and "token:       of the direct 2, generation 0: task arn:t, start s-1, address 10.0.0.1" in out
    left = {"seq": 4, "gen": 1, "epoch": E32, "task": "arn:t", "start": "s-1", "definition": "arn:d", "address": "10.0.0.1", "at": 1990,
            "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}}
    state = dict(STATE, phase="awake", start="s-1", route="leaving", route_gen=1, leave_seen=4, goal=None, left=left,
                 leaving={"seq": 4, "gen": 1, "epoch": E32, "since": 1900, "retry": 0})
    assert cli.status(readers_for(typed(state, JOURNAL)), journal=lambda: [], now=2000) == 0
    assert "witness:     the leave 4 completed (generation 1) for task arn:t, start s-1, 10 s ago" in capsys.readouterr().out


def test_status_names_a_held_receipt_of_the_name(capsys, record):
    held = {"claim": "c" * 32, "outcome": "unanswered", "detail": "the write was not answered"}
    assert cli.status(readers_for(typed(dict(STATE, phase="publishing", held=held), JOURNAL)), journal=lambda: [], now=2000) == 0
    assert f"held:        the mover's receipt for claim {'c' * 32}, outcome unanswered; it is handed in first at the next step" in capsys.readouterr().out


@pytest.mark.parametrize("phase", ["dozing", "Awake"])
def test_a_phase_the_owner_does_not_know_is_shown_with_what_it_waits_for_unreadable(capsys, record, phase):
    assert cli.status(readers_for(typed(dict(STATE, phase=phase), JOURNAL)), journal=lambda: [], now=2000) == 1
    out = capsys.readouterr().out
    assert "bound:       task arn:t" in out and f"waits for:   UNREADABLE: the phase {phase!r} is none the owner knows" in out


@pytest.mark.parametrize("more", [{"held": {"claim": "c" * 32, "outcome": "unanswered"}},
                                  {"open": {"id": "op", "kind": "scale", "count": 1, "outcome": "dispatching", "at": 1500}}])
def test_an_unknown_phase_is_unreadable_also_when_a_held_receipt_or_a_barrier_would_say_more(capsys, record, more):
    assert cli.status(readers_for(typed(dict(STATE, phase="dozing", **more), JOURNAL)), journal=lambda: [], now=2000) == 1
    assert "waits for:   UNREADABLE: the phase 'dozing' is none the owner knows" in capsys.readouterr().out


def test_an_unresolved_phase_without_its_open_change_says_how_to_hand_in_the_receipt(capsys, record):
    assert cli.status(readers_for(typed(dict(STATE, phase="unresolved"), JOURNAL)), journal=lambda: [], now=2000) == 0
    assert "operator:    hand in that change's receipt from the function's log with make owner ARGS=\"--receipt FILE\"" in capsys.readouterr().out


TOKEN = {"epoch": "e", "gen": 0, "seq": 1, "task": "arn:t", "start": "s", "definition": "d", "address": "a", "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}}
LEFT = {"seq": 1, "gen": 1, "epoch": "e", "task": "arn:t", "start": "s", "definition": "d", "address": "a", "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}, "at": 1}


def less(member, key):
    return {name: value for name, value in member.items() if name != key}


@pytest.mark.parametrize("more", [{"open": "op-1"}, {"open": {"id": "g", "kind": "gate", "commands": []}}, {"open": {"id": "x", "kind": "repair"}},
                                  {"affected": [1]}, {"done": ["started"]}, {"held": "c"}, {"cycle": {"seq": 3}},
                                  # what formatting alone would have shown as a value, and times that are not finite
                                  {"open": []}, {"wake": {"pending": "two", "served": 0}}, {"affected": "arn:t2"}, {"deadline": "soon"}, {"deadline": float("inf")},
                                  {"open": {"id": "op", "kind": "scale", "count": 0, "outcome": "accepted", "at": float("inf")}},
                                  {"open": {"id": "op", "kind": "scale", "count": 0, "outcome": "accepted", "at": float("nan")}},
                                  {"open": {"id": "op", "kind": "scale", "count": True, "outcome": "accepted", "at": 1}},
                                  {"open": {"id": "g", "kind": "gate", "commands": [{"admission": "half", "seq": 3}]}},
                                  {"cycle": {"kind": "sleep", "began": float("inf")}}, {"goal": {"kind": "wake", "since": "x"}},
                                  {"wake": {"pending": 1, "served": -1}}, {"held": {"outcome": "unanswered"}}, {"done": [{"what": "started", "at": "x"}]},
                                  {"back_seen": "7"}, {"sleep_seen": -1}, {"route": 5},
                                  # the precisions of its design answer (20:35Z): the phase, the bound fields, why, the gate, the persisted outcomes
                                  {"phase": 7}, {"phase": None}, {"phase": [1]}, {"phase": ""}, {"task": 5}, {"definition": ["d"]}, {"address": ""}, {"start": False},
                                  {"why": 0}, {"gate": {"state": "closed", "seq": 4}}, {"gate": {"admission": "shut", "seq": 4}}, {"gate": {"admission": "open", "seq": True}},
                                  {"gate": []}, {"route": ""}, {"open": {"id": "op", "kind": "scale", "count": 0, "outcome": "refused", "at": 1}},
                                  {"open": {"id": "", "kind": "scale", "count": 0, "outcome": "accepted", "at": 1}}, {"wake": 0}, {"cycle": False}, {"done": ""},
                                  {"affected": {}}, {"held": False}, {"back_seen": True}, {"open": {"id": "g", "kind": "gate", "commands": [{"admission": "open", "seq": False}]}},
                                  # part 5 (4b, v .17): the route's members, by the owner's own validation and what --status renders of them
                                  {"route": "sideways"}, {"route_gen": -1}, {"leave_seen": True}, {"route": "direct", "prepared": {"gen": 0}},
                                  {"prepared": {"epoch": "e", "gen": 0, "seq": 1, "task": "arn:t", "start": "s", "definition": "d", "address": "a"}},
                                  {"route": "direct", "prepared": {"epoch": "e", "gen": 0, "seq": 1, "task": 5, "start": "s", "definition": "d", "address": "a"}},
                                  {"leaving": {"seq": 1, "gen": 1, "epoch": "e", "since": 1, "retry": 0}},
                                  {"route": "leaving", "leaving": {"seq": 1, "gen": 1, "epoch": "e", "retry": 0}},
                                  {"route": "leaving", "leaving": {"seq": 1, "gen": 1, "epoch": "e", "since": float("inf"), "retry": 0}},
                                  {"halt": {"kind": "count-refused", "count": 1, "op": "op", "at": 1, "after": 0}},
                                  {"phase": "halted", "halt": {"kind": "count-refused", "count": 2, "op": "op", "at": 1, "after": 0}},
                                  {"left": {"seq": 1, "gen": 1, "epoch": "e", "task": "arn:t", "start": "s", "at": "x"}},
                                  {"route_work": {"purpose": "dance", "seq": 1, "gen": 0, "epoch": "e"}},
                                  # v .19: every member in its WHOLE form, by the owner's one validator
                                  {"route": "direct", "prepared": less(TOKEN, "seq")}, {"route": "direct", "prepared": less(TOKEN, "task")},
                                  {"route": "direct", "prepared": less(TOKEN, "name")}, {"route": "direct", "prepared": dict(TOKEN, seq=True)},
                                  {"route": "direct", "prepared": dict(TOKEN, gen=float("nan"))}, {"route": "direct", "prepared": dict(TOKEN, name=dict(TOKEN["name"], revision=True))},
                                  {"route": "leaving", "route_gen": 1, "leaving": {"seq": 1, "gen": 1, "epoch": "e", "since": 10 ** 400, "retry": 0}},
                                  {"route": "leaving", "route_gen": 1, "leaving": {"seq": 1, "gen": 1, "epoch": "e", "since": 1, "retry": 0}, "left": less(LEFT, "name")},
                                  {"route": "leaving", "route_gen": 1, "leaving": {"seq": 1, "gen": 1, "epoch": "e", "since": 1, "retry": 0}, "left": dict(LEFT, at=float("inf"))},
                                  {"back_done": {"seq": 1, "gen": 1, "epoch": "e", "task": "arn:t", "start": "s", "at": float("nan")}},
                                  {"phase": "halted", "halt": {"kind": "not-adoptable", "count": 1, "op": "op", "at": 1, "after": 0}},
                                  {"goal": {"kind": "back", "seq": 2, "epoch": "e", "since": 1}}])
def test_status_says_an_owner_state_of_another_form_as_unreadable_never_in_part(capsys, record, more):
    assert cli.status(readers_for(typed(dict(STATE, **more), JOURNAL)), journal=lambda: [], now=2000) == 1
    out = capsys.readouterr().out
    assert "ownership:   ACTIVE, and the owner's state is UNREADABLE in its form: " in out and "bound:" not in out and "reservation: 1" in out


def test_the_journal_is_make_origins_own_read_only_view_and_never_the_movers_step(monkeypatch):
    made = []

    class World:
        def __init__(self, changing=False):
            made.append(changing)

    class Mover:
        def view(self, env):
            assert isinstance(env, World)
            return ["journal: version 25"]

        def __getattr__(self, name):
            raise AssertionError("the journal's view asked the mover for " + name)

    monkeypatch.setattr(cli, "load_origin", lambda: types.SimpleNamespace(World=World, mover=Mover()))
    assert cli.journal_view() == ["journal: version 25"] and made == [False]


def test_the_journal_view_is_make_origins_own_module():
    origin = cli.load_origin()
    assert origin.mover.view.__name__ == "view" and "changing" in inspect.signature(origin.World).parameters
    assert Path(inspect.getsourcefile(origin.main)) == ROOT / "deploy" / "aws" / "origin.py"


def test_status_says_a_journal_make_origin_could_not_read_and_ends_with_1(capsys, record):
    lines = ["journal: version 25", "could not be read: the zone could not be listed"]
    assert cli.status(readers_for(typed()), journal=lambda: lines) == 1
    assert "could not be read: the zone could not be listed\njournal:     UNREADABLE (said above)" in capsys.readouterr().out


def test_the_status_readers_try_once_and_wait_briefly():
    for name, c in cli.readers().items():
        assert c.meta.service_model.service_name == name and c.meta.region_name == "us-east-2"
        assert c.meta.config.retries.get("total_max_attempts") == 1 and c.meta.config.read_timeout <= 10 and c.meta.config.connect_timeout <= 5


# --- further cases of this suite ---

import copy

from botocore.exceptions import IncompleteReadError


@pytest.mark.parametrize("kind", ["truncated", "timeout"])
def test_an_answer_whose_body_does_not_arrive_whole_is_not_known_and_never_invoked_again(tmp_path, capsys, kind):
    """invoke() returned, and its body's read failed: the function ran, and what the owner did is not known."""
    path = write(tmp_path, COUNT)
    original = path.read_bytes()
    raw = json.dumps({"handed": {"state": "recorded", "text": "kept"}}).encode()

    class Broken:
        def read(self, *args):
            raise ReadTimeoutError(endpoint_url="https://lambda.us-east-2.amazonaws.com")
    payload = StreamingBody(io.BytesIO(raw[:len(raw) // 2]), len(raw)) if kind == "truncated" else Broken()
    c, stub = stubbed({"StatusCode": 200, "ExecutedVersion": "$LATEST", "Payload": payload}, COUNT)
    assert cli.main(["--receipt", str(path)], client=c) == 1
    stub.assert_no_pending_responses()
    out = capsys.readouterr().out
    assert "did not arrive whole" in out and "NOT KNOWN" in out and "not invoked again" in out and "was not invoked" not in out
    assert path.read_bytes() == original


def test_a_function_error_whose_body_does_not_read_is_still_said_as_a_function_error(tmp_path, capsys):
    path = write(tmp_path, COUNT)
    raw = b'{"errorMessage": "boom"}'
    c, _ = stubbed({"StatusCode": 200, "FunctionError": "Unhandled", "Payload": StreamingBody(io.BytesIO(raw[:5]), len(raw))}, COUNT)
    assert cli.main(["--receipt", str(path)], client=c) == 1
    out = capsys.readouterr().out
    assert "the function failed (Unhandled), and its body could not be read (IncompleteReadError)" in out and path.exists()
    assert issubclass(IncompleteReadError, Exception)


@pytest.mark.parametrize("count, phase", [(1, "starting"), (0, "stopping")])
def test_a_change_the_real_owner_journalled_and_did_not_send_is_never_said_as_accepted(capsys, record, count, phase):
    """begin_scale journals the phase WITH its open operation before the request; a process can end right there."""
    owner, stored = cli.load("owner"), []

    class Crash(BaseException):
        pass

    class Env:
        def new_id(self):
            return "the-real-claim"

        def now(self):
            return 1200

        def save(self, version, state):
            stored.append(copy.deepcopy(state))
            return "ok"

        def scale(self, count):
            raise Crash()
    with pytest.raises(Crash):
        owner.begin_scale(Env(), 3, dict(STATE, phase="asleep" if count else "waiting"), count, phase)
    state = stored[-1]
    assert (state["phase"], state["open"]["outcome"]) == (phase, "dispatching")
    assert cli.status(readers_for(typed(state, JOURNAL)), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "accepted start" not in out and "accepted stop" not in out and f"phase {phase}," in out
    assert f"the answer of the change of the task count to {count}, which has no recorded terminal answer (dispatching: journalled, and it may have been sent)" in out
    assert 'hand it in with make owner ARGS="--receipt FILE"; no switch clears an unknown' in out


def test_a_held_receipt_of_the_name_comes_before_the_phase(capsys, record):
    held = {"claim": "c" * 32, "outcome": "unanswered", "detail": "x"}
    assert cli.status(readers_for(typed(dict(STATE, phase="publishing", held=held), JOURNAL)), journal=lambda: [], now=2000) == 0
    assert "waits for:   the mover's answer for the held receipt of the name, which is handed in first at every step" in capsys.readouterr().out


def test_an_accepted_stop_keeps_the_words_of_its_phase(capsys, record):
    op = {"id": "op-7", "kind": "scale", "count": 0, "outcome": "accepted", "from": "waiting", "to": "stopping", "at": 1700}
    assert cli.status(readers_for(typed(dict(STATE, phase="stopping", open=op), JOURNAL)), journal=lambda: [], now=2000) == 0
    assert f"waits for:   {cli.WAITS['stopping'][0]}" in capsys.readouterr().out


def test_the_real_origin_views_own_failure_line_is_detected(capsys, record):
    """The integration contract of the journal's failure line (decision 4): make origin's REAL view, given a reading
    that raises its Unreadable, says it in a line, and --status says the journal UNREADABLE and ends with 1."""
    origin = cli.load_origin()

    class Bad:
        def load(self):
            raise origin.Unreadable("controlled journal failure")
    assert cli.status(readers_for(typed(STATE, JOURNAL)), journal=lambda: origin.mover.view(Bad()), now=2000) == 1
    assert "could not be read: controlled journal failure\njournal:     UNREADABLE (said above)" in capsys.readouterr().out


# --- a time no float holds; an attempts' record that does not decode ---

HUGE = 10 ** 400            # valid JSON in the owner's string attribute, and no float


@pytest.mark.parametrize("more, said", [
    ({"phase": "stopping", "open": {"id": "op", "kind": "scale", "count": 0, "outcome": "accepted", "at": HUGE}}, "lacks its id, its count of 0 or 1, an outcome it is kept with, or a finite time"),
    ({"goal": {"kind": "wake", "since": HUGE}}, "goal is not a mapping with its kind and a finite time"),
    ({"cycle": {"kind": "sleep", "seq": 3, "began": HUGE}}, "cycle is not a mapping with its kind"), ({"deadline": HUGE}, "deadline is not a finite time"),
    ({"done": [{"what": "started", "at": HUGE}]}, "done is not a list of completed entries"), ({"deadline": 1e308}, None)])
def test_a_time_no_float_holds_is_said_unreadable_and_the_later_sections_are_still_shown(capsys, record, more, said):
    code = cli.status(readers_for(typed(dict(STATE, **more), JOURNAL)), journal=lambda: ["journal: as make origin shows it"], now=2000)
    out = capsys.readouterr().out
    assert "reservation: 1" in out and "journal: as make origin shows it" in out
    if said is None:                                   # a finite float, however far: shown, never a crash
        assert code == 0 and "deadline:    in " in out
    else:
        assert code == 1 and "UNREADABLE in its form: " in out and said in out


def test_an_attempts_record_that_does_not_decode_is_said_unreadable_untouched_and_the_journal_is_still_read(capsys, record):
    record.write_bytes(b'{"epoch": "x"}\n\xff\xfe not text\n')
    before = record.read_bytes()
    assert cli.status(readers_for(typed()), journal=lambda: ["journal: as make origin shows it"]) == 1
    out = capsys.readouterr().out
    assert "activation attempts: UNREADABLE (UnicodeDecodeError)\njournal: as make origin shows it" in out and record.read_bytes() == before


HANDED_ONLY = {"handover": {"id": "a" * 32}}      # a journal the operator's command owns: no active marker


def test_status_shows_a_bootstrap_deploys_claim_from_the_same_answer_or_says_it_unreadable(capsys, record):
    """b2.4 (the adapter's contract, section 9, v .17): --status shows the claim, its phase, time, target and outcome."""
    held = {"at": "2026-12-05T02:00:00Z", "attempt": None, "id": "c" * 32, "outcome": None, "phase": "claimed", "target": None}
    assert cli.status(readers_for(dict(typed(journal=HANDED_ONLY), deploy_claim={"S": json.dumps(held, sort_keys=True)})), journal=lambda: []) == 0
    assert "deploy claim: claimed, id " + "c" * 32 + ", acquired 2026-12-05T02:00:00Z" in capsys.readouterr().out
    assert cli.status(readers_for(typed(journal=HANDED_ONLY)), journal=lambda: []) == 0 and "deploy claim: none" in capsys.readouterr().out
    assert cli.status(readers_for(dict(typed(journal=HANDED_ONLY), deploy_claim={"S": "{"})), journal=lambda: []) == 1
    assert "deploy claim: UNREADABLE (the deploy's claim on the item is not JSON)" in capsys.readouterr().out
    assert cli.status(readers_for(None, app_error="ProvisionedThroughputExceededException"), journal=lambda: []) == 1
    assert "deploy claim: UNREADABLE (the item could not be read)" in capsys.readouterr().out
