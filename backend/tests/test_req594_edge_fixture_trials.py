"""REQ-594 clause 6, step 6 part 3, the disposable half: make edge-fixture-trials (deploy/aws/edge_fixture_trials.py),
TC-REQ-594-77.

The command is loaded as it is, on the run tool's own stand-in for AWS (test_req594_edge_fixture_run.py). The edge is a
stand-in too: it asks the REAL fixture handler for the origin's answer and replaces an error by the page with status
503 exactly when the stand-in distribution's configuration holds a custom error response for that code; it can keep an
error for a path for some seconds, lose a request, or answer with an error of its own.
"""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("fixture_run_suite", ROOT / "backend" / "tests" / "test_req594_edge_fixture_run.py")      # its Aws stand-in
trials = load("edge_fixture_trials", ROOT / "deploy" / "aws" / "edge_fixture_trials.py")
run, fixture = trials.run_, trials.run_.fixture_
T0 = 1796166000.0


class Edge:
    """CloudFront in front of the fixture, for one distribution of the AWS stand-in."""
    def __init__(self, aws, state_path):
        self.aws, self.state_path, self.asked, self.stick, self.kept = aws, state_path, [], 0.0, {}
        self.break_path, self.unmapped_code, self.skew, self.touch = None, None, 0.0, None

    def now(self):
        return T0 + self.aws.clock

    def probe(self, base_url, path):
        trials.pace()
        self.asked.append(path)
        state = json.loads(self.state_path.read_text())
        (ident,) = self.aws.mine()["dists"]
        assert base_url == f"https://d{ident.lower()}.cloudfront.net"
        config = self.aws.dists[ident]["config"]
        mapped = {e["ErrorCode"] for e in config["CustomErrorResponses"].get("Items", [])} - {self.unmapped_code}
        page = fixture.neuter((ROOT / "deploy/aws/waking-page/index.html").read_text(encoding="utf-8"))
        seen = {"path": path, "wall_start": self.now(), "wall_end": self.now() + 0.05, "ended": "exit", "exit": 0, "headers": {"x-amz-cf-pop": "FRA56-P1", "x-cache": "Miss from cloudfront"}}
        if self.touch:
            self.touch()
        if path == self.break_path == "client":
            return dict(seen, exit=28, status=None, content_type=None, sha256=None, size=None)
        fixture.RUN = state["run"]
        answer = fixture.handle({"requestContext": {"http": {"method": "GET"}}, "rawPath": path}, lambda: page, self.now() + self.skew)
        if path == self.break_path:                      # an error of the integration, not the fixture's answer
            answer = {"statusCode": 502, "body": "Bad Gateway", "headers": {"Content-Type": "text/html"}}
        kept = self.kept.get(path)
        if kept and self.now() < kept[0]:
            answer = kept[1]
        elif answer["statusCode"] in mapped:
            answer = {"statusCode": 503, "body": page, "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "X-Fixture": state["run"],
                                                                   "X-Fixture-Answer": "page", "X-Fixture-Clock": f"{self.now():.3f}"}}
            if self.stick:
                self.kept[path] = (self.now() + self.stick, answer)
        body = answer["body"].encode()
        seen["headers"].update({k.lower(): v for k, v in answer["headers"].items() if k.lower() in trials.KEPT})
        return dict(seen, status=answer["statusCode"], content_type=answer["headers"]["Content-Type"], sha256=hashlib.sha256(body).hexdigest(), size=len(body))


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = base.Aws()
    monkeypatch.setattr(run.aws_, "aws", w.aws)           # the one function every aws call goes through
    monkeypatch.setattr(run.time, "sleep", w.sleep)
    monkeypatch.setattr(run.time, "monotonic", lambda: w.clock)
    monkeypatch.setattr(run.time, "time", lambda: T0 + w.clock)
    monkeypatch.setattr(run, "STATE", tmp_path / "edge-fixture.json")
    monkeypatch.setattr(trials, "_last_start", [None])
    w.state = tmp_path / "edge-fixture.json"
    w.edge = Edge(w, w.state)
    monkeypatch.setattr(trials, "probe", w.edge.probe)
    assert run.main(["--create"]) == 0
    return w


def go(world, capsys, *argv):
    capsys.readouterr()
    code = trials.main(list(argv))
    return code, capsys.readouterr().out


def record(world):
    return json.loads(world.state.read_text())


