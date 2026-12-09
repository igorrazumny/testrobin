"""REQ-594 step 6 part 5: the edge tool's record (deploy/aws/edge_route.py; its contract v .4, sections 2 and 4; its code
design v3, sections 2 and 3): one executor by a kernel lock, one machine per operation, the local record, and the
coordinator edge#route with acquire, the phases, cancel and release, each write one wire request settled by its mark.
The module is loaded as it is; its aws entry is the table stand-in (backend/tests/edge_table.py). TC-REQ-594-93."""
import fcntl
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import edge_table  # noqa: E402

spec = importlib.util.spec_from_file_location("edge_route", HERE.parents[1] / "deploy" / "aws" / "edge_route.py")
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)
MACHINE = hashlib.sha256(b"6A1B2C3D-0000-4000-8000-00000000ABCD").hexdigest()
BOUND = {"account": "123456789012", "region": "us-east-2", "table": "testrobin-lifecycle", "distribution": "EXAMPLEDIST001", "machine": MACHINE}


@pytest.fixture
def table(monkeypatch, tmp_path):
    t = edge_table.Table()
    monkeypatch.setattr(route, "STATE", tmp_path / "edge_routes")
    monkeypatch.setattr(route.aws_, "aws", t)                   # origin.once goes through the same entry
    return t


def item(t):
    got = t.items.get("edge#route")
    return {k: route.rec.plain(v) for k, v in got.items()} if got else None


def test_one_executor_at_a_time_by_a_kernel_lock_on_one_stable_file(table):
    first = route.take_lock()
    inode = os.stat(route.lock_path()).st_ino
    with pytest.raises(route.Busy, match="another edge operation runs"):
        route.take_lock()
    assert route.held_lock(first) == first                       # the holder's own description
    other = os.open(route.lock_path(), os.O_RDWR)
    with pytest.raises(route.Busy, match="held by another executor"):
        route.held_lock(other)
    os.close(other)
    elsewhere = os.open(route.STATE / "not-the-lock", os.O_RDWR | os.O_CREAT, 0o600)
    with pytest.raises(route.Busy, match="not the edge lock"):
        route.held_lock(elsewhere)
    with pytest.raises(route.Busy, match="only under the shell"):
        route.held_lock(987)
    os.close(first)
    again = route.take_lock()
    assert os.stat(route.lock_path()).st_ino == inode            # the same file: its inode never changes
    os.close(again)


def test_the_shells_lock_outlives_the_child_that_took_it(table):
    route.STATE.mkdir(parents=True)
    script = (f'exec 9>>"{route.lock_path()}"; "{sys.executable}" -I -c "import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)" '
              '&& echo locked && read line')
    shell = subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert shell.stdout.readline().strip() == "locked"
        with pytest.raises(route.Busy):
            route.take_lock()                                    # the child has exited; the shell's fd 9 keeps the lock
    finally:
        shell.communicate("go\n", timeout=30)
    os.close(route.take_lock())                                  # free once the shell has ended


def test_the_machine_is_the_hash_of_its_hardware_identity_and_an_unreadable_one_refuses(tmp_path):
    out = '  "IOPlatformUUID" = "6a1b2c3d-0000-4000-8000-00000000abcd"\n'
    run = lambda *a, **k: subprocess.CompletedProcess(a, 0, out, "")      # noqa: E731
    assert route.machine(run, tmp_path / "none") == MACHINE
    nothing = lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")   # noqa: E731
    with pytest.raises(route.Refused, match="identity cannot be read"):
        route.machine(nothing, tmp_path / "none")
    (tmp_path / "machine-id").write_text("0123456789abcdef0123456789abcdef\n")
    assert route.machine(nothing, tmp_path / "machine-id") == hashlib.sha256(b"0123456789abcdef0123456789abcdef").hexdigest()


def test_a_machine_id_of_another_form_refuses(tmp_path):
    nothing = lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")   # noqa: E731
    (tmp_path / "machine-id").write_text("not-a-machine-id\n")
    with pytest.raises(route.Refused, match="identity cannot be read"):
        route.machine(nothing, tmp_path / "machine-id")


@pytest.mark.parametrize("change", [lambda i: i.update(w={"S": "not-a-mark"}), lambda i: i.update(bound=route.rec.typed(dict(BOUND, more="x"))),
                                    lambda i: i.update(bound=route.rec.typed({k: v for k, v in BOUND.items() if k != "machine"}))])     # a member missing
def test_a_coordinator_whose_mark_or_binding_is_of_another_form_is_unreadable(table, change):
    route.acquire("origin", BOUND, "igor", 1000.0)
    change(table.items["edge#route"])
    with pytest.raises(route.Unreadable, match="not of this tool's form"):
        route.coordinator()


