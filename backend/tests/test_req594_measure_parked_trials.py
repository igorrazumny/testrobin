"""REQ-594 clause 6 (the parked measurement plan, sections 13 and 14): the trials of the
parked measurement. First part: the probe, with the real curl against a server on this machine that answers as the
test says, byte by byte (a raw socket, so that interim header blocks, bodies without a length and cut answers are
exactly what is sent).
"""
import importlib.util
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("measure_parked_trials", ROOT / "deploy" / "aws" / "measure_parked_trials.py")
trials = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trials)

BUCKET = "origin.m0123456789ab.testrobin.ai"
S3_BODY = (f"<html><head><title>404 Not Found</title></head><body><ul>\n<li>Code: NoSuchWebsiteConfiguration</li>\n"
           f"<li>BucketName: {BUCKET}</li>\n<li>RequestId: R1</li></ul></body></html>").encode()


def answer(status, headers, body=b""):
    lines = [f"HTTP/1.1 {status}"] + [f"{k}: {v}" for k, v in headers.items()] + [f"Content-Length: {len(body)}", "Connection: close", "", ""]
    return "\r\n".join(lines).encode() + body


class Server:
    """Answers each connection with what `script(path, send)` sends; counts the paths it was asked."""
    def __init__(self, script):
        self.script, self.asked = script, []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(conn,), daemon=True).start()

    def one(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                more = conn.recv(4096)
                if not more:
                    return
                data += more
            path = data.split(b" ", 2)[1].decode()
            self.asked.append(path)
            self.script(path, conn.sendall)
        except OSError:
            pass
        finally:
            conn.close()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"


@pytest.fixture
def served():
    made = []

    def make(script):
        made.append(Server(script))
        return made[-1]
    yield make
    for s in made:
        s.sock.close()


def test_the_curl_here_ends_bodies_of_unknown_length_and_an_older_one_is_told_apart():
    assert trials.curl_version() >= trials.NEEDS

    def old(args, **kw):
        return subprocess.CompletedProcess(args, 0, "curl 8.3.0 (x86_64) libcurl/8.3.0\n", "")
    assert trials.curl_version(old) == (8, 3, 0) < trials.NEEDS

    def broken(args, **kw):
        raise OSError("no such file")
    assert trials.curl_version(broken) is None


def test_the_origins_answer_and_cloudfronts_error_are_told_apart_with_what_was_seen(served):
    def script(path, send):
        if path == "/origin":
            send(answer("404 Not Found", {"sErVeR": "AmazonS3", "X-Cache": "Error from cloudfront", "x-amz-cf-pop": "ZRH55-P1",
                                          "X-Amz-Cf-Id": "abc==", "x-amz-request-id": "R1", "Age": "3"}, S3_BODY))
        elif path == "/error":
            send(answer("503 Service Unavailable", {"Server": "CloudFront", "X-Cache": "Error from cloudfront"}, b"<html>error</html>"))
        elif path == "/other-bucket":
            send(answer("404 Not Found", {"Server": "AmazonS3"}, S3_BODY.replace(BUCKET.encode(), b"somebody.elses.bucket")))
        elif path == "/fine":
            send(answer("200 OK", {"Server": "AmazonS3"}, b"hello"))
        elif path == "/s3-503":
            send(answer("503 Slow Down", {"Server": "AmazonS3"}, b"slow down"))
    s = served(script)
    seen = trials.probe(s.url("/origin"))
    assert trials.classify(seen, BUCKET) == ("origin-shaped", None)
    assert (seen["ended"], seen["exit"], seen["status"], seen["code"], seen["bucket"]) == ("exit", 0, 404, "NoSuchWebsiteConfiguration", BUCKET)
    assert seen["headers"]["server"] == "AmazonS3" and seen["headers"]["x-amz-cf-pop"] == "ZRH55-P1" and seen["headers"]["age"] == "3"
    assert seen["remote_ip"] == "127.0.0.1" and seen["http_version"] == "1.1" and set(seen["timings"]) == set(trials.TIMINGS)
    assert seen["mono_end"] >= seen["mono_start"] and seen["wall_end"] >= seen["wall_start"] and "RequestId: R1" in seen["body"]
    assert trials.classify(trials.probe(s.url("/error")), BUCKET) == ("error-observed", "503")
    assert trials.classify(trials.probe(s.url("/other-bucket")), BUCKET) == ("unexpected", "404 from AmazonS3")
    assert trials.classify(trials.probe(s.url("/fine")), BUCKET) == ("unexpected", "200 from AmazonS3")
    assert trials.classify(trials.probe(s.url("/s3-503")), BUCKET) == ("unexpected", "503 from AmazonS3"), "an error is CloudFront's only when CloudFront says so"


def test_interim_header_blocks_are_not_the_answer(served):
    def script(path, send):
        send(b"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\nServer: Early\r\n\r\n")
        send(answer("404 Not Found", {"SERVER": "AmazonS3"}, S3_BODY))
    seen = trials.probe(served(script).url("/t/1"))
    assert seen["status"] == 404 and seen["headers"] == {"server": "AmazonS3", "content-length": str(len(S3_BODY)), "connection": "close"}
    assert trials.classify(seen, BUCKET) == ("origin-shaped", None)


@pytest.mark.parametrize("how", ["declared", "undeclared", "chunked"])
def test_a_body_past_the_limit_ends_the_probe_whatever_its_framing(served, how):
    big = b"x" * (trials.BODY_LIMIT * 3)

    def script(path, send):
        if how == "declared":
            send(answer("200 OK", {"Server": "AmazonS3"}, big))
        elif how == "undeclared":
            send(b"HTTP/1.1 200 OK\r\nServer: AmazonS3\r\nConnection: close\r\n\r\n" + big)
        else:
            send(b"HTTP/1.1 200 OK\r\nServer: AmazonS3\r\nTransfer-Encoding: chunked\r\n\r\n")
            for _ in range(48):
                send(b"1000\r\n" + b"x" * 4096 + b"\r\n")
            send(b"0\r\n\r\n")
    seen = trials.probe(served(script).url("/big"))
    assert seen["exit"] == 63 and trials.classify(seen, BUCKET) == ("client", "too-large")
    assert seen["body"] is None or len(seen["body"]) <= trials.KEPT


def test_the_whole_transfer_has_one_limit_whether_headers_or_body_are_slow(served):
    def script(path, send):
        if path == "/slow-headers":
            time.sleep(3)
            send(answer("404 Not Found", {"Server": "AmazonS3"}, S3_BODY))
        else:
            send(b"HTTP/1.1 404 Not Found\r\nServer: AmazonS3\r\nConnection: close\r\n\r\n" + S3_BODY[:-20])
            for _ in range(30):                     # the rest drips: every read succeeds, the transfer never ends in time
                time.sleep(0.2)
                send(b" ")
    s = served(script)
    for path in ("/slow-headers", "/slow-body"):
        began = time.monotonic()
        seen = trials.probe(s.url(path), max_time=1.0, connect=1.0, process=4.0)
        assert time.monotonic() - began < 2.5 and seen["exit"] == 28, path
        assert trials.classify(seen, BUCKET) == ("client", "timeout"), "a client failure outranks the answer's beginning"
    assert seen["status"] == 404 and seen["code"] == "NoSuchWebsiteConfiguration" and seen["bucket"] == BUCKET, "what came is kept as evidence"


def test_the_origins_beginning_followed_by_a_cut_is_a_client_failure(served):
    def script(path, send):
        send(f"HTTP/1.1 404 Not Found\r\nServer: AmazonS3\r\nContent-Length: {len(S3_BODY) + 500}\r\nConnection: close\r\n\r\n".encode() + S3_BODY)
    seen = trials.probe(served(script).url("/cut"))
    assert seen["exit"] == 18 and seen["bucket"] == BUCKET and trials.classify(seen, BUCKET) == ("client", "body-cut")


def test_a_redirect_is_an_answer_and_its_target_is_never_asked(served):
    def script(path, send):
        send(answer("302 Found", {"Server": "CloudFront", "Location": "/elsewhere"}))
    s = served(script)
    seen = trials.probe(s.url("/moved"))
    assert seen["status"] == 302 and s.asked == ["/moved"] and trials.classify(seen, BUCKET) == ("unexpected", "302 from CloudFront")


def test_what_ended_the_process_is_named_as_itself(served, monkeypatch):
    held = threading.Event()

    def script(path, send):
        held.wait(20)
    s = served(script)
    began = time.monotonic()
    seen = trials.probe(s.url("/hang"), max_time=10.0, connect=5.0, process=1.0)
    held.set()
    assert time.monotonic() - began < 3 and (seen["ended"], seen["exit"], seen["timings"]) == ("process-timeout", None, None)
    assert trials.classify(seen, BUCKET) == ("client", "process-timeout")
    left = subprocess.run(["pgrep", "-f", f"127.0.0.1:{s.port}/hang"], capture_output=True, text=True).stdout.split()
    assert left == [], "the child was ended and reaped with the timeout"
    assert trials.classify(trials.probe("http://127.0.0.1:1/none", connect=1.0), BUCKET) == ("client", "connect")
    monkeypatch.setattr(trials, "CURL", "/nonexistent/curl")
    seen = trials.probe(s.url("/x"))
    assert seen["ended"] == "no-program" and trials.classify(seen, BUCKET) == ("client", "no-program")


def test_the_limits_are_cut_at_the_launch_to_the_moment_the_child_must_have_ended_by(served):
    held = threading.Event()
    s = served(lambda path, send: held.wait(20))
    lines = []

    def record(args, **kw):
        lines.append((args, kw["timeout"]))
        return subprocess.run(args, **kw)
    began = time.monotonic()
    seen = trials.probe(s.url("/hang"), max_time=8.0, connect=4.0, process=12.0, run=record, ends=time.monotonic() + 3.0)
    held.set()
    (args, timeout) = lines[0]
    limit = float(args[args.index("--max-time") + 1])
    assert 0.9 < limit <= 1.0 and 1.9 < timeout <= 2.0 and float(args[args.index("--connect-timeout") + 1]) <= limit
    assert seen["exit"] == 28 and time.monotonic() - began < 2.0, "curl ended itself two seconds before the moment, with nobody ending it"
    assert abs(seen["limits"]["max_time"] - limit) < 0.001
    asked = len(s.asked)
    seen = trials.probe(s.url("/late"), run=record, ends=time.monotonic() + 2.4)
    assert seen["ended"] == "not-launched" and len(lines) == 1 and len(s.asked) == asked, "too near: no child, no request"
    assert seen["error"] == "its promised end was too near" and trials.classify(seen, BUCKET) == ("client", "not-launched")
    # the end of what is observed is another moment: a request may reach it and not pass it, and after it none is started
    held.clear()
    began = time.monotonic()
    seen = trials.probe(s.url("/hang"), run=record, ends=time.monotonic() + 30.0, cutoff=time.monotonic() + 1.0)
    held.set()
    limit = float(lines[1][0][lines[1][0].index("--max-time") + 1])
    assert 0.9 < limit <= 1.0 and seen["exit"] == 28 and time.monotonic() - began < 1.5, "cut to the window's end, without the two seconds"
    seen = trials.probe(s.url("/after"), run=record, ends=time.monotonic() + 30.0, cutoff=time.monotonic() + 0.3)
    assert (seen["ended"], seen["error"]) == ("not-launched", "the observation window was over") and len(lines) == 2


def test_a_child_is_started_holding_the_commands_lock_and_keeps_it_when_its_parent_is_killed(served, tmp_path, monkeypatch):
    """No time written beforehand bounds a child; the lock it holds does."""
    import fcntl
    import os
    import signal
    import sys
    connected, release = threading.Event(), threading.Event()

    def script(path, send):
        connected.set()
        release.wait(30)
    s = served(script)
    state = tmp_path / "run.json"
    child = subprocess.Popen([sys.executable, "-c", f"""
import importlib.util, os
os.environ["MEASURE_PARKED_STATE"] = {str(state)!r}
spec = importlib.util.spec_from_file_location("measure_parked", {str(ROOT / "deploy" / "aws" / "measure_parked.py")!r})
mp = importlib.util.module_from_spec(spec); spec.loader.exec_module(mp)
part = mp.trials_part()
with mp.locked():
    part.probe({s.url("/hang")!r}, max_time=20.0, process=25.0, keep=mp.lock_fds())
"""])
    try:
        assert connected.wait(15), "the child's curl reached the server"
        child.send_signal(signal.SIGKILL)                            # the command is killed; only it
        child.wait(10)
        curl = subprocess.run(["pgrep", "-f", f"127.0.0.1:{s.port}/hang"], capture_output=True, text=True).stdout.split()
        assert len(curl) == 1, "its curl is still running"
        monkeypatch.setenv("MEASURE_PARKED_STATE", str(state))
        with pytest.raises(mp.Refused, match="a probe or request of a command that was killed has not ended yet"):
            with mp.locked():
                raise AssertionError("the lock was given while the left-over curl still runs")
        assert mp.main(["--remove"]) == 1, "and so every changing command is refused"
        release.set()                                                # the server lets go; curl ends by itself
        for _ in range(100):
            if not subprocess.run(["pgrep", "-f", f"127.0.0.1:{s.port}/hang"], capture_output=True, text=True).stdout.split():
                break
            time.sleep(0.1)
        with mp.locked():                                            # its last holder is gone: the lock is free
            assert mp.lock_fds() and fcntl.fcntl(mp.lock_fds()[0], fcntl.F_GETFD) >= 0
        assert mp.lock_fds() == ()
        with mp.locked():
            pass                                                     # a command's ordinary end frees it as well
    finally:
        release.set()
        if child.poll() is None:
            child.kill()
        for pid in subprocess.run(["pgrep", "-f", f"127.0.0.1:{s.port}/hang"], capture_output=True, text=True).stdout.split():
            os.kill(int(pid), signal.SIGKILL)


def test_a_command_that_ends_while_something_it_started_still_runs_does_not_take_the_lock_away_from_it(tmp_path, monkeypatch):
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "run.json"))
    with mp.locked():
        left = subprocess.Popen(["sleep", "1.5"], pass_fds=mp.lock_fds())      # as a request that had not ended when the command had to
    try:
        with pytest.raises(mp.Refused, match="has not ended yet"):
            with mp.locked():
                raise AssertionError("the lock was given while what the last command started still runs")
    finally:
        left.wait(10)
    with mp.locked():
        pass


