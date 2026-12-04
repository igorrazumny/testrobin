"""REQ-594 step 6 part 4 (b), b2.3a: make owner ARGS="--receipt FILE" (TC-REQ-594-84; the adapter's contract, section 6
point 5, v .16). The command runs against boto3's real Lambda client under botocore's Stubber, so the request it sends
and the answers it reads have the service's own shapes; a timeout is a client of its own that raises."""
import importlib.util
import io
import json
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


@pytest.mark.parametrize("argv", [[], ["--receipt"], ["--receipt", "a", "b"], ["--live"], ["--activate"]])
def test_other_arguments_and_modes_not_built_send_nothing(capsys, argv):
    assert cli.main(argv, client=Untouchable()) == 1


# --- --status (the contract's section 7, v .16): reads only, says what it cannot read, labels persisted observations ---

APP = {"pk": {"S": "app"}}
INTENT = {"pk": {"S": "intent#live"}}
STATE = {"epoch": "e" * 32, "phase": "proving", "route": "alb", "task": "arn:t", "definition": "arn:d", "address": "10.0.0.1",
         "gate": {"state": "closed", "seq": 4}, "wake": {"pending": 2, "served": 0}, "back_seen": 7, "sleep_seen": 7,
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
    assert "ownership:   INACTIVE" in out and "reservation: 1" in out and '"wake": 0' in out and "activation attempts recorded: 0" in out and "as make origin shows it" in out


def test_status_on_a_coherent_owner_labels_persisted_observations_and_ages_from_their_source(capsys, record):
    record.write_text('{"epoch": "x"}\n{"epoch": "y"}\n')
    intent = {"pk": {"S": "intent#live"}, "wake_pending": {"N": "2"}}
    assert cli.status(readers_for(typed(STATE, JOURNAL), intent), journal=lambda: [], now=2000) == 0
    out = capsys.readouterr().out
    assert "ACTIVE: epoch " + "e" * 32 + ", phase proving, owner_version 3, journal version 25" in out and "persisted observation, not a current reading" in out
    assert "goal wake since 1000 s ago" in out and "started (500 s ago)" in out and "pending 2, served 0; back_seen 7, sleep_seen 7" in out
    assert "activation attempts recorded: 2; the last: {\"epoch\": \"y\"}" in out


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