def test_a_coordinator_that_cannot_be_read_is_unreadable_never_absent(table, monkeypatch):
    monkeypatch.setattr(route.aws_, "aws", lambda *a: (255, "", "\nCould not connect to the endpoint URL\n"))
    with pytest.raises(route.Unreadable, match="could not be read"):
        route.coordinator()


def test_an_acquisition_from_an_old_snapshot_of_a_terminal_coordinator_refuses(table):
    first = route.acquire("origin", BOUND, "igor", 1000.0)
    route.change(first, "done", 1001.0, ("claimed",))

    def other(t):                                                # another operation acquired AND finished in between
        t.items["edge#route"]["version"], t.items["edge#route"]["id"] = {"N": "5"}, {"S": "e" * 32}
    table.other, table.script = other, ["intervene"]
    with pytest.raises(route.Busy, match="acquired edge#route first"):
        route.acquire("alb", BOUND, "igor", 1002.0)
    assert item(table)["id"] == "e" * 32


def test_acquire_claims_an_absent_coordinator_and_binds_the_operation_first_in_its_own_record(table):
    op = route.acquire("origin", BOUND, "arn:aws:iam::123456789012:user/igor", 1000.0)
    got = item(table)
    assert (got["version"], got["id"], got["phase"], got["direction"], got["handoffs"], got["groups"], got["bound"]) == (1, op.ident, "claimed", "origin", [], [], BOUND)
    lines = op.record.lines()
    assert lines[0]["what"] == "acquire" and lines[0]["bound"] == BOUND and lines[-1]["outcome"] == "ok"
    assert oct(os.stat(op.record.path).st_mode & 0o777) == "0o600" and oct(os.stat(route.STATE).st_mode & 0o777) == "0o700"


def test_acquire_refuses_while_another_operation_holds_it_and_follows_a_terminal_one_by_its_version(table):
    first = route.acquire("origin", BOUND, "igor", 1000.0)
    before = item(table)
    with pytest.raises(route.Busy, match=f"held by operation {first.ident}"):
        route.acquire("alb", BOUND, "igor", 1001.0)
    assert item(table) == before
    route.change(first, "done", 1002.0, ("claimed",))
    second = route.acquire("alb", BOUND, "igor", 1003.0)
    assert (item(table)["version"], item(table)["id"], second.ident != first.ident) == (3, second.ident, True)


def test_an_acquisition_that_another_one_overtakes_between_the_read_and_the_write_refuses(table):
    first = route.acquire("origin", BOUND, "igor", 1000.0)
    route.change(first, "done", 1001.0, ("claimed",))

    def other(t):                                                # another machine's fresh acquisition lands first
        t.items["edge#route"]["version"], t.items["edge#route"]["phase"] = {"N": "9"}, {"S": "claimed"}
        t.items["edge#route"]["id"] = {"S": "f" * 32}
    table.other, table.script = other, ["intervene"]
    with pytest.raises(route.Busy, match="acquired edge#route first"):
        route.acquire("alb", BOUND, "igor", 1002.0)
    assert item(table)["id"] == "f" * 32


@pytest.mark.parametrize("modes, writes", [(["lost-applied"], 1), (["lost", "ok"], 2), (["late", "ok"], 2), (["lost", "lost-applied"], 2)])
def test_a_lost_answer_is_settled_by_the_write_mark_and_the_same_write_applies_at_most_once(table, modes, writes):
    table.script = list(modes)
    op = route.acquire("origin", BOUND, "igor", 1000.0)
    assert item(table)["version"] == 1 and item(table)["id"] == op.ident
    assert table.calls.count(["dynamodb", "update-item"]) == writes
    assert op.record.lines()[-1]["outcome"] == "ok"


def test_a_refusal_after_a_lost_answer_settles_nothing_by_itself(table):
    table.script = ["lost", "refused"]
    with pytest.raises(route.Unreadable, match="stays without a known outcome"):
        route.acquire("origin", BOUND, "igor", 1000.0)
    table.script = ["refused"]
    table.items.clear()
    with pytest.raises(route.Refused, match="refused the write"):
        route.acquire("origin", BOUND, "igor", 1000.0)
    table.script = ["lost-applied", "refused"]
    route.acquire("origin", BOUND, "igor", 1000.0)                  # its mark read back: applied, whatever came after


