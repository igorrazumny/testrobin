"""REQ-594 clause 6, step 6 part 3: make edge-measure (deploy/aws/edge_measure.py), TC-REQ-594-74.

The command is loaded as it is. A world stands for what a viewer gets at app.testrobin.ai (the path through the test
origin, the controls through the load balancer), for the distribution and the mover's journal as make edge-check and
make origin read them, and for make origin's own run(), which here changes the world while the probing goes on.
One probe takes one second of the world's clock.
"""
import importlib.util
import json
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHA, TASK, IP = "08ec5fde" + "ab" * 28, "arn:aws:ecs:us-east-2:123456789012:task/testrobin/" + "9c" * 16, "18.117.5.9"


def load():
    spec = importlib.util.spec_from_file_location("edge_measure", ROOT / "deploy" / "aws" / "edge_measure.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


measure = load()


class World:
    def __init__(self):
        self.clock, self.mode, self.check, self.status, self.open = 0.0, "live", "added", "Deployed", None
        self.rev, self.etag, self.edge_open, self.after_run = 1, "E2", None, lambda: None
        self.behaviours = [{"PathPattern": "/_wake*", "TargetOriginId": "testrobin-wake"},
                           {"PathPattern": measure.PATH, "TargetOriginId": "testrobin-origin-check"}]
        self.controls = {"/": 200, "/health": 200, "/_wake/status": 200}
        self.probes, self.script, self.proved, self.ran = [], {}, 0, []
        self.run_takes, self.run_result, self.lag = 3, 0, 2        # probes the command takes; its result; probes until viewers see the change
        self.changed_at, self.release, self.applied = None, threading.Event(), threading.Event()

    def answer(self, path):
        seen = {"path": path, "wall_start": self.clock, "mono_start": self.clock, "ended": "exit", "exit": 0, "status": 200, "content_type": "image/png",
                "server": "uvicorn", "x_cache": "Miss from cloudfront", "sha256": SHA, "size": 8763, "time_total": 0.05}
        if path != measure.PATH:
            seen.update(status=self.controls[path], content_type="text/html", sha256="c" * 64, size=100)
        else:
            n = len(self.probes) + 1
            mode = self.mode
            if self.changed_at is not None and n < self.changed_at + self.lag:      # viewers still see the state before
                mode = "parked" if self.mode == "live" else "live"
            if mode == "parked":
                seen.update(status=502, content_type="text/html", server="CloudFront", x_cache="Error from cloudfront", sha256="e" * 64, size=900)
            seen.update(self.script.get(n, {}))
            self.probes.append(seen)
            if self.release_at == n:               # the command ends now: wait until it has changed the world, so the count is exact
                self.release.set()
                assert self.applied.wait(20)
        self.clock += 1.0
        seen["wall_end"] = seen["mono_end"] = self.clock
        return seen

    release_at = None

    def run(self, env, want, bound=None):
        self.ran.append((want, bound))
        self.release_at = len(self.probes) + self.run_takes
        assert self.release.wait(20), "the probing did not go on while the command ran"
        self.mode, self.changed_at, self.rev = want[0], len(self.probes) + 1, self.rev + 1
        self.after_run()
        self.applied.set()
        return self.run_result

    def sleep(self, seconds):
        self.clock += 0.0

    def rows(self):
        return [json.loads(line) for line in measure.RECORD.read_text().splitlines()]


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World()
    monkeypatch.setattr(measure, "probe", w.answer)
    monkeypatch.setattr(measure, "RECORD", tmp_path / "edge-measure.jsonl")
    monkeypatch.setattr(measure.time, "sleep", w.sleep)
    monkeypatch.setattr(measure.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(measure.edge_, "find", lambda: "EXAMPLEDIST001")
    monkeypatch.setattr(measure.edge_, "read", lambda d: (w.status, w.etag, {"CacheBehaviors": {"Quantity": len(w.behaviours), "Items": w.behaviours}}))
    monkeypatch.setattr(measure.edge_, "load", lambda: {"open": w.edge_open, "added": {"fingerprint": "f"}, "done": []})

    def holds(config, state):
        if w.check not in ("added", "none"):
            raise measure.Refused(w.check)
        return w.check
    monkeypatch.setattr(measure.edge_, "holds", holds)

    class Journal:
        def __init__(self, changing=False):
            pass

        def load(self):
            return 4, {"published": {"mode": w.mode, "rev": w.rev, "address": IP if w.mode == "live" else None}, "open": w.open,
                       "done": [{"seq": w.rev, "id": f"/change/C{w.rev}", "claimed": "t1", "closed": "t2", "outcome": "accepted", "confirmed": "insync"}]}
    monkeypatch.setattr(measure.origin_, "World", Journal)
    monkeypatch.setattr(measure.origin_, "run", w.run)

    def proved():
        w.proved = len(w.probes) + 1               # the probe number the proof came before
        return TASK, IP
    monkeypatch.setattr(measure.origin_, "proved", proved)
    return w


def go(world, capsys, *argv):
    code = measure.main(list(argv))
    return code, capsys.readouterr().out


def based(world, capsys):
    world.check = "none"
    assert go(world, capsys, "--baseline")[0] == 0
    world.check, world.probes = "added", []


def test_the_baseline_is_taken_before_the_check_and_kept(world, capsys):
    world.check = "none"
    code, out = go(world, capsys, "--baseline")
    (row,) = world.rows()
    assert code == 0 and "BASELINE: /assets/icon-32.png answers 200, image/png, 8763 bytes" in out
    assert row["sha256"] == SHA and row["controls"] == {"/": 200, "/health": 200, "/_wake/status": 200}
    world.check = "added"
    code, out = go(world, capsys, "--baseline")
    assert code == 1 and "the baseline is taken before make edge-check ARGS=--add" in out and len(world.rows()) == 1
    world.check, world.status = "none", "InProgress"
    code, out = go(world, capsys, "--baseline")
    assert code == 1 and "is InProgress, not Deployed" in out and len(world.rows()) == 1


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.script.update({2: {"sha256": "d" * 64}}), "does not answer three times alike with 200"),
    (lambda w: w.script.update({1: {"status": 404}}), "does not answer three times alike with 200"),
    (lambda w: w.script.update({n: {"content_type": "text/html"} for n in (1, 2, 3)}), "does not answer three times alike with 200 and image/png"),
    (lambda w: w.controls.update({"/health": 503}), "a control does not answer 200 today"),
])
def test_a_baseline_that_is_not_steady_is_not_kept(world, capsys, bend, why):
    world.check = "none"
    bend(world)
    code, out = go(world, capsys, "--baseline")
    assert code == 1 and why in out and not measure.RECORD.exists()


