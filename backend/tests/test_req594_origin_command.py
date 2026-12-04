"""REQ-594 clause 6, step 6 part 2: make origin (deploy/aws/origin.py), the mover's bootstrap command, TC-REQ-594-72.

The command is loaded as it is, with the real mover. The aws command is a stand-in that answers in the shapes read
live on 2026-12-01 (get-item prints nothing for a missing item and {"Item": ...} otherwise; get-parameter's
ParameterNotFound; get-change) and as the services document their writes (a failed condition, a parameter that exists,
InvalidChangeBatch). dig, the task's reading and the served-certificate check are given as functions.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ZONE, NAME, MARK = "Z0123456789EXAMPLE001", "origin.app.testrobin.ai.", "/testrobin/origin/handed-over"
SETUP = '"v=1 rev=0 owner=setup-04b930b44f77aeb0 mode=parked target=none"'
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "9c" * 16
IP, IP2 = "18.117.5.9", "3.14.15.92"
SERVERS = ["ns-170.awsdns-21.com", "ns-612.awsdns-12.net"]


def load():
    spec = importlib.util.spec_from_file_location("origin_command", ROOT / "deploy" / "aws" / "origin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


origin = load()
REAL_ONCE = origin.once                             # the command's own way to send a change, before any fixture replaces it
mover = origin.mover


def said(code, operation):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: refused\n"


class Aws:
    def __init__(self):
        self.sets = mover.pair(NAME, SETUP, None)
        self.item = {"pk": {"S": "app"}, "dry_run": {"M": {"at": {"S": "t"}}}, "dry_run_version": {"N": "7"}}
        self.params, self.calls, self.fail = {}, [], {}
        self.task, self.checked, self.check_code = (TASK, IP), None, 0
        self.status, self.follow, self.ns, self.clock, self.next_change = "INSYNC", True, None, 0.0, 1
        self.propagate()

    def propagate(self):
        self.ns = json.loads(json.dumps(self.sets))

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail and self.fail[cmd]:
            answer = self.fail[cmd].pop(0)
            if answer is not None:
                return answer
        if cmd == "route53 list-hosted-zones":
            return 0, json.dumps({"HostedZones": [{"Id": f"/hostedzone/{ZONE}", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}], "IsTruncated": False}), ""
        if cmd == "route53 get-hosted-zone":
            return 0, json.dumps({"DelegationSet": {"NameServers": SERVERS}}), ""
        if cmd == "route53 list-resource-record-sets":
            assert after("--start-record-name") == NAME
            later = [{"Name": "www.testrobin.ai.", "Type": "CNAME", "TTL": 500, "ResourceRecords": [{"Value": "d2.cloudfront.net"}]}]
            return 0, json.dumps({"ResourceRecordSets": sorted(self.sets, key=lambda s: s["Type"]) + later, "IsTruncated": False}), ""
        if cmd == "route53 change-resource-record-sets":
            assert after("--hosted-zone-id") == ZONE
            batch = json.loads(after("--change-batch"))
            deletes = [c["ResourceRecordSet"] for c in batch["Changes"] if c["Action"] == "DELETE"]
            if sorted(deletes, key=json.dumps) != sorted(self.sets, key=json.dumps):
                return said("InvalidChangeBatch", "ChangeResourceRecordSets")
            self.sets = [c["ResourceRecordSet"] for c in batch["Changes"] if c["Action"] == "CREATE"]
            if self.follow:
                self.propagate()
            self.next_change += 1
            return 0, json.dumps({"ChangeInfo": {"Id": f"/change/C{self.next_change:04d}", "Status": "PENDING", "Comment": batch["Comment"]}}), ""
        if cmd == "route53 get-change":
            return 0, json.dumps({"ChangeInfo": {"Id": after("--id"), "Status": self.status}}), ""
        if cmd == "dynamodb get-item":
            assert after("--table-name") == "testrobin-lifecycle" and json.loads(after("--key")) == {"pk": {"S": "app"}} and "--consistent-read" in args
            return 0, (json.dumps({"Item": self.item}) if self.item is not None else ""), ""
        if cmd == "dynamodb update-item":
            values = json.loads(after("--expression-attribute-values"))
            assert after("--update-expression") == "SET origin_journal = :j, origin_version = :n"
            assert after("--condition-expression") == ("origin_version = :v" if ":v" in values else
                                                        "attribute_not_exists(origin_version) AND attribute_not_exists(origin_journal)")
            assert set(values) <= {":j", ":n", ":v"} and int(values[":n"]["N"]) == int(values.get(":v", {"N": "0"})["N"]) + 1
            have = (self.item or {}).get("origin_version")
            if (":v" in values and have != values[":v"]) or (":v" not in values and (have is not None or "origin_journal" in (self.item or {}))):
                return said("ConditionalCheckFailedException", "UpdateItem")
            self.item = dict(self.item or {"pk": {"S": "app"}}, origin_journal=values[":j"], origin_version=values[":n"])
            return 0, "", ""
        if cmd == "ssm get-parameter":
            name = after("--name")
            return (0, json.dumps({"Parameter": {"Name": name, "Type": "String", "Value": self.params[name], "Version": 1}}), "") if name in self.params \
                else said("ParameterNotFound", "GetParameter")
        if cmd == "ssm put-parameter":
            assert "--no-overwrite" in args and after("--type") == "String"
            if after("--name") in self.params:
                return said("ParameterAlreadyExists", "PutParameter")
            self.params[after("--name")] = after("--value")
            return 0, json.dumps({"Version": 1, "Tier": "Standard"}), ""
        raise AssertionError(f"unexpected call: {args}")

    def dig(self, server, name=None, kind="TXT"):
        assert server in SERVERS
        return [s["ResourceRecords"][0]["Value"] for s in self.ns if s["Type"] == kind]

    def check(self, seen=None):
        self.checked = self.task
        if seen is not None and self.check_code == 0:
            seen.update(task=self.task[0], address=self.task[1])
        return self.check_code

    def journal(self):
        return json.loads(self.item["origin_journal"]["S"])

    def writes(self):
        return [c for c in self.calls if c[:2] in (["route53", "change-resource-record-sets"], ["dynamodb", "update-item"], ["ssm", "put-parameter"])]

    def sent(self):
        return [json.loads(c[c.index("--change-batch") + 1]) for c in self.calls if c[:2] == ["route53", "change-resource-record-sets"]]

    def txt(self):
        return [s["ResourceRecords"][0]["Value"] for s in self.sets if s["Type"] == "TXT"][0]

    def sleep(self, seconds):
        self.clock += seconds


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = Aws()
    monkeypatch.setattr(origin.aws_, "aws", w.aws)
    monkeypatch.setattr(origin, "once", w.aws)
    monkeypatch.setattr(origin.name_, "dig", w.dig)
    monkeypatch.setattr(origin, "task", lambda: w.task)
    monkeypatch.setattr(origin.served_, "check", w.check)
    monkeypatch.setattr(origin.time, "sleep", w.sleep)
    monkeypatch.setattr(origin.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(origin, "RECEIPTS", tmp_path)
    w.receipts = tmp_path
    return w


def go(world, capsys, *argv):
    code = origin.main(list(argv))
    return code, capsys.readouterr().out


def test_live_proves_the_task_hands_the_name_over_and_points_it_at_the_task(world, capsys):
    code, out = go(world, capsys, "--live")
    assert code == 0 and world.checked == (TASK, IP) and "  done: change 1 is confirmed (insync): the name is live at 18.117.5.9, revision 1" in out
    owner = world.journal()["owner"]
    assert world.params[MARK] == owner and world.sets == mover.pair(NAME, f'"v=1 rev=1 owner={owner} mode=live target={IP}"', IP)
    order = [" ".join(c[:2]) for c in world.writes()]
    assert order == ["dynamodb update-item", "ssm put-parameter", "dynamodb update-item", "route53 change-resource-record-sets",
                     "dynamodb update-item", "dynamodb update-item"]                       # hand-over, mark, claim, request, receipt, closing
    assert world.item["dry_run"] == {"M": {"at": {"S": "t"}}} and world.item["dry_run_version"] == {"N": "7"}      # the dry run's attributes untouched
    assert world.item["origin_version"] == {"N": "4"}


def test_park_takes_the_address_away_and_a_second_run_changes_nothing(world, capsys):
    go(world, capsys, "--live")
    code, out = go(world, capsys, "--park")
    assert code == 0 and "the name is parked, revision 2" in out and len(world.sets) == 1 and "mode=parked target=none" in world.txt()
    writes = len(world.writes())
    code, out = go(world, capsys, "--park")
    assert code == 0 and "the name is already parked, revision 2, and every name server gives it" in out and len(world.writes()) == writes


def test_status_writes_nothing(world, capsys):
    code, out = go(world, capsys, "--status")
    assert code == 0 and "empty (no hand-over yet)" in out and "hand-over mark: not there" in out and world.writes() == []
    go(world, capsys, "--live")
    writes = len(world.writes())
    code, out = go(world, capsys, "--status")
    assert code == 0 and "journal: version 4" in out and f"A TTL 60 {IP}" in out and "name server 2: TXT" in out and len(world.writes()) == writes


def test_the_state_item_missing_altogether_is_an_empty_journal(world, capsys):
    world.item = None                                  # the CLI prints nothing for an item that does not exist
    code, out = go(world, capsys, "--park")
    assert code == 0 and world.item["pk"] == {"S": "app"} and world.journal()["rev"] == 1


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "check_code", 1), "the served-certificate check was not made against the task and address read first"),
    (lambda w: setattr(w, "check", lambda seen=None: seen.update(task=TASK, address=IP2) or 0), "the served-certificate check was not made against the task and address read first"),
])
def test_live_without_a_proof_of_this_very_task_changes_nothing(world, capsys, monkeypatch, bend, why):
    bend(world)
    monkeypatch.setattr(origin.served_, "check", world.check)
    code, out = go(world, capsys, "--live")
    assert code == 1 and why in out and world.writes() == []


def test_a_task_that_changes_after_the_proof_stops_before_the_request(world, capsys, monkeypatch):
    reads = {"n": 0}

    def task():
        reads["n"] += 1
        return (TASK, IP) if reads["n"] <= 3 else (TASK.replace("9c", "8b"), IP2)     # the proof's read, then two steps, then another task
    monkeypatch.setattr(origin, "task", task)
    code, out = go(world, capsys, "--live")
    assert code == 1 and "the service's task or its address changed since the check; nothing further is sent" in out
    assert world.sent() == [] and world.sets == mover.pair(NAME, SETUP, None)


def test_a_lost_answer_is_unresolved_and_the_next_run_sends_nothing(world, capsys):
    go(world, capsys, "--park")
    world.fail["route53 change-resource-record-sets"] = [(1, "", "TimeoutExpired")]
    code, out = go(world, capsys, "--live")
    assert code == 1 and "  unresolved: change 2 was sent and not answered (TimeoutExpired)" in out and "the old state does not prove" in out
    code, out = go(world, capsys, "--park")
    assert code == 1 and "unresolved" in out and len(world.sent()) == 2       # the park, and the one request that got no answer


@pytest.mark.parametrize("code_", ["InvalidChangeBatch", "PriorRequestNotComplete", "AccessDenied"])
def test_route_53s_own_refusal_closes_the_change(world, capsys, code_):
    go(world, capsys, "--park")
    world.fail["route53 change-resource-record-sets"] = [said(code_, "ChangeResourceRecordSets")]
    code, out = go(world, capsys, "--live")
    assert code == 1 and f"  refused: Route 53 refused change 2 ({code_}); nothing was changed" in out and world.journal()["open"] is None


@pytest.mark.parametrize("answer", [said("Throttling", "ChangeResourceRecordSets"), said("InternalError", "ChangeResourceRecordSets"),
                                    said("InvalidChangeBatch", "ListResourceRecordSets"), (0, "{}", ""), (0, "not json", ""),
                                    (0, json.dumps({"ChangeInfo": {"Id": "C1"}}), "")])
def test_everything_else_is_not_a_refusal(world, capsys, answer):
    go(world, capsys, "--park")
    world.fail["route53 change-resource-record-sets"] = [answer]
    code, out = go(world, capsys, "--live")
    assert code == 1 and "  unresolved: change 2 was sent and not answered" in out and world.journal()["open"]["outcome"] == "unanswered"


def test_a_lost_condition_sends_nothing_and_an_unanswered_write_of_a_kept_claim_is_closed_as_never_sent(world, capsys):
    go(world, capsys, "--park")
    world.fail["dynamodb update-item"] = [said("ConditionalCheckFailedException", "UpdateItem")]
    code, out = go(world, capsys, "--live")
    assert code == 1 and "  conflict: another writer changed the journal first; nothing was sent" in out and len(world.sent()) == 1
    real = world.aws

    def kept_unanswered(*args):
        answer = real(*args)
        if list(args[:2]) == ["dynamodb", "update-item"] and not state.get("done"):
            state["done"] = True
            return 1, "", "TimeoutExpired"             # written, and the answer never came
        return answer
    state = {}
    origin.once = kept_unanswered
    code, out = go(world, capsys, "--live")
    assert "  never-sent: the claim's write was not answered; it was found kept and is closed as never sent" in out and len(world.sent()) == 1


def test_a_receipt_the_journal_cannot_take_is_handed_in_again_by_the_same_run(world, capsys):
    go(world, capsys, "--park")
    world.fail["dynamodb update-item"] = [None, said("InternalServerError", "UpdateItem"), said("InternalServerError", "UpdateItem")]
    code, out = go(world, capsys, "--live")
    assert code == 0 and "  receipt-unsaved: change 2: what became of its request (accepted: /change/C0003)" in out and "  recorded: the receipt of claim" in out
    assert world.journal()["done"][-1]["id"] == "/change/C0003" and list(world.receipts.iterdir()) == [] and len(world.sent()) == 2


def test_a_receipt_still_unsaved_at_the_end_is_kept_in_a_file_and_handed_in_later(world, capsys):
    go(world, capsys, "--park")
    world.fail["dynamodb update-item"] = [None] + [said("InternalServerError", "UpdateItem")] * 400
    code, out = go(world, capsys, "--live")
    files = list(world.receipts.iterdir())
    assert code == 1 and "A RECEIPT IS NOT IN THE JOURNAL. It is kept in" in out and len(files) == 1
    receipt = json.loads(files[0].read_text())
    assert receipt["outcome"] == "accepted" and receipt["detail"] == "/change/C0003" and world.journal()["open"]["outcome"] == "dispatching"
    world.fail["dynamodb update-item"] = []
    code, out = go(world, capsys, "--park")            # until it is handed in, nothing is sent
    assert code == 1 and "closed only with its receipt" in out and len(world.sent()) == 2
    code, out = go(world, capsys, "--receipt", str(files[0]))
    assert code == 0 and "  recorded: " in out and "  settled: change 2 is confirmed (insync)" in out and world.journal()["open"] is None
    code, out = go(world, capsys, "--receipt", str(files[0]))                        # handed in again: the journal holds it, and its file is left alone
    assert code == 0 and "is in the journal already" in out and files[0].exists()


def test_a_change_that_is_not_confirmed_within_the_budget_says_so_and_a_later_run_finishes_it(world, capsys):
    world.status = "PENDING"
    code, out = go(world, capsys, "--park")
    assert code == 1 and "NOT CONFIRMED: the 300 s in which this run starts a new step are over" in out and world.clock >= 300 and len(world.sent()) == 1
    world.status = "INSYNC"
    code, out = go(world, capsys, "--park")
    assert code == 0 and len(world.sent()) == 1


def test_once_the_owner_is_active_the_command_only_reads(world, capsys):
    go(world, capsys, "--park")
    journal = dict(world.journal(), active={"at": "t"})
    world.item["origin_journal"] = {"S": json.dumps(journal)}
    writes = len(world.writes())
    for argv in (["--live"], ["--park"], ["--receipt", "/nonexistent"]):
        code, out = go(world, capsys, *argv)
        assert code == 1 and "the lifecycle owner is active" in out and len(world.writes()) == writes
    assert go(world, capsys, "--status")[0] == 0


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.fail.update({"dynamodb get-item": [said("AccessDeniedException", "GetItem")]}), "the lifecycle's state item could not be read"),
    (lambda w: w.fail.update({"dynamodb get-item": [(0, "[]", "")]}), "the lifecycle's state item did not read as an item"),
    (lambda w: w.item.update(origin_version={"N": "3"}), "do not read as a version and a value"),
    (lambda w: w.item.update(origin_version={"N": "0"}, origin_journal={"S": "{}"}), "do not read as a version and a value"),
    (lambda w: w.fail.update({"ssm get-parameter": [said("AccessDeniedException", "GetParameter")]}), "the hand-over mark could not be read"),
    (lambda w: w.params.update({MARK: "f" * 32}), "the hand-over mark exists and the journal records no hand-over"),
])
def test_what_cannot_be_read_changes_nothing(world, capsys, bend, why):
    bend(world)
    code, out = go(world, capsys, "--park")
    assert code == 1 and why in out and world.sent() == []


@pytest.mark.parametrize("argv", [[], ["--status", "x"], ["--receipt"], ["--force"], ["--live", "--park"]])
def test_other_arguments_change_nothing(world, capsys, argv):
    assert origin.main(argv) == 1 and "usage: origin.py" in capsys.readouterr().err and world.calls == []


def test_the_makefile_runs_it_isolated_and_one_request_means_one_attempt():
    assert "origin:\n\tpython3 -I deploy/aws/origin.py $(ARGS)\n" in (ROOT / "Makefile").read_text()
    text = (ROOT / "deploy" / "aws" / "origin.py").read_text()
    assert 'os.environ.update(AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")' in text      # what it means when run: the last case of this file


def test_once_the_owner_becomes_active_during_a_run_nothing_more_is_written(world, capsys, monkeypatch):
    """The first reading sees no owner; the owner takes the journal while the certificate
    check runs. Every later reading of this run refuses."""
    go(world, capsys, "--park")

    def check(seen=None):
        journal = dict(world.journal(), active={"at": "t"})
        world.item.update(origin_journal={"S": json.dumps(journal)}, origin_version={"N": str(int(world.item["origin_version"]["N"]) + 1)})
        seen.update(task=TASK, address=IP)
        return 0
    monkeypatch.setattr(origin.served_, "check", check)
    writes = len(world.writes())
    code, out = go(world, capsys, "--live")
    assert code == 1 and "the lifecycle owner is active" in out and len(world.writes()) == writes and len(world.sent()) == 1


def test_the_task_is_read_again_before_a_step_that_follows_a_pending_one(world, capsys, monkeypatch):
    """This run proved one task and waits on an older pending change; when that settles, the task is another."""
    world.status = "PENDING"
    go(world, capsys, "--park")                        # leaves an open, pending change
    state = {"sleeps": 0}

    def sleep(seconds):
        state["sleeps"] += 1
        world.clock += seconds
        if state["sleeps"] == 2:                       # while this run waits: the old change settles and the task is replaced
            world.status, world.task = "INSYNC", (TASK.replace("9c", "8b"), IP2)
    monkeypatch.setattr(origin.time, "sleep", sleep)
    code, out = go(world, capsys, "--live")
    assert code == 1 and "the service's task or its address changed since the check; nothing further is sent" in out
    assert len(world.sent()) == 1 and len(world.sets) == 1          # only the park's request; the name is still parked


def test_no_request_is_launched_after_the_runs_time_and_its_claim_is_closed_as_never_sent(world, capsys, monkeypatch):
    """Readings inside one step can outlast the run's time; the request is then not launched."""
    go(world, capsys, "--park")
    real = world.dig

    def slow(server, name=None, kind="TXT"):
        world.clock += 100.0                           # each of the four readings takes a hundred seconds
        return real(server, name, kind)
    real_listing = origin.name_.at_name

    def slow_listing(zone, name=None):
        world.clock += 400.0
        return real_listing(zone, name)
    monkeypatch.setattr(origin.name_, "at_name", slow_listing)
    code, out = go(world, capsys, "--live")
    assert code == 1 and "  never-sent: change 2 was claimed and its request was not launched" in out and len(world.sent()) == 1
    assert world.journal()["open"] is None and world.journal()["done"][-1]["outcome"].startswith("refused: never sent by its caller")
    monkeypatch.setattr(origin.name_, "at_name", real_listing)
    world.clock = 0.0
    assert go(world, capsys, "--live")[0] == 0 and len(world.sent()) == 2


