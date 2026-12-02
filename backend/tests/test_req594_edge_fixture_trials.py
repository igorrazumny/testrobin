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
        self.pop = lambda path: "FRA56-P1"               # the edge location that answers a path; None: the header is missing

    def now(self):
        return T0 + self.aws.clock

    def probe(self, base_url, path, *window):
        self.asked.append(path)
        state = json.loads(self.state_path.read_text())
        (ident,) = self.aws.mine()["dists"]
        assert base_url == f"https://d{ident.lower()}.cloudfront.net"
        config = self.aws.dists[ident]["config"]
        mapped = {e["ErrorCode"] for e in config["CustomErrorResponses"].get("Items", [])} - {self.unmapped_code}
        page = fixture.neuter((ROOT / "deploy/aws/waking-page/index.html").read_text(encoding="utf-8"))
        seen = {"path": path, "wall_start": self.now(), "wall_end": self.now() + 0.05, "mono_start": self.aws.clock, "mono_end": self.aws.clock + 0.05, "ended": "exit", "exit": 0,
                "remote_ip": "203.0.113.1", "headers": {"x-cache": "Miss from cloudfront"}}
        where = self.pop(path)
        if where:
            seen["headers"]["x-amz-cf-pop"] = where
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


def lines(world):
    path = world.state.with_name(f"edge-fixture-trials-{record(world)['run']}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def rows(world):
    return [row for row in lines(world) if "event" not in row]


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

    def broken(base_url, path, *window):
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
    assert code == 1 and "no mapping request of this run explains them" in out and record(world)["mapped"] == [] and not updates(world)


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


@pytest.mark.parametrize("stick, first_ok", [(0.0, (-1.0, 1.0)), (12.0, (3.0, 14.5))])      # with no error kept, the fixed path's 200 is one request beside the new path's
def test_the_flip_gives_an_interval_for_the_fixed_path_counted_from_a_new_paths_200(world, capsys, stick, first_ok):
    mapped_world(world, capsys)
    world.edge.stick = stick
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 0 and "OBSERVED at FRA56-P1 (an interval" in out and "not a caching time" in out and got["passed"] and got["primed_errors"] >= 3
    assert first_ok[0] <= got["first_ok_after"] <= first_ok[1] and got["last_error_after"] < got["first_ok_after"]
    assert [(e["pop"], e["complete"], e["addresses"]) for e in got["edges"]] == [("FRA56-P1", True, ["203.0.113.1"])] and "OBSERVED at FRA56-P1" in out
    flips = [r for r in rows(world) if r["phase"] == "flip"]
    assert len({r["path"] for r in flips if not r.get("fixed")}) == len([r for r in flips if not r.get("fixed")])      # every other path is new
    assert all(b["wall_start"] - a["wall_start"] >= 1.0 for a, b in zip(flips, flips[1:]))                           # one request a second


def test_a_fixed_path_that_keeps_the_error_is_reported_as_still_the_error_not_as_a_time(world, capsys):
    mapped_world(world, capsys)
    world.edge.stick = 10000.0
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 0 and got["first_ok_after"] is None and "still with the error (a lower bound" in got["why"] and got["last_error_after"] > 60


@pytest.mark.parametrize("bend, why", [
    (lambda w: None, "INCONCLUSIVE: at no single named edge location were 3 errors of the fixed path seen before"),      # the origin is past the threshold at once
    (lambda w: setattr(w.edge, "unmapped_code", 503), "VOID:"),                                                 # the error arrives unmapped
])
def test_a_flip_without_a_primed_error_or_with_another_answer_gives_no_result(world, capsys, bend, why, monkeypatch):
    mapped_world(world, capsys)
    monkeypatch.setattr(trials, "FLIP_AHEAD", 0 if why.startswith("INCONCLUSIVE") else 40)
    real = world.edge.probe

    def later(base_url, path, *window):
        if path.startswith("/flip/"):
            bend(world)
        return real(base_url, path)
    trials.probe = later
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "the flip gives no result" in out and why in out and record(world)["trials"]["flip"]["passed"] is False


def test_a_client_failure_voids_the_flip(world, capsys):
    mapped_world(world, capsys)
    real, n = world.edge.probe, [0]

    def failing(base_url, path, *window):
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

    def broken(base_url, path, *window):
        world.edge.break_path = path if path.startswith("/ok/") else None
        return real(base_url, path)
    trials.probe = broken
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "the fixture's 200 with its clock did not arrive; nothing was measured" in out and "flip" not in (record(world).get("trials") or {})


def test_errors_seen_only_after_a_new_path_showed_the_200_do_not_prime_the_flip(world, capsys, monkeypatch):
    mapped_world(world, capsys)
    monkeypatch.setattr(trials, "FLIP_AHEAD", 4)         # the threshold comes before three errors can be seen
    world.edge.stick = 10000.0                           # and the fixed path keeps its error long after it
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 1 and "INCONCLUSIVE" in out and got["edges"][0]["primed_errors"] in (1, 2) and got["edges"][0]["complete"] is False and got["passed"] is False
    assert len([r for r in rows(world) if r["phase"] == "flip" and r.get("fixed") and r["kind"] == "page:503"]) > 3      # it went on showing the error


def test_a_fixed_path_that_shows_the_error_again_after_its_200_voids_the_flip(world, capsys):
    mapped_world(world, capsys)
    real, state = world.edge.probe, {}

    def relapsing(base_url, path, *window):
        if "/fixed-" in path and state.get("ok"):
            return dict(real(base_url, "/e/503/again"), path=path)
        seen = real(base_url, path)
        if "/fixed-" in path and seen["status"] == 200:
            state["ok"] = True
        return seen
    trials.probe = relapsing
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "VOID: at FRA56-P1 the fixed path showed the error again after its 200" in out


@pytest.mark.parametrize("source", ["refused", "disable"])
def test_mappings_are_the_runs_only_by_its_own_mapping_request(world, capsys, source):
    """A refused mapping update, or the run tool's disable, is no evidence that this
    run made the mappings found on the distribution."""
    go(world, capsys, "--unmapped")
    ident = base.dist_of(world)
    if source == "refused":
        world.fail["cloudfront update-distribution"] = [base.said("PreconditionFailed", "UpdateDistribution")]
        assert go(world, capsys, "--map")[0] == 1
    else:
        config = json.loads(json.dumps(world.dists[ident]["config"]))
        config["Enabled"] = False
        state = record(world)
        run.with_config(config, lambda path: run.send(state, "update", "distribution", "UpdateDistribution", "cloudfront", "update-distribution", "--id", ident,
                                                      "--if-match", world.dists[ident]["etag"], "--distribution-config", path))
    r = record(world)
    wanted = run.intended(run.names(r["run"]), r["resources"]["url"]["host"], r["resources"]["oac"]["id"], (502, 503, 504))
    world.dists[ident].update(config=json.loads(json.dumps(wanted)), etag="EFOREIGN", status="Deployed")
    code, out = go(world, capsys, "--map")
    assert code == 1 and "no mapping request of this run explains them" in out and record(world)["mapped"] == []


def test_the_mapping_requests_intent_is_in_the_record_before_it_goes_out(world, capsys):
    go(world, capsys, "--unmapped")
    real, seen = world.aws, {}

    def watching(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            seen.update(record(world)["mapping"], ops=len(record(world)["ops"]))
        return real(*args)
    run.aws_.aws = watching
    assert go(world, capsys, "--map")[0] == 0
    assert seen["if_match"] == "E1" and seen["id"] == base.dist_of(world) and seen["seq"] == seen["ops"] and len(seen["config_sha256"]) == 64


CHANGES = [lambda w, n: w.functions[n].update(CodeSha256="different-code"), lambda w, n: w.functions[n].update(Layers=[{"Arn": "x"}]),
           lambda w, n: w.policies[n].update({"extra": {"Sid": "extra", "Effect": "Allow"}}), lambda w, n: w.urls.update({n: "uother.lambda-url.us-east-2.on.aws"})]


@pytest.mark.parametrize("when, change", [(when, change) for when in ("before", "during") for change in CHANGES]
                         + [("during", lambda w, n: w.functions[n].update(LastModified="2026-12-02T09:00:00.000+0000"))])     # a new write of the function, whatever it wrote
def test_a_fixture_that_changed_before_or_during_a_phase_voids_it(world, capsys, when, change):
    """CloudFront's ETag does not move when the function behind it is changed."""
    name = base.name_of(world)

    def now():
        change(world, name)
        world.edge.touch = None
    if when == "before":
        now()
    else:
        world.edge.touch = now
    code, out = go(world, capsys, "--unmapped")
    assert code == 1 and ("the run's fixture is not as the run made it" in out or "the fixture changed during the phase" in out)
    assert (record(world).get("trials") or {}).get("unmapped", {}).get("passed") is not True
    if when == "before":
        assert world.edge.asked == []


@pytest.mark.parametrize("pops, why", [(lambda path: "ZRH55-P2" if "/fixed-" in path else "FRA56-P1", "locations seen: ['FRA56-P1', 'ZRH55-P2']"), (lambda path: None, "answers without a location")])
def test_the_flip_needs_the_new_path_and_the_fixed_path_at_one_named_edge(world, capsys, pops, why):
    """A fixed path answered in Zurich and new paths answered in Frankfurt are not one comparison."""
    mapped_world(world, capsys)
    world.edge.pop = pops
    code, out = go(world, capsys, "--flip")
    assert code == 1 and "INCONCLUSIVE" in out and why in out and record(world)["trials"]["flip"]["passed"] is False
    assert len([r for r in rows(world) if r["phase"] == "flip"]) > 100       # five 200s of the fixed path at an edge without its control end nothing: the whole window is used


def test_two_edges_are_judged_each_by_itself(world, capsys):
    mapped_world(world, capsys)
    turn = {"n": 0}

    def alternating(path):
        if "/flip/" not in path:
            return "FRA56-P1"
        turn["n"] += 1
        return "FRA56-P1" if (turn["n"] - 1) // 2 % 2 == 0 else "ZRH55-P2"      # each pair of new and fixed path at one location, by turns
    world.edge.pop = alternating
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 0 and sorted(e["pop"] for e in got["edges"] if e["complete"]) == ["FRA56-P1", "ZRH55-P2"] and out.count("OBSERVED at ") == 2


def test_the_flips_times_are_monotonic_and_a_step_of_the_wall_clock_changes_nothing(world, capsys, monkeypatch):
    """A wall clock stepped by two minutes had become two minutes of measured recovery."""
    mapped_world(world, capsys)
    real, offset = world.edge.probe, [0.0]
    monkeypatch.setattr(run.time, "time", lambda: T0 + world.clock + offset[0])

    def stepped(base_url, path, *window):
        seen = real(base_url, path)
        if "/new-" in path and seen["status"] == 200 and offset[0] == 0.0:
            offset[0] = 120.0
        return seen
    trials.probe = stepped
    code, out = go(world, capsys, "--flip")
    assert code == 0 and abs(record(world)["trials"]["flip"]["first_ok_after"]) == pytest.approx(1.0)      # one request apart, as without the step


def test_nothing_is_launched_after_the_window_and_a_late_answer_is_kept_but_not_used(world, capsys):
    mapped_world(world, capsys)
    world.edge.stick = 10000.0
    real, state, launched_late = world.edge.probe, {}, []

    def slow(base_url, path, *window):
        if "deadline" in state and world.clock >= state["deadline"]:
            launched_late.append(path)
        seen = real(base_url, path)
        if path.startswith("/ok/"):
            state["deadline"] = world.clock + trials.FLIP_AHEAD + trials.FLIP_AFTER
        if "/new-" in path and 0 < state["deadline"] - world.clock < 3:
            world.clock += trials.MAX_TIME               # this answer takes the rest of the window and more
            seen.update(mono_end=world.clock, status=500)       # and is no answer of either kind: used, it would void the flip
        return seen
    trials.probe = slow
    code, out = go(world, capsys, "--flip")
    flips = [r for r in rows(world) if r["phase"] == "flip"]
    assert code == 0 and "VOID" not in out and flips[-1]["kind"] == "other"
    assert launched_late == [] and [r["late"] for r in flips].count(True) == 1 and flips[-1]["late"] is True and "/new-" in flips[-1]["path"]


def test_a_slow_first_answer_does_not_end_the_flip_before_a_new_path_was_asked(world, capsys):
    mapped_world(world, capsys)
    real, first = world.edge.probe, [True]

    def slow_first(base_url, path, *window):
        seen = real(base_url, path)
        if first[0] and path.startswith("/ok/"):
            first[0] = False
            world.clock += 19.0
            seen["mono_end"] = world.clock
        return seen
    trials.probe = slow_first
    code, out = go(world, capsys, "--flip")
    assert code == 0 and any("/new-" in path for path in world.edge.asked) and record(world)["trials"]["flip"]["primed_errors"] >= 3


def test_every_answer_is_on_disk_with_its_token_before_the_next_is_asked(world, capsys):
    real, seen = world.edge.probe, []

    def counting(base_url, path, *window):
        seen.append(len(lines(world)))                   # what the file holds when this one is asked
        return real(base_url, path)
    trials.probe = counting
    go(world, capsys, "--unmapped")
    token = record(world)["trials"]["unmapped"]["token"]
    assert seen == [1, 2, 3, 4, 5]                       # the phase's start line, then one line per answer already given
    assert lines(world)[0]["event"] == "start" and lines(world)[-1]["event"] == "result" and all(row["token"] == token for row in lines(world))
    assert lines(world)[0]["pins"]["code_sha256"] == record(world)["resources"]["function"]["code_sha256"]


def test_text_html_is_the_type_itself_with_or_without_parameters():
    page = hashlib.sha256(b"page").hexdigest()
    seen = {"ended": "exit", "exit": 0, "status": 503, "sha256": page, "headers": {}}
    for content_type, expected in (("text/html", "page:503"), ("Text/HTML; charset=utf-8", "page:503"), ("text/html-sandboxed", "other"), ("text/htmlx; a=b", "other"), (None, "other")):
        assert trials.kind(dict(seen, content_type=content_type), "r1", page) == expected


def unanswered_map(world, capsys):
    """The unmapped phase passed and the mapping update went out, unanswered and not applied."""
    go(world, capsys, "--unmapped")
    world.fail["cloudfront update-distribution"] = [(1, "", "TimeoutExpired")]
    assert go(world, capsys, "--map")[0] == 1 and record(world)["mapping"]["if_match"] == "E1"
    r = record(world)
    return json.loads(json.dumps(run.intended(run.names(r["run"]), r["resources"]["url"]["host"], r["resources"]["oac"]["id"], (502, 503, 504))))


@pytest.mark.parametrize("spoil, etag", [(lambda state: state["ops"][-1].update(waived="WAIVED by the operator"), "E2"),          # the request was waived
                                         (lambda state: state["mapping"].update(config_sha256="0" * 64), "E2"),                   # it asked for another configuration
                                         (lambda state: None, "E1")])                                                             # the distribution is still on the ETag it was sent against
def test_mappings_are_explained_only_by_the_unwaived_request_for_exactly_them_on_a_moved_etag(world, capsys, spoil, etag):
    wanted = unanswered_map(world, capsys)
    state = record(world)
    spoil(state)
    world.state.write_text(json.dumps(state))
    world.dists[base.dist_of(world)].update(config=wanted, etag=etag, status="Deployed")
    code, out = go(world, capsys, "--map")
    assert code == 1 and record(world)["mapped"] == [] and len(updates(world)) == 1
    assert "no mapping request of this run explains them" in out or "other requests of the run are unresolved" in out


def test_a_mapping_request_answered_done_is_not_sent_again_when_the_mappings_are_gone(world, capsys):
    go(world, capsys, "--unmapped")
    assert go(world, capsys, "--map")[0] == 0
    ident, state = base.dist_of(world), record(world)
    plain = json.loads(json.dumps(run.intended(run.names(state["run"]), state["resources"]["url"]["host"], state["resources"]["oac"]["id"], ())))
    world.dists[ident].update(config=plain, etag="E7", status="Deployed")          # somebody took the mappings away again
    state["mapped"] = []
    state["trials"]["unmapped"]["etag_after"] = "E7"
    world.state.write_text(json.dumps(state))
    code, out = go(world, capsys, "--map")
    assert code == 1 and "is in the record and the distribution does not show the mappings" in out and len(updates(world)) == 1


def test_a_mapping_request_whose_receipt_was_never_written_is_settled_by_the_same_reading(world, capsys):
    """The process ends after the update applied and before its outcome was saved; the
    record says "sending". The mappings on a moved ETag settle exactly that request; absent, it is not sent again."""
    go(world, capsys, "--unmapped")
    real = world.aws

    def dying(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            real(*args)
            raise SystemExit("killed before the receipt")
        return real(*args)
    run.aws_.aws = dying
    with pytest.raises(SystemExit):
        trials.main(["--map"])
    run.aws_.aws = real
    assert record(world)["ops"][-1]["outcome"] == "sending" and record(world)["mapped"] == []
    code, out = go(world, capsys, "--map")
    assert code == 0 and record(world)["mapped"] == [502, 503, 504] and len(updates(world)) == 1 and not run.open_ops(record(world))


def test_a_mapping_request_left_as_sending_is_not_sent_again_while_the_mappings_are_absent(world, capsys):
    go(world, capsys, "--unmapped")
    real = world.aws

    def dying(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            raise SystemExit("killed before anything applied")
        return real(*args)
    run.aws_.aws = dying
    with pytest.raises(SystemExit):
        trials.main(["--map"])
    run.aws_.aws = real
    code, out = go(world, capsys, "--map")
    assert code == 1 and "it is not sent again" in out and updates(world) == [] and record(world)["mapped"] == []


def test_a_location_where_the_fixed_path_was_not_seen_after_the_control_is_not_complete(world, capsys):
    """From the threshold on the fixed path is answered in Zurich and the new paths stay in Frankfurt.
    Frankfurt has the control and the errors before it and nothing of the fixed path afterwards."""
    mapped_world(world, capsys)
    world.edge.pop = lambda path: "ZRH55-P2" if "/fixed-" in path and world.edge.now() >= int(path.split("/")[2]) - 1 else "FRA56-P1"
    code, out = go(world, capsys, "--flip")
    got = record(world)["trials"]["flip"]
    assert code == 1 and "INCONCLUSIVE" in out and got["passed"] is False and [e["complete"] for e in got["edges"]] == [False, False]
    assert got["edges"][0]["pop"] == "FRA56-P1" and got["edges"][0]["primed_errors"] >= 3 and got["edges"][0]["first_ok_after"] is None


def test_the_real_probe_starts_nothing_after_the_deadline_also_when_its_own_setup_was_slow(monkeypatch):
    """The check is at the place where curl is started, and the start is dated there."""
    clock, started = [4.0], []
    real_directory = trials.tempfile.TemporaryDirectory

    class Slow:
        def __enter__(self):
            self.under = real_directory()
            name = self.under.__enter__()
            clock[0] += 1.0
            return name

        def __exit__(self, *args):
            return self.under.__exit__(*args)

    def curl(args, **more):
        started.append((clock[0], args[args.index("--max-time") + 1], more["timeout"]))
        raise OSError("no curl here")
    monkeypatch.setattr(trials.tempfile, "TemporaryDirectory", Slow)
    monkeypatch.setattr(trials.subprocess, "run", curl)
    monkeypatch.setattr(trials.time, "monotonic", lambda: clock[0])
    assert trials.probe("https://d1.cloudfront.net", "/ok/x", 4.5) is None and started == []
    seen = trials.probe("https://d1.cloudfront.net", "/ok/x", 9.0)                 # 3 s are left when curl starts: its own limit is cut to them
    assert started == [(6.0, "3.0", 8.0)] and seen["mono_start"] == 6.0 and seen["ended"] == "no-program"


def test_a_probe_that_started_nothing_gives_no_answer_and_no_line(world, capsys):
    """The real probe refuses at the place where curl would start; launch hands that on: nothing was asked."""
    before, seen = len(lines(world)), []

    def refusing(base_url, path, deadline):
        seen.append(deadline)
        return None
    trials.probe = refusing
    s = {"base": "https://d1.cloudfront.net", "run": record(world)["run"], "page": "x", "phase": "flip", "token": "t"}
    assert trials.launch(s, "/ok/x", world.clock + 5) is None and seen == [world.clock + 5] and len(lines(world)) == before


def test_the_mapping_update_carries_the_configuration_as_read_with_only_the_error_responses_replaced(world, capsys):
    """Met live on 2026-12-02 (run 1e78ae92): the intended form names the certificate block as the run chose it, and
    CloudFront refuses an update that does not carry its own full form (InvalidViewerCertificate). The stand-in now
    refuses like that; what is sent is the reading with one key replaced."""
    go(world, capsys, "--unmapped")
    ident = base.dist_of(world)
    before = json.loads(json.dumps(world.dists[ident]["config"]))
    real, sent = world.aws, {}

    def watching(*args):
        if list(args[:2]) == ["cloudfront", "update-distribution"]:
            sent.update(json.loads(Path(args[args.index("--distribution-config") + 1].removeprefix("file://")).read_text()))
        return real(*args)
    run.aws_.aws = watching
    assert go(world, capsys, "--map")[0] == 0
    assert sent["ViewerCertificate"] == before["ViewerCertificate"] and "CertificateSource" in sent["ViewerCertificate"]
    assert {k: v for k, v in sent.items() if k != "CustomErrorResponses"} == {k: v for k, v in before.items() if k != "CustomErrorResponses"}
    assert sent["CustomErrorResponses"]["Quantity"] == 3 and before["CustomErrorResponses"] == {"Quantity": 0}
