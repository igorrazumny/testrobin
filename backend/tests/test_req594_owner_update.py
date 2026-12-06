"""REQ-594 step 6: make owner ARGS=--update (deploy/aws/owner_update.py; the adapter's contract, section 15, v .22). This
first part: the target and its package, the attempt's record, the configuration the operating model needs, and the
protocol-rest predicate. Stand-ins only: no AWS, no network."""
import base64
import hashlib
import importlib.util
import io
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


up = _load("owner_update_under_test", ROOT / "deploy/aws/owner_update.py")
cli = _load("owner_cli_for_update", ROOT / "deploy/aws/owner_cli.py")
MAIN, OLD, SIDE = "a" * 40, "b" * 40, "c" * 40


class Git:
    """A stand-in for git: origin/main, its first-parent line, HEAD, the tree's status and the five modules."""

    def __init__(self, head=MAIN, dirty=b"", line=(MAIN, OLD)):
        self.head, self.dirty, self.line, self.asked = head, dirty, line, []

    def __call__(self, *args):
        self.asked.append(args)
        if args[:2] == ("rev-parse", "origin/main"):
            return MAIN.encode()
        if args[:2] == ("rev-parse", "HEAD"):
            return self.head.encode()
        if args[0] == "status":
            return self.dirty
        if args[:2] == ("rev-parse", "--verify"):
            return args[2].split("^")[0].encode()
        if args[:2] == ("rev-list", "--first-parent"):
            return "\n".join(self.line).encode()
        if args[0] == "show":
            return f"# {args[1]}\n".encode()
        raise AssertionError(args)


def test_the_target_is_a_first_parent_commit_or_this_clean_main():
    assert up.target_commit(None, Git()) == MAIN
    assert up.target_commit(OLD, Git()) == OLD                                  # an earlier released main state
    for git, given, why in ((Git(head=OLD), None, "not origin/main"), (Git(dirty=b" M x"), None, "has changes"),
                            (Git(), SIDE, "first-parent")):
        with pytest.raises(up.Refused, match=why):
            up.target_commit(given, git)


def test_the_package_is_deterministic_and_named_by_its_hash():
    raw, sha, files = up.package(MAIN, cli.MODULES, Git())
    again, sha_again, _ = up.package(MAIN, cli.MODULES, Git())
    assert raw == again and sha == sha_again == base64.b64encode(hashlib.sha256(raw).digest()).decode()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        infos = archive.infolist()
        assert [i.filename for i in infos] == sorted(cli.MODULES)
        assert {i.date_time for i in infos} == {up.ZIP_TIME} and {i.external_attr >> 16 for i in infos} == {0o100644}
        assert all(archive.read(name) == files[name] for name in cli.MODULES)


def test_the_record_keeps_whole_lines_and_ignores_a_cut_last_one(tmp_path):
    written = []
    record = up.Record(lambda line, path: written.append((line, path)), attempt="f" * 32, folder=tmp_path)
    record.line("begin", lambda: 5.0, target=MAIN)
    assert written == [({"kind": "begin", "attempt": "f" * 32, "at": 5.0, "target": MAIN}, tmp_path / ("f" * 32 + ".jsonl"))]
    path = tmp_path / "r.jsonl"
    path.write_text('{"kind": "begin"}\n{"kind": "freeze"}\n{"kind": "fro')
    assert [line["kind"] for line in up.Record.read(path)] == ["begin", "freeze"]