def rows(world):
    path = world.state.with_name(f"edge-fixture-trials-{record(world)['run']}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def updates(world):
    return [c for c in world.calls if c[:2] == ["cloudfront", "update-distribution"]]


def test_the_unmapped_phase_shows_each_code_as_the_fixtures_own_answer(world, capsys):
    code, out = go(world, capsys, "--unmapped")
    got = record(world)["trials"]["unmapped"]
    assert code == 0 and "PASSED: phase unmapped" in out and got["passed"] and got["etag"] == got["etag_after"] == "E1"
    token = got["token"]
    assert world.edge.asked == ["/_wake/page", f"/ok/{token}", f"/e/502/{token}", f"/e/503/{token}", f"/e/504/{token}"]
    assert [r["kind"] for r in rows(world)] == ["page:200", "fixture:ok", "fixture:502", "fixture:503", "fixture:504"] and not updates(world)
    assert all(r["phase"] == "unmapped" and r["headers"]["x-amz-cf-pop"] for r in rows(world))


def test_a_502_that_is_not_the_fixtures_own_does_not_pass_as_the_source_of_a_later_page(world, capsys):
    """A viewer 502 alone could be a failure of the integration."""
    world.edge.break_path = "prefix"
    real = world.edge.probe

    def broken(base_url, path):
        world.edge.break_path = path if path.startswith("/e/502/") else None
        return real(base_url, path)
    trials.probe = broken
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and "did NOT pass" in out and "was other (status 502), expected fixture:502" in out and record(world)["trials"]["unmapped"]["passed"] is False
    code, out = go(world, capsys, "--map")
    assert code == 1 and "the unmapped phase has not passed" in out and not updates(world)


def test_a_phase_asks_nothing_unless_the_run_and_its_distribution_are_exactly_as_the_phase_needs(world, capsys):
    code, out = go(world, capsys, "--mapped")
    assert code == 1 and "this phase needs [502, 503, 504]" in out and world.edge.asked == []
    world.dists[base.dist_of(world)]["config"].update(WebACLId="arn:aws:wafv2:x")
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and "config.WebACLId" in out and "nothing was asked" in out and world.edge.asked == []
    world.dists[base.dist_of(world)]["config"].update(WebACLId="")
    world.account = "111111111111"
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and "this caller is 111111111111" in out and world.edge.asked == []
    world.account = base.ACCOUNT
    assert run.main(["--remove"]) == 0
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and "there is no created run" in out and world.edge.asked == []


def test_a_waived_request_is_still_an_unresolved_one_for_the_trials(world, capsys):
    """A waiver resolves nothing, so a run with one is no quiet experiment."""
    state = record(world)
    state["ops"].append({"seq": len(state["ops"]) + 1, "kind": "update", "resource": "log", "operation": "PutRetentionPolicy", "at": "2026-12-02T00:00:00Z",
                         "epoch": 0, "outcome": "unknown", "detail": "TimeoutExpired", "waived": "WAIVED by the operator"})
    world.state.write_text(json.dumps(state))
    assert run.blocking(record(world)) == [] and len(run.open_ops(record(world))) == 1
    for phase in ("--unmapped", "--map"):
        code, out = go(world, capsys, phase)
        assert code == 1 and world.edge.asked == [] and not updates(world)
    code, out = go(world, capsys, "--unmapped")
    assert "waived ones included" in out and "no quiet experiment" in out
    state["ops"].pop()                                 # the same for --map once the unmapped phase has passed: a waived update of the distribution
    world.state.write_text(json.dumps(state))
    assert go(world, capsys, "--unmapped")[0] == 0
    state = record(world)
    state["ops"].append({"seq": len(state["ops"]) + 1, "kind": "update", "resource": "distribution", "operation": "UpdateDistribution", "at": "2026-12-02T00:00:00Z",
                         "epoch": 0, "outcome": "unknown", "detail": "TimeoutExpired", "waived": "WAIVED by the operator"})
    world.state.write_text(json.dumps(state))
    code, out = go(world, capsys, "--map")
    assert code == 1 and "other requests of the run are unresolved, waived ones included" in out and not updates(world)


def test_a_phase_does_not_count_when_the_distribution_changed_during_it(world, capsys):
    def touch():
        world.dists[base.dist_of(world)]["etag"] = "E9"
        world.edge.touch = None
    world.edge.touch = touch
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and "the distribution changed during the phase" in out and record(world)["trials"]["unmapped"]["passed"] is False and len(rows(world)) == 5


def test_map_adds_exactly_the_three_mappings_by_one_conditional_update_after_the_unmapped_phase(world, capsys):
    code, out = go(world, capsys, "--map")
    assert code == 1 and "run --unmapped first" in out and not updates(world)
    go(world, capsys, "--unmapped")
    code, out = go(world, capsys, "--map")
    (sent,) = updates(world)
    config = world.dists[base.dist_of(world)]["config"]
    assert code == 0 and "DONE:" in out and sent[sent.index("--if-match") + 1] == "E1" and record(world)["mapped"] == [502, 503, 504]
    assert config["CustomErrorResponses"] == {"Quantity": 3, "Items": [{"ErrorCode": c, "ResponsePagePath": "/_wake/page", "ResponseCode": "503", "ErrorCachingMinTTL": 0} for c in (502, 503, 504)]}
    assert not run.differs(run.intended(run.names(record(world)["run"]), record(world)["resources"]["url"]["host"], record(world)["resources"]["oac"]["id"], ()),
                           dict(config, CustomErrorResponses={"Quantity": 0}))          # nothing else moved
    assert not run.open_ops(record(world))
    code, out = go(world, capsys, "--map")
    assert code == 0 and len(updates(world)) == 1         # a second --map sends nothing
    assert run.main(["--status"]) == 0 and run.main(["--create"]) == 0 and len(updates(world)) == 1      # the run tool reads the mapped run as intended


@pytest.mark.parametrize("applied", [True, False])
def test_an_unanswered_update_is_settled_only_by_a_reading_that_shows_the_mappings(world, capsys, applied):
    go(world, capsys, "--unmapped")
    real, state = world.aws, {}

    def lost(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"] and not state.get("done"):
            state["done"] = True
            if applied:
                real(*args)
            else:
                world.calls.append(list(args))
            return 1, "", "TimeoutExpired"
        return real(*args)
    run.aws_.aws = lost
    code, out = go(world, capsys, "--map")
    if applied:
        assert code == 0 and "the update against ETag E1 is unknown" in out and record(world)["mapped"] == [502, 503, 504] and not run.open_ops(record(world))
        return
    assert code == 1 and "run --map again" in out and record(world)["mapped"] == [] and len(run.blocking(record(world))) == 1
    code, out = go(world, capsys, "--mapped")
    assert code == 1 and "requests of the run are unresolved" in out and world.edge.asked[5:] == []
    code, out = go(world, capsys, "--map")              # it is not sent again while it is unanswered
    assert code == 1 and "it is not sent again" in out and len(updates(world)) == 1 and record(world)["mapped"] == []
    world.dists[base.dist_of(world)]["config"] = json.loads(json.dumps(run.intended(run.names(record(world)["run"]), record(world)["resources"]["url"]["host"],
                                                                                  record(world)["resources"]["oac"]["id"], (502, 503, 504))))
    world.dists[base.dist_of(world)]["etag"] = "E2"     # it arrives after all
    code, out = go(world, capsys, "--map")
    assert code == 0 and len(updates(world)) == 1 and record(world)["mapped"] == [502, 503, 504] and not run.open_ops(record(world))


def test_mappings_this_run_did_not_send_are_not_taken_as_its_own(world, capsys):
    go(world, capsys, "--unmapped")
    r = record(world)
    wanted = run.intended(run.names(r["run"]), r["resources"]["url"]["host"], r["resources"]["oac"]["id"], (502, 503, 504))
    world.dists[base.dist_of(world)]["config"]["CustomErrorResponses"] = wanted["CustomErrorResponses"]
    code, out = go(world, capsys, "--map")
    assert code == 1 and "holds no request that made them" in out and record(world)["mapped"] == [] and not updates(world)


def mapped_world(world, capsys):
    go(world, capsys, "--unmapped")
    assert go(world, capsys, "--map")[0] == 0
    world.edge.asked.clear()


def test_the_mapped_phase_wants_503_html_and_exactly_the_page_for_each_code(world, capsys):
    mapped_world(world, capsys)
    code, out = go(world, capsys, "--mapped")
    got = record(world)["trials"]["mapped"]
    assert code == 0 and "PASSED: phase mapped" in out and got["passed"] and got["token"] != record(world)["trials"]["unmapped"]["token"]
    assert [r["kind"] for r in rows(world) if r["phase"] == "mapped"] == ["page:200", "fixture:ok", "page:503", "page:503", "page:503"]
    world.edge.unmapped_code = 504                       # the edge does not replace one of them
    code, out = go(world, capsys, "--mapped")
    assert code == 1 and "was fixture:504 (status 504), expected page:503" in out and record(world)["trials"]["mapped"]["passed"] is False


@pytest.mark.parametrize("stick, first_ok", [(0.0, (1.0, 1.0)), (12.0, (3.0, 14.5))])
def test_the_flip_gives_an_interval_for_the_fixed_path_counted_from_a_new_paths_200(world, capsys, stick, first_ok):
    mapped_world(world, capsys)
    world.edge.stick = stick
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 0 and "OBSERVED (an interval" in out and "not a caching time" in out and got["passed"] and got["primed_errors"] >= 3
    assert first_ok[0] <= got["first_ok_after"] <= first_ok[1] and got["last_error_after"] < got["first_ok_after"] and got["pops"] == ["FRA56-P1"]
    flips = [r for r in rows(world) if r["phase"] == "flip"]
    assert len({r["path"] for r in flips if not r.get("fixed")}) == len([r for r in flips if not r.get("fixed")])      # every other path is new
    assert all(b["wall_start"] - a["wall_start"] >= 1.0 for a, b in zip(flips, flips[1:]))                           # one request a second


def test_a_fixed_path_that_keeps_the_error_is_reported_as_still_the_error_not_as_a_time(world, capsys):
    mapped_world(world, capsys)
    world.edge.stick = 10000.0
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 0 and got["first_ok_after"] is None and "still showed the error" in got["why"] and got["last_error_after"] > 60


@pytest.mark.parametrize("bend, why", [
    (lambda w: setattr(w.edge, "skew", 100.0), "INCONCLUSIVE: 0 errors were seen on the fixed path"),      # the origin is past the threshold from the start
    (lambda w: setattr(w.edge, "unmapped_code", 503), "VOID:"),                                                 # the error arrives unmapped
])
def test_a_flip_without_a_primed_error_or_with_another_answer_gives_no_result(world, capsys, bend, why):
    mapped_world(world, capsys)
    real = world.edge.probe

    def later(base_url, path):
        if path.startswith("/flip/"):
            bend(world)
        return real(base_url, path)
    trials.probe = later
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "the flip gives no result" in out and why in out and record(world)["trials"]["flip"]["passed"] is False


def test_a_client_failure_voids_the_flip(world, capsys):
    mapped_world(world, capsys)
    real, n = world.edge.probe, [0]

    def failing(base_url, path):
        n[0] += 1
        world.edge.break_path = "client" if n[0] == 4 else None
        if n[0] == 4:
            world.edge.break_path = path
            seen = real(base_url, path)
            return dict(seen, exit=28, status=None, content_type=None, sha256=None, size=None)
        return real(base_url, path)
    trials.probe = failing
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "VOID:" in out and "was client" in out


def test_status_writes_nothing_and_the_commands_exclude_each_other_and_the_run_tool(world, capsys, monkeypatch):
    go(world, capsys, "--unmapped")
    before, calls = world.state.read_bytes(), len(world.calls)
    code, out = go(world, capsys, "--status")
    assert code == 0 and '"passed": true' in out and world.state.read_bytes() == before and len(world.calls) == calls
    import fcntl
    with open(world.state.with_suffix(".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, out = go(world, capsys, "--map")
        assert code == 1 and "another make edge-fixture or edge-fixture-trials is running" in out and not updates(world)
        assert run.main(["--remove"]) == 1
    capsys.readouterr()
    assert trials.main([]) == 1 and trials.main(["--flip", "x"]) == 1 and trials.main(["--other"]) == 1
    assert "edge-fixture-trials:\n\tpython3 -I deploy/aws/edge_fixture_trials.py $(ARGS)\n" in (ROOT / "Makefile").read_text()


def test_the_real_probe_is_one_curl_get_with_the_whole_body_hashed_and_no_other_process_exists(monkeypatch, tmp_path):
    text = (ROOT / "deploy/aws/edge_fixture_trials.py").read_text()
    assert text.count("subprocess.") == 2 and text.count("subprocess.run(args") == 1 and "Popen" not in text and "os.system" not in text
    body = b"x" * 74846
    seen = {}

    def curl(args, **more):
        seen.update(args=args)
        Path(args[args.index("--output") + 1]).write_bytes(body)
        Path(args[args.index("--dump-header") + 1]).write_text("HTTP/2 503 \r\ncontent-type: text/html\r\nx-cache: Error from cloudfront\r\nx-amz-cf-pop: FRA56-P1\r\nX-Fixture-Answer: page\r\nset-cookie: no\r\n\r\n")
        return type("R", (), {"returncode": 0, "stdout": json.dumps({"http_code": 503, "content_type": "text/html"}), "stderr": ""})()
    monkeypatch.setattr(trials.subprocess, "run", curl)
    monkeypatch.setattr(trials, "_last_start", [None])
    got = trials.probe("https://d1.cloudfront.net", "/e/503/abc")
    assert got["status"] == 503 and got["size"] == 74846 and got["sha256"] == hashlib.sha256(body).hexdigest()
    assert got["headers"] == {"x-cache": "Error from cloudfront", "x-amz-cf-pop": "FRA56-P1", "x-fixture-answer": "page"}
    args = seen["args"]
    assert args[0] == "/usr/bin/curl" and args[-1] == "https://d1.cloudfront.net/e/503/abc" and args[args.index("--retry") + 1] == "0"
    assert int(args[args.index("--max-filesize") + 1]) > 74846 and "--compressed" not in args and "-X" not in args and "--data" not in args
    assert trials.kind(got, "run", hashlib.sha256(body).hexdigest()) == "page:503"



def test_an_answer_is_the_page_or_the_fixtures_own_only_with_every_mark_of_it():
    page = hashlib.sha256(b"page").hexdigest()
    body = hashlib.sha256(fixture.BODIES["503"].encode()).hexdigest()
    seen = {"ended": "exit", "exit": 0, "status": 503, "content_type": "text/html; charset=utf-8", "sha256": page, "headers": {}}
    assert trials.kind(seen, "r1", page) == "page:503" and trials.kind(dict(seen, content_type="text/plain"), "r1", page) == "other"
    own = dict(seen, content_type="text/plain; charset=utf-8", sha256=body, headers={"x-fixture": "r1", "x-fixture-answer": "503"})
    assert trials.kind(own, "r1", page) == "fixture:503"
    assert trials.kind(own, "another-run", page) == "other"                                       # another run's function
    assert trials.kind(dict(own, sha256=hashlib.sha256(b"Service Unavailable").hexdigest()), "r1", page) == "other"     # the status and the header, another body
    assert trials.kind(dict(own, status=502), "r1", page) == "other" and trials.kind(dict(own, exit=28), "r1", page) == "client"


def test_a_refused_update_changes_nothing_and_is_said(world, capsys):
    go(world, capsys, "--unmapped")
    world.fail["cloudfront update-distribution"] = [base.said("PreconditionFailed", "UpdateDistribution")]
    code, out = go(world, capsys, "--map")
    assert code == 1 and "the update was refused (PreconditionFailed)" in out and record(world)["mapped"] == [] and not run.open_ops(record(world))
    assert world.dists[base.dist_of(world)]["config"]["CustomErrorResponses"] == {"Quantity": 0}


def test_the_flip_measures_nothing_without_the_fixtures_200_first(world, capsys):
    mapped_world(world, capsys)
    real = world.edge.probe

    def broken(base_url, path):
        world.edge.break_path = path if path.startswith("/ok/") else None
        return real(base_url, path)
    trials.probe = broken
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "the fixture's 200 did not arrive; nothing was measured" in out and "flip" not in (record(world).get("trials") or {})


def test_errors_seen_only_after_a_new_path_showed_the_200_do_not_prime_the_flip(world, capsys, monkeypatch):
    mapped_world(world, capsys)
    monkeypatch.setattr(trials, "FLIP_AHEAD", 4)         # the threshold comes before three errors can be seen
    world.edge.stick = 10000.0                           # and the fixed path keeps its error long after it
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 1 and "INCONCLUSIVE" in out and got["primed_errors"] in (1, 2) and got["passed"] is False
    assert len([r for r in rows(world) if r["phase"] == "flip" and r.get("fixed") and r["kind"] == "page:503"]) > 3      # it went on showing the error


def test_a_fixed_path_that_shows_the_error_again_after_its_200_voids_the_flip(world, capsys):
    mapped_world(world, capsys)
    real, state = world.edge.probe, {}

    def relapsing(base_url, path):
        if "/fixed-" in path and state.get("ok"):
            return dict(real(base_url, "/e/503/again"), path=path)
        seen = real(base_url, path)
        if "/fixed-" in path and seen["status"] == 200:
            state["ok"] = True
        return seen
    trials.probe = relapsing
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "VOID: the fixed path showed the error again after its 200" in out