def test_a_phase_write_is_conditioned_on_the_id_the_version_and_the_phase(table):
    op = route.acquire("origin", BOUND, "igor", 1000.0)
    stale = route.Operation(op.record, op.version, dict(op.item))
    route.change(op, "origin", 1001.0, ("claimed",))
    with pytest.raises(route.Busy, match="moved under operation"):
        route.change(stale, "alb", 1002.0, ("claimed", "origin"))         # an old version: never applied
    with pytest.raises(route.Busy):
        route.change(op, "cancelled", 1003.0, ("claimed",))               # not a phase it may leave from
    assert item(table)["phase"] == "origin" and item(table)["version"] == 2


def test_cancel_only_a_claimed_operation_without_handoff_or_group(table):
    op = route.acquire("origin", BOUND, "igor", 1000.0)
    route.cancel(op.ident, BOUND, 1001.0)
    assert item(table)["phase"] == "cancelled"
    op = route.acquire("origin", BOUND, "igor", 1002.0)
    table.items["edge#route"]["handoffs"] = route.rec.typed([{"kind": "direct", "receipt": "a" * 32}])
    with pytest.raises(route.Busy, match="never cancelled"):
        route.cancel(op.ident, BOUND, 1003.0)
    route.change(route.resume(op.ident, BOUND), "origin", 1004.0, ("claimed",))
    table.items["edge#route"]["handoffs"] = route.rec.typed([])
    with pytest.raises(route.Busy, match="is origin"):
        route.cancel(op.ident, BOUND, 1005.0)


@pytest.mark.parametrize("phase", ["claimed", "origin", "alb", "returned-without-owner"])
def test_release_is_a_held_paths_alone(table, phase):
    op = route.acquire("other:build", BOUND, "igor", 1000.0)
    if phase != "claimed":
        route.change(op, phase, 1001.0, ("claimed",))
    with pytest.raises(route.Busy, match="does not end it"):
        route.release(op.ident, BOUND, 1002.0)


def test_release_waits_for_every_group_of_the_held_path_to_be_settled(table):
    op = route.change(route.acquire("other:build", BOUND, "igor", 1000.0), "held", 1001.0, ("claimed",))
    unknown = [{"kind": "attempt", "etag": "E1", "n": 1}, {"kind": "outcome", "etag": "E1", "n": 1, "outcome": "unknown"}]
    table.items["edge#route"]["groups"] = route.rec.typed(unknown)
    with pytest.raises(route.Busy, match="not settled .ETag E1"):
        route.release(op.ident, BOUND, 1002.0)
    table.items["edge#route"]["groups"] = route.rec.typed(unknown + [{"kind": "closed", "etag": "E1", "why": "another ETag read: E2"},
                                                                     {"kind": "attempt", "etag": "E2", "n": 1}, {"kind": "outcome", "etag": "E2", "n": 1, "outcome": "refused"}])
    route.release(op.ident, BOUND, 1003.0)
    assert item(table)["phase"] == "released"


def test_another_machine_never_resumes_cancels_or_releases_an_unfinished_operation_even_with_its_record(table):
    op = route.change(route.acquire("other:build", BOUND, "igor", 1000.0), "held", 1001.0, ("claimed",))
    there = dict(BOUND, machine="b" * 64)                         # a copy of the same record, on another machine
    for act in (lambda: route.resume(op.ident, there), lambda: route.cancel(op.ident, there, 1002.0), lambda: route.release(op.ident, there, 1002.0)):
        with pytest.raises(route.Busy, match="bound to another"):
            act()
    table.items["edge#route"]["bound"] = route.rec.typed(there)     # the coordinator names another machine
    with pytest.raises(route.Busy, match="never taken over"):
        route.resume(op.ident, BOUND)
    assert item(table)["phase"] == "held"


def test_a_resume_needs_its_own_record_and_the_coordinators_current_operation(table):
    with pytest.raises(route.Busy, match="no record of its own"):
        route.resume("c" * 32, BOUND)
    op = route.acquire("origin", BOUND, "igor", 1000.0)
    route.change(op, "done", 1001.0, ("claimed",))
    newer = route.acquire("alb", BOUND, "igor", 1002.0)
    with pytest.raises(route.Busy, match=f"not edge#route's operation now .{newer.ident}"):
        route.resume(op.ident, BOUND)
    with pytest.raises(route.Refused, match="no operation id"):
        route.resume("../../etc", BOUND)


def test_a_coordinator_or_a_record_of_another_form_is_unreadable_never_a_default(table):
    table.items["edge#route"] = {"pk": {"S": "edge#route"}, "version": {"N": "1"}, "phase": {"S": "claimed"}}
    with pytest.raises(route.Unreadable, match="not of this tool's form"):
        route.acquire("origin", BOUND, "igor", 1000.0)
    table.items.clear()
    op = route.acquire("origin", BOUND, "igor", 1000.0)
    op.record.path.write_text("not json\n")
    with pytest.raises(route.Unreadable, match="not this tool's"):
        route.resume(op.ident, BOUND)


