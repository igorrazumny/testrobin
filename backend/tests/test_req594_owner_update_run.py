"""REQ-594 step 6: make owner ARGS=--update, its run and its recovery (deploy/aws/owner_update.py; the adapter's
contract, section 15, v .24). The traces of section 15 on stand-ins for Lambda (a completion gives the function a NEW
RevisionId, as production does), the item, the two clocks and the record. No AWS, no network."""
import base64
import copy
import hashlib
import importlib.util
import json
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


up = _load("owner_update_for_run", ROOT / "deploy/aws/owner_update.py")
cli = _load("owner_cli_for_update_run", ROOT / "deploy/aws/owner_cli.py")
mover = cli.load("origin_mover")
MAIN, OLD, ATTEMPT = "a" * 40, "b" * 40, "f" * 32
NAME, ADDRESS = "origin.app.testrobin.ai.", "18.222.4.254"
ACCOUNT, ZONE = "123456789012", "Z1"
WANT = cli.expected(ACCOUNT, ZONE)                       # what section 2 sets up, by owner_cli's own values (v .24)
ENV = dict(WANT["Environment"]["Variables"])


class Git:
    """origin/main is MAIN, this checkout is clean main, OLD an earlier first-parent state; a module's bytes name its commit."""

    def __call__(self, *args):
        if args[:2] in (("rev-parse", "origin/main"), ("rev-parse", "HEAD")):
            return MAIN.encode()
        if args[0] == "status":
            return b""
        if args[:2] == ("rev-parse", "--verify"):
            return args[2].split("^")[0].encode()
        if args[:2] == ("rev-list", "--first-parent"):
            return f"{MAIN}\n{OLD}".encode()
        if args[0] == "show":
            return f"# {args[1]}\n".encode()
        raise AssertionError(args)


TARGET_RAW, TARGET_SHA, TARGET_FILES = up.package(MAIN, cli.MODULES, Git())
BASE_RAW, BASE_SHA, _ = up.package(OLD, cli.MODULES, Git())


class Refusal(Exception):
    """A service's own answer: its error code and HTTP status, as botocore's ClientError carries them."""

    def __init__(self, code, status):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


def digest(raw):
    return base64.b64encode(hashlib.sha256(raw).digest()).decode()


class Lam:
    """Lambda as the update meets it. An update is InProgress for `polls` reads, then Successful (or Failed) with a NEW
    RevisionId from `finals` (production, v .23). `modes` plays the next sends: answered | lost (applied, no answer) |
    dropped (not applied, no answer) | late (applied at the next send) | refused (409) | failed."""

    def __init__(self, finals=("r3",), modes=()):
        self.raw, self.sha, self.revision, self.status = BASE_RAW, BASE_SHA, "r1", "Successful"
        self.conf = dict({key: value for key, value in WANT.items() if key not in ("Environment", "rule", "LastUpdateStatus")},
                         Environment={"Variables": dict(ENV)}, LoggingConfig={"LogFormat": "Text", "LogGroup": "/aws/lambda/testrobin-owner"},
                         SnapStart={"ApplyOn": "None"})
        self.finals, self.modes, self.sent, self.late, self.polls, self.final = list(finals), list(modes), [], None, 0, None

    def get_function(self, **asked):
        if self.status == "InProgress":
            self.polls -= 1
            if self.polls < 0:
                self.status, self.revision = self.final
        return {"Configuration": dict(self.conf, RevisionId=self.revision, CodeSha256=self.sha, LastUpdateStatus=self.status),
                "Code": {"Location": "https://package.invalid/" + self.sha}}

    def apply(self, raw, final):
        self.raw, self.sha, self.revision, self.status, self.polls = raw, digest(raw), "r2", "InProgress", 2
        self.final = (final, self.finals.pop(0) if self.finals else "r3")

    def update_function_code(self, FunctionName, ZipFile, RevisionId, Publish):
        self.sent.append(RevisionId)
        if self.late is not None:                       # an earlier send lands first
            self.apply(*self.late)
            self.late = None
        mode = self.modes.pop(0) if self.modes else "answered"
        if mode in ("refused", "refused-moved"):
            self.revision = "r9" if mode == "refused-moved" else self.revision        # another change, made meanwhile
            raise Refusal("ResourceConflictException", 409)
        if RevisionId != self.revision:
            raise Refusal("PreconditionFailedException", 412)
        if mode == "dropped":
            raise TimeoutError("read timeout")
        if mode == "late":
            self.late = (ZipFile, "Successful")
            raise TimeoutError("read timeout")
        self.apply(ZipFile, "Failed" if mode == "failed" else "Successful")
        if mode == "stuck":
            self.polls = 10 ** 6
        if mode == "lost":
            raise TimeoutError("read timeout")
        if mode == "internal":                          # applied, and the service answers 500: not known, never a refusal
            raise Refusal("ServiceException", 500)
        return {"RevisionId": self.revision, "CodeSha256": self.sha, "LastUpdateStatus": "InProgress"}

    def fetch(self, location):
        return self.raw if location.endswith(self.sha) else b"another package"

    def get_function_concurrency(self, **asked):
        return {"ReservedConcurrentExecutions": 1}

    def list_provisioned_concurrency_configs(self, **asked):
        return {"ProvisionedConcurrencyConfigs": []}

    def get_function_event_invoke_config(self, **asked):
        return {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60}