@pytest.mark.parametrize("how", ["mkdir", "write"])
def test_a_receipt_whose_file_cannot_be_written_is_printed_whole(world, capsys, monkeypatch, how):
    """Regression case."""
    go(world, capsys, "--park")
    world.fail["dynamodb update-item"] = [None] + [said("InternalServerError", "UpdateItem")] * 400
    if how == "mkdir":
        monkeypatch.setattr(origin, "RECEIPTS", world.receipts / "a-file")
        (world.receipts / "a-file").write_text("not a folder")
    else:
        monkeypatch.setattr(origin.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("no space left")))
    code, out = go(world, capsys, "--live")
    claim = world.journal()["open"]["claim"]
    assert code == 1 and "COULD NOT BE SAVED TO A FILE" in out
    assert json.dumps({"claim": claim, "detail": "/change/C0003", "outcome": "accepted"}, sort_keys=True) in out


def test_a_receipt_file_is_replaced_whole_and_a_stopped_hand_in_keeps_the_receipt(world, capsys):
    go(world, capsys, "--park")
    world.fail["dynamodb update-item"] = [None] + [said("InternalServerError", "UpdateItem")] * 400
    go(world, capsys, "--live")
    (path,) = list(world.receipts.iterdir())
    before = path.read_text()
    world.fail["dynamodb update-item"] = []
    world.fail["dynamodb get-item"] = [said("InternalServerError", "GetItem")] * 400      # the journal cannot be read at the hand-in
    code, out = go(world, capsys, "--receipt", str(path))
    assert code == 1 and path.read_text() == before and [p.name for p in world.receipts.iterdir()] == [path.name]
    world.fail["dynamodb get-item"] = []
    assert go(world, capsys, "--receipt", str(path))[0] == 0


