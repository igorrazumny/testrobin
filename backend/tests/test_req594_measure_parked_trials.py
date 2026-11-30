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