class Sts:
    def get_caller_identity(self, **asked):
        return {"Account": ACCOUNT}


class Route53:
    def list_hosted_zones(self, **asked):
        return {"HostedZones": [{"Id": f"/hostedzone/{ZONE}", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}], "IsTruncated": False}


class Clock:
    """The wall clock and this process's monotonic clock; a sleep advances both and runs what is due."""

    def __init__(self, wall=1_800_000_000.0):
        self.mono, self.wall, self.hooks = 0.0, wall, []

    def monotonic(self):
        return self.mono

    def now(self):
        return self.wall + self.mono

    def sleep(self, seconds):
        self.mono += seconds
        for due in [hook for hook in self.hooks if hook[0] <= self.mono]:
            self.hooks.remove(due)
            due[1]()


class Table:
    """`app` and `intent#live` as DynamoDB holds them. UpdateItem evaluates the "#a = :b AND ..." conditions; `modes`
    plays the next writes (ok | lost | dropped); `before` runs before the next write is evaluated (another writer)."""

    def __init__(self, clock, state=None, phase="awake"):
        state = state or at_rest(phase)
        journal = {"handover": {"id": "a" * 32, "zone": "Z1", "name": NAME, "setup": '"v=1 rev=0 owner=setup-04b930b44f77aeb0 mode=parked target=none"', "at": "t"},
                   "owner": "a" * 32, "seq": 8, "rev": 9, "active": {"epoch": "e1", "at": "t"}, "open": None, "done": [],
                   "published": {"txt": mover.txt(9, "a" * 32, "live", ADDRESS), "address": ADDRESS, "rev": 9, "mode": "live", "id": "/change/C0000",
                                 "claim": "b" * 32, "confirmed": "insync"}}
        self.items = {"app": {"pk": {"S": "app"}, "owner": {"S": json.dumps(state, sort_keys=True)}, "owner_version": {"N": "7"},
                              "origin_journal": {"S": json.dumps(journal, sort_keys=True)}, "origin_version": {"N": "29"}},
                      "intent#live": {"pk": {"S": "intent#live"}, "wake_pending": {"N": "2"}}}
        self.clock, self.modes, self.before, self.sent = clock, [], [], []

    def get_item(self, TableName, Key, ConsistentRead):
        item = self.items.get(Key["pk"]["S"])
        return {"Item": copy.deepcopy(item)} if item is not None else {}

    def update_item(self, **request):
        self.sent.append((self.clock.mono, request))
        if self.before:
            self.before.pop(0)(self)
        mode = self.modes.pop(0) if self.modes else "ok"
        if mode == "dropped":
            raise TimeoutError("read timeout")
        item, names, values = self.items["app"], request["ExpressionAttributeNames"], request["ExpressionAttributeValues"]
        for clause in request["ConditionExpression"].split(" AND "):
            name, value = clause.split(" = ")
            if item.get(names[name]) != values[value]:
                raise Refusal("ConditionalCheckFailedException", 400)
        for part in request["UpdateExpression"][len("SET "):].split(", "):
            name, value = part.split(" = ")
            item[names[name]] = values[value]
        if mode == "lost":
            raise TimeoutError("read timeout")

    def owner(self):
        return json.loads(self.items["app"]["owner"]["S"]), int(self.items["app"]["owner_version"]["N"]), int(self.items["app"]["origin_version"]["N"])


def at_rest(phase="awake"):
    state = {"epoch": "e1", "phase": "awake", "task": "arn:task/1", "start": "s1", "definition": "testrobin:66", "address": ADDRESS,
             "gate": {"admission": "open", "seq": 2}, "seq_floor": 1, "wake": {"pending": 2, "served": 2}, "sleep_seen": 3, "back_seen": 1,
             "open": None, "cycle": None, "deadline": None, "goal": None, "held": None, "affected": [], "route": "alb", "done": []}
    if phase == "asleep":
        state.update(phase="asleep", task=None, start=None, definition=None, address=None, gate=None)
    return state