def test_every_aws_call_of_the_command_goes_through_the_one_function_a_stand_in_replaces(world, capsys, monkeypatch):
    """On 2026-12-01 another tool's changes had a path of their own (a process started in its file) that an older
    stand-in did not know, and ten real requests went out. Here: with ONLY aws_.aws replaced and every way to start a
    process forbidden, a whole live, park and status run; each change goes out as one attempt (the CLI's own retries
    off for that call only), and the file itself cannot start a process."""
    text = (ROOT / "deploy" / "aws" / "origin.py").read_text()
    assert "subprocess" not in text and "Popen" not in text and "os.system" not in text and "os.exec" not in text and "os.spawn" not in text
    import os
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError(f"a process was started: {args[:1]}")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "4")
    monkeypatch.delenv("AWS_RETRY_MODE", raising=False)
    real, seen = world.aws, []

    def watched(*args):
        seen.append((" ".join(args[:2]), os.environ.get("AWS_MAX_ATTEMPTS"), os.environ.get("AWS_RETRY_MODE")))
        return real(*args)
    monkeypatch.setattr(origin.aws_, "aws", watched)       # the one function; nothing else of AWS is replaced
    monkeypatch.setattr(origin, "once", REAL_ONCE)         # the command's own once(), not the fixture's
    assert go(world, capsys, "--live")[0] == 0 and go(world, capsys, "--park")[0] == 0 and go(world, capsys, "--status")[0] == 0
    changes = {"dynamodb update-item", "route53 change-resource-record-sets", "ssm put-parameter"}
    assert changes <= {s[0] for s in seen} and len(world.sent()) == 2
    assert all((attempts, mode) == (("1", "standard") if call in changes else ("4", None)) for call, attempts, mode in seen)
    assert os.environ.get("AWS_MAX_ATTEMPTS") == "4" and "AWS_RETRY_MODE" not in os.environ      # as it was, afterwards