def test_compare_wants_the_baselines_bytes_and_the_controls_as_before(world, capsys):
    assert go(world, capsys, "--compare")[0] == 1          # no baseline yet
    based(world, capsys)
    code, out = go(world, capsys, "--compare")
    assert code == 0 and "answers exactly the baseline's bytes three times, with the check's entries in place and first for the path" in out
    world.script = {len(world.probes) + 2: {"sha256": "d" * 64}}
    code, out = go(world, capsys, "--compare")
    assert code == 1 and "does not answer as in the baseline" in out and "make edge-check ARGS=--remove" in out
    world.script, world.controls["/health"] = {}, 502
    code, out = go(world, capsys, "--compare")
    assert code == 1 and "a control does not answer as in the baseline" in out


def test_a_park_is_observed_from_before_its_launch_to_after_its_end(world, capsys):
    based(world, capsys)
    code, out = go(world, capsys, "--park")
    rows = world.rows()
    kinds = [r["kind"] for r in rows]
    assert code == 0 and world.ran == [(("parked", None), None)]
    launch = kinds.index("command-launched")
    before = [r for r in rows[:launch] if r["kind"] == "probe"]
    assert len(before) == 5 and all(r["class"] == "origin" and r["since_launch"] is None for r in before)     # five answers first
    during = [r for r in rows[launch:kinds.index("command-ended")] if r["kind"] == "probe"]
    assert len(during) >= world.run_takes                                                                    # probing went on while the command ran
    summary = rows[-1]
    # probes 1 to 5 before the launch, 6 to 8 while the command runs, 9 and 10 until viewers see the change, errors from 11
    assert summary["kind"] == "summary" and summary["command_result"] == 0 and summary["counts"]["origin"] == 10 and summary["usable"] is True
    assert summary["mover_receipt"]["id"] == "/change/C2" and summary["tail"]["origin"] == 2 and summary["last_in_a_row"] >= 170 and all("sha256" in r for r in before)
    assert summary["first_after"] == 5.0 and summary["last_before"] == 4.0 and summary["controls_after"] == {"/": 200, "/health": 200, "/_wake/status": 200}
    after_end = [r for r in rows[kinds.index("command-ended"):] if r["kind"] == "probe"]
    assert len(after_end) >= 178 and "OBSERVED" in out      # 180 s from the moment the command itself ended and "the first error at 5.0 s" in out and "the last answer of the app at 4.0 s" in out and "NOT USABLE" not in out