def owner_steps(table):
    """A legitimate write of the owner: its version + 1, the journal's version as it is."""
    state, version, _ = table.owner()
    table.items["app"]["owner"] = {"S": json.dumps(dict(state, done=[{"what": "a step", "at": 1.0}]), sort_keys=True)}
    table.items["app"]["owner_version"] = {"N": str(version + 1)}


class Crash(BaseException):
    """The process ends here (a kill): nothing of the run's own handling sees it."""


class World:
    def __init__(self, tmp_path, lam=None, phase="awake"):
        self.clock, self.lam, self.folder, self.said, self.invoked = Clock(), lam or Lam(), tmp_path, [], []
        self.table = Table(self.clock, phase=phase)

    def cli(self, crash=None, before=False):
        """owner_cli as the commands get it, with its lines kept; `crash` ends the process after (or before) that line."""
        def append(line, path):
            if crash == line["kind"] and before:
                raise Crash(line["kind"])
            cli.record_attempt(line, path)
            if crash == line["kind"]:
                raise Crash(line["kind"])
        given = types.SimpleNamespace(**{key: value for key, value in vars(cli).items() if not key.startswith("__")})
        given.say, given.record_attempt = self.said.append, append
        return given

    def kwargs(self):
        return dict(clients={"dynamodb": self.table, "lambda": self.lam, "sts": Sts(), "route53": Route53()}, git=Git(), folder=self.folder, now=self.clock.now,
                    monotonic=self.clock.monotonic, sleep=self.clock.sleep, fetch=self.lam.fetch, invoke=lambda: self.invoked.append(1) or "observed")

    def run(self, target=None, crash=None, before=False, checks=None):
        return up.run(target, self.cli(crash, before), checks=checks or (lambda files, data: []), attempt=ATTEMPT, **self.kwargs())

    def recover(self):
        self.clock.mono = 0.0                            # a new process: its own monotonic clock
        return up.recover(self.cli(), **self.kwargs())

    def kinds(self):
        return [line["kind"] for line in up.Record.read(self.folder / f"{ATTEMPT}.jsonl")]

    def releases(self):
        return [at for at, request in self.table.sent if ":old" in request["ExpressionAttributeValues"]]


WHOLE = ["begin", "freeze", "frozen", "install", "installed", "unfreeze", "released", "check", "done"]


def released_after_the_barrier(world, version=9, jversion=31):
    state, owner_version, origin_version = world.table.owner()
    assert (state, owner_version, origin_version) == (at_rest(), version, jversion)         # the state read, its own JSON, both versions + 2
    assert world.lam.sha == TARGET_SHA and world.lam.status == "Successful"


def test_a_whole_run_installs_waits_the_whole_barrier_after_the_observed_completion_and_releases(tmp_path):
    world = World(tmp_path)
    assert world.run() == 0
    assert world.kinds() == WHOLE and world.invoked == [1]
    lines = up.Record.read(tmp_path / f"{ATTEMPT}.jsonl")
    installed = next(line for line in lines if line["kind"] == "installed")
    assert (installed["revision"], installed["sha"]) == ("r3", TARGET_SHA)          # the completion's, not the answer's r2 (v .23)
    assert lines[1]["frozen"] == up.frozen_text(json.dumps(at_rest(), sort_keys=True), ATTEMPT, TARGET_SHA, lines[0]["at"])
    observed = 2 * up.INSTALL_POLL                                                    # the third read showed it complete
    assert world.releases() == [observed + up.BARRIER_SECONDS]                        # no earlier than T_c + 685 s, monotonic
    released_after_the_barrier(world)
    assert lines[0]["baseline"] == {"revision": "r1", "sha": BASE_SHA} and lines[0]["config"]["Timeout"] == 300


def test_an_answer_naming_the_revision_the_completion_keeps_is_accepted(tmp_path):
    world = World(tmp_path, Lam(finals=["r2"]))                                         # completion keeps the answer's revision
    assert world.run() == 0
    assert up.Record.read(tmp_path / f"{ATTEMPT}.jsonl")[4]["revision"] == "r2"


def test_a_lost_install_answer_is_proved_by_one_positive_getfunction(tmp_path):
    world = World(tmp_path, Lam(modes=["lost"]))
    assert world.run() == 0 and world.lam.sent == ["r1"] and world.kinds() == WHOLE