def test_the_change_request_is_started_holding_the_lock_too(tmp_path, monkeypatch):
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "run.json"))
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "{}", ""

    def run_(cmd, **kw):
        seen.update(kw)
        return Done
    monkeypatch.setattr(mp.subprocess, "run", run_)
    with mp.locked():
        mp.aws_once("route53", "change-resource-record-sets")
        assert seen["pass_fds"] == mp.lock_fds() != ()
    mp.aws_once("route53", "change-resource-record-sets")
    assert seen["pass_fds"] == ()


def test_a_write_out_that_does_not_parse_and_a_missing_header_file_are_said(served):
    s = served(lambda path, send: send(answer("404 Not Found", {"Server": "AmazonS3"}, S3_BODY)))

    def garbled(args, **kw):
        r = subprocess.run(args, **kw)
        return subprocess.CompletedProcess(args, r.returncode, "not json", r.stderr)
    seen = trials.probe(s.url("/a"), run=garbled)
    assert seen["timings"] is None and trials.classify(seen, BUCKET) == ("client", "write-out"), "the right answer without its timings is not counted"

    def nothing_written(args, **kw):
        return subprocess.CompletedProcess(args, 0, "{}", "")
    seen = trials.probe(s.url("/b"), run=nothing_written)
    assert seen["ended"] == "output-failure" and trials.classify(seen, BUCKET) == ("client", "output-failure")