def test_a_claim_that_reads_back_absent_is_fenced_by_the_command_and_a_void_receipt_ends_nothing_but_itself(world, capsys):
    """The owner's contract v .12, traces 36 and 37, through the command's own World and the aws stand-in. The claim's
    write is not answered and the journal reads back without it: the journal is written again unchanged, nothing goes
    to Route 53, and no receipt is left. With that fence unanswered too, the run holds the never-sent receipt, hands it
    in, gets void, and GOES ON to the target it was started for: no file is written, and the name ends live."""
    go(world, capsys, "--park")
    sent, journal = len(world.sent()), world.journal()
    world.fail["dynamodb update-item"] = [said("InternalServerError", "UpdateItem")]      # the claim's own write: not answered, not applied
    code, out = go(world, capsys, "--live")
    assert code == 1 and "  store-unknown: " in out and "can no longer be written; nothing was sent" in out and "A RECEIPT" not in out
    assert len(world.sent()) == sent and world.journal() == journal and not list(world.receipts.iterdir())
    world.fail["dynamodb update-item"] = [said("InternalServerError", "UpdateItem")] * 2     # and the fence is not answered either
    code, out = go(world, capsys, "--live")
    assert code == 0 and "  never-sent: " in out and "  void: " in out and out.index("  void: ") < out.index("  sent: ") and "  done: " in out
    assert "A RECEIPT" not in out and not list(world.receipts.iterdir()) and len(world.sent()) == sent + 1 and world.journal()["open"] is None