def test_an_install_that_shows_the_old_hash_and_lands_late_counts_only_by_positive_evidence(tmp_path):
    world = World(tmp_path, Lam(modes=["late"]))
    assert world.run() == 0
    assert world.lam.sent == ["r1", "r1"]                    # the bound request again; the first landed first: PreconditionFailed
    assert world.kinds() == ["begin", "freeze", "frozen", "install", "install", "installed", "unfreeze", "released", "check", "done"]


def test_failed_after_a_send_leaves_the_owner_frozen(tmp_path):
    world = World(tmp_path, Lam(modes=["failed"]))
    assert world.run() == 2 and world.kinds()[-1] == "install"
    assert world.table.owner()[0]["phase"] == "updating" and world.releases() == []
    assert world.clock.mono < up.INSTALL_BUDGET and "'Failed'" in world.said[-1]           # at once, not at the budget's end


def test_a_definitive_refusal_of_the_first_send_releases_the_old_code(tmp_path):
    world = World(tmp_path, Lam(modes=["refused"]))
    assert world.run() == 1
    assert world.kinds() == ["begin", "freeze", "frozen", "install", "install-refused", "unfreeze-old", "unfrozen-old"]
    assert world.table.owner() == (at_rest(), 9, 31) and world.lam.sha == BASE_SHA and world.invoked == []


def test_a_refusal_of_a_resend_after_an_unknown_send_is_unresolved(tmp_path):
    world = World(tmp_path, Lam(modes=["dropped", "refused"]))
    assert world.run() == 2 and world.table.owner()[0]["phase"] == "updating"


@pytest.mark.parametrize("modes", [["lost"], ["dropped"], ["dropped", "lost"]])
def test_the_freeze_answer_lost_is_settled_by_a_read_and_the_same_write(tmp_path, modes):
    world = World(tmp_path)
    world.table.modes = list(modes)
    assert world.run() == 0 and world.kinds() == WHOLE
    freezes = [request for _, request in world.table.sent if ":new" in request["ExpressionAttributeValues"]]
    assert len({json.dumps(request, sort_keys=True) for request in freezes}) == 1          # the SAME conditional write each time


def test_an_owner_step_before_the_freeze_means_never_frozen(tmp_path):
    world = World(tmp_path)
    world.table.before = [owner_steps]
    assert world.run() == 1 and world.lam.sent == [] and world.table.owner()[0]["phase"] == "awake"


def test_an_old_invocations_save_in_flight_fails_after_the_freeze(tmp_path):
    world, store = World(tmp_path), cli.load("owner_store")
    step = store.Step(world.table, cli.TABLE, None, cli.load("owner"), mover)
    version, state = step.owner_load()                  # an old invocation read before the freeze ...
    read = up.texts(world.table.items["app"])
    frozen = up.frozen_text(read[0], ATTEMPT, TARGET_SHA, 1.0)
    assert up.send(world.table, up.freeze_request(cli.TABLE, store.KEY, read, frozen), store.code_of, store.CONFLICT) == "ok"
    assert step.owner_save(version, dict(state, wake={"pending": 3, "served": 2})) == "conflict"      # ... its save lands after: refused


def test_the_new_code_on_the_frozen_state_does_nothing():
    owner, frozen = cli.load("owner"), json.loads(up.frozen_text(json.dumps(at_rest(), sort_keys=True), ATTEMPT, TARGET_SHA, 1.0))
    env = types.SimpleNamespace(load=lambda: (8, frozen))
    got = owner.step(env)
    assert got["state"] == "stopped" and got["phase"] == "updating"


def test_another_change_of_the_function_before_the_release_keeps_it_frozen(tmp_path):
    world = World(tmp_path)
    world.clock.hooks.append((300.0, lambda: setattr(world.lam, "revision", "r9")))
    assert world.run() == 2 and world.kinds()[-1] == "installed" and world.table.owner()[0]["phase"] == "updating"


def test_the_release_answer_lost_then_a_step_of_the_target_is_released_by_test_b(tmp_path):
    world = World(tmp_path)
    original = world.table.update_item

    def release_lost_then_a_step(**request):
        if ":old" not in request["ExpressionAttributeValues"]:
            return original(**request)
        original(**request)                               # applied ...
        owner_steps(world.table)                          # ... the target steps at once ...
        raise TimeoutError("read timeout")                # ... and the answer is lost
    world.table.update_item = release_lost_then_a_step
    assert world.run() == 0 and world.kinds() == WHOLE and world.table.owner()[1] == 10


def test_a_release_read_as_another_attempts_freeze_is_c(tmp_path):
    world = World(tmp_path)
    world.table.modes = ["ok", "dropped"]

    def other(table):
        state, version, _ = table.owner()
        frozen = dict(state, phase="updating", updating={"from": "awake", "attempt": "0" * 32, "target": "X=", "at": 1.0})
        table.items["app"]["owner"] = {"S": json.dumps(frozen, sort_keys=True)}
    world.table.before = [lambda table: None, other]
    assert world.run() == 2 and world.kinds()[-1] == "unfreeze"