def test_the_command_line_takes_no_configuration_no_proxy_no_retry_and_does_not_fail_on_a_status(served):
    lines = []

    def record(args, **kw):
        lines.append(args)
        return subprocess.run(args, **kw)
    s = served(lambda path, send: send(answer("503 Service Unavailable", {"Server": "CloudFront"}, b"e")))
    seen = trials.probe(s.url("/t/abc/1"), run=record)
    (args,) = lines
    assert args[:2] == [trials.CURL, "-q"], "-q first: no ~/.curlrc"
    for pair in (["--noproxy", "*"], ["--retry", "0"], ["--max-redirs", "0"], ["--max-filesize", str(trials.BODY_LIMIT)], ["--proto", "=http"]):
        assert any(args[i:i + 2] == pair for i in range(len(args))), pair
    assert not {"--fail", "-f", "--location", "-L", "--compressed", "--insecure", "-k"} & set(args)
    assert seen["exit"] == 0 and trials.classify(seen, BUCKET) == ("error-observed", "503")


# --- the record and the state's facts about trials (plan section 14) -----------------------------------------------------
import json  # noqa: E402
import os  # noqa: E402

spec = importlib.util.spec_from_file_location("measure_parked", ROOT / "deploy" / "aws" / "measure_parked.py")
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)
part = mp.trials_part()                     # the same file, as measure_parked.py loads it for --trial


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "run.json"))
    state = {"v": mp.VERSION, "run": "0123456789ab", "began": "2026-12-01T10:00:00Z", "zone": {"name": "m0123456789ab.testrobin.ai."}}
    mp.save(state)
    return state