def test_a_live_proves_the_task_before_any_probe_and_reports_the_first_answer(world, capsys):
    based(world, capsys)
    world.mode = "parked"
    code, out = go(world, capsys, "--live")
    assert code == 0 and world.proved == 1 and world.ran == [(("live", IP), (TASK, IP))]
    summary = world.rows()[-1]
    assert summary["first_after"] == 5.0 and summary["counts"]["error"] == 10 and "the first answer of the app at 5.0 s" in out


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "check", "none"), "the distribution does not hold the check"),
    (lambda w: setattr(w, "status", "InProgress"), "is InProgress, not Deployed"),
    (lambda w: setattr(w, "check", "the distribution holds part of the check"), "holds part of the check"),
    (lambda w: setattr(w, "edge_open", {"etag": "E2", "attempts": [{}]}), "make edge-check has a change whose outcome is not known"),
    (lambda w: w.behaviours.insert(0, {"PathPattern": "/assets/*", "TargetOriginId": "testrobin-alb"}), "the first behaviour that matches /assets/icon-32.png is /assets/*"),
    (lambda w: w.behaviours.insert(0, {"PathPattern": "assets/*", "TargetOriginId": "testrobin-alb"}), "the first behaviour that matches /assets/icon-32.png is assets/*"),
    (lambda w: w.behaviours.insert(0, {"PathPattern": "assets/icon-32.png", "TargetOriginId": "testrobin-alb"}), "the first behaviour that matches /assets/icon-32.png is assets/icon-32.png"),
    (lambda w: w.behaviours.insert(0, {"PathPattern": "*.png", "TargetOriginId": "testrobin-alb"}), "the first behaviour that matches /assets/icon-32.png is *.png"),
    (lambda w: w.behaviours.insert(0, {"PathPattern": "/assets/icon-3?.png", "TargetOriginId": "testrobin-alb"}), "the first behaviour that matches /assets/icon-32.png is /assets/icon-3?.png"),
    (lambda w: setattr(w, "open", {"seq": 2}), "the mover's journal has an open change"),
    (lambda w: w.controls.update({"/": 500}), "a control does not answer as in the baseline"),
    (lambda w: setattr(w, "mode", "parked"), "the origin name is already parked"),
    (lambda w: w.script.update({3: {"status": 502, "server": "CloudFront", "sha256": "e" * 64}}), "before the change the path answers error, not origin; nothing was launched"),
])
def test_nothing_is_launched_unless_the_start_is_as_it_must_be(world, capsys, bend, why):
    based(world, capsys)
    bend(world)
    code, out = go(world, capsys, "--park")
    assert code == 1 and why in out and world.ran == [] and "command-launched" not in [r["kind"] for r in world.rows()]


def test_an_unexpected_answer_voids_the_observation_and_the_running_command_is_still_waited_for(world, capsys):
    based(world, capsys)
    world.script = {7: {"status": 200, "sha256": "d" * 64}}        # after the launch: not the baseline's bytes, not CloudFront's error
    world.run_takes = 1
    world.release_at = None
    real = world.run

    def run(env, want, bound=None):
        world.ran.append("started")
        world.release.wait(20)
        world.mode, world.rev = want[0], world.rev + 1
        return 0
    measure.origin_.run = run
    threading.Timer(0.2, world.release.set).start()               # the command ends after the observation gave up
    code, out = go(world, capsys, "--park")
    kinds = [r["kind"] for r in world.rows()]
    assert code == 1 and "VOID: probe 7" in out and "is NOT undone" in out
    assert world.mode == "parked" and kinds[-2:] == ["void", "command-ended"] and world.rows()[-1]["result"] == 0