def test_refusals_before_anything_is_sent(tmp_path):
    frozen_by_another = up.frozen_text(json.dumps(at_rest(), sort_keys=True), "0" * 32, "X=", 1.0)
    for change, said in ((lambda w: w.table.items["app"].update(owner={"S": json.dumps(dict(at_rest(), phase="closing"), sort_keys=True)}), "protocol rest"),
                         (lambda w: w.table.items["app"].update(owner={"S": frozen_by_another}), "--update-recover"),
                         (lambda w: w.lam.conf.update(Timeout=900), "timeout"),
                         (lambda w: setattr(w.lam, "sha", TARGET_SHA), "already runs"),
                         (lambda w: w.table.items["intent#live"].update(wake_pending={"N": "5"}), "not yet latched")):
        world = World(tmp_path / said.replace(" ", "_"))
        world.folder.mkdir()
        change(world)
        assert world.run() == 1 and world.table.sent == [] and world.lam.sent == [] and not list(world.folder.glob("*.jsonl"))      # its lock file stays
        assert said in world.said[-1], world.said
    world = World(tmp_path / "checks")
    world.folder.mkdir()
    assert world.run(checks=lambda files, data: ["(i) a trap: ecs.describe_services"]) == 1 and world.table.sent == []
    assert "target checks refuse" in world.said[-1]


def test_a_rollback_to_an_earlier_first_parent_state(tmp_path):
    world = World(tmp_path)
    world.lam.raw, world.lam.sha = TARGET_RAW, TARGET_SHA          # MAIN runs; the target is OLD
    assert world.run(target=OLD) == 0 and world.lam.sha == BASE_SHA


@pytest.mark.parametrize("crash,before", [("begin", False), ("freeze", False), ("frozen", True), ("frozen", False), ("install", False),
                                          ("installed", True), ("installed", False), ("unfreeze", False), ("released", True),
                                          ("released", False), ("check", False)])
def test_a_crash_after_each_line_is_recovered_by_the_last_line(tmp_path, crash, before):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash=crash, before=before)
    world.clock.wall += 36_000.0                          # the wall clock jumped forward: it proves no elapsed time
    sent_before = len(world.table.sent)
    code = world.recover()
    if crash == "begin":
        assert code == 1 and world.table.sent == [] and world.table.owner() == (at_rest(), 7, 29)
        return
    assert code == 0 and world.kinds()[-1] == "done"
    released_after_the_barrier(world)
    if crash in ("frozen", "install", "installed") or (crash == "freeze"):
        observed = [at for at, request in world.table.sent[sent_before:] if ":old" in request["ExpressionAttributeValues"]]
        assert observed and observed[0] >= up.BARRIER_SECONDS                  # the WHOLE barrier again, on the new process's clock
    if crash == "check":
        assert world.invoked == [] and up.Record.read(tmp_path / f"{ATTEMPT}.jsonl")[-1]["check"] == "check not observed"


def test_recovery_of_a_refused_install_and_of_what_fits_no_row(tmp_path):
    world = World(tmp_path, Lam(modes=["refused"]))
    with pytest.raises(Crash):
        world.run(crash="unfreeze-old", before=True)
    assert world.recover() == 1 and world.kinds()[-1] == "unfrozen-old" and world.table.owner() == (at_rest(), 9, 31)
    path = tmp_path / f"{ATTEMPT}.jsonl"
    path.write_text(path.read_text() + json.dumps({"kind": "strange", "attempt": ATTEMPT, "at": 1.0}) + "\n")
    assert world.recover() == 2 and "fits no row" in world.said[-1]