BEGAN = 1796119200.0                        # 2026-12-01T10:00:00Z


def test_the_two_hours_count_from_the_runs_first_resource_and_an_unreadable_anchor_leaves_none(run):
    assert part.budget_left(run, lambda: BEGAN) == 7200.0 and part.budget_left(run, lambda: BEGAN + 7100) == 100.0
    assert part.budget_left(run, lambda: BEGAN + 7200) == 0.0 and part.budget_left(run, lambda: BEGAN + 90000) == 0.0
    assert part.budget_left(run, lambda: BEGAN - 5) == 0.0, "a clock before the anchor is not more budget"
    for bad in ({}, {"began": None}, {"began": "yesterday"}, {"began": 1796119200}):
        assert part.budget_left(bad, lambda: BEGAN) == 0.0


def test_every_line_is_on_disk_when_the_call_returns_and_a_whole_tail_is_appended_to(run, tmp_path):
    record = part.Record(run)
    record.write("trial-start", trial="steady-1-aa", kind="steady")
    on_disk = (tmp_path / "measure-parked-0123456789ab.1.jsonl").read_bytes()       # read while the file is still open
    assert json.loads(on_disk) == {"line": "trial-start", "trial": "steady-1-aa", "kind": "steady"} and on_disk.endswith(b"\n")
    record.write("probe", n=1)
    record.close()
    again = part.Record(mp.load())
    again.write("probe", n=2)
    again.close()
    lines = [json.loads(x) for x in (tmp_path / "measure-parked-0123456789ab.1.jsonl").read_text().splitlines()]
    assert [x["line"] for x in lines] == ["trial-start", "probe", "probe"] and mp.load()["stream"] == {"segment": 1, "closed": []}