class Lam:
    """A stand-in for the Lambda client's reads, as the function is set up; `bad` changes one answer."""

    def __init__(self, **bad):
        self.conf = {"Timeout": 300, "Runtime": "python3.13", "Architectures": ["arm64"],
                     "LoggingConfig": {"LogFormat": "Text", "LogGroup": "/aws/lambda/testrobin-owner"}, "SnapStart": {"ApplyOn": "None"}}
        self.conf.update(bad.pop("conf", {}))
        self.reserved, self.provisioned = bad.pop("reserved", 1), bad.pop("provisioned", [])
        self.settings = dict({"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60}, **bad.pop("settings", {}))

    def get_function(self, **asked):
        return {"Configuration": dict(self.conf), "Code": {"Location": "x"}}

    def get_function_concurrency(self, **asked):
        return {"ReservedConcurrentExecutions": self.reserved} if self.reserved is not None else {}

    def list_provisioned_concurrency_configs(self, **asked):
        return {"ProvisionedConcurrencyConfigs": self.provisioned}

    def get_function_event_invoke_config(self, **asked):
        return dict(self.settings)


def test_the_operating_models_configuration_is_read_before_anything_is_sent():
    wrong, answer = up.configuration_problems(Lam(), "testrobin-owner", cli.empty_vpc)
    assert wrong == [] and answer["Configuration"]["Timeout"] == 300
    for bad, said in (({"conf": {"Timeout": 900}}, "timeout"), ({"conf": {"Layers": [{"Arn": "x"}]}}, "layer"),
                      ({"conf": {"VpcConfig": {"SubnetIds": ["s"], "SecurityGroupIds": [], "VpcId": "v"}}}, "VPC"),
                      ({"conf": {"LoggingConfig": {"LogFormat": "JSON", "LogGroup": "/aws/lambda/testrobin-owner"}}}, "log"),
                      ({"conf": {"SnapStart": {"ApplyOn": "PublishedVersions"}}}, "SnapStart"), ({"reserved": None}, "reserved"),
                      ({"reserved": 2}, "reserved"), ({"provisioned": [{"x": 1}]}, "provisioned"),
                      ({"settings": {"MaximumRetryAttempts": 2}}, "asynchronous"), ({"settings": {"MaximumEventAgeInSeconds": 3600}}, "asynchronous")):
        wrong, _ = up.configuration_problems(Lam(**bad), "testrobin-owner", cli.empty_vpc)
        assert len(wrong) == 1 and said in wrong[0], (bad, wrong)


def at_rest(**more):
    state = {"epoch": "e1", "phase": "awake", "task": "arn:task/1", "start": "s1", "definition": "testrobin:66", "address": "18.222.4.254",
             "gate": {"admission": "open", "seq": 2}, "seq_floor": 1, "wake": {"pending": 2, "served": 2}, "sleep_seen": 3, "back_seen": 1,
             "open": None, "cycle": None, "deadline": None, "goal": None, "held": None, "affected": [], "route": "alb", "done": []}
    state.update(more)
    return state


NOTHING = {"wake": 2, "sleep": 3, "route": None}         # wanted_of's shape (the owner's contract 4b, v .17: one typed route intent)
OWNER = cli.load("owner")
MODEL = OWNER.ROUTE_MODEL


def rest(state, want=NOTHING, target=MODEL):
    return up.rest_problems(state, want, cli.form_problems, cli.whole, cli.text, OWNER, target)


def test_protocol_rest_is_the_predicate_written_in_section_15():
    assert rest(at_rest()) == []
    asleep = at_rest(phase="asleep", task=None, start=None, definition=None, address=None, gate=None)
    assert rest(asleep) == []
    for change in ({"phase": "closing"}, {"open": {"kind": "gate", "id": "g", "commands": [{"admission": "closed", "seq": 3}]}},
                   {"held": {"claim": "c", "outcome": "accepted"}}, {"goal": {"kind": "recover", "since": 1.0}},
                   {"cycle": {"kind": "sleep", "seq": 4, "began": 1.0}}, {"deadline": 5.0}, {"affected": ["arn:task/0"]}, {"carried": [1]},
                   {"wake": {"pending": 3, "served": 2}}, {"wake": {"pending": True, "served": 2}}, {"route": "sideways"}, {"epoch": None},
                   {"task": None}, {"sleep_seen": -1}, {"done": {}}):
        assert rest(at_rest(**change)), change
    assert rest(dict(asleep, task="arn:task/1"))                                # asleep with a bound process
    for want in (dict(NOTHING, wake=3), dict(NOTHING, sleep=4), dict(NOTHING, route={"kind": "back", "seq": 2, "old": True}),
                 dict(NOTHING, route={"kind": "leave", "seq": 1, "epoch": "e1", "gen": 0, "old": False})):
        assert rest(at_rest(), want), want


TOKEN = {"epoch": "e1", "gen": 0, "seq": 2, "task": "arn:task/1", "start": "s1", "definition": "testrobin:66", "address": "18.222.4.254",
         "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}}


def test_protocol_rest_reads_the_route_by_its_model_and_the_latest_route_intent_by_its_watermark():
    """The owner's contract 4b, "The update and the route" (v .17): a route other than a quiet alb (route alb with no
    route work) only for a target that declares this route model; a rollback to code without one only at a quiet alb;
    a malformed route state never reads as a quiet alb; halted is no rest; the latest route intent seen by its kind's
    watermark, an old-form one included."""
    direct = at_rest(route="direct", prepared=TOKEN, direct_seen=2, commit_seen=3)
    leaving = at_rest(route="leaving", route_gen=1, leave_seen=4, leaving={"seq": 4, "gen": 1, "epoch": "e1", "since": 10.0, "retry": 0},
                      left={"seq": 4, "gen": 1, "epoch": "e1", "task": "arn:task/1", "start": "s1", "definition": "testrobin:66", "address": "18.222.4.254",
                            "at": 11.0, "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}})
    worked = at_rest(direct_seen=6, route_work={"purpose": "prepare", "seq": 6, "gen": 0, "epoch": "e1"})
    after_back = at_rest(route_gen=2, back_seen=5, back_done={"seq": 5, "gen": 2, "epoch": "e1", "task": "arn:task/1", "start": "s1", "at": 12.0})
    for state in (direct, leaving, worked, after_back, at_rest()):
        assert rest(state) == [], state
    for state in (direct, leaving, worked):
        for target in (None, "4b-v99"):
            assert any(f"declares the route model {MODEL}" in problem for problem in rest(state, target=target)), (state, target)
    assert rest(after_back, target=None) == [] and rest(at_rest(), target=None) == []          # a quiet alb, before or after a return
    malformed = at_rest(route="direct", prepared={"gen": 0})
    assert rest(malformed) and rest(malformed, target=None) and all("quiet" not in problem for problem in rest(malformed))
    assert rest(at_rest(phase="halted", route="leaving", route_gen=1, leave_seen=4, leaving={"seq": 4, "gen": 1, "epoch": "e1", "since": 10.0, "retry": 0},
                        route_work={"purpose": "leave", "seq": 4, "gen": 1, "epoch": "e1"}, halt={"kind": "count-refused", "count": 1, "op": "op-1", "at": 1.0, "after": 0}))
    for kind, mark in (("leave", "leave_seen"), ("back", "back_seen"), ("retry", "retry_seen"), ("direct", "direct_seen"), ("commit", "commit_seen")):
        want = dict(NOTHING, route={"kind": kind, "seq": 4, "epoch": "e1", "gen": 0, "old": False})
        assert rest(at_rest(**{mark: 4}), want) == [] and rest(at_rest(**{mark: 3}), want), kind
    old = dict(NOTHING, route={"kind": "back", "seq": 2, "old": True})
    assert rest(at_rest(), old) and rest(at_rest(back_seen=2), old) == []


def test_the_route_model_a_target_declares_is_read_from_its_owner_module():
    assert up.declared_model((up.REPO / up.LIFE / "owner.py").read_bytes()) == MODEL
    assert up.declared_model(b'"""an owner from before part 5"""\nKEEP = 20\n') is None and up.declared_model(None) is None
    assert up.declared_model(b'x = 1\n# ROUTE_MODEL = "4b-v17" in a comment\n') is None
    assert up.declared_model(b'ROUTE_MODEL = "4b-v17"\nprint(ROUTE_MODEL)\n') == "4b-v17"          # only read elsewhere: still the one declaration


@pytest.mark.parametrize("source", [
    b'"""An owner from before part 5. Its docstring shows the line:\nROUTE_MODEL = "4b-v17"\n"""\nKEEP = 20\n',      # no assignment at all
    b'ROUTE_MODEL = "4b-v17"\nROUTE_MODEL = "4b-v16"\n',                     # a conflicting reassignment: never the first one
    b'ROUTE_MODEL = "4b-v17"\nROUTE_MODEL = "4b-v17"\n',                     # a second binding, even of the same text
    b'ROUTE_MODEL: str = "4b-v17"\n', b'if True:\n    ROUTE_MODEL = "4b-v17"\n', b'A = ROUTE_MODEL = "4b-v17"\n', b'ROUTE_MODEL, B = "4b-v17", 1\n',
    b'ROUTE_MODEL = "4b-v17"\nfrom os import sep as ROUTE_MODEL\n', b'ROUTE_MODEL = "4b-v17"\ndef f():\n    global ROUTE_MODEL\n    ROUTE_MODEL = "x"\n',
    b'ROUTE_MODEL = 17\n', b'ROUTE_MODEL = ""\n', b'V = 17\nROUTE_MODEL = f"4b-v{V}"\n', b'ROUTE_MODEL = "4b-v17"\ndef (:\n', b'ROUTE_MODEL = "4b-v17"\x00\n',
], ids=["docstring-only", "conflicting-reassignment", "same-reassignment", "annotated", "in-a-block", "chained", "tuple", "import-as", "global-in-a-function",
        "not-a-string", "empty", "f-string", "does-not-parse", "null-byte"])
def test_an_ambiguous_or_unsupported_declaration_gives_no_route_model_and_runs_nothing(source):
    assert up.declared_model(source) is None


# --- the freeze and the release (the owner's contract, 4c) ----------------------------------------------------------

class Table:
    """The item app as DynamoDB holds it; UpdateItem evaluates exactly the "#a = :b AND ..." conditions these writes send."""

    def __init__(self, item, fail=None):
        self.item, self.fail, self.sent = item, fail, []

    def update_item(self, **request):
        self.sent.append(request)
        if self.fail:
            raise self.fail
        names, values = request["ExpressionAttributeNames"], request["ExpressionAttributeValues"]
        for clause in request["ConditionExpression"].split(" AND "):
            name, value = clause.split(" = ")
            if self.item.get(names[name]) != values[value]:
                error = Exception("ConditionalCheckFailedException")
                error.response = {"Error": {"Code": "ConditionalCheckFailedException"}}
                raise error
        for part in request["UpdateExpression"][len("SET "):].split(", "):
            name, value = part.split(" = ")
            self.item[names[name]] = values[value]


def code_of(failed):
    return getattr(failed, "response", {}).get("Error", {}).get("Code")


STATE = at_rest()
ITEM = {"pk": {"S": "app"}, "owner": {"S": cli.json.dumps(STATE, sort_keys=True)}, "owner_version": {"N": "7"},
        "origin_journal": {"S": '{"active": {"epoch": "e1"}}'}, "origin_version": {"N": "29"}}


def test_the_freeze_and_the_release_are_the_two_conditional_writes_of_4c():
    table, read = Table(dict(ITEM)), up.texts(ITEM)
    frozen = up.frozen_text(read[0], "f" * 32, "SHA=", 100.0)
    assert cli.json.loads(frozen) == dict(STATE, phase="updating", updating={"from": "awake", "attempt": "f" * 32, "target": "SHA=", "at": 100.0})
    assert up.send(table, up.freeze_request("t", {"pk": {"S": "app"}}, read, frozen), code_of, "ConditionalCheckFailedException") == "ok"
    assert up.frozen_by(up.texts(table.item), read, frozen) and table.item["origin_journal"] == ITEM["origin_journal"]
    again = up.send(table, up.freeze_request("t", {"pk": {"S": "app"}}, read, frozen), code_of, "ConditionalCheckFailedException")
    assert again == "conflict"                                                   # the first landed first: the read decides
    assert up.send(table, up.release_request("t", {"pk": {"S": "app"}}, read, frozen), code_of, "ConditionalCheckFailedException") == "ok"
    assert up.texts(table.item) == (read[0], 9, read[2], 31)                     # the read state's own JSON, both versions + 2
    assert up.released_by(up.texts(table.item), read, frozen, "f" * 32, "e1", coherent=True)


def test_the_release_test_reads_b_and_c_apart():
    read = up.texts(ITEM)
    frozen = up.frozen_text(read[0], "f" * 32, "SHA=", 100.0)
    after = (cli.json.dumps(dict(STATE, wake={"pending": 3, "served": 3}), sort_keys=True), 10, read[2], 31)    # the target stepped since
    assert up.released_by(after, read, frozen, "f" * 32, "e1", coherent=True)
    assert not up.released_by((frozen, 8, read[2], 30), read, frozen, "f" * 32, "e1", coherent=True)          # still frozen: (a)
    assert not up.released_by((cli.json.dumps(dict(STATE, epoch="e2"), sort_keys=True), 10, read[2], 31), read, frozen, "f" * 32, "e1", True)
    assert not up.released_by(after, read, frozen, "f" * 32, "e1", coherent=False)
    other = cli.json.dumps(dict(STATE, phase="updating", updating={"attempt": "0" * 32}), sort_keys=True)
    assert not up.released_by((other, 10, read[2], 31), read, frozen, "f" * 32, "e1", coherent=True)          # another attempt: (c)
    assert not up.released_by((after[0], 9, read[2], 30), read, frozen, "f" * 32, "e1", coherent=True)        # the journal's version not advanced


def test_a_send_is_ok_a_failed_condition_or_unknown():
    lost = Exception("Read timeout")
    assert up.send(Table(dict(ITEM), fail=lost), {"x": 1}, code_of, "ConditionalCheckFailedException") == "unknown"
    assert up.texts({"owner": {"S": "x"}}) is None


# --- the install's evidence (B) and the barrier (A) ----------------------------------------------------------------

def installed(raw, sha, status="Successful", **conf):
    return {"Configuration": dict({"RevisionId": "r2", "CodeSha256": sha, "LastUpdateStatus": status, "Timeout": 300}, **conf),
            "Code": {"Location": "https://example.invalid/package"}}


def test_only_positive_evidence_says_installed():
    raw, sha, files = up.package(MAIN, cli.MODULES, Git())
    before = {"Configuration": {"RevisionId": "r1", "CodeSha256": "OLD=", "LastUpdateStatus": "Successful", "Timeout": 300}}
    fetch = lambda location: raw                                                           # noqa: E731
    assert up.installed_problem(installed(raw, sha), before, sha, files, fetch) is None
    assert "target's package" in up.installed_problem(installed(raw, "OLD="), before, sha, files, fetch)
    assert "InProgress" in up.installed_problem(installed(raw, sha, status="InProgress"), before, sha, files, fetch)
    assert "configuration changed" in up.installed_problem(installed(raw, sha, Timeout=900), before, sha, files, fetch)
    other, other_sha, _ = up.package(OLD, cli.MODULES, Git())
    assert "not the one the function names" in up.installed_problem(installed(raw, sha), before, sha, files, lambda location: other)
    assert "could not be downloaded" in up.installed_problem(installed(raw, sha), before, sha, files, lambda location: 1 / 0)
    changed = dict(files, **{"owner.py": b"# changed\n"})
    assert "owner.py is not the target's" in up.modules_problem(raw, sha, changed)


def test_the_barrier_waits_its_whole_length_on_the_monotonic_clock():
    now, waits = [100.0], []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds
    up.barrier(100.0, lambda: now[0], sleep)
    assert now[0] >= 100.0 + 685 and sum(waits) == 685 and max(waits) <= 30.0
    waits.clear()
    up.barrier(0.0, lambda: now[0], sleep)                                         # already past: no wait
    assert waits == []


# --- make owner's routing, and --status on a frozen owner (owner_cli.py) --------------------------------------------

def test_owner_cli_routes_the_update_and_its_recovery():
    calls = []

    class Stub:
        def run(self, target, given, clients):
            calls.append(("run", target, given.FUNCTION))
            return 0

        def recover(self, given, clients, attempt=None):
            calls.append(("recover", given.FUNCTION, attempt))
            return 2
    assert cli.main(["--update"], update=Stub()) == 0 and cli.main(["--update", "--target", OLD], update=Stub()) == 0
    assert cli.main(["--update-recover"], update=Stub()) == 2 and cli.main(["--update-recover", "f" * 32], update=Stub()) == 2
    assert calls == [("run", None, "testrobin-owner"), ("run", OLD, "testrobin-owner"), ("recover", "testrobin-owner", None),
                     ("recover", "testrobin-owner", "f" * 32)]
    for wrong in (["--update", OLD], ["--update", "--target"], ["--update-recover", "x", "y"]):
        assert cli.main(wrong, update=Stub()) == 1
    assert len(calls) == 4


def test_status_shows_a_frozen_owner_with_its_attempt_target_and_since():
    frozen = cli.json.loads(up.frozen_text(cli.json.dumps(STATE, sort_keys=True), "f" * 32, "SHA=", 100.0))
    assert cli.form_problems(frozen) == []
    lines, known = cli.described(frozen, 8, 30, 160.0)
    assert known and f"updating:    attempt {'f' * 32}, target SHA=, since 60 s ago (frozen from phase awake)" in lines
    assert any(line.startswith("waits for:   the release by the code update") for line in lines)
    assert cli.waiting(dict(frozen, held={"claim": "c", "outcome": "accepted"}))[0].startswith("the release")     # inert: no hand-in first
    for bad in ({"attempt": "x"}, {"from": "awake", "attempt": "x", "target": "SHA=", "at": 1.0},
                {"from": "awake", "attempt": "f" * 32, "target": "SHA=", "at": float("inf")}, "updating"):
        assert any(problem.startswith("updating is not") for problem in cli.form_problems(dict(frozen, updating=bad))), bad