def test_recovery_refuses_a_package_that_is_not_the_recorded_one(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    path = tmp_path / f"{ATTEMPT}.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[0]["package"] = "another="
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert world.recover() == 2 and world.lam.sent == [] and "not the recorded one" in world.said[-1]


def test_recovery_sends_no_release_again_after_another_change_of_the_function(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="unfreeze")                        # the line written, the release not sent
    world.lam.revision = "r9"                              # another change of the function since
    assert world.recover() == 2 and world.releases() == [] and world.table.owner()[0]["phase"] == "updating"


def test_a_refusal_while_the_function_moved_keeps_the_owner_frozen(tmp_path):
    world = World(tmp_path, Lam(modes=["refused-moved"]))
    assert world.run() == 2 and world.kinds()[-1] == "install-refused" and world.releases() == []


def test_recovery_installs_nothing_on_an_item_no_longer_frozen_by_this_attempt(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    world.table.items["app"]["owner"] = {"S": json.dumps(at_rest(), sort_keys=True)}      # not this attempt's freeze any more
    assert world.recover() == 2 and world.lam.sent == [] and "not frozen exactly by this attempt" in world.said[-1]


def test_an_install_answered_by_a_5xx_is_not_known_and_is_proved_by_evidence(tmp_path):
    world = World(tmp_path, Lam(modes=["internal"]))
    assert world.run() == 0 and world.lam.sent == ["r1"] and world.kinds() == WHOLE


def test_an_update_never_seen_complete_stays_frozen_within_its_budget(tmp_path):
    world = World(tmp_path, Lam(modes=["stuck"]))
    assert world.run() == 2 and world.kinds()[-1] == "install" and world.clock.mono <= up.INSTALL_BUDGET
    assert "not observed complete" in world.said[-1]


def test_recovery_takes_the_freeze_holder_never_a_done_record(tmp_path):
    older = {"kind": "begin", "attempt": "0" * 32, "at": 1.0}
    (tmp_path / ("0" * 32 + ".jsonl")).write_text(json.dumps(older) + "\n" + json.dumps(dict(older, kind="done")) + "\n")
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    assert world.recover() == 0 and world.kinds() == WHOLE


def test_an_item_that_is_no_one_activation_after_the_release_is_c(tmp_path):
    world = World(tmp_path)
    original = world.table.update_item

    def release_then_another_marker(**request):
        original(**request)
        if ":old" in request["ExpressionAttributeValues"]:
            journal = json.loads(world.table.items["app"]["origin_journal"]["S"])
            world.table.items["app"]["origin_journal"] = {"S": json.dumps(dict(journal, active={"epoch": "e2", "at": "t"}), sort_keys=True)}
    world.table.update_item = release_then_another_marker
    assert world.run() == 2 and world.kinds()[-1] == "unfreeze" and "NOT as one activation" in world.said[-1]


def test_a_lost_freeze_while_the_owner_moved_is_not_sent_again(tmp_path):
    world = World(tmp_path)
    world.table.modes, world.table.before = ["dropped"], [owner_steps]
    assert world.run() == 2 and world.lam.sent == []
    assert len([request for _, request in world.table.sent if ":new" in request["ExpressionAttributeValues"]]) == 1


def test_a_completion_that_reads_the_baselines_revision_proves_nothing(tmp_path):
    world = World(tmp_path, Lam(finals=["r1"]))
    assert world.run() == 2 and world.kinds()[-1] == "install" and "bound baseline" in world.said[-1]


def test_recovery_observes_the_recorded_installed_revision_or_stays_frozen(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="installed")
    world.lam.revision = "r8"                              # the target's hash, Successful, another revision
    assert world.recover() == 2 and world.releases() == [] and "not the recorded installed one" in world.said[-1]


def test_a_function_that_shows_the_target_before_the_install_is_not_taken_for_this_attempts(tmp_path):
    world = World(tmp_path)

    def installed_meanwhile(table):
        world.lam.raw, world.lam.sha, world.lam.revision = TARGET_RAW, TARGET_SHA, "r7"
    world.table.before = [installed_meanwhile]
    assert world.run() == 2 and world.lam.sent == [] and world.kinds()[-1] == "frozen"


def test_a_baseline_that_is_not_successful_at_the_install_gets_no_send(tmp_path):
    world = World(tmp_path)
    def another_update_under_way(table):                  # the baseline's own revision and hash, InProgress (another update)
        world.lam.status, world.lam.polls, world.lam.final = "InProgress", 10 ** 6, ("Successful", "r1")
    world.table.before = [another_update_under_way]
    assert world.run() == 2 and world.lam.sent == [] and "neither the baseline nor" in world.said[-1]


# --- v .24: one executor per attempt, recovery by the freeze holder, the scope, meaningful identities ------------------

def test_an_attempt_held_by_another_process_is_neither_run_nor_recovered(tmp_path):
    world = World(tmp_path)
    held = up.hold(tmp_path, ATTEMPT, world.clock.now)          # another process's lock (another open file description)
    try:
        assert world.run() == 1 and world.table.sent == [] and world.lam.sent == [] and "another process holds" in world.said[-1]
    finally:
        up.release_hold(held)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    held = up.hold(tmp_path, ATTEMPT, world.clock.now)
    try:
        sent = len(world.table.sent)
        assert world.recover() == 2 and len(world.table.sent) == sent and world.lam.sent == [] and "another process holds" in world.said[-1]
    finally:
        up.release_hold(held)
    assert world.recover() == 0 and world.kinds()[-1] == "done"


def test_a_holder_that_changes_between_the_selection_and_the_lock_is_refused(tmp_path, monkeypatch):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    taken = up.hold

    def another_freezes_first(folder, attempt, now):          # meanwhile ATTEMPT was released and another attempt froze
        state = dict(at_rest(), phase="updating", updating={"from": "awake", "attempt": "c" * 32, "target": "X=", "at": 1.0})
        world.table.items["app"]["owner"] = {"S": json.dumps(state, sort_keys=True)}
        return taken(folder, attempt, now)
    monkeypatch.setattr(up, "hold", another_freezes_first)
    assert world.recover() == 2 and "now frozen by the update attempt " + "c" * 32 in world.said[-1] and world.lam.sent == []


def test_the_recovery_of_its_own_install_still_in_progress_waits_for_its_whole_evidence(tmp_path):
    world = World(tmp_path)

    def dies():
        raise Crash("the process ends while the update is InProgress")
    world.clock.hooks.append((1.0, dies))                    # at the completion's first wait
    with pytest.raises(Crash):
        world.run()
    assert world.kinds()[-1] == "install" and world.lam.status == "InProgress"
    assert world.recover() == 0 and world.lam.sent == ["r1"] and world.kinds()[-1] == "done"      # observed, never sent again


def test_recovery_selects_by_the_item_or_a_name_and_never_guesses(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    assert world.recover() == 0
    begin = {"kind": "begin", "attempt": "1" * 32, "at": 1.0}
    for name in ("1" * 32, "2" * 32):                         # two unfinished records, the item not frozen
        (tmp_path / f"{name}.jsonl").write_text(json.dumps(dict(begin, attempt=name)) + "\n" + json.dumps({"kind": "frozen", "attempt": name, "at": 2.0}) + "\n")
    assert world.recover() == 2 and "several update attempts are unfinished" in world.said[-1] and "1" * 32 in world.said[-1]
    assert up.recover(world.cli(), attempt="3" * 32, **world.kwargs()) == 2 and "no record of the update attempt" in world.said[-1]
    assert up.recover(world.cli(), attempt="nothex", **world.kwargs()) == 2 and "32 hexadecimal characters" in world.said[-1]
    frozen = dict(at_rest(), phase="updating", updating={"from": "awake", "attempt": "9" * 32, "target": "X=", "at": 1.0})
    world.table.items["app"]["owner"] = {"S": json.dumps(frozen, sort_keys=True)}
    assert up.recover(world.cli(), attempt="1" * 32, **world.kwargs()) == 2 and "frozen by the update attempt " + "9" * 32 in world.said[-1]
    assert world.recover() == 2 and "whose record is not on this machine" in world.said[-1]
    (tmp_path / f"{'9' * 32}.jsonl").write_text(json.dumps(dict(begin, attempt="9" * 32)) + "\n")      # the holder's record is here too
    assert up.recover(world.cli(), attempt="1" * 32, **world.kwargs()) == 2 and f"frozen by the update attempt {'9' * 32}, not {'1' * 32}" in world.said[-1]


def test_a_refused_first_freeze_is_a_terminal_line(tmp_path):
    world = World(tmp_path)
    world.table.before = [owner_steps]
    assert world.run() == 1 and world.kinds()[-1] == "freeze-refused"
    assert world.recover() == 1 and "no update attempt is unfinished" in world.said[-1]
    sent = len(world.table.sent)
    assert up.recover(world.cli(), attempt=ATTEMPT, **world.kwargs()) == 1 and "NEVER FROZEN" in world.said[-1]      # named: still nothing is sent
    assert len(world.table.sent) == sent and world.lam.sent == []


def test_a_record_of_another_scope_is_not_replayed(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="frozen")
    path = tmp_path / f"{ATTEMPT}.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[0]["table"] = "another-lifecycle-table"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert world.recover() == 2 and world.lam.sent == [] and "another account, function, region or table" in world.said[-1]


def test_a_record_of_another_account_or_name_is_not_acted_on(tmp_path, monkeypatch):
    """v .25: the record's envelope is checked under the attempt's lock BEFORE any early return, appended line or
    invoke: a completed or abandoned record recovered under another account's credentials, or copied under another
    attempt's name, is unresolved; nothing is invoked and nothing appended."""
    def named(world):
        return up.recover(world.cli(), attempt=ATTEMPT, **world.kwargs())
    cases = (("released", lambda w: w.run(crash="check", before=True), World.recover, 0),
             ("check", lambda w: w.run(crash="check"), World.recover, 0),
             ("done", lambda w: w.run(), named, 0),
             ("begin", lambda w: w.run(crash="freeze", before=True), named, 1))
    for last, make, recover, then in cases:
        world = World(tmp_path / last)
        world.folder.mkdir()
        try:
            make(world)
        except Crash:
            pass
        kinds, invoked = world.kinds(), list(world.invoked)
        assert kinds[-1] == last
        monkeypatch.setattr(Sts, "get_caller_identity", lambda self, **asked: {"Account": "210987654321"})
        assert recover(world) == 2 and world.invoked == invoked and world.kinds() == kinds, (last, world.said[-1])
        assert "another account" in world.said[-1]
        monkeypatch.undo()
        assert recover(world) == then, (last, world.said[-1])
    world = World(tmp_path / "copied")
    world.folder.mkdir()
    with pytest.raises(Crash):
        world.run(crash="check", before=True)
    copy = world.folder / f"{'b' * 32}.jsonl"
    copy.write_text((world.folder / f"{ATTEMPT}.jsonl").read_text())
    text = copy.read_text()
    assert up.recover(world.cli(), attempt="b" * 32, **world.kwargs()) == 2 and world.invoked == [] and copy.read_text() == text
    assert "holds lines of another attempt" in world.said[-1]
    path = world.folder / f"{ATTEMPT}.jsonl"
    path.write_text("".join(line + "\n" for line in path.read_text().splitlines()[1:]))          # its begin line lost
    assert up.recover(world.cli(), attempt=ATTEMPT, **world.kwargs()) == 2 and world.invoked == []
    assert "does not begin with its begin line" in world.said[-1]


def test_an_identity_is_a_meaningful_value():
    good = base64.b64encode(bytes(range(32))).decode()
    assert up.meaningful("r1", good) and up.meaningful("r1", TARGET_SHA)
    for revision, sha in ((None, good), ("", good), ("r1", None), ("r1", ""), ("r1", "A" * 44), ("r1", good[:-1] + "x"), ("r1", "not base64 at all"),
                          ("r1", base64.b64encode(bytes(31)).decode()), ("r1", good.rstrip("="))):
        assert not up.meaningful(revision, sha), (revision, sha)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    loose = good[:42] + alphabet[alphabet.index(good[42]) | 1] + "="        # the same 32 bytes, its two unused bits set
    assert loose != good and base64.b64decode(loose, validate=True) == bytes(range(32))         # Python's decoder ignores them
    assert not up.meaningful("r1", loose)                                    # not the canonical encoding: no identity


def test_section_two_refuses_before_anything_is_sent(tmp_path):
    """v .24: the function exactly as section 2 sets it up, by owner_cli's own values for this account and zone."""
    other = dict(ENV, LIFECYCLE_TABLE="another-lifecycle-table")
    for change, said in ((lambda w: w.lam.conf.update(Handler="owner_function.no_such_handler"), "its Handler is 'owner_function.no_such_handler'"),
                         (lambda w: w.lam.conf.update(Environment={"Variables": other}), "its environment is not the one"),
                         (lambda w: setattr(w.lam, "status", "Failed"), "its LastUpdateStatus is 'Failed'")):
        world = World(tmp_path / said.split()[1])
        world.folder.mkdir()
        change(world)
        assert world.run() == 1 and world.table.sent == [] and world.lam.sent == [] and not list(world.folder.glob("*.jsonl"))
        assert said in world.said[-1], world.said


def test_a_baseline_or_a_completion_without_a_meaningful_identity(tmp_path):
    """v .24: a baseline without a meaningful RevisionId refuses before anything is sent; a completion answer without
    one is no evidence: never installed, never released, unresolved at the budget's end with the owner frozen."""
    for i, revision in enumerate((None, "")):
        world = World(tmp_path / f"baseline{i}")
        world.folder.mkdir()
        world.lam.revision = revision
        assert world.run() == 1 and world.table.sent == [] and world.lam.sent == [] and "no meaningful value" in world.said[-1]
    world = World(tmp_path / "completion", Lam(finals=[""]))
    world.folder.mkdir()
    assert world.run() == 2 and "installed" not in world.kinds() and world.releases() == []
    assert world.table.owner()[0]["phase"] == "updating"


def test_a_recorded_installed_identity_that_is_no_value_is_not_replayed(tmp_path):
    world = World(tmp_path)
    with pytest.raises(Crash):
        world.run(crash="installed")
    path = tmp_path / f"{ATTEMPT}.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[-1]["revision"] = ""
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert world.recover() == 2 and world.releases() == [] and "no meaningful value" in world.said[-1]