def test_a_cut_tail_is_never_appended_to_and_stays_identifiable(run, tmp_path):
    first = tmp_path / "measure-parked-0123456789ab.1.jsonl"
    record = part.Record(run)
    record.write("trial-start", trial="wake-1-aa")
    record.close()
    with open(first, "ab") as f:
        f.write(b'{"line": "probe", "n": 1, "sta')                    # the command died in the middle of a line
    size = first.stat().st_size
    record = part.Record(mp.load())
    assert mp.load()["stream"] == {"segment": 2, "closed": [{"segment": 1, "bytes": size, "whole": False}]}, "in the state before any line"
    record.write("trial-start", trial="wake-2-bb")
    record.close()
    assert first.stat().st_size == size and first.read_bytes().endswith(b'"sta'), "the old evidence is as it was left"
    assert json.loads((tmp_path / "measure-parked-0123456789ab.2.jsonl").read_text())["trial"] == "wake-2-bb"


def test_a_line_that_cannot_be_written_is_an_error_of_its_own(run, tmp_path, monkeypatch):
    record = part.Record(run)
    record.file.close()
    with pytest.raises(part.EvidenceLost, match="a probe line of the record could not be written"):
        record.write("probe", n=1)
    record = part.Record(mp.load())
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(part.EvidenceLost, match="a trial-end line"):
        record.write("trial-end", outcome="valid")
    monkeypatch.undo()
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "run.json"))
    (tmp_path / "measure-parked-0123456789ab.1.jsonl").unlink()
    (tmp_path / "measure-parked-0123456789ab.1.jsonl").mkdir()
    with pytest.raises(part.EvidenceLost, match="the record could not be opened"):
        part.Record(mp.load())