def test_a_command_that_fails_is_recorded_and_the_run_says_not_done(world, capsys):
    based(world, capsys)
    world.run_result = 1
    real = world.run

    def failing(env, want, bound=None):
        world.ran.append((want, bound))
        world.release_at = len(world.probes) + 3
        assert world.release.wait(20)
        world.applied.set()                                        # it changed nothing
        return 1
    measure.origin_.run = failing
    code, out = go(world, capsys, "--park")
    assert code == 1 and world.rows()[-1]["command_result"] == 1 and world.rows()[-1]["usable"] is False
    assert "NOT USABLE as a controlled measurement" in out and "the change's command ended with 1" in out


@pytest.mark.parametrize("seen, kind", [
    ({"status": 200, "content_type": "image/png", "sha256": SHA}, "origin"),
    ({"status": 200, "content_type": "image/png", "sha256": "d" * 64}, "unexpected"),
    ({"status": 200, "content_type": "text/html", "sha256": SHA}, "unexpected"),
    ({"status": 502, "server": "CloudFront"}, "error"), ({"status": 503, "server": "CloudFront"}, "error"), ({"status": 504, "server": "CloudFront"}, "error"),
    ({"status": 502, "server": "uvicorn"}, "unexpected"), ({"status": 403, "server": "CloudFront"}, "unexpected"),
    ({"exit": 28}, "client"), ({"ended": "process-timeout", "exit": None}, "client"),
])
def test_what_counts_as_the_apps_answer_an_error_a_client_failure_and_anything_else(seen, kind):
    row = {"ended": "exit", "exit": 0, "status": None, "content_type": None, "sha256": None, "server": None, **seen}
    assert measure.classify(row, {"content_type": "image/png", "sha256": SHA}) == kind


def test_status_writes_nothing_and_other_arguments_start_nothing(world, capsys):
    based(world, capsys)
    before = measure.RECORD.read_text()
    code, out = go(world, capsys, "--status")
    assert code == 0 and '"kind": "baseline"' in out and measure.RECORD.read_text() == before
    for argv in ([], ["--park", "--live"], ["--cycle"]):
        assert measure.main(argv) == 1 and "usage: edge_measure.py" in capsys.readouterr().err
    assert world.ran == [] and "edge-measure:\n\tpython3 -I deploy/aws/edge_measure.py $(ARGS)\n" in (ROOT / "Makefile").read_text()


def test_the_wrong_header_check_goes_through_the_certificate_checks_own_rule_and_wants_403_twice(world, capsys, monkeypatch):
    calls = {}

    def check(connect=None, **more):
        calls["connect"] = connect
        return 0
    monkeypatch.setattr(measure.served_, "check", check)
    code, out = go(world, capsys, "--wrong-header")
    assert code == 0 and callable(calls["connect"]) and world.rows()[-1] == {"kind": "wrong-header", "at": world.rows()[-1]["at"], "checked": True}
    text = (ROOT / "deploy" / "aws" / "edge_measure.py").read_text()
    assert 'WRONG = "edge-measure-deliberately-wrong-origin-header-value"' in text and "EDGE_ORIGIN_SECRET" not in text


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "check", "none"), "the distribution changed during the observation"),                  # the pair removed after the launch
    (lambda w: setattr(w, "etag", "E9"), "the distribution changed during the observation"),                     # anybody's update
    (lambda w: setattr(w, "rev", w.rev + 1), "not parked revision 2"),                                           # another change of the name as well
    (lambda w: setattr(w, "mode", "live"), "not parked revision 2"),
])
def test_an_observation_during_which_something_else_moved_is_kept_and_not_usable(world, capsys, bend, why):
    """With the pair removed after the launch the controls still answer and the icon comes
    through the load balancer. The run rechecks the distribution and the journal afterwards."""
    based(world, capsys)
    world.lag = 10 ** 6 if "distribution" in why else 2          # with the pair gone the viewer keeps getting the app's bytes
    world.after_run = lambda: bend(world)
    code, out = go(world, capsys, "--park")
    summary = world.rows()[-1]
    assert code == 1 and summary["kind"] == "summary" and summary["usable"] is False and "NOT USABLE as a controlled measurement" in out and why in out