VOID = {"claim": "e" * 32, "outcome": "refused", "detail": mover.NEVER_SENT}      # a never-sent receipt whose claim is in no journal


def test_a_run_for_a_receipt_alone_ends_when_that_receipt_is_void_whatever_else_is_open(world, capsys, tmp_path):
    """The owner's contract v .13, trace 37: make origin ARGS="--receipt FILE" was started
    for the receipt and for nothing else. Once the receipt is void the run ends with 0: another change that is open and
    not answered is not looked at. The fence is the one write, and the file is left as it was."""
    go(world, capsys, "--park")
    world.fail["route53 change-resource-record-sets"] = [(1, "", "TimeoutExpired")]
    assert go(world, capsys, "--live")[0] == 1 and world.journal()["open"]["outcome"] == "unanswered"
    journal, sent, version = world.journal(), len(world.sent()), int(world.item["origin_version"]["N"])
    path = tmp_path / "handed.json"
    path.write_text(json.dumps(VOID))
    text = path.read_text()
    code, out = go(world, capsys, "--receipt", str(path))
    assert code == 0 and "  void: " in out and "unresolved" not in out and "NOT CONFIRMED" not in out and "A RECEIPT" not in out
    assert world.journal() == journal and len(world.sent()) == sent and int(world.item["origin_version"]["N"]) == version + 1
    assert path.read_text() == text and [p.name for p in world.receipts.iterdir()] == [path.name]