def test_a_trials_id_is_in_the_state_before_use_and_never_given_twice(run):
    a = part.reserve_trial(run, "wake", lambda: 5.0)
    assert mp.load()["trials"] == [a] and a["started"] is False and a["ended"] is None and a["id"].startswith("wake-1-")
    b = part.reserve_trial(run, "wake", lambda: 6.0)                 # the first one failed before its start line
    c = part.reserve_trial(mp.load(), "sleep", lambda: 7.0)
    assert b["id"].startswith("wake-2-") and c["id"].startswith("sleep-3-") and len({a["id"], b["id"], c["id"]}) == 3
    state = mp.load()
    assert part.unfinished(state) == [], "a reserved id without a start line was not a trial"
    state["trials"][1]["started"] = True
    state["trials"][2].update(started=True, ended="valid")
    assert [t["id"] for t in part.unfinished(state)] == [b["id"]]


def test_the_time_of_the_last_probe_is_written_before_each_one_and_never_makes_the_run_quieter(run):
    assert part.quiet_for(run, lambda: 100.0) is None and part.still_probing(run, lambda: 100.0) == 0.0
    part.note_probe(run, lambda: 100.0)
    assert mp.load()["probing"] == {"last_start": 100.0, "active_until": 113.0, "ended": None}, "on disk before the probe goes"
    assert part.still_probing(run, lambda: 105.0) == 8.0 and part.still_probing(run, lambda: 113.0) == 0.0
    assert part.still_probing(run, lambda: -1e9) == 13.0, "it waits no longer than one probe can run"
    # a note whose end was never written (the command was killed): no time written beforehand is taken for the child's end
    assert part.quiet_for(run, lambda: 200.0) == 0.0 and part.quiet_for(run, lambda: 99999.0) == 0.0
    part.probing_over(run, lambda: 300.0)                            # found by the next command: over only now
    assert mp.load()["probing"]["ended"] == 300.0 and part.quiet_for(run, lambda: 420.0) == 120.0
    part.probing_over(run, lambda: 900.0)
    assert mp.load()["probing"]["ended"] == 300.0, "an end that is written stays"
    part.note_probe(run, lambda: 500.0)
    part.probing_over(run, lambda: 501.0)                            # the command's own end, before the last probe's promised end
    assert part.quiet_for(run, lambda: 600.0) == 87.0, "counted from the later of the two"
    assert part.quiet_for(run, lambda: 50.0) == 0.0, "a clock that went back starts a new full wait"
    for broken in ({"probing": {"last_start": 1, "ended": 5.0}}, {"probing": {"active_until": "soon", "ended": 5.0}}, {"probing": {"active_until": 1.0}}):
        assert part.quiet_for(broken, lambda: 500.0) == 0.0


def dig_says(status, flags, answer=(), authority=(), code=0):
    text = (f";; Got answer:\n;; ->>HEADER<<- opcode: QUERY, status: {status}, id: 4711\n"
            f";; flags: {flags}; QUERY: 1, ANSWER: {len(answer)}, AUTHORITY: {len(authority)}, ADDITIONAL: 1\n\n"
            ";; OPT PSEUDOSECTION:\n; EDNS: version: 0, flags:; udp: 4096\n" + "".join(x + "\n" for x in answer) + "\n" + "".join(x + "\n" for x in authority))
    return lambda args, **kw: subprocess.CompletedProcess(args, code, text, "")