def test_an_observation_that_does_not_end_on_thirty_answers_of_the_new_kind_is_not_usable(world, capsys):
    based(world, capsys)
    world.script = {40: {"ended": "process-timeout", "exit": None, "status": None}}     # one failed request early in the tail: recorded, and the end is steady
    code, out = go(world, capsys, "--park")
    assert code == 0 and world.rows()[-1]["tail"]["client"] == 1 and world.rows()[-1]["last_client"] is not None
    w2 = world
    w2.mode, w2.rev, w2.probes, w2.changed_at, w2.release_at = "live", w2.rev, [], None, None
    w2.release, w2.applied = threading.Event(), threading.Event()
    w2.script = {n: {"ended": "process-timeout", "exit": None, "status": None} for n in (170, 185)}   # failures near the end: the end is not steady
    code, out = go(w2, capsys, "--park")
    assert code == 1 and "last 30 answers are not all the new kind" in out and w2.rows()[-1]["usable"] is False


def test_two_measuring_commands_never_run_at_once(world, capsys):
    import fcntl
    measure.RECORD.parent.mkdir(exist_ok=True)
    with open(measure.RECORD.with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        for argv in ("--baseline", "--compare", "--park", "--live", "--wrong-header"):
            code, out = go(world, capsys, argv)
            assert code == 1 and "another make edge-measure is running; nothing was started" in out
        assert go(world, capsys, "--status")[0] == 0               # reading is never locked out
    assert world.probes == [] and world.ran == []


def test_run_ids_are_never_alike(world, capsys):
    based(world, capsys)
    go(world, capsys, "--park")
    world.release, world.applied, world.changed_at, world.release_at = threading.Event(), threading.Event(), None, None
    go(world, capsys, "--live")
    runs = {r["run"] for r in world.rows() if r["kind"] == "start"}
    assert len(runs) == 2 and all(len(r.rsplit("-", 1)[1]) == 8 for r in runs)


class Slow:
    """A TLS socket whose answer arrives one byte per 0.6 s of the fake clock, however long each read may wait."""
    def __init__(self, clock, data=b"HTTP/1.1 403 Forbidden\r\n\r\n"):
        self.clock, self.data, self.timeouts, self.sent = clock, list(data), [], b""

    def settimeout(self, seconds):
        self.timeouts.append(seconds)

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        self.clock[0] += 0.6
        return bytes([self.data.pop(0)]) if self.data else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_wrong_header_request_keeps_the_checks_one_deadline_at_every_read():
    """One byte every 0.6 s with two seconds left ends after the deadline, not after the whole line."""
    clock = [0.0]
    tls = Slow(clock)

    class Context:
        def wrap_socket(self, raw, server_hostname=None):
            assert server_hostname == "app.testrobin.ai"
            return tls
    left = lambda: 2.0 - clock[0]   # noqa: E731
    with pytest.raises(TimeoutError):
        measure.wrong_status("18.117.5.9", left, connect=lambda where, timeout: Slow(clock), context=Context())
    assert clock[0] <= 2.0 + 0.6 and all(0 < t <= 2.0 for t in tls.timeouts) and b"X-TestRobin-Origin: edge-measure-deliberately-wrong" in tls.sent
    clock[0] = 0.0
    quick = Slow(clock)

    class Quick(Context):
        def wrap_socket(self, raw, server_hostname=None):
            return quick
    assert measure.wrong_status("18.117.5.9", lambda: 60.0 - clock[0], connect=lambda where, timeout: Slow(clock), context=Quick()) == "403"
    with pytest.raises(TimeoutError):                              # with nothing left, nothing is started
        measure.wrong_status("18.117.5.9", lambda: 0.0, connect=lambda where, timeout: pytest.fail("connected after the deadline"), context=Quick())


def test_the_probe_itself_one_bounded_curl_per_request_and_one_request_a_second(monkeypatch, tmp_path):
    """The transport: the real probe() with curl replaced. Baseline's and the controls' requests are paced too."""
    clock, starts, calls = [100.0], [], []
    monkeypatch.setattr(measure.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(measure.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(measure, "_last_start", [None])

    def run(args, capture_output=True, text=True, timeout=None):
        starts.append(clock[0])
        calls.append((args, timeout))
        clock[0] += 0.05
        Path(args[args.index("--output") + 1]).write_bytes(b"png-bytes")
        Path(args[args.index("--dump-header") + 1]).write_text("HTTP/2 100\r\n\r\nHTTP/2 200\r\nserver: uvicorn\r\nX-Cache: Miss from cloudfront\r\n\r\n")

        class R:
            returncode, stdout, stderr = 0, json.dumps({"http_code": 200, "content_type": "image/png", "time_total": 0.04}), ""
        return R
    monkeypatch.setattr(measure.subprocess, "run", run)
    seen = [measure.probe(path) for path in (measure.PATH, "/", "/health", "/_wake/status", measure.PATH, measure.PATH)]
    assert [round(b - a, 6) for a, b in zip(starts, starts[1:])] == [1.0] * 5                   # six requests, a second apart, whatever they ask
    args, timeout = calls[0]
    assert args[0] == "/usr/bin/curl" and args[1] == "-q" and timeout == 12.0 and args[-1] == "https://app.testrobin.ai/assets/icon-32.png"
    for flag, value in (("--max-time", "8.0"), ("--connect-timeout", "4.0"), ("--retry", "0"), ("--max-redirs", "0"), ("--max-filesize", str(1 << 20)), ("--proto", "=https")):
        assert args[args.index(flag) + 1] == value
    assert not {"--insecure", "-k", "--location", "-L", "--compressed"} & set(args)
    assert seen[0]["status"] == 200 and seen[0]["server"] == "uvicorn" and seen[0]["x_cache"] == "Miss from cloudfront" and seen[0]["size"] == 9

    def broken(args, capture_output=True, text=True, timeout=None):
        class R:
            returncode, stdout, stderr = 0, "not json", ""
        return R
    monkeypatch.setattr(measure.subprocess, "run", broken)
    assert measure.probe(measure.PATH)["ended"] == "output-failure"

    def hung(args, capture_output=True, text=True, timeout=None):
        raise measure.subprocess.TimeoutExpired(args, timeout)
    monkeypatch.setattr(measure.subprocess, "run", hung)
    bad = measure.probe(measure.PATH)
    assert bad["ended"] == "process-timeout" and measure.classify(bad, {"content_type": "image/png", "sha256": "x"}) == "client"


def test_a_comparison_during_which_the_distribution_changed_is_not_a_comparison(world, capsys):
    based(world, capsys)
    real = world.answer

    def answer(path):
        if len(world.probes) == 2:
            world.etag = "E3"                                      # somebody's update while the path is being compared
        return real(path)
    measure.probe = answer
    code, out = go(world, capsys, "--compare")
    assert code == 1 and "the distribution changed while it was compared" in out and "COMPARED" not in out
    for bend, why in ((lambda: setattr(world, "status", "InProgress"), "is InProgress, not Deployed"),
                      (lambda: setattr(world, "check", "the distribution holds part of the check: no behaviour for the path"), "holds part of the check")):
        world.status, world.check = "Deployed", "added"
        bend()
        code, out = go(world, capsys, "--compare")                 # in progress, or only a fragment of the check
        assert code == 1 and why in out and "COMPARED" not in out


@pytest.mark.parametrize("pattern, yes", [
    ("/assets/icon-32.png", True), ("assets/icon-32.png", True), ("/assets/*", True), ("assets/*", True), ("*", True), ("/*", True), ("*.png", True),
    ("/assets/icon-3?.png", True), ("/_wake*", False), ("/assets/icon-32.pn", False), ("/Assets/*", False), ("/assets/icon-[3]2.png", False), ("assets", False),
])
def test_a_pattern_applies_as_cloudfront_reads_it(pattern, yes):
    """The leading slash of a pattern is optional."""
    assert measure.matches(pattern) is yes


def test_a_slashless_earlier_pattern_stops_the_comparison_too(world, capsys):
    based(world, capsys)
    world.behaviours.insert(0, {"PathPattern": "assets/*", "TargetOriginId": "testrobin-alb"})
    code, out = go(world, capsys, "--compare")
    assert code == 1 and "the path does not go to the test origin" in out and "COMPARED" not in out
