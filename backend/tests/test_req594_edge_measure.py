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
        self.mode, self.changed_at = want[0], len(self.probes) + 1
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
    monkeypatch.setattr(measure.edge_, "read", lambda d: (w.status, "E2", {"the": "config"}))
    monkeypatch.setattr(measure.edge_, "load", lambda: {"open": None, "added": {"fingerprint": "f"}, "done": []})
    monkeypatch.setattr(measure.edge_, "holds", lambda config, state: w.check)
    monkeypatch.setattr(measure.edge_, "found", lambda config: (None, None, []) if w.check == "none" else ({"Id": "x"}, {"PathPattern": "p"}, []))

    class Journal:
        def __init__(self, changing=False):
            pass

        def load(self):
            return 4, {"published": {"mode": w.mode, "rev": 1, "address": IP if w.mode == "live" else None}, "open": w.open}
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


@pytest.mark.parametrize("bend, why", [
    (lambda w: w.script.update({2: {"sha256": "d" * 64}}), "does not answer three times alike with 200"),
    (lambda w: w.script.update({1: {"status": 404}}), "does not answer three times alike with 200"),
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
    assert code == 0 and "answers exactly the baseline's bytes three times, with the check's entries in place" in out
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
    launch = kinds.index("launch")
    before = [r for r in rows[:launch] if r["kind"] == "probe"]
    assert len(before) == 5 and all(r["class"] == "origin" and r["since_launch"] is None for r in before)     # five answers first
    during = [r for r in rows[launch:kinds.index("command-ended")] if r["kind"] == "probe"]
    assert len(during) >= world.run_takes                                                                    # probing went on while the command ran
    summary = rows[-1]
    # probes 1 to 5 before the launch, 6 to 8 while the command runs, 9 and 10 until viewers see the change, errors from 11
    assert summary["kind"] == "summary" and summary["command_result"] == 0 and summary["counts"]["origin"] == 10
    assert summary["first_after"] == 5.0 and summary["last_before"] == 4.0 and summary["controls_after"] == {"/": 200, "/health": 200, "/_wake/status": 200}
    after_end = [r for r in rows[kinds.index("command-ended"):] if r["kind"] == "probe"]
    assert len(after_end) >= 180 and "OBSERVED" in out and "the first error at 5.0 s" in out and "the last answer of the app at 4.0 s" in out


def test_a_live_proves_the_task_before_any_probe_and_reports_the_first_answer(world, capsys):
    based(world, capsys)
    world.mode = "parked"
    code, out = go(world, capsys, "--live")
    assert code == 0 and world.proved == 1 and world.ran == [(("live", IP), (TASK, IP))]
    summary = world.rows()[-1]
    assert summary["first_after"] == 5.0 and summary["counts"]["error"] == 10 and "the first answer of the app at 5.0 s" in out


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w, "check", "none"), "does not hold the check as recorded"),
    (lambda w: setattr(w, "status", "InProgress"), "does not hold the check as recorded"),
    (lambda w: setattr(w, "open", {"seq": 2}), "the mover's journal has an open change"),
    (lambda w: w.controls.update({"/": 500}), "a control does not answer as in the baseline"),
    (lambda w: setattr(w, "mode", "parked"), "the origin name is already parked"),
    (lambda w: w.script.update({3: {"status": 502, "server": "CloudFront", "sha256": "e" * 64}}), "before the change the path answers error, not origin; nothing was launched"),
])
def test_nothing_is_launched_unless_the_start_is_as_it_must_be(world, capsys, bend, why):
    based(world, capsys)
    bend(world)
    code, out = go(world, capsys, "--park")
    assert code == 1 and why in out and world.ran == [] and "launch" not in [r["kind"] for r in world.rows()]


def test_an_unexpected_answer_voids_the_observation_and_the_running_command_is_still_waited_for(world, capsys):
    based(world, capsys)
    world.script = {7: {"status": 200, "sha256": "d" * 64}}        # after the launch: not the baseline's bytes, not CloudFront's error
    world.run_takes = 1
    world.release_at = None
    real = world.run

    def run(env, want, bound=None):
        world.ran.append("started")
        world.release.wait(20)
        world.mode = want[0]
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
    assert code == 1 and world.rows()[-1]["command_result"] == 1 and "the command ended with 1" in out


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