def test_a_run_for_a_receipt_alone_is_not_failed_by_its_budget_once_the_receipt_is_void(world, capsys, tmp_path, monkeypatch):
    """The fence is confirmed after the run's time for new steps is over: the receipt is settled, and that is the end."""
    go(world, capsys, "--park")
    real = world.aws

    def slow(*args):
        result = real(*args)
        if args[:2] == ("dynamodb", "update-item") and result[0] == 0:
            world.clock += origin.BUDGET + 1
        return result
    monkeypatch.setattr(origin, "once", slow)
    path = tmp_path / "handed.json"
    path.write_text(json.dumps(VOID))
    code, out = go(world, capsys, "--receipt", str(path))
    assert code == 0 and "  void: " in out and "NOT CONFIRMED" not in out and [p.name for p in world.receipts.iterdir()] == [path.name]


def test_a_recorded_receipt_still_goes_on_to_the_change_it_belongs_to(world, capsys):
    """The control: `recorded` is not the end of a run for a receipt alone. The change the receipt belongs to is looked
    at, and one that was sent and has no answer leaves the run unresolved, as before."""
    go(world, capsys, "--park")
    world.fail["route53 change-resource-record-sets"] = [(1, "", "TimeoutExpired")]
    world.fail["dynamodb update-item"] = [None] + [said("InternalServerError", "UpdateItem")] * 400      # the claim is written, its receipt never
    assert go(world, capsys, "--live")[0] == 1
    (path,) = list(world.receipts.iterdir())
    assert json.loads(path.read_text())["outcome"] == "unanswered" and world.journal()["open"]["outcome"] == "dispatching"
    world.fail["dynamodb update-item"] = []
    code, out = go(world, capsys, "--receipt", str(path))
    assert code == 1 and "  recorded: " in out and "  unresolved: " in out and world.journal()["open"]["outcome"] == "unanswered"