class ShortWrites:
    """The os module as edge_route uses it, with every write cut to 5 bytes."""

    def __getattr__(self, name):
        return getattr(os, name)

    def write(self, fd, data):
        return os.write(fd, bytes(data[:5]))


def test_a_short_write_goes_on_until_the_file_is_whole_and_an_existing_name_is_never_written_over(table, monkeypatch):
    """v .5: a NEW file whole and 0600; a name in use refuses; the record's line whole too."""
    monkeypatch.setattr(route, "os", ShortWrites())
    path = route.publish(route.STATE / "op" / "E1-1.json", b'{"a": "0123456789"}')
    assert path.read_bytes() == b'{"a": "0123456789"}' and oct(os.stat(path).st_mode & 0o777) == "0o600"
    with pytest.raises(FileExistsError):
        route.publish(path, b"{}")
    record = route.Record("a" * 32)
    record.add(what="x", text="0123456789" * 3)
    assert path.read_bytes() == b'{"a": "0123456789"}' and record.lines()[0]["text"] == "0123456789" * 3
    assert route.next_number(path.parent, "E1", [3]) == 4 and route.next_number(path.parent, "E1") == 2 and route.next_number(path.parent, "E7") == 1


def test_a_records_name_and_its_folders_are_synced_again_in_a_new_process_even_when_they_exist(table, monkeypatch):
    record = route.Record("b" * 32)
    record.add(what="first")
    synced, real = [], route._fsync_folder
    monkeypatch.setattr(route, "_fsync_folder", lambda path: synced.append(Path(path)) or real(path))
    monkeypatch.setattr(route, "_durable", set())                # a new process: nothing made durable yet
    record.add(what="second")
    assert synced.count(route.STATE) == 2 and route.STATE.parent in synced       # the folder, then the record's name in it


def test_a_bound_holds_for_its_stage_only_a_nested_one_never_extends_it_and_settling_alone_is_exempt():
    """v .5: the bound's scope, restored however its stage ends; nothing after it inherits it."""
    now = {"t": 0.0}
    clock = lambda: now["t"]                                      # noqa: E731
    route.bounded()                                               # no stage, no bound
    with route.bound(10.0, clock, "the outer stage"):
        with route.bound(50.0, clock, "an inner stage"):          # never past the outer's 10
            now["t"] = 10.0
            with pytest.raises(route.Bound, match="an inner stage"):
                route.bounded()
            with route.settling():
                route.bounded()                                   # settling a request already begun
        with pytest.raises(route.Bound, match="the outer stage"):
            route.bounded()
    route.bounded()
    with pytest.raises(RuntimeError):
        with route.bound(5.0, clock, "a stage that fails"):
            raise RuntimeError("the stage failed")
    route.bounded()
    assert route._limits == [] and route._settling == [0]


def test_the_stand_in_evaluates_the_grammar_the_tool_uses():
    names, values = {"#a": "a", "#b": "b"}, {":x": {"S": "x"}, ":y": {"S": "y"}, ":n": {"N": "1"}}
    item = {"a": {"S": "x"}, "b": {"N": "1"}}
    assert edge_table.holds("#a IN (:x, :y) AND #b = :n", item, names, values)
    assert edge_table.holds("attribute_not_exists(#a) OR (#a = :y OR #b = :n)", item, names, values)
    assert not edge_table.holds("#a = :y AND (#b = :n OR attribute_not_exists(#b))", item, names, values)
    new = edge_table.applied("SET #a = :y, #b = list_append(#b, :l)", {"b": {"L": [{"S": "1"}]}}, names, dict(values, **{":l": {"L": [{"S": "2"}]}}))
    assert new == {"a": {"S": "y"}, "b": {"L": [{"S": "1"}, {"S": "2"}]}}


def test_the_binding_names_the_account_the_region_the_table_the_distribution_and_the_machine(monkeypatch):
    answers = {"sts": {"Account": "123456789012"}}
    monkeypatch.setattr(route.aws_, "asked", lambda what, *args: answers[args[0]])
    monkeypatch.setattr(route.edge_check, "find", lambda: "EXAMPLEDIST001")
    assert route.binding(lambda: MACHINE) == BOUND
    answers["sts"] = {"Account": "not-an-account"}
    with pytest.raises(route.Refused, match="account could not be read"):
        route.binding(lambda: MACHINE)