NAME = "origin.m0123456789ab.testrobin.ai."
SOA_LINE = "m0123456789ab.testrobin.ai.\t60\tIN\tSOA\tns-1.awsdns-01.org. awsdns-hostmaster.amazon.com. 1 7200 900 1209600 60"


def test_a_name_servers_answer_keeps_its_code_its_flags_its_ttls_and_the_soa():
    seen = part.observe("ns-1.awsdns-01.org", NAME, "A", dig_says("NOERROR", "qr aa", [f"{NAME} 60 IN A 3.5.128.222"]))
    assert seen == {"rcode": "NOERROR", "authoritative": True, "truncated": False, "answers": [{"ttl": 60, "value": "3.5.128.222"}], "soa": None}
    assert part.holds(seen, ["3.5.128.222"]) and not part.holds(seen, [])
    nodata = part.observe("ns-1.awsdns-01.org", NAME, "A", dig_says("NOERROR", "qr aa", authority=[SOA_LINE]))
    assert nodata["answers"] == [] and nodata["soa"] == {"zone": "m0123456789ab.testrobin.ai.", "ttl": 60, "fields":
                                                         ["ns-1.awsdns-01.org.", "awsdns-hostmaster.amazon.com.", "1", "7200", "900", "1209600", "60"]}
    assert part.holds(nodata, []) and not part.holds(nodata, ["3.5.128.222"])
    args = []
    part.observe("ns-1.awsdns-01.org", NAME, "TXT", lambda a, **kw: args.append((a, kw)) or dig_says("NOERROR", "qr aa")(a))
    assert "+norecurse" in args[0][0] and "+tries=1" in args[0][0] and args[0][0][-1] == "@ns-1.awsdns-01.org" and args[0][1]["timeout"] == 5


def test_an_answer_that_is_not_the_servers_own_complete_one_holds_nothing():
    for status, flags in (("SERVFAIL", "qr aa"), ("REFUSED", "qr"), ("NOERROR", "qr"), ("NOERROR", "qr aa tc")):
        seen = part.observe("s", NAME, "A", dig_says(status, flags, [f"{NAME} 60 IN A 3.5.128.222"] if status == "NOERROR" else []))
        assert seen["rcode"] == status and not part.holds(seen, ["3.5.128.222"]) and not part.holds(seen, []), (status, flags)
    assert part.holds(part.observe("s", NAME, "A", dig_says("NXDOMAIN", "qr aa", authority=[SOA_LINE])), [])
    other = part.observe("s", NAME, "A", dig_says("NOERROR", "qr aa", ["elsewhere.testrobin.ai. 60 IN A 3.5.128.222"]))
    assert other == {"unknown": "an answer for another name or type"} and not part.holds(other, [])
    short = dig_says("NOERROR", "qr aa", [f"{NAME} 60 IN A 3.5.128.222"])
    cut = lambda a, **kw: subprocess.CompletedProcess(a, 0, short(a).stdout.replace("ANSWER: 1", "ANSWER: 2"), "")   # noqa: E731
    assert part.observe("s", NAME, "A", cut) == {"unknown": "the answer's lines do not fit its own counts"}
    assert part.observe("s", NAME, "A", dig_says("NOERROR", "qr aa", code=9)) == {"unknown": "dig exit 9"}
    assert part.observe("s", NAME, "A", lambda a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(a, 5))) == {"unknown": "timeout"}
    assert part.observe("s", NAME, "A", lambda a, **kw: (_ for _ in ()).throw(FileNotFoundError())) == {"unknown": "FileNotFoundError"}
    assert part.observe("s", NAME, "A", lambda a, **kw: subprocess.CompletedProcess(a, 0, "", "")) == {"unknown": "no answer header"}
